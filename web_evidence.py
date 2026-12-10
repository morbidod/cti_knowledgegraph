#!/usr/bin/env python3
"""
web_evidence.py — raccoglie dal web il testo che descrive cosa fa un'azienda.
Nessuna dipendenza da LLM o RAG: restituisce solo l'evidenza, da passare poi al resto della pipeline.

    pip install requests beautifulsoup4
    export SERPER_API_KEY=...

    from web_evidence import get_web_evidence
    ev = get_web_evidence("Eurospin Italia S.p.A.", comune="Verona")
    ev["evidence_text"]   # testo unico pronto per LLM/RAG (max ~3800 caratteri)
    ev["website"], ev["kg"], ev["snippets"], ev["site_text"]

- 1 chiamata Serper per azienda, con cache su disco (rilanciare non consuma crediti).
- Gli aggregatori (ufficiocamerale, registroimprese, Cerved...) sono esclusi: ripubblicano
  l'ATECO che vuoi verificare, l'evidenza non sarebbe indipendente.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

SERPER_URL = "https://google.serper.dev/search"
UA = "Mozilla/5.0 (compatible; web-evidence/1.0)"

_FORME_GIURIDICHE = {
    "spa",
    "srl",
    "srls",
    "snc",
    "sas",
    "scpa",
    "scarl",
    "societa",
    "responsabilita",
    "limitata",
    "azioni",
    "unico",
    "socio",
    "breve",
    "italiana",
    "italia",
    "europe",
    "group",
    "gruppo",
    "azienda",
    "unione",
    "servizi",
}


def _match_brand_domain(name: str, url: str) -> bool:
  dom = _domain(url).split(".")[0]
  tokens = [
      t
      for t in re.findall(r"[a-z0-9]{3,}", name.lower())
      if t not in _FORME_GIURIDICHE
  ]
  return any(t in dom for t in tokens[:3])

AGGREGATORS = (
    "ufficiocamerale", "registroimprese", "infocamere", "fatturatoitalia", "informazione-aziende",
    "companyreports", "reportaziende", "cerved", "opencorporates", "dnb.com", "atoka", "creditsafe",
    "ilsole24ore.com/azienda", "paginegialle", "paginebianche", "tuttitalia",
    "aziende.it", "europages", "kompass", "ateco", "istat.it","partnerbase", "zoominfo", "crunchbase", "pitchbook", "apollo.io"
)
SOCIAL = ("facebook.com", "instagram.com", "twitter.com", "x.com", "linkedin.com", "youtube.com",
          "tiktok.com", "indeed.", "glassdoor.", "trustpilot.", "pinterest.")
SUBPAGE_HINTS = ("chi-siamo", "chisiamo", "about", "azienda", "servizi", "services", "prodotti",
                 "products", "attivita", "cosa-facciamo", "soluzioni", "company", "profilo")


# ------------------------------------------------------------------------------ filtri
def _domain(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def is_noise(url: str) -> bool:
    """True per aggregatori camerali e social: non entrano nell'evidenza."""
    u = url.lower()
    return any(a in u for a in AGGREGATORS) or any(s in _domain(url) for s in SOCIAL)


# ------------------------------------------------------------------------------ Serper
def serper_search(q: str, api_key: str, gl: str = "it", hl: str = "it", num: int = 10,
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


def search_company(
    name: str,
    api_key: str,
    comune: str | None = None,
    website: str | None = None,
    cache_dir: str | None = ".cache_serper",
    max_snippets: int = 6,
) -> dict:
  """Scheda Google, sito ufficiale e snippet (senza aggregatori)."""
  q = " ".join(x for x in [name, comune or "", "azienda attività chi siamo"] if x)
  data = serper_search(q, api_key, cache_dir=cache_dir)
  kg = data.get("knowledgeGraph") or {}
  organic = data.get("organic") or []

  def _estrai_candidati(items: list[dict]) -> list[str]:
    return [
        o["link"]
        for o in items
        if o.get("link")
        and not is_noise(o["link"])
        and "wikipedia" not in o["link"]
        and not o["link"].lower().endswith(".pdf")
    ]

  candidati_sito = _estrai_candidati(organic)
  site = website or kg.get("website")

  if not site:
    site = next(
        (u for u in candidati_sito if _match_brand_domain(name, u)), None
    )

  # Fallback mirato SOLO se nessun risultato organico ha il brand nel dominio
  if not site:
    data_sito = serper_search(
        f'"{name}" sito ufficiale', api_key, cache_dir=cache_dir, num=5
    )
    cand_fallback = _estrai_candidati(data_sito.get("organic") or [])
    site = next(
        (u for u in cand_fallback if _match_brand_domain(name, u)),
        candidati_sito[0] if candidati_sito else None,
    )

  snippets: list[str] = []
  for o in organic:
    link = o.get("link", "")
    if link and not is_noise(link):
      s = f"{o.get('title', '')}. {o.get('snippet', '')}".strip()
      if s and s not in snippets:
        snippets.append(s)
  ans = data.get("answerBox") or {}
  return {
      "query": q,
      "website": site,
      "kg": {
          "title": kg.get("title"),
          "type": kg.get("type"),
          "description": kg.get("description"),
      },
      "answer_box": ans.get("answer") or ans.get("snippet"),
      "snippets": snippets[:max_snippets],
  }

# --------------------------------------------------------------------------- sito web
def _page_text(html: str) -> tuple[str, BeautifulSoup]:
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "svg", "nav", "footer", "form", "iframe"]):
        t.decompose()
    parts = [soup.title.get_text(" ", strip=True)] if soup.title else []
    for m in soup.find_all("meta", attrs={"name": ["description", "keywords"]}):
        parts.append(m.get("content", ""))
    for m in soup.find_all("meta", attrs={"property": "og:description"}):
        parts.append(m.get("content", ""))
    parts.append(soup.get_text(" ", strip=True))
    return re.sub(r"\s+", " ", " ".join(parts)), soup


def read_site(url: str | None, max_pages: int = 4, max_chars: int = 2500, timeout: int = 15) -> str:
    """Home + pagine tipo 'chi siamo/servizi/prodotti'. Stringa vuota se il sito non è leggibile
    (bloccato, errore, contenuti caricati via JavaScript)."""
    if not url:
        return ""
    if not url.startswith("http"):
        url = "https://" + url
    try:
        s = requests.Session()
        s.headers["User-Agent"] = UA
        r = s.get(url, timeout=timeout)
        r.raise_for_status()
        text, soup = _page_text(r.text)
        texts, seen, host = [text], {r.url}, urlparse(r.url).netloc
        links = []
        for a in soup.find_all("a", href=True):
            h = urljoin(r.url, a["href"]).split("#")[0]
            if urlparse(h).netloc == host and h not in seen and h not in links:
                if any(k in (h + " " + a.get_text(" ", strip=True)).lower() for k in SUBPAGE_HINTS):
                    links.append(h)
        for h in links[: max_pages - 1]:
            try:
                p = s.get(h, timeout=timeout)
                if p.ok and "text/html" in p.headers.get("content-type", ""):
                    texts.append(_page_text(p.text)[0])
            except requests.RequestException:
                continue
        return " ".join(texts)[:max_chars]
    except requests.RequestException:
        return ""


# ------------------------------------------------------------------------- entry point
def build_evidence_text(web: dict, site_text: str, limit: int = 3800) -> str:
  parts = []
  kg = web.get("kg") or {}
  if kg.get("description"):
    parts.append(
        f"[Scheda Google] {kg.get('title') or ''} ({kg.get('type') or ''}):"
        f" {kg['description']}"
    )
  if web.get("answer_box"):
    parts.append(f"[Risposta] {web['answer_box']}")
  # Prima gli snippet sintetici di Google (alta densità informativa)
  if web.get("snippets"):
    parts.append(
        "[Risultati di ricerca]\n"
        + "\n".join(f"- {s}" for s in web["snippets"])
    )
  # Poi l'estratto dal sito web ufficiale
  if site_text:
    parts.append(f"[Sito ufficiale {web.get('website') or ''}] {site_text}")
  return "\n\n".join(parts)[:limit]


def get_web_evidence(name: str, api_key: str | None = None, comune: str | None = None,
                     website: str | None = None, read_website: bool = True,
                     cache_dir: str | None = ".cache_serper") -> dict:
    """
    Ritorna: website, kg, answer_box, snippets, site_text, evidence_text, evidence_ok (bool),
    query. `evidence_ok` è False se il testo è troppo corto per dire cosa fa l'azienda.
    """
    api_key = api_key or os.getenv("SERPER_API_KEY")
    if not api_key:
        raise RuntimeError("SERPER_API_KEY non impostata")
    web = search_company(name, api_key, comune, website, cache_dir)
    site_text = read_site(web["website"]) if read_website else ""
    text = build_evidence_text(web, site_text)
    return {**web, "site_text": site_text, "evidence_text": text, "evidence_ok": len(text) >= 150}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Evidenza web su cosa fa un'azienda")
    ap.add_argument("name")
    ap.add_argument("--comune")
    ap.add_argument("--website")
    a = ap.parse_args()
    out = get_web_evidence(a.name, comune=a.comune, website=a.website)
    print(json.dumps(out, ensure_ascii=False, indent=2))
