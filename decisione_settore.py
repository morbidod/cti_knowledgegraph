from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Segnali:
    settore_codice: str | None = None
    conf_codice: str | None = None  # "alta" | "media" | "bassa"
    settori_secondari: list[str] = field(default_factory=list)
    strumentale: bool = False

    settore_web: str | None = None
    qualita_web: str = "assente"  # "forte" | "debole" | "assente"
    candidati_rag: list[str] = field(default_factory=list)

    nis_compatibili: set[str] | list[str] | None = None
    storico: str | None = None
    storico_indipendente: bool = False

    r0: dict = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)


def decidi_settore(s: Segnali, policy: str = "entita") -> dict:
    sc, sw, q, cc = s.settore_codice, s.settore_web, s.qualita_web, s.conf_codice
    if q == "assente":
        sw = None
    nis = set(s.nis_compatibili or [])
    flags = list(s.flags)
    r0 = s.r0 or {}

    def fin(settore, regola, stato, conf, motivo, prio=None, candidati=None, llm=False):
        if settore is None or s.storico is None:
            esito = "non_verificabile"
        else:
            esito = "confermato" if settore == s.storico else "corretto"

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

    # ---- R0: regole sulla denominazione / IPA
    if r0.get("stato") == "risolto":
        return fin(
            r0["settore_target"],
            "R0",
            "automatico",
            r0.get("confidenza") or "media",
            f"regola sul nome: {r0.get('regola')}",
        )
    if r0.get("stato") == "da_confermare" and (
        sw == r0.get("settore_target") or (sc is None and sw in (None, "Altre società private"))
    ):
        flags.append("r0_prevale_su_web_generico")
        return fin(
            r0["settore_target"],
            "R0",
            "provvisorio",
            "media",
            f"regola IPA {r0.get('regola')} applicata in assenza di ATECO",
        )
    if r0.get("stato") == "da_confermare" and sw == r0.get("settore_target") and q in ("forte", "debole"):
        flags.append("r0_confermata_dal_web")
        return fin(
            sw,
            "R0",
            "automatico",
            "media",
            f"regola sul nome {r0.get('regola')} confermata dal web",
        )
    if r0.get("hint_settori"):
        flags.append("r0_hint:" + "|".join(r0["hint_settori"]))

    # ---- R_NIS_STORICO: consenso tra settore storico e dichiarazione NIS2
    # Prevale su ATECO generico/obsoleto o evidenza web debole/assente
    if s.storico and nis and s.storico in nis and sc != s.storico:
        if not (q == "forte" and sw and sw != s.storico):
            flags += ["consenso_nis_storico", "ateco_superato_da_nis_storico"]
            stato = "automatico" if s.storico_indipendente else "provvisorio"
            conf = "alta" if s.storico_indipendente else "media"
            cand = list(dict.fromkeys([x for x in (s.storico, sc, sw) if x]))
            return fin(
                s.storico,
                "R_NIS_STORICO",
                stato,
                conf,
                f"consenso tra settore storico e dichiarazione NIS2 ({s.storico}) prevale su ATECO ({sc})",
                candidati=cand,
            )

    # ---- Nessun codice ATECO mappabile
    if sc is None:
        if sw and q == "forte":
            flags.append("da_solo_web")
            return fin(sw, "R6", "provvisorio", "media", "nessun codice mappabile; evidenza web forte")
        if sw:
            flags += ["da_solo_web", "evidenza_debole"]
            return fin(sw, "R6", "revisione", "bassa", "nessun codice mappabile; evidenza web debole", prio="normale")
        return fin(None, "R1", "revisione", None, "nessun codice mappabile e nessuna evidenza web", prio="normale")

    # ---- Solo codice ATECO (nessuna evidenza web utile)
    if sw is None:
        flags.append("non_verificato_web")
        if nis and sc not in nis:
            cand = list(dict.fromkeys([sc, *sorted(nis)]))
            return fin(
                sc,
                "R4_NIS",
                "revisione",
                "bassa",
                "solo codice disponibile ma incoerente con la dichiarazione NIS2",
                prio="alta",
                candidati=cand,
                llm=True,
            )
        if cc == "alta":
            return fin(sc, "R4", "provvisorio", "media", "solo codice affidabile, nessuna evidenza web")
        if s.storico_indipendente and s.storico == sc:
            flags.append("storico_concorde")
            return fin(sc, "R5", "provvisorio", "bassa", "solo codice fragile, ma lo storico indipendente concorda")
        return fin(sc, "R5", "revisione", "bassa", "solo codice fragile, nessuna evidenza web", prio="normale")

    # ---- Fonti concordi (codice primario == web)
    if sc == sw:
        if cc in ("alta", "media") and q == "forte":
            return fin(sc, "R2", "automatico", "alta", "codice e web concordano")
        flags.append("conferma_parziale")
        if nis and sc not in nis:
            cand = list(dict.fromkeys([sc, *sorted(nis)]))
            return fin(
                sc,
                "R3_NIS",
                "revisione",
                "bassa",
                "codice e web debole concordano, ma contraddicono la dichiarazione NIS2",
                prio="alta",
                candidati=cand,
                llm=True,
            )
        conf = "alta" if sc in nis else "media"
        return fin(sc, "R3", "automatico", conf, "codice e web concordano, ma una fonte è fragile")

    # ---- R_COD_NIS: consenso tra codice primario affidabile e dichiarazione NIS2 (sc in nis)
    # Prevale anche se il web/RAG diverge o richiama un codice secondario incoerente con NIS2
    if nis and sc in nis and cc in ("alta", "media") and not s.strumentale:
        flags.append("consenso_codice_nis")
        cand = list(dict.fromkeys([x for x in (sc, sw) if x]))
        if s.storico and s.storico == sc:
            flags.append("storico_concorde")
            return fin(
                sc,
                "R_COD_NIS_STORICO",
                "automatico",
                "alta",
                f"consenso tra codice primario, dichiarazione NIS2 e storico ({sc}) prevale sul web ({sw})",
                candidati=cand,
            )
        return fin(
            sc,
            "R_COD_NIS",
            "provvisorio",
            "media",
            f"consenso tra codice primario e dichiarazione NIS2 ({sc}) prevale sul web ({sw})",
            candidati=cand,
        )

    # ---- Fonti discordi: prevalenza di un codice ATECO secondario confermato dal web
    if sw in s.settori_secondari and (q == "forte" or (nis and sw in nis and sc not in nis)):
        flags.append("prevalenza_web_non_primario")
        if nis and sw not in nis:
            compat_sec = [x for x in dict.fromkeys((*s.settori_secondari, *s.candidati_rag)) if x in nis]
            if len(compat_sec) == 1:
                flags.append("nis_correzione_secondario")
                return fin(
                    compat_sec[0],
                    "R7_NIS",
                    "provvisorio",
                    "media",
                    "il web richiama un secondario incoerente con NIS2; prevale il secondario compatibile NIS2",
                )
            cand = list(dict.fromkeys([sw, *s.settori_secondari, *sorted(nis)]))
            return fin(
                sw,
                "R7_NIS",
                "revisione",
                "bassa",
                "il web coincide con un codice ATECO secondario ma contraddice NIS2",
                prio="alta",
                candidati=cand,
                llm=True,
            )
        stato_r7 = "automatico" if q == "forte" else "provvisorio"
        return fin(sw, "R7", stato_r7, "media", "il web coincide con un codice ATECO secondario")

    # ---- Fonti discordi con evidenza web forte
    if q == "forte" and not s.strumentale:
        flags.append("ateco_divergente")
        if nis and sw in nis:
            return fin(sw, "R8", "automatico", "alta", "web forte, NIS compatibile con il web")
        if nis and sc in nis and sw not in nis:
            flags.append("nis_sostiene_codice")
            cand = list(dict.fromkeys([sc, sw]))
            return fin(
                sc,
                "R8",
                "provvisorio",
                "media",
                "web forte ma la dichiarazione NIS sostiene il codice",
                candidati=cand,
            )
        if nis and sc not in nis and sw not in nis:
            cand = list(dict.fromkeys([sc, sw, *sorted(nis)]))
            return fin(
                None,
                "R8_NIS",
                "revisione",
                "bassa",
                "web forte contro il codice, ma entrambi incoerenti con NIS2",
                prio="alta",
                candidati=cand,
                llm=True,
            )
        return fin(sw, "R8", "automatico", "media", "web forte contro il codice dichiarato")

    if q == "forte" and s.strumentale:
        flags.append("strumentale_vs_brand")
        if nis and sw in nis and sc not in nis:
            return fin(sw, "R9", "provvisorio", "media", "codice strumentale; la dichiarazione NIS sostiene il web")
        if nis and sc in nis and sw not in nis:
            flags.append("nis_sostiene_codice")
            cand = list(dict.fromkeys([sc, sw]))
            return fin(
                sc,
                "R9",
                "provvisorio",
                "media",
                "codice strumentale; la dichiarazione NIS sostiene il codice",
                candidati=cand,
            )
        scelto = sc if policy == "entita" else sw
        cand = list(dict.fromkeys([x for x in (sc, sw, *sorted(nis)) if x]))
        return fin(
            scelto,
            "R9",
            "revisione",
            "bassa",
            f"codice strumentale contro web forte; policy '{policy}'",
            prio="alta",
            candidati=cand,
            llm=True,
        )

    # ---- Evidenza web debole: spareggio NIS su (sc, sw, candidati_rag), poi R10/R11
    flags.append("evidenza_debole")
    regola = "R10" if cc in ("alta", "media") else "R11"
    pool_nis = list(dict.fromkeys([x for x in (sc, sw, *s.candidati_rag) if x]))
    compat = [x for x in pool_nis if x in nis]
    if len(compat) == 1:
        flags.append("nis_spareggio")
        return fin(
            compat[0],
            regola,
            "provvisorio",
            "media",
            "evidenza debole; spareggio con la dichiarazione NIS",
        )

    if regola == "R10":
        return fin(sc, "R10", "provvisorio", "bassa", "evidenza web debole: si tiene il codice")

    cand = list(dict.fromkeys([x for x in (sc, sw, *s.candidati_rag, s.storico) if x]))
    flags.append("arbitrato_llm")
    return fin(
        None,
        "R11",
        "revisione",
        "bassa",
        "fonti discordi e fragili: serve l'arbitro",
        prio="normale",
        candidati=cand,
        llm=True,
    )