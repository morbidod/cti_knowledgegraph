#!/usr/bin/env python3
"""
real_activity.py — cosa fa REALMENTE un'azienda e confronto con l'ATECO dichiarato.

Pipeline (2 chiamate Serper per azienda, con cache su disco):
  1. Serper: ricerca "<ragione sociale> <comune> azienda attività" -> knowledge graph, sito ufficiale,
     snippet. Gli aggregatori (ufficiocamerale, registroimprese...) sono ESCLUSI dall'evidenza:
     ripubblicano lo stesso ATECO che vogliamo verificare, il confronto sarebbe circolare.
  2. Lettura leggera del sito ufficiale (crawl_site di ateco_resolver.py, se presente).
  3. LLM locale (Ollama, output JSON vincolato): riassume l'attività reale e la riscrive come 1-3
     descrizioni brevi "in stile ATECO" (es. "Commercio all'ingrosso di prodotti alimentari").
  4. RAG ChromaDB: interroga con quelle descrizioni (testi corti = retrieval migliore del testo del sito).
  5. Verdetto: settore reale vs settore del codice dichiarato, più confronto a livello di divisione ATECO.

Verdetti:  coerente | coerente_codice_diverso | divergente | indeterminato
Flag:      ateco_strumentale (holding, direzione aziendale, supporto ufficio, immobiliare: il
           mismatch è atteso se l'entità legale è la società di servizio di un gruppo),
           possibile_omonimia, evidenza_debole

Env: SERPER_API_KEY
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field, asdict
from urllib.parse import urlparse

import requests

from rag_evidence import rag_evidence

SERPER_URL = "https://google.serper.dev/search"
OLLAMA_URL = "http://localhost:11434/api/chat"

# siti che ripubblicano dati camerali / ATECO: non sono evidenza indipendente
AGGREGATORS = (
    "ufficiocamerale", "registroimprese", "infocamere", "fatturatoitalia", "informazione-aziende",
    "companyreports", "reportaziende", "cerved", "opencorporates", "dnb.com", "atoka", "creditsafe",
    "ilsole24ore.com/azienda", "paginegialle", "paginebianche", "tuttitalia",
    "aziende.it", "europages", "kompass", "ateco", "istat.it",
)
SOCIAL = ("facebook.com", "instagram.com", "twitter.com", "x.com", "linkedin.com", "youtube.com",
          "tiktok.com", "indeed.", "glassdoor.", "trustpilot.", "pinterest.")

# prefissi ATECO "strumentali": l'attività dichiarata non coincide con il business del brand
INSTRUMENTAL = {
    "64.2": "società di partecipazione (holding)",
    "70.1": "direzione aziendale / sedi centrali",
    "82.1": "supporto alle funzioni d'ufficio",
    "68":   "attività immobiliari",
    "66.3": "gestione fondi",
}

ENDPOINTS_LLM = {
    "jan": {
        "url": os.getenv("JAN_API_URL", "http://127.0.0.1:1337/v1/chat/completions"),
        "model": os.getenv("JAN_MODEL", "Jan-v3_5-4B-Q4_K_M"),
        "api_key": os.getenv("JAN_API_KEY", "LA_TUA_API_KEY"),
    },
    "ollama": {
        "url": os.getenv("OLLAMA_OPENAI_URL", "http://127.0.0.1:11434/v1/chat/completions"),
        "model": os.getenv("OLLAMA_MODEL", "qwen2.5:3b"),
        "api_key": "ollama",
    },
}

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "auto")
# ------------------------------------------------------------------------------ utils
def _digits(c) -> str:
    return re.sub(r"\D", "", str(c or ""))


def _domain(u: str) -> str:
    return urlparse(u).netloc.lower().removeprefix("www.")


def _is_noise(url: str) -> bool:
    d = url.lower()
    return any(a in d for a in AGGREGATORS) or any(s in _domain(url) for s in SOCIAL)


def _instrumental(code: str) -> str | None:
    d = _digits(code)
    for pref, label in INSTRUMENTAL.items():
        if d.startswith(_digits(pref)):
            return label
    return None


# --------------------------------------------------------------------------- 1. Serper
def serper(q: str, api_key: str, gl: str = "it", hl: str = "it", num: int = 10,
           cache_dir: str | None = ".cache_serper") -> dict:
    key = hashlib.sha1(f"{q}|{gl}|{hl}|{num}".encode()).hexdigest()
    path = os.path.join(cache_dir, key + ".json") if cache_dir else None
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    r = requests.post(SERPER_URL, timeout=30,
                      headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                      json={"q": q, "gl": gl, "hl": hl, "num": num})
    r.raise_for_status()
    data = r.json()
    if path:
        os.makedirs(cache_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    return data


def gather_web_evidence(name: str, api_key: str, comune: str | None = None, website: str | None = None,
                        cache_dir: str | None = ".cache_serper", max_snippets: int = 6) -> dict:
    q = " ".join(x for x in [name, comune or "", "azienda attività chi siamo"] if x)
    data = serper(q, api_key, cache_dir=cache_dir)
    kg = data.get("knowledgeGraph") or {}
    organic = data.get("organic") or []

    site = website or kg.get("website")
    if not site:
        site = next((o["link"] for o in organic if o.get("link") and not _is_noise(o["link"])
                     and "wikipedia" not in o["link"]), None)

    snippets = []
    for o in organic:
        link = o.get("link", "")
        if link and not _is_noise(link):
            s = f"{o.get('title', '')}. {o.get('snippet', '')}".strip()
            if s and s not in snippets:
                snippets.append(s)
    ans = data.get("answerBox") or {}
    return {
        "website": site,
        "kg_title": kg.get("title"),
        "kg_type": kg.get("type"),
        "kg_description": kg.get("description"),
        "answer_box": ans.get("answer") or ans.get("snippet"),
        "snippets": snippets[:max_snippets],
        "query": q,
    }


def read_site(url: str | None, max_chars: int = 2500) -> str:
    if not url:
        return ""
    try:
        from ateco_resolver import crawl_site
        return crawl_site(url, max_pages=4, max_chars=max_chars)["text"]
    except Exception:
        return ""                                   # sito JS / bloccato: restano gli snippet


def build_evidence_text(name: str, web: dict, site_text: str, limit: int = 3800) -> str:
    parts = []
    if web.get("kg_description"):
        parts.append(f"[Scheda Google] {web.get('kg_title', '')} ({web.get('kg_type', '')}): {web['kg_description']}")
    if web.get("answer_box"):
        parts.append(f"[Risposta] {web['answer_box']}")
    if site_text:
        parts.append(f"[Sito ufficiale {web.get('website', '')}] {site_text}")
    if web.get("snippets"):
        parts.append("[Risultati di ricerca]\n" + "\n".join(f"- {s}" for s in web["snippets"]))
    return "\n\n".join(parts)[:limit]


# ----------------------------------------------------------------------------- 2. LLM

def summarize_activity(
    company_name: str,
    evidence_text: str,
    model: str | None = None,
    provider: str = LLM_PROVIDER,
    timeout: int = 60,
) -> dict:
    """Restituisce il dict atteso da costruisci_segnali.py usando Jan AI o Ollama."""
    sintesi = summarize_activity_slm(
        company_name=company_name,
        evidence_text=evidence_text,
        provider=provider,
        timeout=timeout,
    )
    return {
        "attivita_reale": sintesi,
        "descrizioni_ateco": [sintesi] if sintesi else [],
        "evidenza_sufficiente": bool(sintesi),
        "possibile_omonimia": False,
    }





def _chiama_chat_locale(messages: list[dict], provider: str = LLM_PROVIDER,
                       max_tokens: int = 180, timeout: int = 60) -> str:
    """Invia una richiesta OpenAI-compatible a Ollama o Jan AI (con fallback se provider='auto')."""
    ordine = ["jan", "ollama"] if provider == "auto" else [provider]
    ultimo_err = None

    for prov in ordine:
        cfg = ENDPOINTS_LLM[prov]
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg['api_key']}",
        }
        payload = {
            "model": cfg["model"],
            "messages": messages,
            "temperature": 0,
            "max_tokens": max_tokens,
            "stream": False,
        }
        try:
            r = requests.post(cfg["url"], headers=headers, json=payload, timeout=timeout)
            r.raise_for_status()
            data = r.json()
            return data["choices"][0]["message"]["content"].strip()
        except Exception as e:
            ultimo_err = e
            continue

    raise RuntimeError(f"Nessun server LLM locale ({ordine}) ha risposto: {ultimo_err}")


def summarize_activity_slm(
    company_name: str,
    evidence_text: str,
    provider: str = LLM_PROVIDER,
    timeout: int = 60,
) -> str:
    """Distilla dal testo web una descrizione tecnica oggettiva (1 frase) in stile ATECO."""
    if not evidence_text or not evidence_text.strip():
        return ""

    prompt = (
        f'Testo estratto dal web:\n"""{evidence_text[:3000]}"""\n\n'
        "Scrivi SOLO una descrizione tecnica e oggettiva di massimo 1 frase che "
        "indichi l'attività economica principale o i servizi erogati da questa azienda.\n"
        "REGOLE:\n"
        "- Mantieni sempre la natura giuridica o settoriale dell'attività se presente (es. assicurativa, bancaria, sanitaria, di trasporto, manifatturiera).\n"
        "- NON nominare mai l'azienda, la ragione sociale o i clienti/destinatari.\n"
        "- Inizia direttamente con l'attività in forma nominale o all'infinito "
        "(es. 'Progettazione e fornitura di...', 'Fabbricazione di...', 'Erogazione di servizi di...').\n"
        "- Usa un linguaggio tecnico e oggettivo come una voce Istat ATECO.\n"
        "- Rispondi solo con la declaratoria."
    )

    messages = [
        {
            "role": "system",
            "content": "Sei un analista camerale. Sintetizza l'attività economica reale di un'impresa in italiano formale ed essenziale.",
        },
        {"role": "user", "content": prompt},
    ]

    try:
        sintesi = _chiama_chat_locale(messages, provider=provider, max_tokens=180, timeout=timeout)
        return re.sub(r"\s+", " ", sintesi)
    except Exception as e:
        print(f"[WARN SLM] Sintesi fallita ({e})")
        return ""

# --------------------------------------------------------------------------- 3. verdetto
@dataclass
class Verification:
    name: str
    verdict: str
    declared_code: str | None
    declared_sector: str | None
    real_sector: str | None = None
    real_activity: str = ""
    ateco_queries: list[str] = field(default_factory=list)
    rag_scores: dict = field(default_factory=dict)
    rag_margin: float = 0.0
    rag_codes: list[dict] = field(default_factory=list)
    division_match: bool | None = None
    flags: list[str] = field(default_factory=list)
    website: str | None = None
    note: str = ""

    def to_dict(self):
        return asdict(self)


def verify_activity(
    name: str,
    declared_code: str | None,
    map_sector,                      # ATECO -> settore (es. Ateco25SectorMapper.map_sector o lambda c: mp.map_sector(c, "bassa"))
    collection,                      # la tua collection ChromaDB
    serper_key: str | None = None,
    comune: str | None = None,
    website: str | None = None,
    model: str = "qwen2.5:3b",
    cache_dir: str | None = ".cache_serper",
    min_margin: float = 0.15,
) -> Verification:
    serper_key = serper_key or os.getenv("SERPER_API_KEY")
    if not serper_key:
        raise RuntimeError("SERPER_API_KEY non impostata")

    decl_sector = map_sector(declared_code) if declared_code else None
    v = Verification(name, "indeterminato", declared_code, decl_sector)
    if declared_code and (lab := _instrumental(declared_code)):
        v.flags.append(f"ateco_strumentale: {lab}")

    web = gather_web_evidence(name, serper_key, comune, website, cache_dir)
    v.website = web["website"]
    evidence = build_evidence_text(name, web, read_site(web["website"]))
    if len(evidence) < 150:
        v.note = "evidenza web insufficiente"
        v.flags.append("evidenza_debole")
        return v

    summ = summarize_activity(name, evidence, model)
    v.real_activity = summ.get("attivita_reale", "")
    v.ateco_queries = summ.get("descrizioni_ateco", [])
    if summ.get("possibile_omonimia"):
        v.flags.append("possibile_omonimia")
    if not summ.get("evidenza_sufficiente", True):
        v.flags.append("evidenza_debole")
        v.note = "l'LLM non trova nel testo cosa fa l'azienda"
        return v

    queries = v.ateco_queries + ([v.real_activity] if v.real_activity else [])
    ev = rag_evidence(collection=collection, queries=queries, top_k=5)
    v.rag_scores, v.rag_margin, v.rag_codes = ev["scores"], ev["margin"], ev["codes"]
    v.real_sector = ev["top"]
    if not v.real_sector:
        v.note = "il RAG non ha trovato attività simili"
        return v
    if ev["margin"] < min_margin:
        v.flags.append("evidenza_debole")

    if declared_code:
        dd = _digits(declared_code)[:2]
        v.division_match = any(_digits(c["codice_ateco"])[:2] == dd for c in v.rag_codes)

    if not decl_sector:
        v.note = "codice dichiarato non mappabile a un settore"
    elif v.real_sector == decl_sector:
        v.verdict = "coerente" if v.division_match else "coerente_codice_diverso"
        if v.verdict == "coerente_codice_diverso":
            v.note = "stesso settore ma divisione ATECO diversa (es. ingrosso vs dettaglio)"
    else:
        v.verdict = "divergente"
        v.note = f"dichiarato '{decl_sector}', dal web risulta '{v.real_sector}'"
        if any(f.startswith("ateco_strumentale") for f in v.flags):
            v.note += "; codice strumentale: l'entità legale potrebbe essere la società di servizio del gruppo"
    if "evidenza_debole" in v.flags and v.verdict == "divergente":
        v.verdict = "indeterminato"
        v.note = "possibile divergenza ma evidenza debole: " + v.note
    return v


if __name__ == "__main__":
    import sys
    print("Uso: from real_activity import verify_activity  (vedi docstring)", file=sys.stderr)
