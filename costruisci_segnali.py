from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass
import inspect
import json
import math
import re
from typing import Any, Callable


# ==============================================================================
# 1. STRUTTURE DATI E CONFIGURAZIONE
# ==============================================================================

CAMPI_DEFAULT: dict[str, str] = {
    "id": "id",
    "denominazione": "denominazione",
    "partita_iva": "partita_iva",
    "codice_fiscale": "codice_fiscale",
    "comune": "comune",
    "sito": "sito_web",
    "ateco": "atecos",
    "nis": "settori_nis_autodichiarati",  # <--- Nome esatto nel DataFrame
    "storico": "settore_originario",
}


@dataclass(init=False)
class Contesto:
    mapper: Any
    collection: Any
    r0_fn: Callable[..., Any] | None
    ateco_web_fn: Callable[..., list[str]] | None
    riassumi_fn: Callable[..., dict] | None

    usa_web: bool
    usa_adk_researcher: bool
    usa_gemini_search: bool
    gemini_model: str

    storico_indipendente: bool
    min_sim: float
    soglia_margine_rag: float
    nis_map: dict[str, set[str]]
    campi: dict[str, str]

    def __init__(
        self,
        mapper: Any,
        collection: Any = None,
        r0_fn: Callable[..., Any] | None = None,
        ateco_web_fn: Callable[..., list[str]] | None = None,
        riassumi_fn: Callable[..., dict] | None = None,
        usa_web: bool = False,
        usa_adk_researcher: bool = True,
        usa_gemini_search: bool = False,
        gemini_model: str = "gemini-2.5-flash",
        storico_indipendente: bool = True,
        min_sim: float = 0.45,
        soglia_margine_rag: float = 0.12,
        nis_map: dict[str, set[str]] | None = None,
        campi: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> None:
        self.mapper = mapper
        self.collection = collection
        self.r0_fn = r0_fn
        self.ateco_web_fn = ateco_web_fn
        self.riassumi_fn = riassumi_fn

        self.usa_web = usa_web
        self.usa_adk_researcher = usa_adk_researcher
        self.usa_gemini_search = usa_gemini_search
        self.gemini_model = kwargs.get("model") or gemini_model

        self.storico_indipendente = storico_indipendente
        self.min_sim = min_sim
        self.soglia_margine_rag = soglia_margine_rag
        self.nis_map = dict(nis_map) if nis_map else {}
        self.campi = dict(campi) if campi else dict(CAMPI_DEFAULT)


# ==============================================================================
# 2. HELPER DI NORMALIZZAZIONE, PARSING E ADAPTER
# ==============================================================================

def _txt(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and math.isnan(val):
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none", "null", "n/d", "na") else s


def _vuoto(val: Any) -> bool:
    """Restituisce True se il valore è None, NaN, stringa vuota o segnaposto nullo."""
    return _txt(val) == ""


def _norm_id_11(val: Any) -> str:
    """Estrae le cifre di P.IVA/CF numerico e ripristina eventuali zeri iniziali fino a 11 cifre."""
    if val is None:
        return ""
    s = _txt(val)
    if s.endswith(".0"):
        s = s[:-2]
    d = re.sub(r"\D", "", s)
    return d.zfill(11) if 8 <= len(d) <= 11 else ""


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", _txt(s)).strip().lower()


def _split_multi(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, (list, tuple, set)):
        out = []
        for x in val:
            t = _txt(x)
            if t:
                out.append(t)
        return out
    s = _txt(val)
    if not s:
        return []
    if s.startswith("[") and s.endswith("]"):
        try:
            arr = json.loads(s)
            if isinstance(arr, list):
                return [_txt(x) for x in arr if _txt(x)]
        except Exception:
            try:
                arr = ast.literal_eval(s)
                if isinstance(arr, (list, tuple)):
                    return [_txt(x) for x in arr if _txt(x)]
            except Exception:
                pass
    parti = re.split(r"\s*[;|\n]\s*", s)
    return [p.strip() for p in parti if p.strip()]


def _pulisci_codice_ateco(raw: str) -> str:
    s = _txt(raw)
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

def _ripara_mojibake(s: str) -> str:
    """Corregge eventuali stringhe UTF-8 lette come Latin-1 (es. 'AttivitÃ\\xa0' -> 'Attività')."""
    if not s:
        return ""
    try:
        if "Ã" in s or "â" in s:
            return s.encode("latin1").decode("utf-8")
    except Exception:
        pass
    return s


def _risolvi_ateco_da_descrizione(
    cod: str,
    desc: str,
    collection: Any,
    mapper: Any = None,
    min_sim_desc: float = 0.55,
) -> dict | None:
    """
    Mappa un elemento (codice, descrizione) di 'atecos' interrogando ChromaDB 2022
    tramite la descrizione, vincolando i candidati alla stessa divisione ATECO (prime 2 cifre)
    per evitare falsi amici semantici (es. 62.10 'programmazione' -> 60.10 'programmazione TV').
    """
    desc_pulita = _ripara_mojibake(_txt(desc))
    div_2 = re.sub(r"\D", "", cod)[:2]

    if collection is not None and len(desc_pulita) >= 8:
        rag_desc = rag_evidence(
            collection=collection,
            queries=[desc_pulita],
            top_k=15,
            min_sim=min_sim_desc,
            mapper=mapper,
        )
        codes_all = rag_desc.get("codes") or []

        # Filtra i match 2022 che appartengono alla stessa divisione (prime 2 cifre) del codice DB
        codes_stessa_div = [
            c for c in codes_all
            if re.sub(r"\D", "", str(c.get("codice_ateco", ""))).startswith(div_2)
        ] if div_2 else codes_all

        candidati_validi = codes_stessa_div if codes_stessa_div else codes_all

        if candidati_validi:
            best = candidati_validi[0]
            top_sett = best.get("settore")
            top_sim = float(best.get("similarita") or 0.0)

            # Calcola il margine rispetto al primo settore diverso nei candidati validi
            second_sim = next(
                (float(c["similarita"]) for c in candidati_validi[1:] if c.get("settore") and c.get("settore") != top_sett),
                0.0,
            )
            margine = round(top_sim - second_sim, 4) if second_sim > 0 else 1.0

            if top_sett and top_sim >= min_sim_desc:
                conf = "alta" if (top_sim >= 0.68 and margine >= 0.08) else "media"
                return {
                    "codice": cod,
                    "settore": top_sett,
                    "conf": conf,
                    "metodo": "rag_descrizione_ateco",
                    "nota": f"sim={top_sim:.3f}, margin={margine:.3f}, match_2022={best['codice_ateco']}",
                }

    # Fallback sul mapper classico se la descrizione è assente o sotto soglia
    return _invoca_mapper(mapper, cod)

def _estrai_coppie_ateco(record: dict, c: dict[str, str]) -> list[tuple[str, str]]:
    """
    Estrae tutte le coppie (codice_ateco, descrizione) dalla colonna 'atecos'
    formattata come [{'code': '71.12.20', 'description': '...'}, ...].
    """
    raw = record.get(c["ateco"])
    if raw is None:
        return []

    if isinstance(raw, str):
        s = raw.strip()
        if not s or s.lower() in ("nan", "none", "null", "[]"):
            return []
        if s.startswith("[") and s.endswith("]"):
            try:
                raw = json.loads(s)
            except Exception:
                try:
                    raw = ast.literal_eval(s)
                except Exception:
                    raw = [s]
        else:
            raw = _split_multi(s)

    if not isinstance(raw, (list, tuple)):
        return []

    coppie: list[tuple[str, str]] = []
    visti: set[str] = set()

    for item in raw:
        if isinstance(item, dict):
            cod_raw = item.get("code") or item.get("codice") or item.get("codice_ateco") or ""
            desc_raw = item.get("description") or item.get("descrizione") or ""
            cod = _pulisci_codice_ateco(str(cod_raw))
            desc = _txt(desc_raw)
        else:
            s_item = _txt(item)
            cod = _pulisci_codice_ateco(s_item)
            desc = re.sub(r"^\d{2}(?:\.\d{1,2}(?:\.\d{1,2})?)?\s*[-–:|]?\s*", "", s_item).strip()

        if not cod or cod in visti:
            continue
        visti.add(cod)
        coppie.append((cod, desc))

    return coppie


def _invoca_mapper(mapper: Any, cod: str) -> dict | None:
    """Chiama MapperAdapter.lookup(cod) e converte l'oggetto _Match in dict standard."""
    if mapper is None:
        return None

    res = None
    if hasattr(mapper, "lookup") and callable(mapper.lookup):
        res = mapper.lookup(cod)
    else:
        for nome_metodo in ("map_code", "map", "risolvi", "classify", "resolve"):
            fn = getattr(mapper, nome_metodo, None)
            if callable(fn):
                res = fn(cod)
                break
        if res is None and callable(mapper):
            res = mapper(cod)

    if res is None:
        return None

    if isinstance(res, dict):
        out = dict(res)
        out.setdefault("codice", cod)
        return out

    if isinstance(res, tuple) and res:
        if isinstance(res[0], dict):
            out = dict(res[0])
            out.setdefault("codice", cod)
            return out
        return {
            "codice": cod,
            "settore": res[0] if len(res) > 0 else None,
            "conf": res[1] if len(res) > 1 else "alta",
            "metodo": res[2] if len(res) > 2 else "esatto_2022",
            "nota": res[3] if len(res) > 3 else "",
        }

    if isinstance(res, str):
        return {"codice": cod, "settore": res, "conf": "alta", "metodo": "esatto_2022", "nota": ""}

    # Gestione oggetto _Match restituito da MapperAdapter.lookup(code)
    sett = getattr(res, "settore", None) or getattr(res, "sector", None)
    conf = getattr(res, "conf", None) or getattr(res, "confidence", None) or "alta"
    metodo = getattr(res, "metodo", None) or getattr(res, "method", None) or "esatto_2022"
    nota = getattr(res, "nota", None) or getattr(res, "note", None) or ""
    return {
        "codice": cod,
        "settore": sett,
        "conf": conf,
        "metodo": metodo,
        "nota": nota,
    }

def _invoca_r0(r0_fn: Callable[..., Any] | None, record: dict, c: dict[str, str]) -> dict:
    """Invoca r0_con_ipa (anche se avvolta in functools.partial) e normalizza il risultato in dict."""
    if not r0_fn:
        return {"stato": "escalation"}

    sig = inspect.signature(r0_fn)
    params = sig.parameters
    if "campi" in params:
        raw_r0 = r0_fn(record, campi=c)
    elif "c" in params:
        raw_r0 = r0_fn(record, c=c)
    else:
        raw_r0 = r0_fn(record)

    if isinstance(raw_r0, tuple):
        return raw_r0[0] if raw_r0 and isinstance(raw_r0[0], dict) else {"stato": "escalation"}
    if isinstance(raw_r0, dict):
        return raw_r0
    return {"stato": "escalation"}


def _scegli_codice_principale_db(
    codici_db: list[str],
    mappa_risultati: dict[str, dict],
    codice_suggerito_researcher: str | None = None,
    settore_web: str | None = None,
    nis_comp: set[str] | None = None,
) -> tuple[str | None, list[str]]:
    """
    Elegge il codice ATECO principale tra quelli censiti a DB (non ordinati per rilevanza)
    e restituisce (codice_primario, codici_secondari).
    """
    if not codici_db:
        return None, []

    nis = nis_comp or set()
    suggerito = _pulisci_codice_ateco(codice_suggerito_researcher or "")

    def _score(cod: str) -> tuple:
        info = mappa_risultati.get(cod) or {}
        sett = info.get("settore")
        specificita = len(re.sub(r"\D", "", cod))
        return (
            1 if suggerito and cod == suggerito else 0,          # 1. Scelto dal Researcher tra i codici DB
            1 if settore_web and sett == settore_web else 0,     # 2. Allineato al settore web/RAG
            1 if nis and sett in nis else 0,                     # 3. Coerente con NIS2
            specificita,                                         # 4. Maggiore dettaglio (6 cifre > 4 > 2)
        )

    ordinati = sorted(codici_db, key=_score, reverse=True)
    return ordinati[0], ordinati[1:]


def parse_nis(val: Any, nis_map: dict[str, set[str]] | None = None) -> tuple[list[str], set[str], list[str]]:
    """
    Estrae le etichette NIS2 dichiarate, le mappa ai settori compatibili tramite nis_map
    e restituisce (etichette_dichiarate, settori_compatibili, flags).
    """
    nis_lab = _split_multi(val)
    nis_comp: set[str] = set()
    flags: list[str] = []

    if nis_lab and nis_map:
        mappa_nis = {norm(k): set(v) for k, v in nis_map.items()}
        for et in nis_lab:
            et_norm = norm(et)
            et_base = re.sub(r"\s*\(allegato\s+[ivx]+\)\s*$", "", et_norm).strip()
            if et_norm in mappa_nis:
                nis_comp |= mappa_nis[et_norm]
            elif et_base in mappa_nis:
                nis_comp |= mappa_nis[et_base]
            else:
                flags.append(f"nis_etichetta_sconosciuta:{et}")

    return nis_lab, nis_comp, flags


# ==============================================================================
# 3. INTERROGAZIONE RAG E VALUTAZIONE QUALITÀ EVIDENZA WEB
# ==============================================================================

def rag_evidence(
    collection: Any,
    queries: list[str],
    top_k: int = 5,
    min_sim: float = 0.45,
    mapper: Any = None,
) -> dict:
    """
    Interroga ChromaAdapter (con embedding e5 + prefisso 'query: ') o la collection ChromaDB
    e aggrega i punteggi normalizzati per settore.
    """
    if collection is None or not queries:
        return {"top": None, "margin": 0.0, "scores": {}, "codes": []}

    queries_pulite = [_txt(q) for q in queries if _txt(q)]
    if not queries_pulite:
        return {"top": None, "margin": 0.0, "scores": {}, "codes": []}

    hits_totali: list[dict] = []

    if hasattr(collection, "search") and callable(collection.search):
        for q_clean in queries_pulite:
            hits_totali.extend(collection.search(q_clean, top_k=top_k) or [])
    elif hasattr(collection, "query") and callable(collection.query):
        # ChromaAdapter.query accetta query_texts: list[str], n_results: int, include: list[str]
        raw = collection.query(
            query_texts=queries_pulite,
            n_results=top_k,
            include=["metadatas", "distances"],
        )
        all_metas = raw.get("metadatas") or []
        all_dists = raw.get("distances") or []
        for metas, dists in zip(all_metas, all_dists):
            for meta, dist in zip(metas or [], dists or []):
                if isinstance(meta, dict):
                    hits_totali.append({
                        "codice_ateco": meta.get("codice_ateco") or meta.get("codice"),
                        "settore": meta.get("settore"),
                        "descrizione": meta.get("descrizione", ""),
                        "similarita": round(1.0 - float(dist), 4),
                    })

    best_by_code: dict[str, dict] = {}
    for h in hits_totali:
        cod = _pulisci_codice_ateco(str(h.get("codice_ateco") or h.get("codice") or ""))
        sett = _txt(h.get("settore")) or None
        desc = _txt(h.get("descrizione"))
        sim = float(h.get("similarita") or h.get("score") or 0.0)

        if not cod:
            continue

        if not sett and mapper is not None:
            m_info = _invoca_mapper(mapper, cod)
            if m_info:
                sett = m_info.get("settore")

        if cod not in best_by_code or sim > best_by_code[cod]["similarita"]:
            best_by_code[cod] = {
                "codice_ateco": cod,
                "settore": sett,
                "descrizione": desc,
                "similarita": round(sim, 4),
            }

    codes_sorted = sorted(best_by_code.values(), key=lambda x: x["similarita"], reverse=True)[:top_k]

    pesi: dict[str, float] = defaultdict(float)
    for item in codes_sorted:
        if item["settore"] and item["similarita"] >= min_sim:
            pesi[item["settore"]] += item["similarita"]

    tot = sum(pesi.values())
    scores = {
        k: round(v / tot, 4)
        for k, v in sorted(pesi.items(), key=lambda x: x[1], reverse=True)
    } if tot > 0 else {}

    ordinati = list(scores.items())
    top_sett = ordinati[0][0] if ordinati else None
    margine = round(ordinati[0][1] - (ordinati[1][1] if len(ordinati) > 1 else 0.0), 4) if ordinati else 0.0

    return {
        "top": top_sett,
        "margin": margine,
        "scores": scores,
        "codes": codes_sorted,
    }

def valuta_qualita(ident: dict | None, riass: dict | None, rag: dict | None, ctx: Contesto) -> tuple[str, list[str]]:
    """Classifica la qualità dell'evidenza web/RAG in 'forte', 'debole' o 'assente'."""
    qflags: list[str] = []
    if not riass or not riass.get("evidenza_sufficiente") or not rag or not rag.get("top"):
        return "assente", qflags

    if riass.get("possibile_omonimia"):
        qflags.append("possibile_omonimia")
        return "debole", qflags

    top_sett = rag["top"]
    margine = float(rag.get("margin") or 0.0)
    top_sim = float(rag["codes"][0]["similarita"]) if rag.get("codes") else 0.0
    liv_id = (ident or {}).get("livello")

    if top_sett in ("Altre società private", "Altre società pubbliche"):
        qflags.append("settore_web_generico")

    if not liv_id:
        qflags.append("identita_non_verificata")

    if margine < ctx.soglia_margine_rag:
        qflags.append("margine_rag_basso")

    if (
        liv_id in ("piva", "nome")
        and top_sett not in ("Altre società private", "Altre società pubbliche")
        and margine >= ctx.soglia_margine_rag
        and top_sim >= ctx.min_sim
    ):
        return "forte", qflags

    return "debole", qflags


# ==============================================================================
# 4. COSTRUZIONE SEGNALI ED ENTRYPOINT DI CLASSIFICAZIONE
# ==============================================================================

def costruisci_segnali(record: dict, ctx: Contesto) -> tuple[Any, dict]:
    """
    Costruisce l'oggetto Segnali e la traccia diagnostica per un record aziendale,
    eleggendo dinamicamente il codice ATECO principale tra quelli non ordinati del DB.
    """
    from decisione_settore import Segnali

    c = ctx.campi
    flags: list[str] = []

    rec_id = _txt(record.get(c["id"]))
    nome = _txt(record.get(c["denominazione"]))
    storico = _txt(record.get(c["storico"])) or None
    piva_val = _norm_id_11(record.get(c["partita_iva"])) or _norm_id_11(record.get(c["codice_fiscale"]))

    # 1. Estrazione e mappatura di tutti i settori NIS2 dichiarati
    nis_lab, nis_comp, nis_flags = parse_nis(record.get(c["nis"]), ctx.nis_map)
    flags.extend(nis_flags)

    # 2. Regole deterministiche su denominazione e IPA (R0)
    r0_res = _invoca_r0(ctx.r0_fn, record, c)

    # 3. Estrazione di TUTTI i codici ATECO + descrizioni dal DB (colonna 'atecos')
  
    coppie_ateco_db = _estrai_coppie_ateco(record, c)
    codici_db = [cod for cod, _ in coppie_ateco_db]
    desc_ateco_map = {cod: desc for cod, desc in coppie_ateco_db}
    desc_ateco_list = [desc for _, desc in coppie_ateco_db if desc]

    if not codici_db and not _vuoto(record.get(c["ateco"])):
        flags.append("codice_input_non_valido")

    mappa_risultati: dict[str, dict] = {}
    for cod, desc in coppie_ateco_db:
        res_m = _risolvi_ateco_da_descrizione(
            cod=cod,
            desc=desc,
            collection=ctx.collection,
            mapper=ctx.mapper,
        )
        if res_m and res_m.get("settore"):
            mappa_risultati[cod] = res_m

    # 4. Ricerca web + sintesi attività reale + RAG (saltata se R0 ha già risolto)
    web = riass = rag = ident = None
    qualita, sw = "assente", None
    codice_suggerito_researcher: str | None = None
    raccordo_ateco = ""

    if r0_res.get("stato") == "risolto":
        flags.append("web_saltato_r0")
    elif ctx.usa_adk_researcher and nome:
        try:
            from researcher_pipeline import ricerca_con_adk_researcher

            riass = ricerca_con_adk_researcher(
                denominazione=nome,
                piva_o_cf=piva_val or None,
                comune=_txt(record.get(c["comune"])) or None,
                sito_noto=_txt(record.get(c["sito"])) or None,
                codici_ateco_db=coppie_ateco_db,
                nis_dichiarati=nis_lab,
            )
            codice_suggerito_researcher = riass.get("codice_ateco_prevalente_db")
            raccordo_ateco = (riass.get("raccordo_ateco_storico") or "").upper()

            web = {
                "website": riass.get("sito_ufficiale"),
                "evidence_ok": riass.get("evidenza_sufficiente"),
                "evidence_text": (
                    f"[ADK Researcher] {riass.get('attivita_reale')} | "
                    f"ATECO DB scelto: {codice_suggerito_researcher or 'N/D'} ({raccordo_ateco or 'N/D'})"
                ),
            }
            ident = {
                "livello": "piva" if riass.get("piva_confermata") else ("nome" if riass.get("sito_ufficiale") else None),
                "piva_sul_sito": bool(riass.get("piva_confermata")),
            }

            nis_prim = riass.get("settore_nis2_primario")
            if nis_prim and len(nis_lab) > 1 and ctx.nis_map:
                mappa_nis = {norm(k): set(v) for k, v in ctx.nis_map.items()}
                if norm(nis_prim) in mappa_nis:
                    nis_comp = mappa_nis[norm(nis_prim)]
                    flags.append(f"nis_disambiguato:{nis_prim}")

            if riass.get("evidenza_sufficiente") and ctx.collection is not None:
                rag = rag_evidence(
                    collection=ctx.collection,
                    queries=riass["descrizioni_ateco"],
                    top_k=5,
                    min_sim=ctx.min_sim,
                )
            qualita, qflags = valuta_qualita(ident, riass, rag, ctx)
            flags += qflags
            sw = rag["top"] if qualita != "assente" and rag else None
        except Exception as e:
            flags.append(f"adk_researcher_errore:{type(e).__name__}:{e}")

    # 5. Elezione dinamica del codice ATECO primario tra i codici non ordinati del DB
    c_in, sec_in = _scegli_codice_principale_db(
        codici_db=codici_db,
        mappa_risultati=mappa_risultati,
        codice_suggerito_researcher=codice_suggerito_researcher,
        settore_web=sw,
        nis_comp=nis_comp,
    )

    if c_in and codici_db and c_in != codici_db[0]:
        flags.append(f"ateco_primario_rieletto:{codici_db[0]}->{c_in}")

    m_in = mappa_risultati.get(c_in) if c_in else None
    m_sec = [mappa_risultati[cod] for cod in sec_in if cod in mappa_risultati]

    if m_in and raccordo_ateco in ("CONTENITORE_FORMALE", "OBSOLETO/SUPERATO"):
        if not (sw and m_in.get("settore") == sw):
            m_in["conf"] = "bassa"
            flags.append(f"ateco_db_{raccordo_ateco.lower().replace('/', '_')}")

    # 6. Assemblaggio oggetto Segnali e traccia di audit
    settori_secondari = list(dict.fromkeys([m["settore"] for m in m_sec if m.get("settore")]))
    candidati_rag = list((rag or {}).get("scores", {}).keys())
    strumentale = bool(c_in and c_in.startswith("70.10"))

    segnali = Segnali(
        settore_codice=m_in["settore"] if m_in else None,
        conf_codice=m_in["conf"] if m_in else None,
        settori_secondari=settori_secondari,
        strumentale=strumentale,
        settore_web=sw,
        qualita_web=qualita,
        candidati_rag=candidati_rag,
        nis_compatibili=nis_comp,
        storico=storico,
        storico_indipendente=ctx.storico_indipendente,
        r0=r0_res,
        flags=flags,
    )

    traccia = {
        "id": rec_id,
        "denominazione": nome,
        "settore_originale":storico,
        "nis": {
            "dichiarati": nis_lab,
            "compatibili": sorted(nis_comp),
        },
        "r0": r0_res,
        "coppie_ateco_db": [{"codice": cod, "descrizione": desc_ateco_map.get(cod, "")} for cod in codici_db],
        "descrizioni_ateco_db": desc_ateco_list,
        "codici": {
            "input": m_in,
            "web_primario": None,
            "web_secondari": m_sec,
            "scelto": m_in,
        },
        "web": {
            **(web or {}),
            "identita": ident or {"livello": None, "piva_sul_sito": False},
        } if web else None,
        "riassunto": riass,
        "rag": rag,
        "qualita_web": qualita,
    }

    return segnali, traccia


def _parse_nis_dettagliato(val: Any, nis_map: dict[str, set[str]] | None = None) -> tuple[list[str], set[str], list[str]]:
    """Estrae etichette NIS2 dichiarate, settori compatibili e flags."""
    nis_lab = _split_multi(val)
    nis_comp: set[str] = set()
    flags: list[str] = []

    if nis_lab and nis_map:
        mappa_nis = {norm(k): set(v) for k, v in nis_map.items()}
        for et in nis_lab:
            et_norm = norm(et)
            et_base = re.sub(r"\s*\(allegato\s+[ivx]+\)\s*$", "", et_norm).strip()
            if et_norm in mappa_nis:
                nis_comp |= mappa_nis[et_norm]
            elif et_base in mappa_nis:
                nis_comp |= mappa_nis[et_base]
            else:
                flags.append(f"nis_etichetta_sconosciuta:{et}")

    return nis_lab, nis_comp, flags


def parse_nis(
    val: Any,
    nis_map: dict[str, set[str]] | None = None,
) -> list[str] | tuple[list[str], set[str], list[str]]:
    """
    - Con 1 argomento (chiamata da pipeline_finale.py -> elenca_nis): restituisce la lista delle etichette NIS2.
    - Con 2 argomenti (chiamata da costruisci_segnali): restituisce (etichette_dichiarate, settori_compatibili, flags).
    """
    nis_lab = _split_multi(val)
    if nis_map is None:
        return nis_lab

    nis_comp: set[str] = set()
    flags: list[str] = []

    if nis_lab and nis_map:
        mappa_nis = {norm(k): set(v) for k, v in nis_map.items()}
        for et in nis_lab:
            et_norm = norm(et)
            et_base = re.sub(r"\s*\(allegato\s+[ivx]+\)\s*$", "", et_norm).strip()
            if et_norm in mappa_nis:
                nis_comp |= mappa_nis[et_norm]
            elif et_base in mappa_nis:
                nis_comp |= mappa_nis[et_base]
            else:
                flags.append(f"nis_etichetta_sconosciuta:{et}")

    return nis_lab, nis_comp, flags


def classifica_record(record: dict, ctx: Contesto, policy: str = "entita") -> dict:
    """
    Compatibile con pipeline_finale.py: esegue costruisci_segnali -> decidi_settore
    e restituisce il dizionario decisionale arricchito con la chiave 'traccia'.
    """
    from decisione_settore import decidi_settore

    segnali, traccia = costruisci_segnali(record, ctx)
    dec = decidi_settore(segnali, policy=policy)
    return {**dec, "traccia": traccia}