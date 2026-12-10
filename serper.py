import json
import re
import os
import requests
import ast
import time
from tools import cerca_candidati_ateco

# Inserisci qui la tua API Key (oppure esportala nel terminale: export SERPER_API_KEY="...")
SERPER_API_KEY = os.getenv("SERPER_API_KEY", "b3820641fa0a785bc6de74d6c47162c151b9232d")

DOMINI_RUMORE = ("suppliers.", "linkedin.com", "indeed.", "glassdoor.", "ufficiocamerale", "fatturatoitalia", "reportaziende", "registroimprese")
FRASI_VUOTE = ("nessuna informazione disponibile", "cookie policy", "privacy policy")

def build_activity_query(
    denominazione: str, partita_iva: str = "", provincia: str = ""
) -> str:
  nome = str(denominazione or "").strip()
  piva = str(partita_iva or "").strip()
  prov = str(provincia or "").strip()

  # Esclude pagine burocratiche e rumore (visure, privacy, bandi)
  esclusioni = "" #"-privacy -cookie"

  if piva and piva != "N/D":
    return (
        f'"{nome}" {piva} {provincia} azienda prodotti soluzioni'
        f" {esclusioni}".strip()
    )

  return (
      f'"{nome}" ("chi siamo" OR prodotti OR soluzioni) {prov}'
      f" {esclusioni}".strip()
  )

def _search_serper_raw(query: str, num_results: int = 5, max_retry: int =3) -> str:
  """Esegue una query su Serper.dev e restituisce solo evidenze testuali pulite (senza URL)."""
  url = "https://google.serper.dev/search"
  print("query:",query)
  
  headers = {
      "X-API-KEY": SERPER_API_KEY,
      "Content-Type": "application/json",
      "Connection": "close",
  }
  data = ''
  
  for tentativo in range(1, max_retry+1):
        print("tentativo:",tentativo)

        payload = {
              "q": query,
              "gl": "it",
              "hl": "it",
              "num": num_results,
          }
        if tentativo==2:
          payload['q']=payload['q'].replace("soluzioni","")

        if tentativo==3:
          payload['q']=payload['q'].replace("azienda","organizzazione") 



        response = requests.post(url, headers=headers, json=payload, timeout=10)
        response.raise_for_status()
        data = response.json()
        n_organic = data.get('organic',[])
        if n_organic:
          break
        time.sleep(1 * tentativo)

  estratti = []

  # 1. Knowledge Graph (riquadro laterale di Google)
  kg = data.get("knowledgeGraph")
  if isinstance(kg, dict):
    titolo = kg.get("title", "")
    tipo = kg.get("type", "")
    desc = kg.get("description", "")
    if titolo or tipo or desc:
      estratti.append(f"[KnowledgeGraph] {titolo} ({tipo}) - {desc}")

  # 2. Google Maps / Places (categoria merceologica)
  for place in data.get("places", [])[:2]:
    cat = place.get("category", "")
    addr = place.get("address", "")
    if cat:
      estratti.append(
          f"[GoogleMaps] {place.get('title', '')} | Categoria: {cat} ({addr})"
      )

  # 3. Risultati organici + eventuali sitelinks (sezioni del sito)
  print("organic")
  print(data.get('organic'))
  print("***********************")
  for item in data.get("organic", [])[:num_results]:
    link = item.get("link", "").lower()
    title = item.get("title", "").strip()
    snippet = item.get("snippet", "").strip()
    testo_check = f"{title} {snippet}".lower()

    sitelinks = [
        s.get("title", "") for s in item.get("sitelinks", []) if s.get("title")
    ]
    if any(d in link for d in DOMINI_RUMORE) or any(f in testo_check for f in FRASI_VUOTE):
        continue
    if not snippet:
        continue
    riga = f"- {title}: {snippet}"
    if sitelinks:
      riga += f" [Sezioni sito: {', '.join(sitelinks[:4])}]"
    estratti.append(riga)
  return estratti,data
  return "\n".join(estratti) if estratti else "Nessun risultato trovato."


def query_serper(
    denominazione: str,
    partita_iva: str = "",
    provincia: str = "",
    num_results: int = 5,
) -> dict:

  query = build_activity_query(denominazione,partita_iva,provincia)
  risultati, data= _search_serper_raw(query, num_results=5)

  return {
      "query_eseguita": query,
      "evidenze_formattate": (
          "\n".join(risultati) if risultati else "Nessun risultato trovato."
      ),
      "raw_json": data,
  }

def query_serper_kg(
    denominazione: str,
    partita_iva: str = "",
    provincia: str = "",
    num_results: int = 5,
) -> dict:

  query = f"{denominazione} {provincia}"
  risultati, data= _search_serper_raw(query, num_results=3)

  return {
      "query_eseguita": query,
      "evidenze_formattate": (
          "\n".join(risultati) if risultati else "Nessun risultato trovato."
      ),
      "raw_json": data,
  }

def prepara_query_per_rag(
    evidenze_serper: str,
    denominazione: str,
    provincia: str = "",
    max_parole: int = 25,
) -> str:
  """Pulisce e compatta gli snippet Serper prima di passarli a cerca_candidati_ateco

  (se non usi già l'output distillato del Researcher).
  """
  if not evidenze_serper or "Nessun risultato trovato" in evidenze_serper:
    return ""

  testo = evidenze_serper

  # 1. Rimuove i prefissi dei titoli ("- De Nora Italy: ") e i puntini di troncamento
  righe_pulite = []
  for riga in testo.splitlines():
    if ":" in riga:
      riga = riga.split(":", 1)[1]
    righe_pulite.append(riga)
  testo = " ".join(righe_pulite)

  # 2. Rimuove nome azienda, forme giuridiche, città/provincia e rumore promozionale
  pattern_rumore = [
      re.escape(denominazione),
      r"\b(s\.?p\.?a\.?|s\.?r\.?l\.?|s\.?n\.?c\.?|s\.?a\.?s\.?|s\.?c\.?a\.?r\.?l\.?)\b",
      r"\b(leader globale|soluzioni innovative|scopri di più|partner affidabile|green economy|da circa \d+ anni)\b",
      r"\.\.\.",
  ]
  if provincia:
    pattern_rumore.append(rf"\b{re.escape(provincia)}\b")

  for pat in pattern_rumore:
    testo = re.sub(pat, " ", testo, flags=re.IGNORECASE)

  # 3. Normalizza spazi e taglia alle prime N parole più dense
  testo = re.sub(r"\s+", " ", testo).strip(" ,.-")
  parole = testo.split()
  return " ".join(parole[:max_parole])

OLLAMA_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "qwen2.5:3b"  # oppure il modello che usi già in run_fast_track_agent


def analizza_evidenze_ollama(
    evidenze_serper: str,
    denominazione: str,
    model: str = OLLAMA_MODEL,
) -> dict:
  if not evidenze_serper or "Nessun risultato trovato" in evidenze_serper:
    return {
        "cosa_fa": "Attività non determinabile dalle fonti web.",
        "query_rag": "",
    }

  prompt = f"""Leggi queste informazioni sull'azienda "{denominazione}" e compila ESATTAMENTE queste due righe:

COSA_FA: [Scrivi 2 frasi brevi e concrete in italiano su cosa produce o quali servizi offre l'azienda]
QUERY_RAG: [Scrivi solo 10-15 parole chiave tecniche dei prodotti e settori, senza nome azienda o città]

Informazioni:
{evidenze_serper}

COSA_FA:"""

  try:
    resp = requests.post(
        OLLAMA_URL,
        json={
            "model": model,
            "prompt": prompt,
            "stream": False,
            "keep_alive": "10m",
            "options": {
                "temperature": 0.0,
                "num_predict": 220,
            },
        },
        timeout=60,
    )
    resp.raise_for_status()
    raw_text = resp.json().get("response", "").strip()

    # Ricompone il testo partendo da "COSA_FA:" (dato che il prompt termina con "COSA_FA:")
    full_text = (
        f"COSA_FA: {raw_text}"
        if not raw_text.upper().startswith("COSA_FA:")
        else raw_text
    )

    cosa_fa = ""
    query_rag = ""

    match_cosa = re.search(
        r"COSA_FA:\s*(.+?)(?=\n\s*QUERY_RAG:|$)",
        full_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    match_rag = re.search(
        r"QUERY_RAG:\s*(.+)", full_text, flags=re.IGNORECASE | re.DOTALL
    )

    if match_cosa:
      cosa_fa = match_cosa.group(1).strip().strip("[]")
    if match_rag:
      query_rag = (
          match_rag.group(1).splitlines()[0].strip().strip("[]").strip(".")
      )

    # Debug utile se il modello risponde in formato inatteso
    if not cosa_fa and not query_rag:
      print(f"[DEBUG GEMMA4 RAW]: {raw_text}")

    return {
        "cosa_fa": cosa_fa,
        "query_rag": query_rag,
    }

  except Exception as e:
    print(f"[DEBUG OLLAMA] Errore: {e}")
    return {
        "cosa_fa": "",
        "query_rag": prepara_query_per_rag(evidenze_serper, denominazione),
    }
  
def distilla_attivita_per_rag(
    evidenze_serper: str,
    denominazione: str,
    model: str = OLLAMA_MODEL,
) -> str:
  """Usa l'LLM locale per estrarre dagli snippet Serper una query tecnica

  di max 15 parole ottimizzata per la ricerca vettoriale ATECO.
  """
  if not evidenze_serper or "Nessun risultato trovato" in evidenze_serper:
    return ""

  prompt = f"""Analizza le evidenze web relative all'azienda "{denominazione}" e restituisci un oggetto JSON con esattamente due chiavi: "cosa_fa" e "query_rag".

REGOLE PER "cosa_fa":
- Scrivi 2-3 frasi chiare in italiano che spiegano concretamente cosa fa l'azienda: quali prodotti realizza, quali servizi offre e in quali settori opera.
- Basati SOLO sui fatti presenti negli snippet, senza inventare nulla.

REGOLE PER "query_rag":
- Una sola frase nominale tecnica (massimo 18 parole) con le attività, i materiali e i settori principali (es. "Elettrochimica, rivestimenti catalitici, idrogeno verde, impianti trattamento acque potabili e reflue").
- Niente nomi propri, città o frasi promozionali.

EVIDENZE WEB:
{evidenze_serper}"""

  try:
    resp = requests.post(
        OLLAMA_URL,
        json={
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": {
                "temperature": 0.0,
                "num_predict": 128,  # Forza output breve e veloci tempi di risposta
            },
        },
        timeout=30,
    )
    resp.raise_for_status()
    sintesi = resp.json().get("response", "").strip().strip('"').strip(".")
    return sintesi
  except Exception:
    # Fallback deterministico se Ollama non è attivo
    print("eseguo fallback")
    return prepara_query_per_rag(evidenze_serper, denominazione)
def parse_risposta_ollama(testo: str) -> dict:
  testo = testo.strip()
  # 1. Tentativo standard se il JSON è completo
  try:
    match = re.search(r"\{.*\}", testo, flags=re.DOTALL)
    if match:
      return json.loads(match.group(0))
  except json.JSONDecodeError:
    pass

  # 2. Recupero di emergenza se il JSON è stato troncato prima della chiusura
  cosa_match = re.search(
      r'"cosa_fa"\s*:\s*"([^"]*)', testo, flags=re.DOTALL
  )
  rag_match = re.search(
      r'"query_rag"\s*:\s*"([^"]*)', testo, flags=re.DOTALL
  )

  return {
      "cosa_fa": cosa_match.group(1).strip() if cosa_match else "",
      "query_rag": rag_match.group(1).strip() if rag_match else "",
  }

if __name__ == "__main__":
  # Esempio di test su un'azienda
  denominazione="De Nora"
  partita_iva="00886090158"
  provincia="MI"
  risultato = query_serper(
      denominazione=denominazione,
      partita_iva=partita_iva,
      provincia=provincia
  )
  print("=== RISULTATO QUERY ===")
  print(risultato)
  print("**************")

  print("=== QUERY ESEGUITA ===")
  print(risultato["query_eseguita"])
  

  print("\n=== EVIDENZE ESTRATTE PER GLI AGENTI ===")
  print(risultato["evidenze_formattate"])

  query_rag = distilla_attivita_per_rag(risultato['evidenze_formattate'],denominazione)

  print("Interrogo OLLAMA")
  print("risposta rag:",query_rag)



  dati = parse_risposta_ollama(query_rag)
  print("parsed:",dati)
  cosa_fa = dati.get("cosa_fa", "")
  print("cosafa:",cosa_fa)

  print("eseguo query rag")
  risultati = cerca_candidati_ateco(cosa_fa)
  print("risultati:",risultati)

 
  

  # Decommenta la riga sotto se vuoi ispezionare l'intero JSON restituito da Serper:
  # print(json.dumps(risultato["raw_json"], indent=2, ensure_ascii=False))