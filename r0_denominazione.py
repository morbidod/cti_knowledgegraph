#!/usr/bin/env python3
"""
r0_denominazione.py — R0: regole deterministiche sulla denominazione (+ flag pubblico/privato/pac).

Si chiama prima della pipeline principale:

    from r0_denominazione import r0_classifica

    r = r0_classifica(record)                     # record: dict o riga di DataFrame (.to_dict())
    r = r0_classifica(record, web_snippets=testo) # secondo passaggio, dopo il controllo web

    r["stato"]:
        "risolto"        settore deciso: accettalo e salta la pipeline principale
        "da_confermare"  ipotesi plausibile ma debole: fai il controllo web (quick_web_check_serper)
                         e richiama r0_classifica(record, web_snippets=...)
        "escalation"     nessuna decisione: passa alla pipeline principale; usa hint_settori e flags
                         come contesto, non come risposta

    Altri campi: settore_target, regola, confidenza (alta|media|bassa|None), flags, hint_settori,
    motivo, fonte_decisionale, altre_regole.

Come entrano i flag pubblico/privato/pac (NON affidabili al 100%):
  - non decidono mai da soli: senza una regola sul nome danno solo `hint_settori`;
  - se una regola sul nome scatta, il flag concorde alza il punteggio, quello discorde lo abbassa;
  - flag incoerenti (pubblico e privato entrambi veri, pac senza pubblico) vengono ignorati e segnalati.

Punteggio:  regola alta = 2, media = 1;  flag concorde +1, discorde -1.
            >=2 risolto | 1 da_confermare | <=0 escalation       (confidenza: >=3 alta, 2 media, 1 bassa)

Le regole sono nella tabella REGOLE: per aggiungerne o cambiarne una basta modificare quella.
I pattern lavorano su testo normalizzato (minuscolo, senza accenti, apostrofi come spazi).
`python r0_denominazione.py` esegue l'auto-test.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Mapping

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

PAC, PAL = "Pubblica amministrazione centrale", "Pubblica amministrazione locale"
ORG, PRIV = "Organizzazioni associative", "Altre società private"
UNI, IST, SAN = "Università e ricerca", "Istruzione", "Sanitario"
PARTECIPATE = ("Altre società pubbliche", "Società di servizi pubblici")


# ----------------------------------------------------------------------------- normalizzazione
def norm(text: Any) -> str:
    t = unicodedata.normalize("NFKD", str(text if text is not None else ""))
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = re.sub(r"[’'`´]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def to_bool(x: Any) -> bool | None:
    """True/False/None da bool, 0/1, 'SI'/'NO', NaN..."""
    if x is None:
        return None
    if isinstance(x, str):
        v = x.strip().lower()
        if v in {"true", "t", "1", "si", "sì", "s", "yes", "y", "vero"}:
            return True
        if v in {"false", "f", "0", "no", "n", "falso"}:
            return False
        return None
    try:
        if x != x:                      # NaN
            return None
        return bool(x)
    except Exception:
        return None


# ----------------------------------------------------------------------------- tabella regole
@dataclass(frozen=True)
class Regola:
    id: str
    settore: str | None
    rx: re.Pattern
    conf: str                              # "alta" | "media"
    famiglia: str
    atteso_pubblico: bool | None = None    # cosa ci aspettiamo dal flag pubblico (None = indifferente)
    atteso_pac: bool | None = None         # True = ci aspettiamo pac; False = non ci aspettiamo pac
    blocca_societa: bool = False           # con forma societaria (S.p.A., S.r.l.) la regola non vale
    contraddice: re.Pattern | None = None  # parole nel nome/web che smentiscono la regola
    hint_only: bool = False                # non decide: produce solo hint_settori
    hints: tuple[str, ...] = ()
    nota: str = ""


def _r(p: str) -> re.Pattern:
    return re.compile(p)


CONTRADDICE_STUDI = _r(r"\b(software|cloud|cyber|ict|informatic[ao]|digital[ei]?|tech|immobiliare|"
                       r"compravendita|energia|energetic[ao])\b")
CONTRADDICE_ASSOC = _r(r"\b(internet\s+provider|telecomunicazioni|ospedal[ei]|sanitari[oa])\b")

_PA = dict(blocca_societa=True, atteso_pubblico=True)
_PAC = dict(_PA, atteso_pac=True, famiglia="PA_CENTRALE")
_PAL = dict(_PA, atteso_pac=False, famiglia="PA_LOCALE")

# L'ORDINE conta: vale la prima regola che scatta (le altre finiscono in `altre_regole`).
REGOLE: list[Regola] = [
    # ---- PA centrale
    Regola("PA_MINISTERO", PAC, _r(r"^ministero\b"), "alta", **_PAC),
    Regola("PA_PRESIDENZA", PAC, _r(r"^presidenza\s+(del\s+consiglio|della\s+repubblica)\b"), "alta", **_PAC),
    Regola("PA_AGENZIA_NAZIONALE", PAC, _r(
        r"^agenzia\s+(delle\s+(entrate|dogane|accise)|del\s+demanio|italiana\s+del\s+farmaco|"
        r"per\s+l\s+italia\s+digitale|per\s+la\s+cybersicurezza|per\s+la\s+coesione|"
        r"nazionale\s+per\s+i\s+servizi\s+sanitari)\b"), "alta", **_PAC),
    Regola("PA_ENTI_NAZIONALI", PAC, _r(
        r"^(inps|inail|istat|istituto\s+nazionale\s+(della\s+previdenza\s+sociale|di\s+statistica)|"
        r"istituto\s+superiore\s+di\s+sanita)\b"), "alta", **_PAC),
    Regola("PA_ORGANI_STATO", PAC, _r(
        r"^(corte\s+(dei\s+conti|di\s+cassazione|costituzionale)|consiglio\s+di\s+stato|"
        r"avvocatura\s+(generale\s+)?dello\s+stato|senato\s+della\s+repubblica|camera\s+dei\s+deputati|"
        r"guardia\s+di\s+finanza|arma\s+dei\s+carabinieri|polizia\s+di\s+stato)\b"), "alta", **_PAC),
    Regola("PA_PERIFERICI_STATO", PAC, _r(
        r"^(prefettura|questura|tribunale|procura\s+della\s+repubblica|corte\s+d\s+appello|"
        r"comando\s+(provinciale|regionale|generale))\b"), "media",
        nota="organi periferici dello Stato: verifica che nella tua definizione di PAC rientrino",
        **_PAC),
    Regola("PA_AUTORITA", None, _r(r"^autorita\s+(di\s+bacino|di\s+sistema\s+portuale)\b"), "media",
           "PA_AMBIGUA", hint_only=True, hints=(PAC, PAL), blocca_societa=True,
           nota="enti nazionali o locali: livello da verificare"),
    # ---- PA locale
    Regola("PA_COMUNE", PAL, _r(r"^(comune|citta)\s+di\b"), "alta", **_PAL),
    Regola("PA_CITTA_METROPOLITANA", PAL, _r(r"^citta\s+metropolitana\b"), "alta", **_PAL),
    Regola("PA_PROVINCIA", PAL, _r(r"^provincia\s+(di|autonoma|regionale)\b"), "alta", **_PAL),
    Regola("PA_REGIONE", PAL, _r(r"^regione\s+(autonoma\s+)?[a-z]"), "alta", **_PAL),
    Regola("PA_UNIONE_COMUNI", PAL, _r(
        r"^(unione\s+(dei\s+|di\s+)?comuni|unione\s+montana|comunita\s+montana)\b"), "alta", **_PAL),
    Regola("PA_CAMERA_COMMERCIO", PAL, _r(r"^camera\s+di\s+commercio\b"), "alta",
           nota="ente pubblico camerale: livello locale da validare", **_PAL),
    Regola("PA_CONSORZIO_BONIFICA", PAL, _r(r"^consorzio\s+(di\s+|della\s+)?bonific"), "alta", **_PAL),
    Regola("PA_ENTE_PARCO", PAL, _r(r"^(ente\s+parco|parco\s+(nazionale|regionale))\b"), "media", **_PAL),
    # ---- sanità pubblica
    Regola("SAN_AZIENDE_SANITARIE", SAN, _r(
        r"^(asl|asst|ausl|aulss|usl)\b|^azienda\s+(sanitaria|ospedaliera|ospedaliero|unita\s+sanitaria|"
        r"socio\s*-?\s*sanitaria|zero)\b"), "alta", "SANITA_PUBBLICA",
        atteso_pubblico=True, atteso_pac=False, blocca_societa=True),
    # ---- ordini, casse, associazioni
    Regola("ORG_ORDINE_COLLEGIO", ORG, _r(
        r"\bordine\s+(dei|degli|delle)\s+(medici|chirurghi|odontoiatri|farmacisti|veterinari|biologi|chimici|"
        r"fisici|psicologi|avvocati|notai|dottori\s+commercialisti|commercialisti|ingegneri|architetti|"
        r"geologi|agronomi|infermieri|ostetriche|giornalisti|assistenti\s+sociali|consulenti\s+del\s+lavoro|"
        r"periti|geometri|tecnici)\b|"
        r"\bcollegio\s+(dei\s+|degli\s+|delle\s+)?(geometri|periti|ostetriche|infermieri|ragionieri)\b|"
        r"\bconsiglio\s+nazionale\s+(forense|dei\s+dottori\s+commercialisti)\b"), "alta", "ASSOCIATIVE"),
    Regola("ORG_CASSA", ORG, _r(r"\bcassa\s+edile\b|\bcassa\s+(nazionale\s+)?(di\s+previdenza|forense)\b"),
           "alta", "ASSOCIATIVE"),
    Regola("ORG_FORTE", ORG, _r(
        r"\b(confindustria|confartigianato|confcommercio|confesercenti|coldiretti|sindacato|cgil|cisl|uil|"
        r"pro\s+loco|automobile\s+club|onlus)\b"), "alta", "ASSOCIATIVE", contraddice=CONTRADDICE_ASSOC),
    Regola("ORG_GENERICA", ORG, _r(
        r"(?<!\w)assoc\.(?!\w)|\bassociazione\b(?!\s+professionale)|\bfederazione\b|"
        r"\bunione\s+industriale\b|\barci\b|\baps\b|\bets\b"), "media", "ASSOCIATIVE",
        contraddice=CONTRADDICE_ASSOC),
    # ---- università e ricerca
    Regola("UNI_ENTI_RICERCA", UNI, _r(
        r"^(consiglio\s+nazionale\s+delle\s+ricerche|cnr|infn|ingv)\b|"
        r"^istituto\s+nazionale\s+di\s+(fisica\s+nucleare|geofisica|astrofisica|ricerca)\b|"
        r"^scuola\s+(normale\s+superiore|superiore\s+sant)"), "alta", "UNIVERSITA"),
    Regola("UNI_UNIVERSITA", UNI, _r(r"\b(universita|university|politecnico|ateneo)\b"), "alta", "UNIVERSITA"),
    # ---- istruzione
    Regola("IST_FORTE", IST, _r(
        r"\b(conservatorio|istituto\s+comprensivo|liceo|istituto\s+(tecnico|professionale|magistrale|statale|"
        r"di\s+istruzione)|scuola\s+(dell\s+infanzia|materna|primaria|secondaria|media|elementare|statale|"
        r"paritaria)|accademia\s+di\s+belle\s+arti)\b|(?<!\w)i\.\s?c\.(?!\w)|(?<!\w)i\.i\.s\.?(?!\w)"),
        "alta", "ISTRUZIONE"),
    Regola("IST_SIGLE", IST, _r(r"\b(iti|itis|ipsia|ipseoa|itcg|cpia)\b"), "media", "ISTRUZIONE"),
    Regola("IST_GENERICA", IST, _r(r"\bscuola\b"), "media", "ISTRUZIONE"),
    # ---- studi professionali (qui servono parole di professione, non solo "studio"/"partners")
    Regola("STU_LEGALE", PRIV, _r(
        r"(?<!\w)avv\.(?!\w)|\bavvocat[oi]\b|\bstudio\s+legale\b|\bstudio\s+associato\s+(di\s+)?avvocat"),
        "alta", "STUDI", atteso_pubblico=False, contraddice=CONTRADDICE_STUDI),
    Regola("STU_NOTARILE", PRIV, _r(r"\bnotai[oe]\b|\bstudio\s+notarile\b|\bnotarile\b"),
           "alta", "STUDI", atteso_pubblico=False, contraddice=CONTRADDICE_STUDI),
    Regola("STU_COMMERCIALISTA", PRIV, _r(
        r"\b(commercialist[aei]|revisor[ei]\s+(legal[ei]|contabil[ei])|studio\s+(commerciale|tributario|"
        r"contabile))\b"), "alta", "STUDI", atteso_pubblico=False, contraddice=CONTRADDICE_STUDI),
    Regola("STU_CONSULENTI_LAVORO", PRIV, _r(r"\bconsulent[ei]\s+del\s+lavoro\b"),
           "alta", "STUDI", atteso_pubblico=False, contraddice=CONTRADDICE_STUDI),
    Regola("STU_TECNICO", PRIV, _r(
        r"(?<!\w)(arch|geom|ing)\.(?!\w)|\b(architett[oi]|ingegner[ei]|geometr[ai])\b|"
        r"\bstudio\s+(tecnico|di\s+architettura|di\s+ingegneria)\b"), "alta", "STUDI",
        atteso_pubblico=False, contraddice=CONTRADDICE_STUDI,
        nota="'ing.' richiede il punto: evita ING Bank"),
    Regola("STU_MEDICO", SAN, _r(
        r"\bstudio\s+(medico|odontoiatric[oa]|dentistic[oa])\b|\bpoliambulatorio\b"), "alta", "STUDI",
        atteso_pubblico=False),
]

for _x in REGOLE:                                   # controllo a tempo di importazione
    assert _x.settore is None or _x.settore in TARGET_SECTORS, f"{_x.id}: settore non valido {_x.settore}"

FORMA_SOCIETARIA = _r(
    r"(?<!\w)(s\.?\s?p\.?\s?a\.?|s\.?\s?r\.?\s?l\.?\s?s?\.?|s\.?\s?c\.?\s?a\.?\s?r\.?\s?l\.?|"
    r"s\.?\s?a\.?\s?s\.?|s\.?\s?n\.?\s?c\.?|societa|cooperativa|consortile|soc\.\s?coop)(?!\w)")
PERSONA_FISICA_TITOLO = _r(r"^(avv|ing|arch|geom|dott|dr|rag|not)\.\s+\w+")
GUARDRAIL_CRITICO = _r(r"\b(acquedotto|idric[oa]|energia|gas|trasporti|ospedale|asl|irccs|telecomunicazioni)\b")


# ----------------------------------------------------------------------------- flag dataset
def _flags(record: Mapping[str, Any], f: list[str]) -> dict:
    pub, priv, pac = (to_bool(record.get(k)) for k in ("pubblico", "privato", "pac"))
    if pub is True and priv is True:
        f.append("flag_incoerenti:pubblico_e_privato")
        pub = priv = None
    if pac is True and pub is False:
        f.append("flag_incoerenti:pac_senza_pubblico")
        pac = None
    return {"pubblico": pub, "privato": priv, "pac": pac}


def _punteggio(r: Regola, fl: dict, f: list[str]) -> int:
    s = 2 if r.conf == "alta" else 1
    pub, priv, pac = fl["pubblico"], fl["privato"], fl["pac"]
    if r.atteso_pubblico is True:
        if pub is True and priv is not True:
            s += 1; f.append("flag_pubblico_concorde")
        elif priv is True and pub is not True:
            s -= 1; f.append("flag_pubblico_discorde")
    elif r.atteso_pubblico is False:
        if priv is True and pub is not True:
            s += 1; f.append("flag_privato_concorde")
        elif pub is True and priv is not True:
            s -= 1; f.append("flag_privato_discorde")
    if r.atteso_pac is True:
        if pac is True:
            s += 1; f.append("flag_pac_concorde")
        elif pac is False:
            s -= 1; f.append("flag_pac_discorde")
    elif r.atteso_pac is False and pac is True:
        s -= 1; f.append("flag_pac_discorde")
    return s


def _hint_da_flag(fl: dict) -> list[str]:
    if fl["pac"] is True:
        return [PAC]
    if fl["pubblico"] is True and fl["privato"] is not True:
        return [PAL, SAN, IST, UNI, *PARTECIPATE]
    return []


# ----------------------------------------------------------------------------- funzione principale
def _out(stato, settore=None, regola=None, conf=None, flags=None, hint=None, motivo="", altre=None):
    return {
        "stato": stato, "settore_target": settore, "regola": regola, "confidenza": conf,
        "flags": flags or [], "hint_settori": hint or [], "motivo": motivo,
        "fonte_decisionale": f"R0:{regola}" if regola else None, "altre_regole": altre or [],
    }


def r0_classifica(record: Mapping[str, Any], web_snippets: str | None = None,
                  guardrail_critico: bool = False) -> dict:
    """
    record: serve 'denominazione'; opzionali 'pubblico', 'privato', 'pac' (bool, 0/1, 'SI'/'NO').
    web_snippets: testo del controllo web, per il secondo passaggio.
    guardrail_critico: se True, nomi con acqua/energia/gas/trasporti/ospedale/asl/telecomunicazioni
                       vanno sempre in escalation (spento per default).
    """
    nome = norm(record.get("denominazione"))
    id = record.get("guid") if record.get("guid") else record.get("guid_holistic")
    flags: list[str] = []
    fl = _flags(record, flags)
    if not nome:
        return _out("escalation", flags=flags + ["denominazione_mancante"], hint=_hint_da_flag(fl),
                    motivo="denominazione vuota")

    if guardrail_critico and GUARDRAIL_CRITICO.search(nome):
        return _out("escalation", flags=flags + ["guardrail_critico"], hint=_hint_da_flag(fl),
                    motivo="parola di settore critico nella denominazione")

    societaria = bool(FORMA_SOCIETARIA.search(nome))
    testo = f"{nome} {norm(web_snippets)}" if web_snippets else nome

    match, partecipata = [], False
    for r in REGOLE:
        if not r.rx.search(nome):
            continue
        if r.blocca_societa and societaria:
            partecipata = True
            continue
        match.append(r)

    if partecipata:
        flags.append("possibile_partecipata")

    if not match:
        hint = _hint_da_flag(fl)
        if partecipata:
            hint = list(dict.fromkeys([*PARTECIPATE, *hint]))
        if hint:
            flags.append("solo_flag_dataset" if not partecipata else "solo_nome_partecipata")
        return _out("escalation", flags=flags, hint=hint,
                    motivo="nessuna regola sulla denominazione" + (" (nome da ente pubblico ma forma societaria)"
                                                                   if partecipata else ""))

    r, altre = match[0], [m.id for m in match[1:]]
    if r.hint_only:
        return _out("escalation", regola=r.id, flags=flags + ["livello_pa_da_verificare"],
                    hint=list(r.hints), altre=altre, motivo=r.nota)

    if r.contraddice and r.contraddice.search(testo):
        return _out("escalation", regola=r.id, flags=flags + ["contraddizione_nome_web"],
                    hint=[r.settore], altre=altre,
                    motivo=f"{r.id}: parole nel nome/web smentiscono la regola")

    s = _punteggio(r, fl, flags)
    if PERSONA_FISICA_TITOLO.search(nome) and not societaria:
        flags.append("possibile_persona_fisica")
    if r.nota:
        flags.append(f"nota:{r.nota}")

    stato = "risolto" if s >= 2 else "da_confermare" if s == 1 else "escalation"
    conf = "alta" if s >= 3 else "media" if s == 2 else "bassa" if s == 1 else None

    if stato == "da_confermare" and web_snippets and web_snippets.strip():
        stato, conf = "risolto", "media"                  # controllo web fatto, nessuna contraddizione
        flags.append("conferma_web_assenza_contraddizioni")

    if stato == "escalation":
        return _out("escalation", regola=r.id, flags=flags, hint=[r.settore], altre=altre,
                    motivo=f"{r.id}: i flag del dataset smentiscono la regola")
    print("r:",r)
    guid ={"guid":id}

    return _out(stato, r.settore, r.id, conf, flags, altre=altre,
                motivo=f"{r.id} (punteggio {s})")


def applica_r0(df, web_col: str | None = None, **kw):
    """Aggiunge a un DataFrame le colonne r0_* (una riga = un record). web_col: colonna con gli snippet."""
    import pandas as pd
    rows = []
    for _, row in df.iterrows():
        rec = row.to_dict()
        res = r0_classifica(rec, rec.get(web_col) if web_col else None, **kw)
        rows.append({f"r0_{k}": (", ".join(v) if isinstance(v, list) else v) for k, v in res.items()})
    return pd.concat([df.reset_index(drop=True), pd.DataFrame(rows)], axis=1)


# ----------------------------------------------------------------------------- auto-test
_CASI = [
    # (record, kwargs, settore atteso, stato atteso)
    ({"denominazione": "COMUNE DI VERONA"}, {}, PAL, "risolto"),
    ({"denominazione": "COMUNE DI VERONA", "pubblico": True, "privato": False, "pac": False}, {}, PAL, "risolto"),
    ({"denominazione": "COMUNE DI VERONA", "pubblico": "SI", "privato": "NO", "pac": "NO"}, {}, PAL, "risolto"),
    ({"denominazione": "COMUNE DI VERONA", "pubblico": False, "privato": True}, {}, PAL, "da_confermare"),
    ({"denominazione": "COMUNE DI VERONA", "pubblico": True, "privato": True}, {}, PAL, "risolto"),
    ({"denominazione": "MINISTERO DELL'ECONOMIA E DELLE FINANZE"}, {}, PAC, "risolto"),
    ({"denominazione": "MINISTERO DELL'ECONOMIA E DELLE FINANZE", "pubblico": True, "pac": False}, {}, PAC, "da_confermare"),
    ({"denominazione": "PREFETTURA DI MILANO"}, {}, PAC, "da_confermare"),
    ({"denominazione": "PREFETTURA DI MILANO", "pubblico": True, "pac": True}, {}, PAC, "risolto"),
    ({"denominazione": "CAMERA DI COMMERCIO DI TORINO"}, {}, PAL, "risolto"),
    ({"denominazione": "CONSORZIO DI BONIFICA DEL PO"}, {}, PAL, "risolto"),
    ({"denominazione": "AUTORITA DI BACINO DISTRETTUALE DEL PO"}, {}, None, "escalation"),
    ({"denominazione": "COMUNE DI BRESCIA SERVIZI S.R.L."}, {}, None, "escalation"),
    ({"denominazione": "ASL ROMA 1"}, {}, SAN, "risolto"),
    ({"denominazione": "ASL ROMA 1"}, {"guardrail_critico": True}, None, "escalation"),
    ({"denominazione": "UNIVERSITA DEGLI STUDI DI PADOVA"}, {}, UNI, "risolto"),
    ({"denominazione": "POLITECNICO DI MILANO"}, {}, UNI, "risolto"),
    ({"denominazione": "I.C. G. MARCONI"}, {}, IST, "risolto"),
    ({"denominazione": "ISTITUTO COMPRENSIVO MARCONI"}, {}, IST, "risolto"),
    ({"denominazione": "AVV. MARIO ROSSI"}, {}, PRIV, "risolto"),
    ({"denominazione": "ING. LUCA BIANCHI"}, {}, PRIV, "risolto"),
    ({"denominazione": "ING BANK N.V."}, {}, None, "escalation"),
    ({"denominazione": "STUDIO SOFTWARE CLOUD SRL"}, {}, None, "escalation"),
    ({"denominazione": "CYBER PARTNERS S.R.L."}, {}, None, "escalation"),
    ({"denominazione": "ENERGIKA SRL"}, {}, None, "escalation"),
    ({"denominazione": "STUDIO LEGALE ROSSI E ASSOCIATI"}, {}, PRIV, "risolto"),
    ({"denominazione": "STUDIO LEGALE ROSSI", "web": None}, {"web_snippets": "digital law cloud"}, None, "escalation"),
    ({"denominazione": "ORDINE DEGLI AVVOCATI DI ROMA"}, {}, ORG, "risolto"),
    ({"denominazione": "ASSOC. CULTURALE LUNA"}, {}, ORG, "da_confermare"),
    ({"denominazione": "ASSOC. CULTURALE LUNA"}, {"web_snippets": "associazione di promozione sociale"}, ORG, "risolto"),
    ({"denominazione": "ASSOCIAZIONE INTERNET PROVIDER ITALIANI"}, {}, None, "escalation"),
    ({"denominazione": "FEDERAZIONE ITALIANA GIUOCO CALCIO"}, {}, ORG, "da_confermare"),
    ({"denominazione": "ENERGIKA SRL", "pubblico": True, "pac": True}, {}, None, "escalation"),
]


def _selftest() -> int:
    ko = 0
    for rec, kw, att_sett, att_stato in _CASI:
        r = r0_classifica(rec, **kw)
        ok = r["stato"] == att_stato and r["settore_target"] == att_sett
        ko += not ok
        print(f"{'OK ' if ok else 'KO '} {rec['denominazione'][:42]:42s} {r['stato']:13s} "
              f"{str(r['settore_target'])[:30]:30s} {r['regola'] or '-':22s} {r['hint_settori'][:1] if att_sett is None else ''}")
        if not ok:
            print(f"      atteso: {att_stato} / {att_sett}   flags={r['flags']}")
    print(f"\n{len(_CASI) - ko}/{len(_CASI)} ok")
    return ko


if __name__ == "__main__":
    record={'denominazione':'Ministero dei Trasporti'}
    r = r0_classifica(record)
    print(r)
    #raise SystemExit(_selftest())
