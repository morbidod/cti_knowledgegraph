#!/usr/bin/env python3
"""
sector_resolver.py — assegna il settore merceologico di un soggetto combinando:
  - ATECO dichiarato (Registro Imprese)      -> map_sector()
  - ATECO 2025 ricavati dallo scraping       -> map_sector()
  - testo del sito + LLM locale (Ollama)     -> solo come arbitro quando le fonti discordano

Logica
  1. Mappa ogni codice al suo settore con la TUA funzione map_sector(code) -> str | None
  2. Se dichiarato e scraping portano allo stesso settore  -> "concordante" (LLM non usato)
  3. Se discordano -> l'LLM sceglie UNA etichetta tra quelle ammesse (output vincolato da
     JSON schema con enum: un modello piccolo non può inventare settori)
  4. Se l'LLM non c'è o fallisce -> regola di priorità, e il caso è marcato "da_verificare"

Setup LLM locale:
  ollama pull qwen2.5:3b        # oppure gemma2:2b / gemma3:4b / qwen2.5:7b
  pip install requests
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field, asdict
from typing import Callable, Iterable
from csv_db import CsvDB
from utility import deterministic_db_retriever,get_specialized_pipeline
import requests
import pandas as pd
import sys, os
from dotenv import load_dotenv
from ateco_sector_map import Ateco25SectorMapper
from web_evidence import get_web_evidence
from rag_retriever import AtecoRagRetriever
from build_rag import CHROMA_DIR,COLLECTION_NAME,EMBED_MODEL_NAME
from r0_denominazione import r0_classifica

import os
from pathlib import Path

# Metodo moderno con pathlib (consigliato)
cartella_script = Path(__file__).resolve().parent
os.chdir(cartella_script)


load_dotenv()
MODEL_LOCAL = "qwen2.5:3b"
SERPER_API_KEY = os.getenv('SERPER_API_KEY')
if not SERPER_API_KEY:
   print("Serper api key not set!")
   sys.exit()

OLLAMA_URL = "http://localhost:11434/api/chat"


@dataclass
class SectorResult:
    sector: str | None
    status: str                     # concordante | arbitrato_llm | priorita_regola | da_verificare | nessun_dato
    declared_sector: str | None = None
    scraped_sectors: list[str] = field(default_factory=list)
    confidence: float | None = None
    reason: str = ""
    rag_top: str | None = None          # settore migliore secondo il RAG
    rag_agrees: bool | None = None      # il RAG concorda col settore scelto?

    def to_dict(self):
        return asdict(self)
from collections import Counter
import re

def apply_institutional_rules(
    company_name: str,
    sectors: list[str],
    declared_code: str | None = None,
    scraped_codes: list[str] | None = None,
) -> tuple[str, str] | None:
  """Applica regole deterministiche di dominio ACN/NIS2 su denominazione e codici ATECO

  prima del RAG e dell'arbitraggio LLM.
  Restituisce (settore_assegnato, motivazione) oppure None.
  """
  if not company_name:
    return None

  name_clean = re.sub(r"\s+", " ", company_name).strip()
  name_low = name_clean.lower()

  # Escludi società di capitali (S.p.A., S.r.l., S.a.s., S.n.c.) dalle regole su studi/associazioni
  is_societa_capitali = bool(
      re.search(
          r"\b(s\.?p\.?a\.?|s\.?r\.?l\.?|s\.?a\.?s\.?|s\.?n\.?c\.?|s\.?c\.?p\.?a\.?|holding)\b",
          name_low,
      )
  )

  # 1. PUBBLICHE AMMINISTRAZIONI (Centrale vs Locale)
  pa_centrale_patterns = [
      r"^ministero\b",
      r"^presidenza del consiglio",
      r"^agenzia delle\b",
      r"^agenzia per\b",
      r"^autorità\b",
      r"^inps\b",
      r"^inail\b",
      r"^istat\b",
  ]
  pa_locale_patterns = [
      r"^comune di\b",
      r"^provincia di\b",
      r"^città metropolitana di\b",
      r"^regione\b",
      r"^consiglio regionale\b",
      r"^giunta regionale\b",
      r"^unione dei comuni\b",
      r"^comunità montana\b",
  ]

  if not is_societa_capitali:
    if any(re.search(p, name_low) for p in pa_centrale_patterns):
      target = (
          "Pubblica amministrazione centrale"
          if "Pubblica amministrazione centrale" in sectors
          else "Pubblica amministrazione"
      )
      if target in sectors:
        return (
            target,
            "regola deterministica: ente della Pubblica Amministrazione"
            " centrale",
        )

    if any(re.search(p, name_low) for p in pa_locale_patterns):
      # Usa 'Pubblica amministrazione locale' se presente nella tassonomia, altrimenti fallback PA
      for cand in (
          "Pubblica amministrazione locale",
          "Pubblica amministrazione",
          "Pubblica amministrazione centrale",
      ):
        if cand in sectors:
          return (
              cand,
              "regola deterministica: ente della Pubblica Amministrazione"
              " locale/territoriale",
          )

  # 2. ASSOCIAZIONI, FEDERAZIONI, SINDACATI E PATRONATI -> Organizzazioni associative
  assoc_patterns = [
      r"\bassociazione\b",
      r"\bfederazione\b",
      r"^fed\.?\s*naz\.?",
      r"\bfederagenti\b",
      r"\bfedespedi\b",
      r"\bpatronato\b",
      r"\bsindacato\b",
      r"\bpro loco\b",
      r"\ba\.?s\.?d\.?\b",
      r"\ba\.?p\.?s\.?\b",
      r"\bconfederazione\b",
  ]
  if not is_societa_capitali and "Organizzazioni associative" in sectors:
    if any(re.search(p, name_low) for p in assoc_patterns):
      return (
          "Organizzazioni associative",
          "regola deterministica: associazione/federazione di categoria,"
          " sportiva o ente associativo",
      )

  # 3. STUDI PRIVATI, AVVOCATI, COMMERCIALISTI, INGEGNERIA, ARCHITETTURA -> Altre società private
  # Verifica sia per denominazione (escluse S.p.A./S.r.l.) sia per ATECO divisioni 69 (legale/contabile) e 71.1 (architettura/ingegneria)
  studio_patterns = [
      r"\bstudio\s+(associato|legale|commerciale|tributario|tecnico|di"
      r" ingegneria|di architettura)\b",
      r"^studio\b",
      r"^avv\.?\b",
      r"^avvocato\b",
      r"^dott\.?\s*(comm\.?)?\b",
      r"^dr\.?\b",
      r"^arch\.?\b",
      r"^ing\.?\b",
  ]
  all_codes = [c for c in ([declared_code] + (scraped_codes or [])) if c]
  has_prof_ateco = any(
      str(c).startswith(("69.1", "69.2", "71.11", "71.12")) for c in all_codes
  )

  if "Altre società private" in sectors:
    if (
        not is_societa_capitali
        and any(re.search(p, name_low) for p in studio_patterns)
    ) or (not is_societa_capitali and has_prof_ateco):
      return (
          "Altre società private",
          "regola deterministica: studio professionale privato / attività"
          " legale, contabile, ingegneria o architettura",
      )

  return None

# 1. Regex ancorata alla parola "ATECO" (ignora "codice REA", "codice fiscale", ecc.)
_ATECO_REGEX = re.compile(
    r"(?:cod\.?\s*|codice\s+)?ateco[^\d]{0,12}(\d{2}(?:\.\d{1,2}){1,2}|\d{6})\b",
    re.IGNORECASE,
)


def _estrai_e_ordina_ateco(testi: list[str]) -> list[str]:
  trovati = []
  for testo in testi:
    # Rimuove menzioni esplicite del codice REA (es. "REA è il RM 641717")
    testo_pulito = re.sub(
        r"REA\s*(?:è\s*il\s*)?[A-Z]{2}\s*\d+", "", testo, flags=re.IGNORECASE
    )
    for m in _ATECO_REGEX.finditer(testo_pulito):
      code = m.group(1)
      if "." not in code and len(code) == 6:
        code = f"{code[:2]}.{code[2:4]}.{code[4:6]}"
      # Controllo validità divisione ATECO (01..99)
      if 1 <= int(code[:2]) <= 99:
        trovati.append(code)

  if not trovati:
    return []

  conteggi = Counter(trovati)
  # Ordina prima per specificità (sottocategoria a 6 cifre), poi per frequenza
  return sorted(
      conteggi.keys(),
      key=lambda c: (len(c), conteggi[c]),
      reverse=True,
  )


def cerca_ateco_serper(
    denominazione: str,
    partita_iva: str | None = None,
    provincia: str | None = None,
    api_key: str = SERPER_API_KEY,
) -> dict:
  url = "https://google.serper.dev/search"
  headers = {"X-API-KEY": api_key, "Content-Type": "application/json"}

  prov_clean = (
      str(provincia).strip()
      if provincia and str(provincia).lower() not in ("none", "nan")
      else ""
  )
  piva_raw = (
      re.sub(r"\D", "", str(partita_iva))
      if partita_iva and str(partita_iva) not in ("N/D", "None", "nan", "")
      else ""
  )
  piva_clean = piva_raw.zfill(11) if 8 <= len(piva_raw) <= 11 else piva_raw

  nome_base = re.split(r"\bDI\b|,", denominazione, flags=re.IGNORECASE)[
      0
  ].strip()
  if len(nome_base) < 6:
    nome_base = denominazione[:65]

  portali_ateco = (
      "(site:ufficiocamerale.it OR site:reportaziende.it OR"
      " site:fatturatoitalia.it OR site:registroaziende.it)"
  )

  queries = []
  if len(piva_clean) >= 8:
    queries.append(f'{portali_ateco} "{piva_clean}" "ATECO"')
    queries.append(f'"{piva_clean}" "Codice Ateco"')
  queries.append(f'{portali_ateco} "{nome_base}" {prov_clean} "ATECO"'.strip())

  snippets = []
  testi_raccolti = []

  for q in queries:
    payload = {"q": q, "gl": "it", "hl": "it", "num": 5}
    try:
      resp = requests.post(url, headers=headers, json=payload, timeout=10)
      resp.raise_for_status()
      data = resp.json()

      for item in data.get("organic", []):
        title = item.get("title", "")
        snippet = item.get("snippet", "")
        link = item.get("link", "")
        testo = f"{title} - {snippet}"

        snippets.append(f"- [{link}] {testo}")
        testi_raccolti.append(testo)

      # Si ferma appena trova almeno un codice ATECO valido nei risultati della query
      if _estrai_e_ordina_ateco(testi_raccolti):
        break
    except Exception as e:
      print(f"[ERRORE SERPER ATECO] Query '{q}': {e}")

  unici = _estrai_e_ordina_ateco(testi_raccolti)
  return {
      "ateco_estratti": unici,
      "ateco_primario": unici[0] if unici else None,
      "snippets": "\n".join(snippets[:5]),
  }

def summarize_activity_slm(
    company_name: str,
    evidence_text: str,
    model: str = MODEL_LOCAL,
    url: str = OLLAMA_URL,
    timeout: int = 60,
) -> str:
    """Distilla dal testo web una descrizione tecnica oggettiva (1-2 frasi)
    nello stile delle declaratorie ATECO, pronta per l'embedding RAG.
    """
    if not evidence_text or not evidence_text.strip():
        return ""
    from real_activity import summarize_activity_slm as _summarize_slm, LLM_PROVIDER
    summary_slm = _summarize_slm(
        company_name=company_name,
        evidence_text=evidence_text,
        provider=LLM_PROVIDER,
        timeout=timeout,
    )
    print("summary slm:", summary_slm)
    return summary_slm

  

# ----------------------------------------------------------------------- LLM locale
def ask_llm(site_text: str, declared: dict | None, scraped: list[dict], sectors: list[str],
            model: str = MODEL_LOCAL, url: str = OLLAMA_URL, timeout: int = 120,
            rag: dict | None = None) -> dict:
    """declared = {"code","title","sector"}; scraped = [{"code","title","sector"}, ...]"""
    schema = {
        "type": "object",
        "properties": {
            "settore": {"type": "string", "enum": sectors},
            "confidenza": {"type": "number"},
            "motivo": {"type": "string"},
        },
        "required": ["settore", "confidenza", "motivo"],
    }
    fmt = lambda c: f"- {c['code']} {c.get('title', '')} -> {c.get('sector')}"
    rag_txt = ""
    if rag and rag.get("codes"):
        rag_txt = ("Attività simili trovate nel database ATECO (ricerca semantica sul testo del sito):\n"
                   + "\n".join(f"- {c['descrizione']} -> {c['settore']} (sim. {c['similarita']})"
                               for c in rag["codes"][:5]) + "\n\n")
    prompt = (
        "Classifica il settore merceologico dell'azienda in base all'attività REALE descritta nel testo.\n"
        f"Settori ammessi: {', '.join(sectors)}.\n\n"
        "ATECO dichiarato al Registro Imprese (può essere sbagliato o obsoleto):\n"
        f"{fmt(declared) if declared else '- non disponibile'}\n\n"
        "ATECO suggeriti dal sito:\n"
        f"{chr(10).join(fmt(c) for c in scraped) or '- nessuno'}\n\n"
        f"{rag_txt}"
        f"Testo del sito (estratto):\n\"\"\"{site_text[:3000]}\"\"\"\n\n"
        "Scegli il settore che descrive l'attività prevalente. Motivo: max 2 frasi."
        "REGOLE"
        "Assegna 'Pubblica amministrazione centrale' o 'Pubblica amministrazione locale' SOLO se il soggetto è realmente un Ministero, Comune, Regione, Agenzia pubblica o Ente pubblico non economico; MAI a società di capitali private (S.p.A., S.r.l.) che vendono software, servizi o forniture alla PA."
        "Quando l'ATECO dichiarato e l'ATECO camerale concordano sullo stesso settore (es. entrambi Tecnologico), confermalo a meno che il sito non dimostri chiaramente che il codice ATECO è solo di una holding finanziaria ('Altre società private') o palesemente obsoleto."
    )
    r = requests.post(url, timeout=timeout, json={
        "model": model, "stream": False, "format": schema,
        "options": {"temperature": 0, "num_ctx": 4096},
        "messages": [
            {"role": "system", "content": "Sei un classificatore di settori economici. Rispondi solo in JSON."},
            {"role": "user", "content": prompt},
        ],
    })
    r.raise_for_status()
    out = json.loads(r.json()["message"]["content"])
    if out.get("settore") not in sectors:           # cintura e bretelle
        raise ValueError(f"settore fuori elenco: {out.get('settore')!r}")
    return out


# --------------------------------------------------------------------------- core
def resolve_sector(
    declared_code: str | None,
    scraped_codes: Iterable[str],
    map_sector: Callable[[str], str | None],
    sectors: list[str],
    site_text: str = "",
    title_of: Callable[[str], str] | None = None,
    use_llm: bool = True,
    model: str = MODEL_LOCAL,
    priority: str = "declared",            # "declared" | "scraped" in assenza di LLM
    pa_rule: Callable[[], str | None] | None = None,
    rag: dict | None = None,               # output di rag_evidence(): evidenza semantica dal testo del sito
    rag_top_n: int = 3,                    # quanti settori RAG entrano tra i candidati dell'LLM
) -> SectorResult:
    """
    map_sector : la tua funzione ATECO -> settore (None se il codice non è mappabile)
    sectors    : elenco chiuso delle etichette ammesse (serve a vincolare l'LLM)
    pa_rule    : opzionale, es. lambda: "Pubblica Amministrazione Centrale" se IPA/forma giuridica
                 lo indicano; ha precedenza su tutto
    """
    if pa_rule and (s := pa_rule()):
      return SectorResult(s, "concordante", reason="regola PA (forma giuridica/IPA)")

    title_of = title_of or (lambda c: "")
    mapper_obj = getattr(map_sector, "__self__", None)

    # 1. ATECO dichiarato (sempre ATECO 2022)
    if mapper_obj and hasattr(mapper_obj, "map_declared_2022"):
      decl_sector = (
          mapper_obj.map_declared_2022(declared_code) if declared_code else None
      )
      decl_title = (
          mapper_obj.title_of_2022(declared_code) if declared_code else ""
      )
    else:
      decl_sector = map_sector(declared_code) if declared_code else None
      decl_title = title_of(declared_code) if declared_code else ""

    # 2. ATECO scraped (sempre ATECO 2025 -> transcodifica Istat 1:N)
    scraped = []
    if mapper_obj and hasattr(mapper_obj, "map_scraped_2025_candidates"):
      for c in dict.fromkeys(scraped_codes):
        cands = mapper_obj.map_scraped_2025_candidates(c)
        tit25 = mapper_obj.title_of_2025(c)
        if cands:
          for s in cands:
            scraped.append({"code": c, "title": tit25, "sector": s})
        else:
          scraped.append({"code": c, "title": tit25, "sector": None})
    else:
      scraped = [
          {"code": c, "title": title_of(c), "sector": map_sector(c)}
          for c in dict.fromkeys(scraped_codes)
      ]

    scr_sectors = [x["sector"] for x in scraped if x["sector"]]
    
    res = SectorResult(None, "nessun_dato", decl_sector, scr_sectors)
    rag_scores = (rag or {}).get("scores") or {}
    res.rag_top = (rag or {}).get("top")
    rag_cands = list(rag_scores)[:rag_top_n]

    def _finish(r: SectorResult) -> SectorResult:
        if r.rag_top and r.sector:
            r.rag_agrees = (r.sector == r.rag_top)
        return r

    if not decl_sector and not scr_sectors:
        res.reason = "nessun codice mappabile"
        if rag_cands:                       # nessun codice: il RAG è l'unica evidenza
            res.sector, res.status = rag_cands[0], "da_verificare"
            res.reason = "nessun codice mappabile; settore dal solo RAG"
        return _finish(res)

    # --- caso 1: tutte le fonti puntano allo stesso settore
    all_s = set(scr_sectors) | ({decl_sector} if decl_sector else set())

    # --- Verifica empirica tramite LLM (sempre attiva se use_llm=True e c'è evidenza web)
    if use_llm and site_text.strip():
      try:
        declared = (
            {
                "code": declared_code,
                "title": decl_title,
                "sector": decl_sector,
            }
            if decl_sector
            else None
        )
        # Se c'è il RAG restringe ai settori delle fonti + Top-N del RAG; altrimenti usa tutto l'elenco
        candidates = (
            list(dict.fromkeys(list(all_s) + rag_cands))
            if rag_cands
            else sectors
        )
        out = ask_llm(site_text, declared, scraped, candidates, model, rag=rag)
        res.sector = out["settore"]
        res.confidence = out.get("confidenza")
        res.reason = out.get("motivo", "")

        # Distingue se l'LLM conferma l'ATECO concordante o lo rettifica/integra
        if len(all_s) == 1 and decl_sector and scr_sectors and res.sector in all_s:
          res.status = "concordante_verificato_llm"
        elif res.sector not in all_s:
          res.status = (
              "rettificato_llm"
              if not rag_cands
              else "arbitrato_llm"
          )
          res.reason = (
              f"ATECO ({', '.join(all_s)}) non coerente con attività reale: "
              + res.reason
          )
        else:
          res.status = "arbitrato_llm"

        return _finish(res)
      except (
          requests.RequestException,
          ValueError,
          KeyError,
          json.JSONDecodeError,
      ) as e:
        res.reason = f"LLM non disponibile ({type(e).__name__}); "

    # --- Fallback deterministico (solo se use_llm=False, evidence_ok=False o errore Ollama)
    if len(all_s) == 1 and decl_sector and scr_sectors:
      res.sector, res.status, res.confidence = all_s.pop(), "concordante", 1.0
      return _finish(res)

    if not decl_sector or not scr_sectors:
      res.sector = decl_sector or Counter(scr_sectors).most_common(1)[0][0]
      res.status = "da_verificare"
      res.reason += "una sola fonte disponibile"
      return _finish(res)

    if res.rag_top in all_s:
      res.sector, res.status = res.rag_top, "arbitrato_rag"
      res.confidence = rag_scores.get(res.rag_top)
      res.reason += (
          f"fonti discordanti, deciso dal RAG (margine {rag.get('margin')})"
      )
      return _finish(res)

    scr_top = Counter(scr_sectors).most_common(1)[0][0]
    res.sector = decl_sector if priority == "declared" else scr_top
    res.status = "da_verificare"
    res.reason += f"fonti discordanti, applicata priorità '{priority}'"
    return _finish(res)

# ------------------------------------------------------------------------- demo
filepath = "data/soggetti_dicembre.csv"
file_ateco = "data/ateco_settori_corretto.xlsx"
file_ateco_sintesi = "data/Aggiornamento-2026-Tavola-raccordo-bidirezionale-ATECO-2025-ATECO-2022-italiano.xlsx"
out_csv = "data/risultati.csv"
out_jsonl = "data/risultati.jsonl"

# ============================================================================ PIPELINE INTEGRATA
# Collega i TUOI componenti (CsvDB, cerca_ateco_serper, get_web_evidence, AtecoRagRetriever, mapper)
# al motore a regole R0-R11:  r0_denominazione -> costruisci_segnali -> decisione_settore -> pipeline_finale.
# Richiede nella stessa cartella: r0_denominazione.py, rag_evidence.py, costruisci_segnali.py,
# decisione_settore.py, pipeline_finale.py (e real_activity.py solo se USA_SINTESI_SLM = False).
USA_SINTESI_SLM = False        # True: usa la TUA summarize_activity_slm (declaratoria per il RAG); False: real_activity.summarize_activity
OUT_DIR = "temp/pipeline"


class _Match:
    def __init__(self, sector, confidence, method="", note=""):
        self.sector, self.confidence, self.method, self.note, self.candidates = sector, confidence, method, note, []


class _Sector2022:
    """dict-like cifre->settore sul tuo ATECO 2022 (usa map_declared_2022 del tuo mapper)."""
    def __init__(self, m): self.m = m

    @staticmethod
    def _fmt(k: str) -> str:
        return {2: k, 3: f"{k[:2]}.{k[2:]}", 4: f"{k[:2]}.{k[2:]}", 5: f"{k[:2]}.{k[2:4]}.{k[4:]}",
                6: f"{k[:2]}.{k[2:4]}.{k[4:]}"}.get(len(k), k)

    def get(self, k, default=None):
        try:
            v = self.m.map_declared_2022(self._fmt(k))
        except Exception:
            v = None
        return v or default

    def __contains__(self, k): return self.get(k) is not None
    def __getitem__(self, k):
        v = self.get(k)
        if v is None: raise KeyError(k)
        return v


class MapperAdapter:
    """Espone al motore l'interfaccia (sectors, sector_of, lookup) sopra il tuo Ateco25SectorMapper."""
    def __init__(self, m):
        self.m, self.sectors = m, m.sectors
        self.sector_of = getattr(m, "sector_of", None) or _Sector2022(m)

    def lookup(self, code):
        if hasattr(self.m, "lookup"):
            return self.m.lookup(code)
        try:
            c = [s for s in self.m.map_scraped_2025_candidates(code) if s]
        except Exception:
            c = []
        if not c:
            return _Match(None, "nessuna", "nessun_candidato")
        uniq = list(dict.fromkeys(c))
        if len(uniq) == 1:
            return _Match(uniq[0], "alta" if len(c) == 1 else "media", "raccordo_2025_2022")
        return _Match(Counter(c).most_common(1)[0][0], "bassa", "raccordo_ambiguo", note=" | ".join(uniq))


class ChromaAdapter:
    """collection.query(query_texts=...) con lo STESSO modello con cui hai costruito l'indice (EMBED_MODEL_NAME)."""
    def __init__(self, collection, model_name):
        from sentence_transformers import SentenceTransformer
        self.col, self.model_name = collection, model_name
        self.model = SentenceTransformer(model_name)
        self.prefix = "query: " if "e5" in model_name.lower() else ""
        space = (collection.metadata or {}).get("hnsw:space")
        if space not in (None, "cosine"):
            print(f"[ATTENZIONE] metrica Chroma = {space}: la similarità (1 - distanza) vale solo per 'cosine'")

    def query(self, query_texts, n_results, where=None, include=None):
        emb = self.model.encode([self.prefix + t for t in query_texts], normalize_embeddings=True).tolist()
        return self.col.query(query_embeddings=emb, n_results=n_results, where=where, include=include)


def ateco_web_serper(record) -> list[str] | None:
    """Adattatore per il motore: codici ATECO 2025 dal web (il primo = primario)."""
    f = cerca_ateco_serper(record.get("denominazione") or "", partita_iva=record.get("partita_iva"),
                           provincia=record.get("comune"), api_key=SERPER_API_KEY)
    return f["ateco_estratti"] or None


def riassumi_slm(nome, evidenza) -> dict:
    s = summarize_activity_slm(nome, evidenza, model=MODEL_LOCAL)
    return {"attivita_reale": s, "descrizioni_ateco": [s] if s else [], "evidenza_sufficiente": bool(s),
            "possibile_omonimia": False}


def carica_dataset(db: CsvDB) -> pd.DataFrame:
    recs = []
    for g in db.all_ids():
        r = dict(db.get(g))
        r["guid"] = g
        r["comune"] = r.get("comune") or r.get("provincia")
        recs.append(r)
    return pd.DataFrame(recs)

def nis_mapper(mapper) -> dict[str, set[str]]:
    ammessi = set(mapper.sectors)
    ammessi_lower = {s.lower(): s for s in ammessi}

    nis_map: dict[str, set[str]] = {s: {s} for s in ammessi}

    raw_updates: dict[str, set[str]] = {
        # =====================================================================
        # ALLEGATO I: Settori ad alta criticità
        # =====================================================================
        "Energia": {
            "Energia",
            "Infrastrutture per la produzione e trasmissione di Energia",
        },
        "Trasporti": {
            "Trasporti",
            "Infrastrutture di Trasporto",
        },
        "Bancario": {
            "Servizi finanziari",
            "Settore Bancario",
        },
        "Infrastrutture dei mercati finanziari": {
            "Servizi finanziari",
            "Settore Bancario",
        },
        "Sanità": {
            "Sanità",
            "Sanitario",
            "Strutture Sanitarie",
        },
        "Sanitario": {
            "Sanità",
            "Sanitario",
            "Strutture Sanitarie",
            "Farmaceutico",
        },
        "Acqua potabile": {
            "Fornitura di acqua potabile",
            "Infrastrutture di fornitura e distribuzione di Acqua potabile",
        },
        "Acque reflue": {
            "Società di servizi pubblici",
        },
        "Infrastrutture digitali": {
            "Tecnologico",
            "Telecomunicazioni",
        },
        "Gestione dei servizi TIC": {
            "Tecnologico",
        },
        "Gestione dei servizi TIC (B2B)": {
            "Tecnologico",
        },
        "Gestione dei servizi TIC (business-to-business)": {
            "Tecnologico",
        },
        "Spazio": {
            "Tecnologico",
            "Aerospazio",
            "Aerospazio e difesa",
        },

        # =====================================================================
        # ALLEGATO II: Altri settori critici
        # =====================================================================
        "Servizi postali e di corriere": {
            "Trasporti",
            "Servizi postali e di corriere",
        },
        "Gestione dei rifiuti": {
            "Società di servizi pubblici",
        },
        "Fabbricazione, produzione e distribuzione di sostanze chimiche": {
            "Manifatturiero",
            "Industria chimica",
        },
        "Produzione, trasformazione e distribuzione di alimenti": {
            "Manifatturiero",
            "Commercio all'ingrosso e al dettaglio",
            "Altre società private",
        },
        "Settore alimentari": {
            "Manifatturiero",
            "Commercio all'ingrosso e al dettaglio",
            "Altre società private",
        },
        "Fabbricazione": {
            "Manifatturiero",
        },
        "Fornitori di servizi digitali": {
            "Tecnologico",
        },
        "Ricerca": {
            "Istruzione",
            "Istruzione e ricerca",
            "Università e ricerca",
            "Tecnologico",
            "Altre società private",
        },

        # =====================================================================
        # ALLEGATO III: Amministrazioni centrali, regionali, locali e di altro tipo
        # =====================================================================
        "Amministrazioni centrali": {
            "Pubblica amministrazione centrale",
            "Pubblica Amministrazione",
        },
        "Amministrazioni regionali": {
            "Pubblica amministrazione locale",
            "Pubblica Amministrazione",
        },
        "Amministrazioni locali": {
            "Pubblica amministrazione locale",
            "Pubblica Amministrazione",
        },
        "Altri soggetti pubblici": {
            "Pubblica amministrazione centrale",
            "Pubblica amministrazione locale",
            "Pubblica Amministrazione",
        },
        "Amministrazioni centrali, regionali, locali e di altro tipo (allegato III)": {
            "Pubblica amministrazione centrale",
            "Pubblica amministrazione locale",
            "Pubblica Amministrazione",
            "Istruzione",
            "Istruzione e ricerca",
            "Università e ricerca",
        },

        # =====================================================================
        # ALLEGATO IV: Ulteriori tipologie di soggetti
        # =====================================================================
        "Ulteriori tipologie di soggetto": {
            "Trasporti",
            "Istruzione",
            "Istruzione e ricerca",
            "Altre società private",
            "Società di servizi pubblici",
            "Pubblica Amministrazione",
            "Intrattenimento",
        },
        "Ulteriori tipologie di soggetti": {
            "Trasporti",
            "Istruzione",
            "Istruzione e ricerca",
            "Altre società private",
            "Società di servizi pubblici",
            "Pubblica Amministrazione",
            "Intrattenimento",
        },
        "Trasporto pubblico locale": {
            "Trasporti",
        },
        "Istituti di istruzione": {
            "Istruzione",
            "Istruzione e ricerca",
            "Università e ricerca",
        },
        "Attività di interesse culturale": {
            "Altre società private",
            "Pubblica Amministrazione",
            "Intrattenimento",
        },
        "Società in house": {
            "Società di servizi pubblici",
            "Pubblica Amministrazione",
            "Trasporti",
            "Tecnologico",
        },
    }

    for chiave, candidati in raw_updates.items():
        # Riallinea al casing esatto presente in mapper.sectors e filtra solo quelli validi
        filtrati = {ammessi_lower[c.lower()] for c in candidati if c.lower() in ammessi_lower}
        nis_map[chiave] = filtrati if filtrati else candidati

    return nis_map



def main(argv=None) -> int:
    import argparse
    from costruisci_segnali import Contesto
    from pipeline_finale import esegui_pipeline
    from r0_ipa import IpaIndex, r0_con_ipa
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, help="solo i primi N record da fare (prova)")
    ap.add_argument("--ultimi", type=int, help="solo gli ultimi N record (come lista_guid[-13:])")
    ap.add_argument("--ricomincia", action="store_true")
    ap.add_argument("--gold", help="csv/xlsx con guid + settore_atteso")
    ap.add_argument("--policy", choices=["entita", "gruppo"], default="entita")
    ap.add_argument("--out", default=OUT_DIR)
    ap.add_argument("--no-web", action="store_true")
    a = ap.parse_args(argv)

    df0=pd.read_csv("data/soggetti_dicembre.csv",sep=";")
    print(df0.shape,df0.iloc[0])
    print("Loading dataset from ",filepath)
    db = CsvDB(filepath)
    df = carica_dataset(CsvDB(filepath))
    print("Dataset len:",len(df))


    mapper = Ateco25SectorMapper(file_ateco, file_ateco_sintesi)

    # Filtra automaticamente solo i settori effettivamente esistenti nel tuo mapper

    nis_map =nis_mapper(mapper)

    print("RAG Retrier:",CHROMA_DIR,COLLECTION_NAME,EMBED_MODEL_NAME)
    rag = AtecoRagRetriever(chroma_dir=CHROMA_DIR, collection_name=COLLECTION_NAME, model_name=EMBED_MODEL_NAME)
    print("Chroma count:", rag.collection.count())

    campi = Contesto(mapper=None).campi
    campi["storico"] = next((c for c in ("settore_originario", "settore_holistic", "settore") if c in df.columns))
    campi['ateco']="atecos"
    import functools
    from r0_ipa import IpaIndex, r0_con_ipa

    # Dentro main():
    print("Loading ipa dataset...")
    ipa = IpaIndex.from_xlsx("data/enti.xlsx")
    r0_fn = functools.partial(r0_con_ipa, ipa=ipa)
    ctx = Contesto(mapper=MapperAdapter(mapper), collection=ChromaAdapter(rag.collection, EMBED_MODEL_NAME),
                   serper_key=SERPER_API_KEY, r0_fn=r0_fn, model=MODEL_LOCAL, ateco_web_fn=None,nis_map=nis_map,
                   storico_indipendente=True,usa_adk_researcher=True,
                   riassumi_fn=riassumi_slm if USA_SINTESI_SLM else None, usa_web=not a.no_web, campi=campi)
    gold = None
    if a.gold:
        gold = pd.read_excel(a.gold, dtype=str) if a.gold.endswith("xlsx") else pd.read_csv(a.gold, sep=None, engine="python", dtype=str)
    esegui_pipeline(df, ctx, a.out, a.policy, id_col="guid", limit=a.limit, ricomincia=a.ricomincia, gold=gold)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
