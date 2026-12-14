from __future__ import annotations

import asyncio
import json
import re
import uuid
from google.adk.agents import LlmAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import BaseModel, Field
import os

from tools import google_search_company
from regole import REGOLA_COERENZA_INTRA_DIVISIONE_ATECO
from dotenv import load_dotenv

load_dotenv()
retry_config=types.HttpRetryOptions(
    attempts=5,  # Maximum retry attempts
    exp_base=7,  # Delay multiplier
    initial_delay=1,
    http_status_codes=[429, 500, 503, 504], # Retry on these HTTP errors
)

print("API Key success")
api_key = os.getenv('GOOGLE_API_KEY')


class EsitoResearcher(BaseModel):
    attivita_reale: str = Field(
        description="Sintesi stringata (max 15 parole) focalizzata SOLO su cosa produce o eroga l'azienda, omettendo il settore dei clienti finali."
    )
    codice_ateco_prevalente_db: str | None = Field(
        default=None,
        description="Tra i codici ATECO elencati in anagrafica, il codice (es. '62.10.00') che meglio corrisponde all'attività reale prevalente, oppure null se nessuno è pertinente."
    )
    sito_ufficiale: str | None = Field(default=None)
    piva_confermata: bool = Field(default=False)
    possibile_omonimia: bool = Field(default=False)
    evidenza_sufficiente: bool = Field(default=False)
    raccordo_ateco_storico: str = Field(
        default="CONFORME",
        description="CONFORME | OBSOLETO/SUPERATO | CONTENITORE_FORMALE"
    )
    settore_nis2_primario: str | None = Field(default=None)


researcher_pipeline_agent = LlmAgent(
    name="researcher_pipeline_agent",
    model="gemini-2.5-flash",
    instruction=f"""Sei il ricercatore operativo per la verifica anagrafica e merceologica delle imprese.
Ricevi: Denominazione, Partita IVA 

COMPITI:
1. IDENTIFICAZIONE: Usa obbligatoriamente `google_search_company` con Denominazione e P.IVA/CF per verificare l'attività economica reale dell'impresa ed escludere omonimie.
2. INDICA SOLO l'attività economica prevalente e trainante (core business), tralasciando servizi accessori o marginali
3. SELEZIONE ATECO PREVALENTE: I codici ATECO in anagrafica NON sono ordinati per importanza. Confronta l'attività reale accertata sul web con l'intera lista di codici e descrizioni fornita: indica in `codice_ateco_prevalente_db` il codice dell'elenco che rispecchia il core business prevalente (e imposta `raccordo_ateco_storico` a `CONFORME` se quel codice è coerente, oppure `OBSOLETO/SUPERATO` / `CONTENITORE_FORMALE` se nessuno dei codici in elenco rispecchia l'attività reale).
4. FAI UNA SINTESI della attività reale in 10 15 parole
5. VIETATO citare il settore dei clienti (es. NON scrivere 'per il settore bancario/finanziario' o 'facility management'). Scrivi esclusivamente l'attività tecnica erogata: es. 'Produzione di software, gestione di piattaforme applicative e servizi di elaborazione dati'

Restituisci ESCLUSIVAMENTE un oggetto JSON conforme allo schema richiesto.""",
    tools=[google_search_company],
    output_schema=EsitoResearcher,
)


def _esegui_researcher_sync(prompt: str) -> dict:
    """Esegue il Runner ADK in modo sincrono per un singolo record della pipeline."""
    app_name = "sector_pipeline"
    user_id = "batch_worker"
    session_id = str(uuid.uuid4())

    session_service = InMemorySessionService()
    runner = Runner(
        agent=researcher_pipeline_agent,
        app_name=app_name,
        session_service=session_service,
    )

    async def _run() -> str:
        await session_service.create_session(app_name=app_name, user_id=user_id, session_id=session_id)
        content = types.Content(role="user", parts=[types.Part(text=prompt)])
        final_text = ""
        async for event in runner.run_async(user_id=user_id, session_id=session_id, new_message=content):
            if event.is_final_response() and event.content and event.content.parts:
                final_text = "".join(p.text or "" for p in event.content.parts)
        return final_text

    raw = asyncio.run(_run()).strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    return json.loads(m.group(0)) if m else {}


def ricerca_con_adk_researcher(
    denominazione: str,
    piva_o_cf: str | None = None,
    comune: str | None = None,
    sito_noto: str | None = None,
    codici_ateco_db: list[tuple[str, str]] | None = None,
    nis_dichiarati: list[str] | None = None,
) -> dict:
    """Adapter verso costruisci_segnali.py."""
    if codici_ateco_db:
        elenco_ateco = "\n".join(f"  - {cod}: {desc}" for cod, desc in codici_ateco_db)
    else:
        elenco_ateco = "  Nessuno"

    righe = [
        f"Denominazione: {denominazione}",
        f"Partita IVA / CF: {piva_o_cf or 'N/D'}",
        f"Comune / Sede: {comune or 'N/D'}",
        f"Sito noto: {sito_noto or 'N/D'}",
        f"Codici ATECO censiti in anagrafica (non ordinati per rilevanza):\n{elenco_ateco}",
        f"Settori NIS 2 autodichiarati: {', '.join(nis_dichiarati) if nis_dichiarati else 'Nessuno'}",
    ]
    data = _esegui_researcher_sync("\n".join(righe))
    attivita = (data.get("attivita_reale") or "").strip()

    return {
        "attivita_reale": attivita,
        "codice_ateco_prevalente_db": data.get("codice_ateco_prevalente_db"),
        "descrizioni_ateco": [attivita] if attivita else [],
        "evidenza_sufficiente": bool(data.get("evidenza_sufficiente") and attivita),
        "possibile_omonimia": bool(data.get("possibile_omonimia")),
        "sito_ufficiale": data.get("sito_ufficiale"),
        "piva_confermata": bool(data.get("piva_confermata")),
        "raccordo_ateco_storico": data.get("raccordo_ateco_storico"),
        "settore_nis2_primario": data.get("settore_nis2_primario"),
    }