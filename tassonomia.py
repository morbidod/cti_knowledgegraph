from __future__ import annotations

from collections import defaultdict
import inspect
import os
import re
from typing import Any, Callable
from collections import defaultdict
from functools import partial


import pandas as pd

TARGET_SECTORS = {
    "Sanitario", "Altre società private", "Servizi finanziari", "Tecnologico", "Assicurazioni",
    "Pubblica amministrazione locale", "Fornitura di acqua potabile", "Energia", "Manifatturiero",
    "Istruzione", "Costruzioni", "Università e ricerca", "Società di servizi pubblici", "Trasporti",
    "Pubblica amministrazione centrale", "Commercio all'ingrosso e al dettaglio",
    "Organizzazioni associative", "Farmaceutico", "Telecomunicazioni", "Comunicazione",
    "Persone fisiche", "Aerospazio", "Infrastrutture", "Intrattenimento", "Agricoltura",
    "Aziende operanti nel settore difesa", "Servizi di sanificazione", "Altre società pubbliche",
    "Partiti e associazioni politiche", "Automobilistico", "Estrazione",
    "Servizi di emergenza e sanitificazione",
    "Infrastrutture di fornitura e distribuzione di Acqua potabile",
}


def norm(s: Any) -> str:
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s)).strip().lower()


def pulisci_codice_ateco(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    m = re.match(r"^(\d{2}(?:\.\d{1,2}(?:\.\d{1,2})?)?)\b", s)
    if m:
        return m.group(1)
    d = re.sub(r"\D", "", s)
    if len(d) == 2:
        return d
    if len(d) == 3:
        return f"{d[:2]}.{d[2]}"
    if len(d) == 4:
        return f"{d[:2]}.{d[2:4]}"
    if len(d) == 5:
        return f"{d[:2]}.{d[2:4]}.{d[4]}"
    if len(d) >= 6:
        return f"{d[:2]}.{d[2:4]}.{d[4:6]}"
    return ""


class TassonomiaIndex:
    """
    Unifica in un solo oggetto:
    1) Tabella ATECO 2022 (Excel) per lookup esatto e fallback di prefisso/divisione.
    2) Collezione ChromaDB E5 ('query: ') per ricerca semantica su descrizioni ATECO e web.
    """

    def __init__(
        self,
        mapping_xlsx: str | None = None,
        chroma_path: str | None = None,
        collection_name: str = "ateco_settori",
        embedding_model: str = "intfloat/multilingual-e5-base",
    ) -> None:
        self.exact_map: dict[str, str] = {}
        self.prefix_sectors: dict[str, set[str]] = defaultdict(set)
        self.sectors: set[str] = set()
        self._col = None
        self._ef = None

        if mapping_xlsx and os.path.exists(mapping_xlsx):
            self._carica_excel(mapping_xlsx)

        if chroma_path and os.path.exists(chroma_path):
            self._carica_chroma(chroma_path, collection_name, embedding_model)

    def _carica_excel(self, path: str) -> None:
        df = pd.read_excel(path, dtype=str)
        col_cod = next((c for c in df.columns if "cod" in c.lower() or "ateco" in c.lower()), df.columns[0])
        col_set = next((c for c in df.columns if "settor" in c.lower()), df.columns[1])

        for _, row in df.iterrows():
            cod = pulisci_codice_ateco(row.get(col_cod))
            sett = str(row.get(col_set) or "").strip()
            if not cod or not sett or sett.lower() in ("nan", "none"):
                continue
            self.exact_map[cod] = sett
            self.sectors.add(sett)
            digits = re.sub(r"\D", "", cod)
            for l in (2, 3, 4, 5):
                if len(digits) >= l:
                    self.prefix_sectors[digits[:l]].add(sett)

    def _carica_chroma(self, path: str, name: str, model_name: str) -> None:
        import chromadb
        from chromadb.utils import embedding_functions

        client = chromadb.PersistentClient(path=path)
        if model_name and model_name != "default":
            self._ef = embedding_functions.SentenceTransformerEmbeddingFunction(model_name=model_name)
        self._col = client.get_collection(name)

    def lookup_codice(self, code: str) -> dict | None:
        """Fallback strutturale su codice ATECO 2022 (esatto o prefisso univoco)."""
        cod = pulisci_codice_ateco(code)
        if not cod:
            return None
        if cod in self.exact_map:
            return {
                "codice": cod,
                "settore": self.exact_map[cod],
                "conf": "alta",
                "metodo": "esatto_2022",
                "nota": "",
            }
        digits = re.sub(r"\D", "", cod)
        for l in (5, 4, 3, 2):
            pref = digits[:l]
            if len(pref) == l and len(self.prefix_sectors.get(pref, ())) == 1:
                sett = next(iter(self.prefix_sectors[pref]))
                return {
                    "codice": cod,
                    "settore": sett,
                    "conf": "alta" if l >= 4 else "media",
                    "metodo": f"prefisso_{l}_cifre",
                    "nota": f"pref={pref}",
                }
        return None

    def search_semantic(self, queries: list[str], top_k: int = 5) -> list[dict]:
        """Interroga ChromaDB aggiungendo il prefisso E5 'query: '."""
        if self._col is None or not queries:
            return []
        clean_q = [str(q).strip() for q in queries if str(q).strip()]
        if not clean_q:
            return []

        e5_queries = [q if q.lower().startswith("query:") else f"query: {q}" for q in clean_q]
        if self._ef is not None:
            embs = self._ef(e5_queries)
            raw = self._col.query(query_embeddings=embs, n_results=top_k, include=["metadatas", "distances"])
        else:
            raw = self._col.query(query_texts=e5_queries, n_results=top_k, include=["metadatas", "distances"])

        hits: list[dict] = []
        for metas, dists in zip(raw.get("metadatas") or [], raw.get("distances") or []):
            for meta, dist in zip(metas or [], dists or []):
                if not isinstance(meta, dict):
                    continue
                cod = pulisci_codice_ateco(meta.get("codice_ateco") or meta.get("codice"))
                sett = str(meta.get("settore") or "").strip() or self.exact_map.get(cod)
                if cod:
                    hits.append({
                        "codice_ateco": cod,
                        "settore": sett,
                        "descrizione": str(meta.get("descrizione") or "").strip(),
                        "similarita": round(1.0 - float(dist), 4),
                    })
        return hits


def build_nis_mapper(settori_ammessi: set[str] | None = None) -> dict[str, set[str]]:
    """Mappa le etichette NIS2 (Allegati I-IV) nei settori della tassonomia interna."""
    ammessi = set(settori_ammessi or [])
    ammessi_lower = {s.lower(): s for s in ammessi}
    nis_map: dict[str, set[str]] = {s: {s} for s in ammessi}

    raw_updates: dict[str, set[str]] = {
        # Allegato I
        "Energia": {"Energia", "Infrastrutture per la produzione e trasmissione di Energia"},
        "Trasporti": {"Trasporti", "Infrastrutture di Trasporto"},
        "Bancario": {"Servizi finanziari", "Settore Bancario"},
        "Infrastrutture dei mercati finanziari": {"Servizi finanziari", "Settore Bancario"},
        "Sanità": {"Sanità", "Sanitario", "Strutture Sanitarie", "Farmaceutico"},
        "Sanitario": {"Sanità", "Sanitario", "Strutture Sanitarie", "Farmaceutico"},
        "Acqua potabile": {"Fornitura di acqua potabile", "Infrastrutture di fornitura e distribuzione di Acqua potabile"},
        "Acque reflue": {"Società di servizi pubblici"},
        "Infrastrutture digitali": {"Tecnologico", "Telecomunicazioni"},
        "Gestione dei servizi TIC": {"Tecnologico"},
        "Gestione dei servizi TIC (B2B)": {"Tecnologico"},
        "Gestione dei servizi TIC (business-to-business)": {"Tecnologico"},
        "Spazio": {"Tecnologico", "Aerospazio", "Aerospazio e difesa"},
        # Allegato II
        "Servizi postali e di corriere": {"Trasporti", "Servizi postali e di corriere"},
        "Gestione dei rifiuti": {"Società di servizi pubblici"},
        "Fabbricazione, produzione e distribuzione di sostanze chimiche": {"Manifatturiero", "Industria chimica"},
        "Produzione, trasformazione e distribuzione di alimenti": {
            "Manifatturiero", "Commercio all'ingrosso e al dettaglio", "Altre società private",
        },
        "Settore alimentari": {"Manifatturiero", "Commercio all'ingrosso e al dettaglio", "Altre società private"},
        "Fabbricazione": {"Manifatturiero"},
        "Fornitori di servizi digitali": {"Tecnologico"},
        "Ricerca": {"Istruzione", "Istruzione e ricerca", "Università e ricerca", "Tecnologico", "Altre società private"},
        # Allegato III
        "Amministrazioni centrali": {"Pubblica amministrazione centrale", "Pubblica Amministrazione"},
        "Amministrazioni regionali": {"Pubblica amministrazione locale", "Pubblica Amministrazione"},
        "Amministrazioni locali": {"Pubblica amministrazione locale", "Pubblica Amministrazione"},
        "Altri soggetti pubblici": {
            "Pubblica amministrazione centrale", "Pubblica amministrazione locale", "Pubblica Amministrazione",
        },
        "Amministrazioni centrali, regionali, locali e di altro tipo (allegato III)": {
            "Pubblica amministrazione centrale", "Pubblica amministrazione locale", "Pubblica Amministrazione",
            "Istruzione", "Istruzione e ricerca", "Università e ricerca",
        },
        # Allegato IV
        "Ulteriori tipologie di soggetto": {
            "Trasporti", "Istruzione", "Istruzione e ricerca", "Altre società private",
            "Società di servizi pubblici", "Pubblica Amministrazione", "Intrattenimento",
        },
        "Ulteriori tipologie di soggetti": {
            "Trasporti", "Istruzione", "Istruzione e ricerca", "Altre società private",
            "Società di servizi pubblici", "Pubblica Amministrazione", "Intrattenimento",
        },
        "Trasporto pubblico locale": {"Trasporti"},
        "Istituti di istruzione": {"Istruzione", "Istruzione e ricerca", "Università e ricerca"},
        "Attività di interesse culturale": {"Altre società private", "Pubblica Amministrazione", "Intrattenimento"},
        "Società in house": {"Società di servizi pubblici", "Pubblica Amministrazione", "Trasporti", "Tecnologico"},
    }

    for chiave, candidati in raw_updates.items():
        if ammessi_lower:
            filtrati = {ammessi_lower[c.lower()] for c in candidati if c.lower() in ammessi_lower}
            nis_map[chiave] = filtrati if filtrati else candidati
        else:
            nis_map[chiave] = candidati

    return nis_map


def invoca_r0(r0_fn: Callable[..., Any] | None, record: dict, campi: dict[str, str] | None = None) -> dict:
    if not r0_fn:
        return {"stato": "escalation"}

    # 1. Ricostruisce eventuali partial eliminando kwargs non validi (es. settori_validi)
    if isinstance(r0_fn, partial):
        target_fn = r0_fn.func
        valid_params = inspect.signature(target_fn).parameters
        clean_kw = {k: v for k, v in (r0_fn.keywords or {}).items() if k in valid_params}
        r0_fn = partial(target_fn, *r0_fn.args, **clean_kw)

    # 2. Normalizza i nomi colonna attesi da r0_classifica e r0_con_ipa
    c = campi or {}
    rec_norm = dict(record)
    rec_norm["denominazione"] = (
        record.get(c.get("denominazione", "name"))
        or record.get("denominazione")
        or record.get("soggetto_holistic")
        or ""
    )
    rec_norm["codice_fiscale"] = (
        record.get(c.get("codice_fiscale", "codice_fiscale"))
        or record.get("fiscal_code")
        or ""
    )
    rec_norm["partita_iva"] = (
        record.get(c.get("partita_iva", "partita_iva"))
        or record.get("vat_code")
        or ""
    )
    if not rec_norm.get("guid") and c.get("id"):
        rec_norm["guid"] = record.get(c["id"])

    raw = r0_fn(rec_norm)
    if isinstance(raw, tuple):
        return raw[0] if raw and isinstance(raw[0], dict) else {"stato": "escalation"}
    return raw if isinstance(raw, dict) else {"stato": "escalation"}