#!/usr/bin/env python3
"""
costruisci_segnali.py — dal record grezzo ai `Segnali` per decisione_settore.decidi_settore.

    from costruisci_segnali import Contesto, classifica_record, classifica_dataframe

    ctx = Contesto(mapper=mp, collection=collection, serper_key=..., ateco_web_fn=tua_funzione_ateco_web,
                   nis_map={"Energia": {"Energia"}, "Settore alimentare": {"Manifatturiero", "Commercio all'ingrosso e al dettaglio"}})
    r = classifica_record(record, ctx)                 # dict: settore, regola, stato, confidenza, flags, traccia...
    df_out = classifica_dataframe(df, ctx)             # una riga per record; un errore non ferma il batch

Ordine delle operazioni (le più costose per ultime):
  1. R0 sulla denominazione. Se risolve, il web NON viene interrogato (short_circuit_r0).
  2. Codici: ATECO in input (notazione 2022) e ATECO dal web (2025, via ateco_web_fn), ciascuno -> settore.
  3. Web: evidenza (Serper + sito), riassunto dell'attività con l'LLM locale, RAG -> settore_web.
  4. Qualità dell'evidenza web: forte / debole / assente (identità, evidenza sufficiente, omonimia,
     margine del RAG, etichetta generica).
  5. Scelta del codice di riferimento C*: se i due codici discordano, vince quello che concorda col web.
  6. NIS (via tabella di corrispondenza, facoltativa) e storico.

Qualità del web
  assente  nessun testo utile, l'LLM non trova cosa fa l'azienda, o il RAG non trova nulla
  forte    identità >= `identita_minima`, nessuna omonimia, margine RAG >= min_margin, settore non generico
  debole   tutti gli altri casi (il motivo è nei flag)
Identità: "piva" = la P.IVA compare nel sito (home + pagine privacy/contatti/chi siamo, footer compreso);
          "nome" = tutti i termini della denominazione compaiono nella scheda Google o all'inizio del sito.

`ateco_web_fn(record)` deve restituire: una lista di codici (il primo è il primario), oppure
{"primario": "...", "secondari": [...]}, oppure None.
"""
from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import urljoin, urlparse

import requests

from decisione_settore import Segnali, decidi_settore
from r0_denominazione import FORMA_SOCIETARIA, norm, r0_classifica

UA = "Mozilla/5.0 (compatible; segnali/1.0)"
LEGAL_HINTS = ("privacy", "cookie", "note-legali", "note_legali", "legal", "contatti", "contact",
               "chi-siamo", "about", "imprint", "termini", "dove-siamo", "azienda")
RANK_CONF = {None: 0, "bassa": 1, "media": 2, "alta": 3}
RANK_IDENT = {"nessuna": 0, "nome": 1, "piva": 2}


# ----------------------------------------------------------------------------- contesto
@dataclass
class Contesto:
    mapper: Any                                   # Ateco25SectorMapper (servono .lookup e .sector_of)
    collection: Any = None                        # collezione ChromaDB del RAG
    serper_key: str | None = None
    r0_fn: Callable[[Mapping], dict] | None = None
    ateco_web_fn: Callable[[Mapping], Any] | None = None
    web_fn: Callable[..., dict] | None = None     # (nome, comune, website) -> dict di web_evidence
    riassumi_fn: Callable[[str, str], dict] | None = None   # (nome, evidenza) -> dict dell'LLM
    nis_map: dict[str, set[str]] | None = None
    model: str = "qwen2.5:3b"
    min_margin: float = 0.15
    min_sim: float = 0.30
    identita_minima: str = "nome"                 # "piva" | "nome" | "nessuna"
    catch_all: frozenset = frozenset({"Altre società private"})
    cache_dir: str | None = ".cache_serper"
    leggi_sito: bool = True
    usa_web: bool = True
    short_circuit_r0: bool = True
    storico_indipendente: bool = False
    campi: dict = field(default_factory=lambda: {
        "denominazione": "denominazione", "partita_iva": "partita_iva", "codice_fiscale": "codice_fiscale",
        "ateco_input": "codice_ateco", "comune": "comune", "sito": "sito",
        "nis": "settori_nis_autodichiarati", "storico": "settore_originario"})


# ----------------------------------------------------------------------------- utilità
def digits(x) -> str:
    return re.sub(r"\D", "", str(x or ""))


def _vuoto(v) -> bool:
    return v is None or (isinstance(v, float) and v != v) or str(v).strip().lower() in ("", "nan", "none", "n/d", "nd")


def _txt(v) -> str | None:
    return None if _vuoto(v) else str(v).strip()


def _codice_valido(v) -> str | None:
    s = _txt(v)
    return s if s and 2 <= len(digits(s)) <= 6 and re.match(r"^\d", s) else None


def parse_nis(val) -> list[str]:
    """Etichette NIS da lista, stringa serializzata ('[...]') o testo separato da ; o |."""
    if _vuoto(val):
        return []
    if isinstance(val, str):
        try:
            val = ast.literal_eval(val.strip())
        except Exception:
            val = re.split(r"[;|]", val)
    if isinstance(val, (set, tuple)):
        val = list(val)
    if not isinstance(val, list):
        val = [val]
    out = []
    for x in val:
        if isinstance(x, dict):
            x = x.get("settore") or x.get("sector") or x.get("name") or x.get("label")
        if not _vuoto(x):
            out.append(str(x).strip())
    return out


# ----------------------------------------------------------------------------- codici
def _match(mapper, code: str, v2022: bool) -> dict:
    k = digits(code)
    if v2022 and k in mapper.sector_of:               # codice 2022: il tuo mapping è nativo su 2022
        return {"codice": code, "settore": mapper.sector_of[k], "conf": "alta", "metodo": "esatto_2022", "nota": ""}
    m = mapper.lookup(code)
    return {"codice": code, "settore": m.sector, "conf": None if m.confidence == "nessuna" else m.confidence,
            "metodo": m.method, "nota": m.note}


def _codici_web(val) -> tuple[str | None, list[str]]:
    if val is None:
        return None, []
    if isinstance(val, dict):
        prim, sec = val.get("primario"), val.get("secondari") or []
    else:
        lst = [val] if isinstance(val, str) else list(val)
        prim, sec = (lst[0] if lst else None), lst[1:]
    return _codice_valido(prim), [c for c in (_codice_valido(x) for x in sec) if c]


def _scegli_codice(m_in, m_web, sw, flags):
    cand = [m for m in (m_web, m_in) if m and m["settore"]]
    if not cand:
        return None
    if len(cand) == 1:
        return cand[0]
    a, b = cand                                       # a = web (2025), b = input (2022)
    if a["settore"] == b["settore"]:
        return a if RANK_CONF[a["conf"]] >= RANK_CONF[b["conf"]] else b
    if sw in (a["settore"], b["settore"]):
        flags.append("codici_discordanti_web_arbitra")
        return a if a["settore"] == sw else b
    flags.append("codici_discordanti")
    return a


# ----------------------------------------------------------------------------- identità
def _compatta(html: str) -> str:
    return re.sub(r"[\s.\-/]", "", re.sub(r"<[^>]+>", " ", html))


def _contiene(compatto: str, ids: set[str]) -> bool:
    return any(re.search(rf"(?<!\d){re.escape(i)}(?!\d)", compatto) for i in ids)


def sito_cita_identificativi(url: str, ids: set[str], timeout: int = 12, max_pages: int = 4) -> bool | None:
    """True/False se la P.IVA compare nel sito (HTML grezzo, footer compreso); None se il sito non è leggibile."""
    from bs4 import BeautifulSoup
    try:
        s = requests.Session()
        s.headers["User-Agent"] = UA
        r = s.get(url if url.startswith("http") else "https://" + url, timeout=timeout)
        r.raise_for_status()
    except requests.RequestException:
        return None
    if _contiene(_compatta(r.text), ids):
        return True
    host = urlparse(r.url).netloc
    seen, links = {r.url}, []
    for a in BeautifulSoup(r.text, "html.parser").find_all("a", href=True):
        h = urljoin(r.url, a["href"]).split("#")[0]
        if urlparse(h).netloc == host and h not in seen and h not in links and any(
                k in (h + " " + a.get_text(" ", strip=True)).lower() for k in LEGAL_HINTS):
            links.append(h)
    for h in links[: max_pages - 1]:
        try:
            p = s.get(h, timeout=timeout)
            if p.ok and _contiene(_compatta(p.text), ids):
                return True
        except requests.RequestException:
            continue
    return False


def _nome_core(nome: str) -> list[str]:
    n = re.sub(r"[^a-z0-9 ]", " ", FORMA_SOCIETARIA.sub(" ", norm(nome)))
    stop = {"del", "della", "dei", "degli", "delle", "and", "the", "srl", "spa"}
    return [t for t in n.split() if len(t) > 2 and t not in stop]


def verifica_identita(nome: str, ids: set[str], web: dict, site_url: str | None, leggi_sito: bool) -> dict:
    out = {"livello": None, "piva_sul_sito": None}
    if site_url and ids and leggi_sito:
        out["piva_sul_sito"] = sito_cita_identificativi(site_url, ids)
        if out["piva_sul_sito"]:
            out["livello"] = "piva"
            return out
    toks = _nome_core(nome)
    hay = norm(f"{(web.get('kg') or {}).get('title') or ''} {(web.get('site_text') or '')[:1500]}")
    if toks and all(re.search(rf"\b{re.escape(t)}\b", hay) for t in toks):
        out["livello"] = "nome"
    return out


# ----------------------------------------------------------------------------- qualità web
def valuta_qualita(ident: dict, riass: dict | None, rag: dict | None, ctx: Contesto) -> tuple[str, list[str]]:
    if not riass or not rag or not rag.get("top"):
        return "assente", ["web_senza_esito"]
    if not riass.get("evidenza_sufficiente", True):
        return "assente", ["evidenza_insufficiente"]
    flags = []
    if RANK_IDENT.get(ident["livello"] or "nessuna", 0) < RANK_IDENT[ctx.identita_minima]:
        flags.append("identita_non_verificata")
    if riass.get("possibile_omonimia"):
        flags.append("possibile_omonimia")
    if rag["margin"] < ctx.min_margin:
        flags.append("margine_rag_basso")
    if rag["top"] in ctx.catch_all:
        flags.append("settore_web_generico")
    return ("debole" if flags else "forte"), flags


# ----------------------------------------------------------------------------- funzione principale
def _web(ctx: Contesto, nome, comune, website) -> dict:
    if ctx.web_fn:
        return ctx.web_fn(nome, comune, website)
    from web_evidence import get_web_evidence
    return get_web_evidence(nome, ctx.serper_key, comune, website, read_website=ctx.leggi_sito, cache_dir=ctx.cache_dir)


def _riassumi(ctx: Contesto, nome, evidenza) -> dict:
    if ctx.riassumi_fn:
        return ctx.riassumi_fn(nome, evidenza)
    from real_activity import summarize_activity
    return summarize_activity(nome, evidenza, ctx.model)


def costruisci_segnali(record: Mapping[str, Any], ctx: Contesto) -> tuple[Segnali, dict]:
    from rag_evidence import rag_evidence
    c = ctx.campi
    nome = _txt(record.get(c["denominazione"])) or ""
    traccia: dict = {"id": record.get("guid") or record.get("id"), "denominazione": nome}
    flags: list[str] = []

    storico = _txt(record.get(c["storico"]))
    nis_lab = parse_nis(record.get(c["nis"]))
    nis_comp = None
    if ctx.nis_map and nis_lab:
        mappa = {norm(k): set(v) for k, v in ctx.nis_map.items()}
        nis_comp = set()
        for lab in nis_lab:
            if norm(lab) in mappa:
                nis_comp |= mappa[norm(lab)]
            else:
                flags.append(f"nis_etichetta_sconosciuta:{lab}")
        nis_comp = nis_comp or None
    traccia["nis"] = {"dichiarati": nis_lab, "compatibili": sorted(nis_comp or [])}

    # 1. R0
    #r0 = r0_classifica({**record, "denominazione": nome})
    rec_r0 = {**record, "denominazione": nome}
    r0 = ctx.r0_fn(rec_r0) if ctx.r0_fn else r0_classifica(rec_r0)
    traccia["r0"] = r0
    base = dict(r0=r0, storico=storico, storico_indipendente=ctx.storico_indipendente, nis_compatibili=nis_comp)
    if r0["stato"] == "risolto" and ctx.short_circuit_r0:
        return Segnali(**base, flags=flags + ["web_saltato_r0"]), traccia

    # 2. codici
    c_in = _codice_valido(record.get(c["ateco_input"]))
    if not _vuoto(record.get(c["ateco_input"])) and not c_in:
        flags.append("codice_input_non_valido")
    prim_web, sec_web = None, []
    if ctx.ateco_web_fn:
        try:
            prim_web, sec_web = _codici_web(ctx.ateco_web_fn(record))
        except Exception as e:
            flags.append(f"ateco_web_errore:{type(e).__name__}")
    m_in = _match(ctx.mapper, c_in, True) if c_in else None
    m_web = _match(ctx.mapper, prim_web, False) if prim_web else None
    m_sec = [_match(ctx.mapper, x, False) for x in sec_web]

    # 3-4. web, RAG, qualità
    web = riass = rag = ident = None
    qualita, sw = "assente", None
    if ctx.usa_web and nome:
        try:
            web = _web(ctx, nome, _txt(record.get(c["comune"])), _txt(record.get(c["sito"])))
        except Exception as e:
            flags.append(f"web_errore:{type(e).__name__}")
        if web and web.get("evidence_ok"):
            try:
                riass = _riassumi(ctx, nome, web["evidence_text"])
                queries = list(riass.get("descrizioni_ateco") or []) + [riass.get("attivita_reale") or ""]
                rag = rag_evidence(collection=ctx.collection, queries=queries, top_k=5, min_sim=ctx.min_sim)
            except Exception as e:
                flags.append(f"llm_rag_errore:{type(e).__name__}")
            ids = {i for i in (digits(record.get(c["partita_iva"])), digits(record.get(c["codice_fiscale"]))) if len(i) == 11}
            ident = verifica_identita(nome, ids, web, web.get("website"), ctx.leggi_sito)
            qualita, qflags = valuta_qualita(ident, riass, rag, ctx)
            flags += qflags
            sw = rag["top"] if qualita != "assente" and rag else None
        elif web is not None:
            flags.append("evidenza_web_insufficiente")

    # 5. codice di riferimento
    scelto = _scegli_codice(m_in, m_web, sw, flags)
    strum = False
    if scelto:
        from real_activity import _instrumental
        strum = bool(_instrumental(scelto["codice"]))
        if "ELIMINATO" in (scelto["nota"] or ""):
            flags.append("codice_eliminato_2025")

    traccia.update({
        "codici": {"input": m_in, "web_primario": m_web, "web_secondari": m_sec, "scelto": scelto},
        "web": None if not web else {"website": web.get("website"), "evidence_ok": web.get("evidence_ok"),
                                      "evidence_text": web.get("evidence_text"), "identita": ident},
        "riassunto": riass,
        "rag": None if not rag else {"scores": rag["scores"], "margin": rag["margin"], "codes": rag["codes"][:5]},
        "qualita_web": qualita,
    })
    seg = Segnali(
        **base, settore_codice=scelto["settore"] if scelto else None, conf_codice=scelto["conf"] if scelto else None,
        strumentale=strum, settori_secondari={m["settore"] for m in m_sec if m["settore"]},
        settore_web=sw, qualita_web=qualita, candidati_rag=list(rag["scores"])[:3] if rag else [], flags=flags)
    return seg, traccia


def classifica_record(record: Mapping[str, Any], ctx: Contesto, policy: str = "entita") -> dict:
    seg, tr = costruisci_segnali(record, ctx)
    res = decidi_settore(seg, policy=policy)
    return {**res, "id": tr["id"], "traccia": tr}


def classifica_dataframe(df, ctx: Contesto, policy: str = "entita", salva_traccia: bool = False):
    """Una riga per record. Un errore su un record produce stato 'errore' e il batch prosegue."""
    import pandas as pd
    righe = []
    for _, row in df.iterrows():
        try:
            r = classifica_record(row.to_dict(), ctx, policy)
            tr = r.pop("traccia")
            r["flags"] = "; ".join(r["flags"])
            r["candidati"] = "; ".join(r["candidati"])
            if salva_traccia:
                r["traccia_json"] = json.dumps(tr, ensure_ascii=False, default=str)
        except Exception as e:
            r = {"stato": "errore", "motivo": f"{type(e).__name__}: {e}"}
        righe.append(r)
    return pd.concat([df.reset_index(drop=True), pd.DataFrame(righe).add_prefix("sett_")], axis=1)


# ----------------------------------------------------------------------------- auto-test (rete simulata)
def _selftest() -> int:
    global sito_cita_identificativi
    C, T, W, M = "Commercio all'ingrosso e al dettaglio", "Tecnologico", "Altre società private", "Manifatturiero"

    class Mp:  # mapper finto: 2022 nativo + lookup 2025
        sector_of = {"620100": T, "821909": W, "292309": M, "471120": C}
        def lookup(self, code):
            k = digits(code)
            sec = {"62": T, "82": W, "29": M, "47": C, "46": C}.get(k[:2])
            class R: pass
            r = R(); r.sector, r.confidence, r.method, r.note = sec, "media" if sec else "nessuna", "antenato_uniforme", ""
            return r

    class Col:  # RAG finto
        def query(self, query_texts, n_results, where, include):
            M_, D_ = [], []
            for q in query_texts:
                sec = T if "software" in q.lower() else C if re.search(r"supermerc|commercio|discount", q.lower()) else None
                M_.append([{"codice_ateco": "x", "settore": sec, "livello": "Classe", "descrizione": q}] if sec else [])
                D_.append([0.2] if sec else [])
            return {"metadatas": M_, "distances": D_}

    n = {"web": 0}
    def web_fn(nome, comune, website):
        n["web"] += 1
        if "VUOTA" in nome:
            return {"website": None, "kg": {}, "site_text": "", "evidence_text": "", "evidence_ok": False}
        if "ERRORE" in nome:
            raise TimeoutError()
        txt = "sviluppo software gestionale" if "SOFT" in nome else "catena di supermercati discount"
        return {"website": "https://x.it", "kg": {"title": nome}, "site_text": f"{nome} {txt}",
                "evidence_text": f"{nome}: {txt}. " * 8, "evidence_ok": True}
    riass = lambda nome, ev: {"attivita_reale": ev[:60], "descrizioni_ateco": [ev[:60]],
                              "evidenza_sufficiente": True, "possibile_omonimia": "OMONIMA" in nome}
    ctx = Contesto(mapper=Mp(), collection=Col(), web_fn=web_fn, riassumi_fn=riass,
                   ateco_web_fn=lambda rec: rec.get("_web_codes"),
                   nis_map={"Settore ICT": {T}, "Energia": {"Energia"}})

    trovata = {"v": True}
    sito_cita_identificativi = lambda url, ids, **k: trovata["v"]

    def run(rec, **kw):
        return classifica_record(rec, ctx, **kw)

    casi = []
    # 1 R0 risolto: nessuna chiamata web
    n["web"] = 0
    r = run({"denominazione": "COMUNE DI VERONA", "codice_ateco": "84.11.10"})
    casi.append(("R0 senza web", (r["regola"], n["web"]), ("R0", 0)))
    # 2 R2: codice 2022 + web concordi, P.IVA sul sito
    r = run({"denominazione": "ACME SOFT SRL", "partita_iva": "01234567890", "codice_ateco": "62.01.00"})
    casi.append(("R2 concordi", (r["regola"], r["stato"], r["confidenza"]), ("R2", "automatico", "alta")))
    # 3 R9: codice strumentale (82.1) contro web forte
    r = run({"denominazione": "EUROSPIN ITALIA SPA", "partita_iva": "01234567890", "codice_ateco": "82.19.09"})
    casi.append(("R9 strumentale", (r["regola"], r["stato"], r["settore"]), ("R9", "revisione", W)))
    # 4 web vuoto: solo codice
    r = run({"denominazione": "VUOTA SRL", "codice_ateco": "62.01.00"})
    casi.append(("solo codice -> R4", (r["regola"], r["stato"]), ("R4", "provvisorio")))
    # 5 web in errore: il record non si ferma
    r = run({"denominazione": "ERRORE SRL", "codice_ateco": "62.01.00"})
    casi.append(("web in errore", (r["regola"], any(f.startswith("web_errore") for f in r["flags"])), ("R4", True)))
    # 6 identità non verificata e nome assente dalla scheda -> web debole -> R10
    trovata["v"] = False
    r = run({"denominazione": "ALFA", "partita_iva": "01234567890", "codice_ateco": "29.23.09",
             "_web_codes": None})
    ctx.identita_minima = "piva"
    r = run({"denominazione": "BETA SOFT SRL", "partita_iva": "01234567890", "codice_ateco": "29.23.09"})
    casi.append(("web debole -> R10", (r["regola"], "identita_non_verificata" in r["flags"]), ("R10", True)))
    ctx.identita_minima = "nome"
    trovata["v"] = True
    # 7 codici discordanti: il web arbitra
    r = run({"denominazione": "GAMMA SOFT SRL", "partita_iva": "01234567890", "codice_ateco": "29.23.09",
             "_web_codes": ["62.10.00"]})
    casi.append(("codici discordanti", (r["regola"], "codici_discordanti_web_arbitra" in r["flags"]), ("R2", True)))
    # 8 NIS sul web: R8 con confidenza alta
    r = run({"denominazione": "DELTA SOFT SRL", "partita_iva": "01234567890", "codice_ateco": "47.11.20",
             "settori_nis_autodichiarati": "['Settore ICT']"})
    casi.append(("R8 + NIS", (r["regola"], r["confidenza"], r["coerenza_nis"]), ("R8", "alta", "coerente")))
    # 9 etichetta NIS sconosciuta: segnalata e ignorata
    r = run({"denominazione": "DELTA SOFT SRL", "partita_iva": "01234567890", "codice_ateco": "62.01.00",
             "settori_nis_autodichiarati": ["Boh"]})
    casi.append(("NIS sconosciuta", (any(f.startswith("nis_etichetta_sconosciuta") for f in r["flags"]), r["coerenza_nis"]), (True, "assente")))
    # 10 storico
    r = run({"denominazione": "ACME SOFT SRL", "partita_iva": "01234567890", "codice_ateco": "62.01.00", "settore_originario": M})
    casi.append(("esito vs storico", r["esito_vs_storico"], "corretto"))
    # 11 batch con un record rotto
    import pandas as pd
    df = classifica_dataframe(pd.DataFrame([{"denominazione": "ACME SOFT SRL", "codice_ateco": "62.01.00"},
                                            {"denominazione": None, "codice_ateco": None}]), ctx)
    casi.append(("batch", list(df["sett_stato"]), ["automatico", "revisione"]))

    ko = 0
    for nome, got, att in casi:
        ok = got == att
        ko += not ok
        print(f"{'OK ' if ok else 'KO '} {nome:22s} {got}" + ("" if ok else f"   atteso {att}"))
    print(f"\n{len(casi) - ko}/{len(casi)} ok")
    return ko


if __name__ == "__main__":
    raise SystemExit(_selftest())
