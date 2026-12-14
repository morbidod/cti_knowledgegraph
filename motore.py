from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass, field
import json
import math
import re
from typing import Any, Callable

from tassonomia import TassonomiaIndex, invoca_r0, norm, pulisci_codice_ateco

CAMPI_DEFAULT: dict[str, str] = {
    "id": "guid_holistic",
    "denominazione": "name",
    "partita_iva": "partita_iva",
    "codice_fiscale": "codice_fiscale",
    "comune": "city",
    "sito": "sito_web",
    "ateco": "atecos",
    "nis": "settori",
    "storico": "settore_holistic",
}


@dataclass
class Contesto:
    index: TassonomiaIndex
    r0_fn: Callable[..., Any] | None = None
    nis_map: dict[str, set[str]] = field(default_factory=dict)
    usa_adk_researcher: bool = True
    storico_indipendente: bool = True
    min_sim: float = 0.45
    soglia_margine_rag: float = 0.12
    campi: dict[str, str] = field(default_factory=lambda: dict(CAMPI_DEFAULT))


@dataclass
class Segnali:
    settore_codice: str | None = None
    conf_codice: str | None = None
    settori_secondari: list[str] = field(default_factory=list)
    strumentale: bool = False
    settore_web: str | None = None
    qualita_web: str = "assente"
    candidati_rag: list[str] = field(default_factory=list)
    nis_compatibili: set[str] = field(default_factory=set)
    storico: str | None = None
    storico_indipendente: bool = False
    r0: dict = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)


# ----------------------------------------------------------------------------- Parsing & Normalizzazione
def txt(val: Any) -> str:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none", "null", "n/d", "na") else s


def vuoto(val: Any) -> bool:
    return txt(val) == ""


def ripara_mojibake(s: str) -> str:
    if not s:
        return ""
    try:
        if "Ã" in s or "â" in s:
            s2 = s.encode("latin1").decode("utf-8")
            if "Ã" in s2 or "â" in s2:
                s2 = s2.encode("latin1").decode("utf-8")
            return s2
    except Exception:
        pass
    return s


def norm_id_11(val: Any) -> str:
    s = txt(val)
    if s.endswith(".0"):
        s = s[:-2]
    d = re.sub(r"\D", "", s)
    return d.zfill(11) if 8 <= len(d) <= 11 else ""


def split_multi(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, (list, tuple, set)):
        return [txt(x) for x in val if txt(x)]
    s = txt(val)
    if not s:
        return []
    if s.startswith("[") and s.endswith("]"):
        for parser in (json.loads, ast.literal_eval):
            try:
                arr = parser(s)
                if isinstance(arr, (list, tuple)):
                    return [txt(x) for x in arr if txt(x)]
            except Exception:
                pass
    return [p.strip() for p in re.split(r"\s*[;|\n]\s*", s) if p.strip()]


def parse_nis(val: Any, nis_map: dict[str, set[str]] | None = None) -> tuple[list[str], set[str], list[str]]:
    nis_lab = [ripara_mojibake(x) for x in split_multi(val)]
    nis_comp: set[str] = set()
    flags: list[str] = []
    if nis_lab and nis_map:
        mappa = {norm(k): set(v) for k, v in nis_map.items()}
        for et in nis_lab:
            et_n = norm(et)
            et_base = re.sub(r"\s*\(allegato\s+[ivx]+\)\s*$", "", et_n).strip()
            if et_n in mappa:
                nis_comp |= mappa[et_n]
            elif et_base in mappa:
                nis_comp |= mappa[et_base]
            else:
                flags.append(f"nis_etichetta_sconosciuta:{et}")
    return nis_lab, nis_comp, flags


def estrai_coppie_ateco(raw: Any) -> list[tuple[str, str]]:
    if raw is None:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s.lower() in ("nan", "none", "null", "[]"):
            return []
        if s.startswith("[") and s.endswith("]"):
            for parser in (json.loads, ast.literal_eval):
                try:
                    raw = parser(s)
                    break
                except Exception:
                    pass
        else:
            raw = split_multi(s)
    if not isinstance(raw, (list, tuple)):
        return []

    coppie: list[tuple[str, str]] = []
    visti: set[str] = set()
    for item in raw:
        if isinstance(item, dict):
            cod = pulisci_codice_ateco(item.get("code") or item.get("codice") or item.get("codice_ateco"))
            desc = ripara_mojibake(txt(item.get("description") or item.get("descrizione")))
        else:
            s_item = ripara_mojibake(txt(item))
            cod = pulisci_codice_ateco(s_item)
            desc = re.sub(r"^\d{2}(?:\.\d{1,2}(?:\.\d{1,2})?)?\s*[-–:|]?\s*", "", s_item).strip()
        if cod and cod not in visti:
            visti.add(cod)
            coppie.append((cod, desc))
    return coppie


# ----------------------------------------------------------------------------- RAG & Risoluzione ATECO
def rag_evidence(index: TassonomiaIndex, queries: list[str], top_k: int = 5, min_sim: float = 0.45) -> dict:
    hits = index.search_semantic(queries, top_k=top_k)
    best_by_code: dict[str, dict] = {}
    for h in hits:
        cod = h["codice_ateco"]
        if cod not in best_by_code or h["similarita"] > best_by_code[cod]["similarita"]:
            best_by_code[cod] = h

    codes_sorted = sorted(best_by_code.values(), key=lambda x: x["similarita"], reverse=True)[:top_k]
    pesi: dict[str, float] = defaultdict(float)
    for item in codes_sorted:
        if item["settore"] and item["similarita"] >= min_sim:
            pesi[item["settore"]] += item["similarita"]

    tot = sum(pesi.values())
    scores = {k: round(v / tot, 4) for k, v in sorted(pesi.items(), key=lambda x: x[1], reverse=True)} if tot > 0 else {}
    ordinati = list(scores.items())
    top_sett = ordinati[0][0] if ordinati else None
    margine = round(ordinati[0][1] - (ordinati[1][1] if len(ordinati) > 1 else 0.0), 4) if ordinati else 0.0
    return {"top": top_sett, "margin": margine, "scores": scores, "codes": codes_sorted}


def risolvi_ateco_da_descrizione(cod: str, desc: str, index: TassonomiaIndex, min_sim_desc: float = 0.55) -> dict | None:
    div_2 = re.sub(r"\D", "", cod)[:2]
    if len(desc) >= 8:
        rag_desc = rag_evidence(index, [desc], top_k=15, min_sim=min_sim_desc)
        codes_all = rag_desc.get("codes") or []
        codes_div = [c for c in codes_all if re.sub(r"\D", "", c["codice_ateco"]).startswith(div_2)] if div_2 else codes_all
        validi = codes_div if codes_div else codes_all
        if validi:
            best = validi[0]
            top_sett, top_sim = best.get("settore"), float(best.get("similarita") or 0.0)
            second_sim = next((float(c["similarita"]) for c in validi[1:] if c.get("settore") and c.get("settore") != top_sett), 0.0)
            margine = round(top_sim - second_sim, 4) if second_sim > 0 else 1.0
            if top_sett and top_sim >= min_sim_desc:
                return {
                    "codice": cod,
                    "settore": top_sett,
                    "conf": "alta" if (top_sim >= 0.68 and margine >= 0.08) else "media",
                    "metodo": "rag_descrizione_ateco",
                    "nota": f"sim={top_sim:.3f}, margin={margine:.3f}, match_2022={best['codice_ateco']}",
                }
    return index.lookup_codice(cod)


def valuta_qualita(ident: dict | None, riass: dict | None, rag: dict | None, ctx: Contesto) -> tuple[str, list[str]]:
    qflags: list[str] = []
    if not riass or not riass.get("evidenza_sufficiente") or not rag or not rag.get("top"):
        return "assente", qflags
    if riass.get("possibile_omonimia"):
        return "debole", ["possibile_omonimia"]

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


# ----------------------------------------------------------------------------- Albero Decisionale
def decidi_settore(s: Segnali, policy: str = "entita") -> dict:
    sc, sw, q, cc = s.settore_codice, s.settore_web, s.qualita_web, s.conf_codice
    if q == "assente":
        sw = None
    nis = set(s.nis_compatibili or [])
    flags = list(s.flags)
    r0 = s.r0 or {}

    def fin(settore, regola, stato, conf, motivo, prio=None, candidati=None, llm=False):
        esito = "non_verificabile" if (settore is None or s.storico is None) else ("confermato" if settore == s.storico else "corretto")
        if not nis or settore is None:
            coer = "assente"
        elif settore in nis:
            coer = "coerente"
        else:
            coer = "incoerente"
            if "incoerente_nis" not in flags:
                flags.append("incoerente_nis")
        return {
            "settore": settore,
            "regola": regola,
            "stato": stato,
            "confidenza": conf,
            "priorita_revisione": prio if stato == "revisione" else None,
            "flags": flags,
            "motivo": motivo,
            "esito_vs_storico": esito,
            "coerenza_nis": coer,
            "candidati": candidati or [],
            "richiede_llm": llm,
        }

    # R0: regole su denominazione / IPA
    if r0.get("stato") == "risolto":
        return fin(r0["settore_target"], "R0", "automatico", r0.get("confidenza") or "media", f"regola sul nome: {r0.get('regola')}")
    if r0.get("stato") == "da_confermare" and (sw == r0.get("settore_target") or (sc is None and sw in (None, "Altre società private"))):
        flags.append("r0_prevale_su_web_generico")
        return fin(r0["settore_target"], "R0", "provvisorio", "media", f"regola IPA {r0.get('regola')} applicata in assenza di ATECO")
    if r0.get("hint_settori"):
        flags.append("r0_hint:" + "|".join(r0["hint_settori"]))

    # R_NIS_STORICO: consenso tra settore originale e dichiarazione NIS2
    if s.storico and nis and s.storico in nis and sc != s.storico:
        if not (q == "forte" and sw and sw != s.storico):
            flags += ["consenso_nis_storico", "ateco_superato_da_nis_storico"]
            stato = "automatico" if s.storico_indipendente else "provvisorio"
            conf = "alta" if s.storico_indipendente else "media"
            cand = list(dict.fromkeys([x for x in (s.storico, sc, sw) if x]))
            return fin(s.storico, "R_NIS_STORICO", stato, conf, f"consenso tra settore storico e dichiarazione NIS2 ({s.storico}) prevale su ATECO ({sc})", candidati=cand)

    # Nessun codice ATECO mappabile
    if sc is None:
        if sw and q == "forte":
            flags.append("da_solo_web")
            return fin(sw, "R6", "provvisorio", "media", "nessun codice mappabile; evidenza web forte")
        if sw:
            flags += ["da_solo_web", "evidenza_debole"]
            return fin(sw, "R6", "revisione", "bassa", "nessun codice mappabile; evidenza web debole", prio="normale")
        return fin(None, "R1", "revisione", None, "nessun codice mappabile e nessuna evidenza web", prio="normale")

    # Solo codice ATECO
    if sw is None:
        flags.append("non_verificato_web")
        if nis and sc not in nis:
            return fin(sc, "R4_NIS", "revisione", "bassa", "solo codice disponibile ma incoerente con la dichiarazione NIS2", prio="alta", candidati=list(dict.fromkeys([sc, *sorted(nis)])), llm=True)
        if cc == "alta":
            return fin(sc, "R4", "provvisorio", "media", "solo codice affidabile, nessuna evidenza web")
        if s.storico_indipendente and s.storico == sc:
            flags.append("storico_concorde")
            return fin(sc, "R5", "provvisorio", "bassa", "solo codice fragile, ma lo storico indipendente concorda")
        return fin(sc, "R5", "revisione", "bassa", "solo codice fragile, nessuna evidenza web", prio="normale")

    # Concordanza codice primario == web
    if sc == sw:
        if cc in ("alta", "media") and q == "forte":
            return fin(sc, "R2", "automatico", "alta", "codice e web concordano")
        flags.append("conferma_parziale")
        if nis and sc not in nis:
            return fin(sc, "R3_NIS", "revisione", "bassa", "codice e web debole concordano, ma contraddicono la dichiarazione NIS2", prio="alta", candidati=list(dict.fromkeys([sc, *sorted(nis)])), llm=True)
        return fin(sc, "R3", "automatico", "alta" if sc in nis else "media", "codice e web concordano, ma una fonte è fragile")

    # R_COD_NIS: consenso tra codice primario affidabile e NIS2
    if nis and sc in nis and cc in ("alta", "media") and not s.strumentale:
        flags.append("consenso_codice_nis")
        cand = list(dict.fromkeys([x for x in (sc, sw) if x]))
        if s.storico and s.storico == sc:
            flags.append("storico_concorde")
            return fin(sc, "R_COD_NIS_STORICO", "automatico", "alta", f"consenso tra codice primario, dichiarazione NIS2 e storico ({sc}) prevale sul web ({sw})", candidati=cand)
        return fin(sc, "R_COD_NIS", "provvisorio", "media", f"consenso tra codice primario e dichiarazione NIS2 ({sc}) prevale sul web ({sw})", candidati=cand)

    # Prevalenza codice ATECO secondario confermato dal web
    if sw in s.settori_secondari and (q == "forte" or (nis and sw in nis and sc not in nis)):
        flags.append("prevalenza_web_non_primario")
        if nis and sw not in nis:
            compat_sec = [x for x in dict.fromkeys((*s.settori_secondari, *s.candidati_rag)) if x in nis]
            if len(compat_sec) == 1:
                flags.append("nis_correzione_secondario")
                return fin(compat_sec[0], "R7_NIS", "provvisorio", "media", "il web richiama un secondario incoerente con NIS2; prevale il secondario compatibile NIS2")
            return fin(sw, "R7_NIS", "revisione", "bassa", "il web coincide con un codice ATECO secondario ma contraddice NIS2", prio="alta", candidati=list(dict.fromkeys([sw, *s.settori_secondari, *sorted(nis)])), llm=True)
        return fin(sw, "R7", "automatico" if q == "forte" else "provvisorio", "media", "il web coincide con un codice ATECO secondario")

    # Fonti discordi con web forte
    if q == "forte" and not s.strumentale:
        flags.append("ateco_divergente")
        if nis and sw in nis:
            return fin(sw, "R8", "automatico", "alta", "web forte, NIS compatibile con il web")
        if nis and sc in nis and sw not in nis:
            flags.append("nis_sostiene_codice")
            return fin(sc, "R8", "provvisorio", "media", "web forte ma la dichiarazione NIS sostiene il codice", candidati=list(dict.fromkeys([sc, sw])))
        if nis and sc not in nis and sw not in nis:
            return fin(None, "R8_NIS", "revisione", "bassa", "web forte contro il codice, ma entrambi incoerenti con NIS2", prio="alta", candidati=list(dict.fromkeys([sc, sw, *sorted(nis)])), llm=True)
        return fin(sw, "R8", "automatico", "media", "web forte contro il codice dichiarato")

    if q == "forte" and s.strumentale:
        flags.append("strumentale_vs_brand")
        if nis and sw in nis and sc not in nis:
            return fin(sw, "R9", "provvisorio", "media", "codice strumentale; la dichiarazione NIS sostiene il web")
        if nis and sc in nis and sw not in nis:
            flags.append("nis_sostiene_codice")
            return fin(sc, "R9", "provvisorio", "media", "codice strumentale; la dichiarazione NIS sostiene il codice", candidati=list(dict.fromkeys([sc, sw])))
        scelto = sc if policy == "entita" else sw
        return fin(scelto, "R9", "revisione", "bassa", f"codice strumentale contro web forte; policy '{policy}'", prio="alta", candidati=list(dict.fromkeys([x for x in (sc, sw, *sorted(nis)) if x])), llm=True)

    # Evidenza web debole: spareggio NIS, R10, R11
    flags.append("evidenza_debole")
    regola = "R10" if cc in ("alta", "media") else "R11"
    pool_nis = list(dict.fromkeys([x for x in (sc, sw, *s.candidati_rag) if x]))
    compat = [x for x in pool_nis if x in nis]
    if len(compat) == 1:
        flags.append("nis_spareggio")
        return fin(compat[0], regola, "provvisorio", "media", "evidenza debole; spareggio con la dichiarazione NIS")
    if regola == "R10":
        return fin(sc, "R10", "provvisorio", "bassa", "evidenza web debole: si tiene il codice")
    flags.append("arbitrato_llm")
    return fin(None, "R11", "revisione", "bassa", "fonti discordi e fragili: serve l'arbitro", prio="normale", candidati=list(dict.fromkeys([x for x in (sc, sw, *s.candidati_rag, s.storico) if x])), llm=True)


# ----------------------------------------------------------------------------- Entrypoint singolo record
def classifica_record(record: dict, ctx: Contesto, policy: str = "entita") -> dict:
    c = ctx.campi
    flags: list[str] = []

    rec_id = txt(record.get(c["id"]))
    nome = ripara_mojibake(txt(record.get(c["denominazione"])) or txt(record.get("soggetto_holistic")))
    storico = ripara_mojibake(txt(record.get(c["storico"]))) or None
    piva_val = norm_id_11(record.get(c["partita_iva"])) or norm_id_11(record.get(c["codice_fiscale"]))

    nis_lab, nis_comp, nis_flags = parse_nis(record.get(c["nis"]), ctx.nis_map)
    flags.extend(nis_flags)

    r0_res = invoca_r0(ctx.r0_fn, record, c)

    coppie_ateco_db = estrai_coppie_ateco(record.get(c["ateco"]))
    codici_db = [cod for cod, _ in coppie_ateco_db]
    desc_ateco_map = dict(coppie_ateco_db)

    if not codici_db and not vuoto(record.get(c["ateco"])):
        flags.append("codice_input_non_valido")

    mappa_risultati: dict[str, dict] = {}
    for cod, desc in coppie_ateco_db:
        res_m = risolvi_ateco_da_descrizione(cod, desc, ctx.index)
        if res_m and res_m.get("settore"):
            mappa_risultati[cod] = res_m

    web = riass = rag = ident = None
    qualita, sw = "assente", None
    codice_suggerito: str | None = None
    raccordo_ateco = ""

    if r0_res.get("stato") == "risolto":
        flags.append("web_saltato_r0")
    elif ctx.usa_adk_researcher and nome:
        try:
            from researcher_pipeline import ricerca_con_adk_researcher

            riass = ricerca_con_adk_researcher(
                denominazione=nome,
                piva_o_cf=piva_val or None,
                comune=txt(record.get(c["comune"])) or None,
                sito_noto=txt(record.get(c["sito"])) or None,
                codici_ateco_db=coppie_ateco_db,
                nis_dichiarati=nis_lab,
            )
            codice_suggerito = riass.get("codice_ateco_prevalente_db")
            raccordo_ateco = (riass.get("raccordo_ateco_storico") or "").upper()
            web = {
                "website": riass.get("sito_ufficiale"),
                "evidence_ok": riass.get("evidenza_sufficiente"),
                "evidence_text": f"[ADK Researcher] {riass.get('attivita_reale')} | ATECO DB scelto: {codice_suggerito or 'N/D'} ({raccordo_ateco or 'N/D'})",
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

            if riass.get("evidenza_sufficiente"):
                rag = rag_evidence(ctx.index, riass.get("descrizioni_ateco") or [], top_k=5, min_sim=ctx.min_sim)
            qualita, qflags = valuta_qualita(ident, riass, rag, ctx)
            flags += qflags
            sw = rag["top"] if qualita != "assente" and rag else None
        except Exception as e:
            flags.append(f"adk_researcher_errore:{type(e).__name__}:{e}")

    # Elezione dinamica del codice ATECO principale
    suggerito = pulisci_codice_ateco(codice_suggerito or "")
    if codici_db:
        ordinati = sorted(
            codici_db,
            key=lambda cod: (
                1 if suggerito and cod == suggerito else 0,
                1 if sw and (mappa_risultati.get(cod) or {}).get("settore") == sw else 0,
                1 if nis_comp and (mappa_risultati.get(cod) or {}).get("settore") in nis_comp else 0,
                len(re.sub(r"\D", "", cod)),
            ),
            reverse=True,
        )
        c_in, sec_in = ordinati[0], ordinati[1:]
    else:
        c_in, sec_in = None, []

    if c_in and codici_db and c_in != codici_db[0]:
        flags.append(f"ateco_primario_rieletto:{codici_db[0]}->{c_in}")

    m_in = mappa_risultati.get(c_in) if c_in else None
    m_sec = [mappa_risultati[cod] for cod in sec_in if cod in mappa_risultati]

    if m_in and raccordo_ateco in ("CONTENITORE_FORMALE", "OBSOLETO/SUPERATO") and not (sw and m_in.get("settore") == sw):
        m_in["conf"] = "bassa"
        flags.append(f"ateco_db_{raccordo_ateco.lower().replace('/', '_')}")

    segnali = Segnali(
        settore_codice=m_in["settore"] if m_in else None,
        conf_codice=m_in["conf"] if m_in else None,
        settori_secondari=list(dict.fromkeys([m["settore"] for m in m_sec if m.get("settore")])),
        strumentale=bool(c_in and c_in.startswith("70.10")),
        settore_web=sw,
        qualita_web=qualita,
        candidati_rag=list((rag or {}).get("scores", {}).keys()),
        nis_compatibili=nis_comp,
        storico=storico,
        storico_indipendente=ctx.storico_indipendente,
        r0=r0_res,
        flags=flags,
    )

    traccia = {
        "id": rec_id,
        "denominazione": nome,
        "settore_originale": storico,
        "nis": {"dichiarati": nis_lab, "compatibili": sorted(nis_comp)},
        "r0": r0_res,
        "coppie_ateco_db": [{"codice": cod, "descrizione": desc_ateco_map.get(cod, "")} for cod in codici_db],
        "codici": {"scelto": m_in, "secondari": m_sec},
        "web": {**(web or {}), "identita": ident or {"livello": None, "piva_sul_sito": False}} if web else None,
        "riassunto": riass,
        "rag": rag,
        "qualita_web": qualita,
    }

    dec = decidi_settore(segnali, policy=policy)
    return {**dec, "traccia": traccia}