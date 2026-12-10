#!/usr/bin/env python3
"""
ateco_resolver.py — Ricava il codice ATECO dichiarato di un'azienda e lo confronta
con l'attività reale desunta dal suo sito web.

Pipeline
  1. ATECO dichiarato  -> Openapi Company API (/IT-advanced/{piva})  [token richiesto]
  2. Attività reale    -> crawling leggero del sito (home + pagine "chi siamo/servizi/prodotti")
  3. Classificazione   -> retrieval TF-IDF sulla struttura ATECO 2025 ISTAT (offline)
                          + (opzionale) LLM che sceglie tra i top-k candidati e motiva
  4. Confronto         -> concordanza a livello di divisione / gruppo / classe / sottocategoria

Dipendenze:  pip install requests beautifulsoup4 pandas openpyxl scikit-learn
Opzionale:   pip install anthropic      (per il re-ranking con LLM)

Variabili d'ambiente:
  OPENAPI_TOKEN       token Bearer di openapi.com (servizio Company)
  ANTHROPIC_API_KEY   se si usa --llm

File ATECO: scaricare da ISTAT "Struttura ATECO 2025 italiano inglese (xlsx)"
  https://www.istat.it/classificazione/documenti-ateco/

Esempi:
  python ateco_resolver.py --piva 12485671007 --url https://openapi.com --ateco-file ateco2025.xlsx
  python ateco_resolver.py --url https://www.esempio.it --ateco-file ateco2025.xlsx --llm
  python ateco_resolver.py --piva 12485671007 --declared-only
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field, asdict
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
load_dotenv()

OPENAPI_TOKEN = os.getenv('OPENAPI_TOKEN')


UA = "Mozilla/5.0 (compatible; ateco-resolver/1.0)"
OPENAPI_BASE = "https://company.openapi.com"
OPENAPI_BASE = "https://test.company.openapi.com/IT-start/"
CODE_RE = re.compile(r"^[A-Z]?\s*\d{2}(\.\d{1,2}){0,2}$")
SUBPAGE_HINTS = ("chi-siamo", "chisiamo", "about", "azienda", "servizi", "services",
                 "prodotti", "products", "attivita", "cosa-facciamo", "soluzioni", "company")


# --------------------------------------------------------------------------- utils
def digits(code: str | None) -> str:
    """'J 62.10.00' -> '621000', '6201' -> '6201'."""
    return re.sub(r"\D", "", code or "")


def match_level(a: str | None, b: str | None) -> str:
    """Livello più fine a cui due codici ATECO coincidono."""
    da, db = digits(a), digits(b)
    levels = [(6, "sottocategoria"), (5, "categoria"), (4, "classe"), (3, "gruppo"), (2, "divisione")]
    for n, name in levels:
        if len(da) >= n and len(db) >= n and da[:n] == db[:n]:
            return name
    return "nessuna"


# --------------------------------------------------------- 1. ATECO dichiarato
def _find_key(obj, keys):
    """Ricerca ricorsiva della prima chiave presente (le risposte API cambiano forma)."""
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and obj[k] not in (None, "", {}):
                return obj[k]
        for v in obj.values():
            r = _find_key(v, keys)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, keys)
            if r is not None:
                return r
    return None


def get_declared_ateco(piva: str, token: str, base: str = OPENAPI_BASE) -> dict:
    r = requests.get(f"{base}/IT-advanced/{piva}",
                     headers={"Authorization": f"Bearer {token}", "User-Agent": UA}, timeout=30)
    r.raise_for_status()
    payload = r.json()
    data = payload.get("data", payload)
    rec = data[0] if isinstance(data, list) and data else data

    ateco = _find_key(rec, ["atecoClassification"]) or {}
    primary = ateco.get("ateco", ateco) if isinstance(ateco, dict) else {}
    code = (primary.get("code") if isinstance(primary, dict) else None) \
        or _find_key(rec, ["codice_ateco", "atecoCode"])
    desc = (primary.get("description") if isinstance(primary, dict) else None) \
        or _find_key(rec, ["descrizione_ateco", "atecoDescription"])

    return {
        "ragione_sociale": _find_key(rec, ["companyName", "denominazione"]),
        "stato": _find_key(rec, ["activityStatus", "stato_attivita"]),
        "ateco_code": code,
        "ateco_description": desc,
        "ateco_secondari": _find_key(ateco, ["secondaryAteco", "secondary"]) if isinstance(ateco, dict) else None,
        "raw": rec,
    }


# ------------------------------------------------------- 2. attività reale (web)
def _clean_text(html: str) -> tuple[str, BeautifulSoup]:
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "svg", "nav", "footer", "form", "iframe"]):
        t.decompose()
    parts = []
    if soup.title:
        parts.append(soup.title.get_text(" ", strip=True))
    for m in soup.find_all("meta", attrs={"name": ["description", "keywords"]}):
        parts.append(m.get("content", ""))
    for m in soup.find_all("meta", attrs={"property": "og:description"}):
        parts.append(m.get("content", ""))
    parts.append(soup.get_text(" ", strip=True))
    text = re.sub(r"\s+", " ", " ".join(parts))
    return text, soup


def crawl_site(url: str, max_pages: int = 5, max_chars: int = 15000) -> dict:
    if not url.startswith("http"):
        url = "https://" + url
    sess = requests.Session()
    sess.headers["User-Agent"] = UA
    host = urlparse(url).netloc
    visited, texts = [], []

    resp = sess.get(url, timeout=20)
    resp.raise_for_status()
    text, soup = _clean_text(resp.text)
    visited.append(resp.url)
    texts.append(text)

    # pagine interne promettenti
    candidates = []
    for a in soup.find_all("a", href=True):
        href = urljoin(resp.url, a["href"]).split("#")[0]
        if urlparse(href).netloc != host or href in visited or href in candidates:
            continue
        low = (href + " " + a.get_text(" ", strip=True)).lower()
        if any(h in low for h in SUBPAGE_HINTS):
            candidates.append(href)

    for href in candidates[: max_pages - 1]:
        try:
            r = sess.get(href, timeout=15)
            if r.ok and "text/html" in r.headers.get("content-type", ""):
                t, _ = _clean_text(r.text)
                visited.append(r.url)
                texts.append(t)
        except requests.RequestException:
            continue

    full = " ".join(texts)
    return {"pages": visited, "text": full[:max_chars]}


# ------------------------------------------------------ 3. classificazione ATECO
@dataclass
class AtecoTable:
    codes: list[str]
    titles: list[str]
    notes: list[str] = field(default_factory=list)

    @staticmethod
    def load_sheet(path: str, sheet: str | int | None = None, verbose: bool = False):
        """Trova il foglio e la colonna con più codici ATECO, ricostruisce l'intestazione
        anche se il file ISTAT ha righe di titolo/nota sopra la tabella.
        Ritorna (DataFrame, nome_colonna_codice, nome_foglio)."""
        import pandas as pd
        sheets = pd.read_excel(path, sheet_name=sheet if sheet is not None else None,
                               header=None, dtype=str)
        if not isinstance(sheets, dict):
            sheets = {sheet: sheets}

        best = None  # (punteggio, foglio, raw, indice_colonna)
        for name, raw in sheets.items():
            raw = raw.fillna("").astype(str).apply(lambda s: s.str.strip())
            for c in raw.columns:
                n = int(raw[c].str.match(CODE_RE).sum())
                # i codici veri contengono punti (01.11.00): penalizza colonne di soli interi (es. ORDINE)
                n += int(raw[c].str.contains(r"\d\.\d", regex=True).sum())
                if raw[c].str.contains(r"(?i)^codice", regex=True).any():
                    n *= 2
                if verbose and n:
                    print(f"[inspect] foglio={name!r} colonna#{c}: {n} codici", file=sys.stderr)
                if best is None or n > best[0]:
                    best = (n, name, raw, c)
        if best is None or best[0] == 0:
            raise ValueError(
                f"Nessun codice ATECO riconosciuto in {path} (fogli: {list(sheets)}). "
                "Controlla di aver scaricato 'Struttura ATECO 2025' (xlsx) e prova --inspect.")
        _, name, raw, cidx = best

        code_mask = raw[cidx].str.match(CODE_RE)
        first = code_mask.idxmax()
        # intestazione = riga più vicina sopra i dati con >=2 celle piene e che non sia
        # una riga di sezione (es. "J | INFORMAZIONE E COMUNICAZIONE")
        def is_header(i):
            cell = raw.loc[i, cidx]
            return (raw.loc[i] != "").sum() >= 2 and len(cell) > 2 and not CODE_RE.match(cell)
        header_row = next((i for i in range(first - 1, -1, -1) if is_header(i)), None)
        if header_row is not None:
            first = header_row + 1
        names, seen = [], set()
        for c in raw.columns:
            h = raw.loc[header_row, c] if header_row is not None else ""
            h = h or f"col{c}"
            while h in seen:
                h += "_"
            seen.add(h)
            names.append(h)
        df = raw.loc[first:].copy()
        df.columns = names
        return df, names[list(raw.columns).index(cidx)], name

    @staticmethod
    def _resolve_col(df, col):
        if col is None:
            return None
        if col in df.columns:
            return col
        if str(col).isdigit() and int(col) < len(df.columns):
            return df.columns[int(col)]
        raise ValueError(f"Colonna {col!r} non trovata. Colonne disponibili: {list(df.columns)}")

    @classmethod
    def from_excel(cls, path: str, code_col: str | None = None, title_col: str | None = None,
                   notes_file: str | None = None, sheet: str | None = None,
                   verbose: bool = False) -> "AtecoTable":
        df, auto_code, sheet_name = cls.load_sheet(path, sheet, verbose)
        code_col = cls._resolve_col(df, code_col) or auto_code
        df = df[df[code_col].str.match(CODE_RE)]

        title_col = cls._resolve_col(df, title_col)
        if title_col is None:
            text_cols = [c for c in df.columns if c != code_col
                         and df[c].str.len().mean() > 8 and not df[c].str.match(CODE_RE).mean() > 0.5]
            if not text_cols:
                raise ValueError(f"Nessuna colonna di titoli trovata. Colonne: {list(df.columns)}")
            ita = [c for c in text_cols if re.search(r"ital", c, re.I)]
            tit = [c for c in text_cols if re.search(r"titol|descr|denomin", c, re.I)
                   and not re.search(r"ingl|engl|tedes|deutsch|german", c, re.I)]
            title_col = (ita or tit or [max(text_cols, key=lambda c: df[c].str.len().mean())])[0]

        df = df[df[title_col] != ""].drop_duplicates(subset=[code_col])
        # titoli di tutti i livelli, per arricchire le foglie con i titoli degli antenati
        by_digits = dict(zip(df[code_col].map(digits), df[title_col]))
        # teniamo solo le foglie: sottocategorie a 6 cifre (o il livello più fine presente)
        depth = df[code_col].map(digits).str.len()
        df = df[depth == depth.max()]
        if df.empty:
            raise ValueError(f"Tabella ATECO vuota dopo il filtraggio (codice={code_col!r}, titolo={title_col!r}).")
        if verbose:
            print(f"[inspect] foglio={sheet_name!r} codice={code_col!r} titolo={title_col!r} "
                  f"righe={len(df)}", file=sys.stderr)
            print(df[[code_col, title_col]].head(5).to_string(index=False), file=sys.stderr)

        # contesto gerarchico: classe, gruppo, divisione (esclusa la categoria, spesso identica alla foglia)
        def ancestors(code):
            d = digits(code)
            seen, out = set(), []
            for n in (4, 3, 2):
                t = by_digits.get(d[:n], "")
                if t and t not in seen:
                    seen.add(t); out.append(t)
            return " ".join(out)
        notes = [ancestors(c) for c in df[code_col]]
        if notes_file:  # note esplicative ISTAT (xlsx) per arricchire il retrieval
            n, ncode, _ = cls.load_sheet(notes_file)
            n = n[n[ncode].str.match(CODE_RE)]
            other = [c for c in n.columns if c != ncode]
            n["_k"] = n[ncode].map(digits)
            n["_t"] = n[other].agg(" ".join, axis=1)
            by = n.groupby("_k")["_t"].agg(" ".join).to_dict()
            notes = [f"{a} {by.get(digits(c), '')}" for a, c in zip(notes, df[code_col])]
        return cls(df[code_col].tolist(), df[title_col].tolist(), notes)


class TfidfClassifier:
    def __init__(self, table: AtecoTable):
        from sklearn.feature_extraction.text import TfidfVectorizer
        self.table = table
        docs = [f"{t} {t} {n}" for t, n in zip(table.titles, table.notes or [""] * len(table.titles))]
        self.vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5),
                                   sublinear_tf=True, min_df=1, lowercase=True)
        self.X = self.vec.fit_transform(docs)

    def top_k(self, text: str, k: int = 10) -> list[dict]:
        from sklearn.metrics.pairwise import linear_kernel
        sims = linear_kernel(self.vec.transform([text]), self.X).ravel()
        idx = sims.argsort()[::-1][:k]
        return [{"code": self.table.codes[i], "title": self.table.titles[i],
                 "score": round(float(sims[i]), 4)} for i in idx]


class EmbeddingClassifier:
    """Retrieval semantico: gestisce sinonimi (software ~ programmazione informatica).
    pip install sentence-transformers  — il modello si scarica al primo uso (~1 GB)."""
    def __init__(self, table: AtecoTable, model: str = "intfloat/multilingual-e5-base",
                 cache: str | None = None):
        import numpy as np
        from sentence_transformers import SentenceTransformer
        self.np, self.table, self.model_name = np, table, model
        self.model = SentenceTransformer(model)
        self.prefix = ("query: ", "passage: ") if "e5" in model else ("", "")
        docs = [f"{self.prefix[1]}{t}. {n}" for t, n in zip(table.titles, table.notes)]
        if cache and os.path.exists(cache):
            self.E = np.load(cache)
        else:
            self.E = self.model.encode(docs, batch_size=64, normalize_embeddings=True,
                                       show_progress_bar=True)
            if cache:
                np.save(cache, self.E)

    def top_k(self, text: str, k: int = 10) -> list[dict]:
        np = self.np
        # il sito è lungo: spezzalo in blocchi, punteggio = max + media sui blocchi
        words = text.split()
        chunks = [" ".join(words[i:i + 200]) for i in range(0, max(len(words), 1), 200)][:30]
        Q = self.model.encode([self.prefix[0] + c for c in chunks], normalize_embeddings=True)
        S = Q @ self.E.T
        sims = 0.5 * S.max(axis=0) + 0.5 * S.mean(axis=0)
        idx = sims.argsort()[::-1][:k]
        return [{"code": self.table.codes[i], "title": self.table.titles[i],
                 "score": round(float(sims[i]), 4)} for i in idx]


def llm_rerank(site_text: str, candidates: list[dict], declared: dict | None,
               model: str = "claude-sonnet-5-5") -> dict:
    import anthropic
    client = anthropic.Anthropic()
    cand = "\n".join(f"- {c['code']}: {c['title']}" for c in candidates)
    decl = (f"{declared.get('ateco_code')} — {declared.get('ateco_description')}"
            if declared and declared.get("ateco_code") else "non disponibile")
    prompt = f"""Sei un esperto della classificazione ATECO 2025 (ISTAT).
Dal testo del sito aziendale descrivi l'attività economica REALMENTE svolta e scegli il codice ATECO 2025 più adatto.
Preferisci un codice tra i candidati; se nessuno è adatto puoi proporne un altro indicandolo esplicitamente.

ATECO dichiarato al Registro Imprese: {decl}

Candidati (retrieval):
{cand}

Testo del sito (estratto):
\"\"\"{site_text[:12000]}\"\"\"

Rispondi SOLO con JSON:
{{"attivita_reale": "1-2 frasi", "ateco_code": "xx.xx.xx", "ateco_title": "...",
  "confidenza": 0.0-1.0, "fuori_candidati": true/false,
  "coerente_con_dichiarato": true/false, "motivazione": "max 3 frasi"}}"""
    msg = client.messages.create(model=model, max_tokens=800,
                                 messages=[{"role": "user", "content": prompt}])
    raw = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    m = re.search(r"\{.*\}", raw, re.S)
    return json.loads(m.group(0)) if m else {"raw": raw}


# ------------------------------------------------------------------------ main
def resolve(piva=None, url=None, ateco_file=None, notes_file=None, use_llm=False,
            k=10, code_col=None, title_col=None, model="claude-sonnet-5-5",
            sheet=None, verbose=False, embed_model=None) -> dict:
    out: dict = {"input": {"piva": piva, "url": url}}

    declared = None
    if piva:
        token = OPENAPI_TOKEN
        if not token:
            out["declared_error"] = "OPENAPI_TOKEN non impostato"
        else:
            try:
                declared = get_declared_ateco(piva, token)
                out["declared"] = {k_: v for k_, v in declared.items() if k_ != "raw"}
            except requests.HTTPError as e:
                out["declared_error"] = f"HTTP {e.response.status_code}: {e.response.text[:200]}"

    if url:
        try:
            site = crawl_site(url)
            out["site_pages"] = site["pages"]
        except requests.RequestException as e:
            out["site_error"] = str(e)
            site = None

        if site and ateco_file:
            table = AtecoTable.from_excel(ateco_file, code_col, title_col, notes_file, sheet, verbose)
            if len(site["text"].strip()) < 200:
                out["site_warning"] = ("Poco testo estratto dal sito: probabilmente è renderizzato in "
                                       "JavaScript, la classificazione sarà poco affidabile.")
            if embed_model:
                cache = f"{os.path.splitext(ateco_file)[0]}.{embed_model.replace('/', '_')}.npy"
                clf = EmbeddingClassifier(table, embed_model, cache)
            else:
                clf = TfidfClassifier(table)
            cands = clf.top_k(site["text"], k)
            out["candidates"] = cands
            if use_llm:
                inferred = llm_rerank(site["text"], cands, declared, model)
            else:
                inferred = {"ateco_code": cands[0]["code"], "ateco_title": cands[0]["title"],
                            "confidenza": cands[0]["score"],
                            "metodo": f"{'embed' if embed_model else 'tfidf'}-top1"}
            out["inferred"] = inferred
            if declared and declared.get("ateco_code"):
                out["match"] = match_level(declared["ateco_code"], inferred.get("ateco_code"))
        elif site and not ateco_file:
            out["site_excerpt"] = site["text"][:1000]
    return out


def main():
    p = argparse.ArgumentParser(description="ATECO dichiarato vs attività reale")
    p.add_argument("--piva", help="Partita IVA / codice fiscale")
    p.add_argument("--url", help="sito web dell'azienda")
    p.add_argument("--ateco-file", help="xlsx struttura ATECO 2025 (ISTAT)")
    p.add_argument("--notes-file", help="xlsx note esplicative ATECO 2025 (opzionale)")
    p.add_argument("--code-col", help="nome o indice (0-based) della colonna codici")
    p.add_argument("--title-col", help="nome o indice (0-based) della colonna titoli")
    p.add_argument("--sheet", help="nome del foglio xlsx (default: autodetect)")
    p.add_argument("--inspect", action="store_true",
                   help="mostra foglio/colonne rilevati nel file ATECO ed esce")
    p.add_argument("--llm", action="store_true", help="re-ranking e descrizione con Claude")
    p.add_argument("--model", default="claude-sonnet-5-5")
    p.add_argument("--embed", nargs="?", const="intfloat/multilingual-e5-base", default=None,
                   metavar="MODEL", help="retrieval semantico con sentence-transformers "
                   "(default: intfloat/multilingual-e5-base)")
    p.add_argument("-k", type=int, default=10)
    p.add_argument("--declared-only", action="store_true")
    a = p.parse_args()

    if a.inspect:
        if not a.ateco_file:
            p.error("--inspect richiede --ateco-file")
        AtecoTable.from_excel(a.ateco_file, a.code_col, a.title_col, a.notes_file, a.sheet, verbose=True)
        return
    if not (a.piva or a.url):
        p.error("serve almeno --piva o --url")
    if a.declared_only:
        a.url = None
    res = resolve(a.piva, a.url, a.ateco_file, a.notes_file, a.llm, a.k,
                  a.code_col, a.title_col, a.model, a.sheet, embed_model=a.embed)
    json.dump(res, sys.stdout, ensure_ascii=False, indent=2, default=str)
    print()


if __name__ == "__main__":
    main()