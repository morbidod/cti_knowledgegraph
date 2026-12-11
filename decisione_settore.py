#!/usr/bin/env python3
"""
decisione_settore.py — tabella di decisione R0-R11, come funzione pura (nessuna rete, nessun LLM).

Riceve i segnali già raccolti e restituisce il settore finale con regola, stato e confidenza.
Chi sta a monte produce i segnali (ateco_sector_map, web_evidence/real_activity + RAG, r0_denominazione);
chi sta a valle chiama l'arbitro LLM solo se `richiede_llm` è True.

    from decisione_settore import Segnali, decidi_settore
    r = decidi_settore(Segnali(settore_codice="Commercio all'ingrosso e al dettaglio", conf_codice="alta",
                               settore_web="Commercio all'ingrosso e al dettaglio", qualita_web="forte"))

Segnali
  r0                dict restituito da r0_classifica (o None)
  settore_codice    settore di C* (ateco_sector_map);  conf_codice: "alta" | "media" | "bassa"
  strumentale       True se C* è holding / direzione aziendale / supporto ufficio / immobiliare
  settori_secondari settori dei codici ATECO secondari
  settore_web       settore dall'attività reale (RAG);  qualita_web: "forte" | "debole" | "assente"
  nis_compatibili   settori compatibili con i settori NIS dichiarati (via tabella di corrispondenza);
                    vuoto/None = nessuna dichiarazione o tabella non disponibile -> NIS neutro
  storico, storico_indipendente   settore storico e se è indipendente dal codice ATECO
  candidati_rag     primi settori del RAG, per il caso R11

Esito: settore, regola, stato (automatico | provvisorio | revisione), confidenza (alta | media | bassa),
       priorita_revisione, flags, motivo, esito_vs_storico, coerenza_nis, candidati, richiede_llm.

Policy per R9 (codice strumentale contro web forte): "entita" -> tiene il settore del codice,
"gruppo" -> prende quello del web; in entrambi i casi il record va in revisione prioritaria,
salvo spareggio NIS.
"""
from __future__ import annotations

from dataclasses import dataclass, field

LIV = ["bassa", "media", "alta"]


def _su(c: str) -> str:
    return LIV[min(LIV.index(c) + 1, 2)]


@dataclass
class Segnali:
    r0: dict | None = None
    settore_codice: str | None = None
    conf_codice: str | None = None
    strumentale: bool = False
    settori_secondari: set[str] = field(default_factory=set)
    settore_web: str | None = None
    qualita_web: str = "assente"
    nis_compatibili: set[str] | None = None
    storico: str | None = None
    storico_indipendente: bool = False
    candidati_rag: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)


def decidi_settore(s: Segnali, policy: str = "entita") -> dict:
    sc, sw, q, cc = s.settore_codice, s.settore_web, s.qualita_web, s.conf_codice
    if q == "assente":
        sw = None
    nis = set(s.nis_compatibili or [])
    flags = list(s.flags)
    r0 = s.r0 or {}

    def fin(settore, regola, stato, conf, motivo, prio=None, candidati=None, llm=False):
        if settore is None:
            esito = "non_verificabile"
        elif s.storico is None:
            esito = "non_verificabile"
        else:
            esito = "confermato" if settore == s.storico else "corretto"
        if not nis:
            coer = "assente"
        elif settore is not None and settore in nis:
            coer = "coerente"
        elif settore is None:
            coer = "assente"
        else:
            coer = "incoerente"
            if "incoerente_nis" not in flags:
                flags.append("incoerente_nis")
        return {
            "settore": settore, "regola": regola, "stato": stato, "confidenza": conf,
            "priorita_revisione": prio if stato == "revisione" else None,
            "flags": flags, "motivo": motivo, "esito_vs_storico": esito, "coerenza_nis": coer,
            "candidati": candidati or [], "richiede_llm": llm,
        }

    # ---- R0: regole sulla denominazione
    if r0.get("stato") == "risolto":
        return fin(r0["settore_target"], "R0", "automatico", r0.get("confidenza") or "media",
                   f"regola sul nome: {r0.get('regola')}")
    if r0.get("stato") == "da_confermare" and sw == r0.get("settore_target") and q in ("forte", "debole"):
        flags.append("r0_confermata_dal_web")
        return fin(sw, "R0", "automatico", "media", f"regola sul nome {r0.get('regola')} confermata dal web")
    if r0.get("hint_settori"):
        flags.append("r0_hint:" + "|".join(r0["hint_settori"]))

    # ---- nessun codice mappabile
    if sc is None:
        if sw and q == "forte":
            flags.append("da_solo_web")
            return fin(sw, "R6", "provvisorio", "media", "nessun codice mappabile; evidenza web forte")
        if sw:
            flags += ["da_solo_web", "evidenza_debole"]
            return fin(sw, "R6", "revisione", "bassa", "nessun codice mappabile; evidenza web debole", prio="normale")
        return fin(None, "R1", "revisione", None, "nessun codice mappabile e nessuna evidenza web", prio="normale")

    # ---- solo codice
    if sw is None:
        flags.append("non_verificato_web")
        if cc == "alta":
            return fin(sc, "R4", "provvisorio", "media", "solo codice affidabile, nessuna evidenza web")
        if s.storico_indipendente and s.storico == sc:
            flags.append("storico_concorde")
            return fin(sc, "R5", "provvisorio", "bassa", "solo codice fragile, ma lo storico indipendente concorda")
        return fin(sc, "R5", "revisione", "bassa", "solo codice fragile, nessuna evidenza web", prio="normale")

    # ---- fonti concordi
    if sc == sw:
        if cc in ("alta", "media") and q == "forte":
            return fin(sc, "R2", "automatico", "alta", "codice e web concordano")
        flags.append("conferma_parziale")
        conf = "alta" if sc in nis else "media"
        return fin(sc, "R3", "automatico", conf, "codice e web concordano, ma una fonte è fragile")

    # ---- fonti discordi
    if q == "forte" and sw in s.settori_secondari:
        flags.append("prevalenza_web_non_primario")
        return fin(sw, "R7", "automatico", "media", "il web coincide con un codice ATECO secondario")

    if q == "forte" and not s.strumentale:
        flags.append("ateco_divergente")
        if nis and sw in nis:
            return fin(sw, "R8", "automatico", "alta", "web forte, NIS compatibile con il web")
        if nis and sc in nis and sw not in nis:
            flags.append("nis_sostiene_codice")
            return fin(sc, "R8", "revisione", "bassa", "web forte ma la dichiarazione NIS sostiene il codice",
                       prio="alta")
        return fin(sw, "R8", "automatico", "media", "web forte contro il codice dichiarato")

    if q == "forte" and s.strumentale:
        flags.append("strumentale_vs_brand")
        if nis and sw in nis and sc not in nis:
            return fin(sw, "R9", "provvisorio", "media", "codice strumentale; la dichiarazione NIS sostiene il web")
        if nis and sc in nis and sw not in nis:
            return fin(sc, "R9", "revisione", "bassa", "codice strumentale; la dichiarazione NIS sostiene il codice",
                       prio="alta")
        scelto = sc if policy == "entita" else sw
        return fin(scelto, "R9", "revisione", "bassa",
                   f"codice strumentale contro web forte; policy '{policy}'", prio="alta")

    # q debole: spareggio NIS, poi regole R10/R11
    flags.append("evidenza_debole")
    regola = "R10" if cc in ("alta", "media") else "R11"
    compat = [x for x in dict.fromkeys((sc, sw)) if x in nis]
    if len(compat) == 1:
        flags.append("nis_spareggio")
        return fin(compat[0], regola, "provvisorio", "media", "evidenza debole; spareggio con la dichiarazione NIS")
    if regola == "R10":
        return fin(sc, "R10", "provvisorio", "bassa", "evidenza web debole: si tiene il codice")
    cand = list(dict.fromkeys([x for x in (sc, sw, *s.candidati_rag, s.storico) if x]))
    flags.append("arbitrato_llm")
    return fin(None, "R11", "revisione", "bassa", "fonti discordi e fragili: serve l'arbitro", prio="normale",
               candidati=cand, llm=True)


# ----------------------------------------------------------------------------- auto-test
C, W = "Commercio all'ingrosso e al dettaglio", "Altre società private"
T, M = "Tecnologico", "Manifatturiero"


def _casi():
    return [
        ("R0 risolto", Segnali(r0={"stato": "risolto", "settore_target": "Istruzione", "regola": "IST_FORTE", "confidenza": "alta"}),
         {}, "Istruzione", "R0", "automatico", "alta"),
        ("R0 confermata dal web", Segnali(r0={"stato": "da_confermare", "settore_target": "Organizzazioni associative", "regola": "ORG_GENERICA"},
                                       settore_web="Organizzazioni associative", qualita_web="debole"),
         {}, "Organizzazioni associative", "R0", "automatico", "media"),
        ("R1 niente", Segnali(), {}, None, "R1", "revisione", None),
        ("R6 solo web forte", Segnali(settore_web=T, qualita_web="forte"), {}, T, "R6", "provvisorio", "media"),
        ("R6 solo web debole", Segnali(settore_web=T, qualita_web="debole"), {}, T, "R6", "revisione", "bassa"),
        ("R4 solo codice alta", Segnali(settore_codice=C, conf_codice="alta"), {}, C, "R4", "provvisorio", "media"),
        ("R5 solo codice media", Segnali(settore_codice=C, conf_codice="media"), {}, C, "R5", "revisione", "bassa"),
        ("R5 + storico indipendente", Segnali(settore_codice=C, conf_codice="media", storico=C, storico_indipendente=True),
         {}, C, "R5", "provvisorio", "bassa"),
        ("R2 concordi", Segnali(settore_codice=T, conf_codice="alta", settore_web=T, qualita_web="forte"), {}, T, "R2", "automatico", "alta"),
        ("R3 concordi fragili", Segnali(settore_codice=T, conf_codice="bassa", settore_web=T, qualita_web="forte"), {}, T, "R3", "automatico", "media"),
        ("R3 + NIS compatibile", Segnali(settore_codice=T, conf_codice="bassa", settore_web=T, qualita_web="debole", nis_compatibili={T}),
         {}, T, "R3", "automatico", "alta"),
        ("R7 secondario", Segnali(settore_codice=M, conf_codice="alta", settore_web=C, qualita_web="forte", settori_secondari={C}),
         {}, C, "R7", "automatico", "media"),
        ("R8 web vince", Segnali(settore_codice=W, conf_codice="alta", settore_web=C, qualita_web="forte"), {}, C, "R8", "automatico", "media"),
        ("R8 + NIS sul web", Segnali(settore_codice=W, conf_codice="alta", settore_web=T, qualita_web="forte", nis_compatibili={T}),
         {}, T, "R8", "automatico", "alta"),
        ("R8 NIS sostiene codice", Segnali(settore_codice=M, conf_codice="alta", settore_web=T, qualita_web="forte", nis_compatibili={M}),
         {}, M, "R8", "revisione", "bassa"),
        ("R9 Eurospin, policy entità", Segnali(settore_codice=W, conf_codice="media", strumentale=True, settore_web=C, qualita_web="forte"),
         {}, W, "R9", "revisione", "bassa"),
        ("R9 policy gruppo", Segnali(settore_codice=W, conf_codice="media", strumentale=True, settore_web=C, qualita_web="forte"),
         {"policy": "gruppo"}, C, "R9", "revisione", "bassa"),
        ("R9 + NIS sul web", Segnali(settore_codice=W, conf_codice="media", strumentale=True, settore_web=T, qualita_web="forte", nis_compatibili={T}),
         {}, T, "R9", "provvisorio", "media"),
        ("R10 web debole", Segnali(settore_codice=M, conf_codice="alta", settore_web=T, qualita_web="debole"), {}, M, "R10", "provvisorio", "bassa"),
        ("R10 spareggio NIS", Segnali(settore_codice=M, conf_codice="alta", settore_web=T, qualita_web="debole", nis_compatibili={T}),
         {}, T, "R10", "provvisorio", "media"),
        ("R11 arbitro", Segnali(settore_codice=M, conf_codice="bassa", settore_web=T, qualita_web="debole", candidati_rag=[C]),
         {}, None, "R11", "revisione", "bassa"),
    ]


def _selftest() -> int:
    ko = 0
    for nome, seg, kw, sett, reg, stato, conf in _casi():
        r = decidi_settore(seg, **kw)
        ok = (r["settore"], r["regola"], r["stato"], r["confidenza"]) == (sett, reg, stato, conf)
        ko += not ok
        print(f"{'OK ' if ok else 'KO '} {nome:28s} {r['regola']:4s} {r['stato']:11s} {str(r['confidenza']):6s} {str(r['settore'])[:28]}")
        if not ok:
            print("      ottenuto:", (r["settore"], r["regola"], r["stato"], r["confidenza"]), "flags:", r["flags"])
    # moduli accessori
    r = decidi_settore(Segnali(settore_codice=T, conf_codice="alta", settore_web=T, qualita_web="forte", storico=M, nis_compatibili={C}))
    assert (r["esito_vs_storico"], r["coerenza_nis"], "incoerente_nis" in r["flags"]) == ("corretto", "incoerente", True), r
    r = decidi_settore(Segnali(settore_codice=M, conf_codice="bassa", settore_web=T, qualita_web="debole", storico=C, candidati_rag=[C, "Energia"]))
    assert r["richiede_llm"] and r["candidati"] == [M, T, C, "Energia"], r
    print(f"\n{len(_casi()) - ko}/{len(_casi())} ok + controlli su storico, NIS e candidati")
    return ko


if __name__ == "__main__":
    raise SystemExit(_selftest())
