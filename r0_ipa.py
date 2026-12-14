#!/usr/bin/env python3
"""
r0_ipa.py — R0 basata sull'elenco IPA (open data enti PA) + regole sulla denominazione.

Idea: l'IPA dice "questo soggetto è un ente pubblico di tipo X" (colonna Codice_Categoria).
Ma NON per tutte le categorie ne discende il settore:

  RISOLVI   la categoria determina il settore (scuole -> Istruzione, ASL -> Sanitario, Comuni -> PA locale...)
            alta  -> stato "risolto"
            media -> stato "da_confermare" (il web/ATECO può confermare o smentire)
  HINT      ente pubblico ma il settore dipende dall'attività (consorzi, aziende speciali, fondazioni, ASP,
            autorità d'ambito...): nessun settore forzato, resta la decisione per ATECO/web, con un hint
  SOCIETA   società partecipate / gestori di servizi pubblici / stazioni appaltanti (L37, SA, SAG, S01, S01G):
            "vale l'ateco" -> nessun settore da IPA, solo flag `ente_ipa_societa` + hint (Società di servizi
            pubblici / Altre società pubbliche)

Accorgimenti applicati prima di risolvere:
  - forma societaria nel nome (S.p.A., S.r.l., ...) -> mai risolto da IPA, trattato come SOCIETA
  - L6 (Comuni e consorzi) -> PA locale solo se il nome è davvero un Comune/Unione/Città; i consorzi no
  - ente in liquidazione -> alta scende a media (flag `ente_in_liquidazione`)
  - stesso CF con categorie IPA discordanti -> solo hint (flag `ipa_categorie_discordanti`)
  - IPA e regole sul nome discordano -> vince IPA se alta ma stato "da_confermare" (flag `ipa_nome_discordi`)
  - nome da PA ma assente da IPA -> flag `pa_non_in_ipa` (nessun declassamento: l'elenco può essere vecchio)

Uso:
    ipa = IpaIndex.from_xlsx("enti.xlsx")
    r0  = r0_con_ipa(record, ipa)            # stessa struttura di r0_classifica
    ctx = Contesto(..., r0_fn=functools.partial(r0_con_ipa, ipa=ipa))
Le categorie sono in CATEGORIE: modificale a piacere (es. AFAM: UNI o IST).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from r0_denominazione import (FORMA_SOCIETARIA, IST, PAC, PAL, PARTECIPATE, SAN, UNI, ORG, norm, r0_classifica)

# azione: "risolvi" | "hint" | "societa"
@dataclass(frozen=True)
class Cat:
    azione: str
    settore: str | None = None
    conf: str = "alta"                  # alta | media (solo per "risolvi")
    hint: tuple[str, ...] = ()
    nome_ok: str | None = None          # regex sul nome normalizzato: se non combacia, la categoria non risolve
    desc: str = ""


_COMUNE = r"^(comune|citta|unione|comunita|municipio|provincia|regione)\b"

CATEGORIE: dict[str, Cat] = {
    # --- istruzione / ricerca / sanità
    "L33": Cat("risolvi", IST, "alta", desc="Istituzioni scolastiche"),
    "L17": Cat("risolvi", UNI, "alta", desc="Università"),
    "L43": Cat("risolvi", UNI, "media", desc="AFAM (conservatori, accademie): cambia in IST se preferisci"),
    "L28": Cat("risolvi", UNI, "media", desc="Consorzi/centri interuniversitari"),
    "C8":  Cat("risolvi", UNI, "media", desc="Enti di ricerca"),
    "L7":  Cat("risolvi", SAN, "alta", desc="ASL"),
    "L8":  Cat("risolvi", SAN, "alta", desc="Aziende ospedaliere, IRCCS"),
    "C12": Cat("risolvi", SAN, "alta", desc="Istituti zooprofilattici"),
    # --- PA centrale
    "C1":  Cat("risolvi", PAC, "alta", desc="Ministeri"),
    "C2":  Cat("risolvi", PAC, "alta", desc="Organi costituzionali"),
    "C10": Cat("risolvi", PAC, "alta", desc="Agenzie fiscali"),
    "C11": Cat("risolvi", PAC, "alta", desc="Forze di polizia"),
    "C5":  Cat("risolvi", PAC, "alta", desc="Autorità indipendenti"),
    "C16": Cat("risolvi", PAC, "alta", desc="INPS/INAIL"),
    # --- PA locale
    "L4":  Cat("risolvi", PAL, "alta", desc="Regioni e consigli regionali"),
    "L5":  Cat("risolvi", PAL, "alta", desc="Province"),
    "L45": Cat("risolvi", PAL, "alta", desc="Città metropolitane"),
    "L6":  Cat("risolvi", PAL, "alta", nome_ok=_COMUNE, desc="Comuni (i consorzi di L6 restano hint)"),
    "L12": Cat("risolvi", PAL, "alta", desc="Comunità/unioni montane"),
    "L18": Cat("risolvi", PAL, "alta", desc="Unioni di comuni"),
    "L35": Cat("risolvi", PAL, "media", desc="Camere di commercio"),
    "L38": Cat("risolvi", PAL, "media", desc="Enti parco"),
    "L10": Cat("risolvi", PAL, "media", desc="Enti per il turismo"),
    "L13": Cat("risolvi", PAL, "media", desc="Agenzie regionali sviluppo agricolo"),
    "L15": Cat("risolvi", PAL, "media", desc="Enti diritto allo studio"),
    "L19": Cat("risolvi", PAL, "media", desc="Agenzie regionali lavoro"),
    "L21": Cat("risolvi", PAL, "media", desc="Agenzie regionali agricole"),
    # --- associativi
    "C14": Cat("risolvi", ORG, "alta", desc="Ordini professionali"),
    "C13": Cat("risolvi", ORG, "media", desc="Automobile Club"),
    # --- ente pubblico ma settore dipende dall'attività
    "L1":  Cat("hint", hint=(PAL,), desc="Altre amministrazioni locali/aziende speciali"),
    "L2":  Cat("hint", hint=(PAL, UNI), desc="Agenzie regionali (ARPA, istituti)"),
    "C3":  Cat("hint", hint=(PAC, "Trasporti"), desc="Altri enti nazionali"),
    "C7":  Cat("hint", hint=("Intrattenimento", UNI), desc="Fondazioni/musei/istituzioni culturali"),
    "L11": Cat("hint", hint=("Trasporti", "Infrastrutture", PAC), desc="Autorità di sistema portuale"),
    "L16": Cat("hint", hint=("Intrattenimento",), desc="Fondazioni lirico-sinfoniche"),
    "L31": Cat("hint", hint=("Intrattenimento",), desc="Teatri stabili"),
    "L20": Cat("hint", hint=(PAC,), desc="ARAN"),
    "L22": Cat("hint", hint=(SAN, UNI, PAL), desc="Agenzie regionali sanità/ricerca"),
    "L24": Cat("hint", hint=(PAL, "Energia"), desc="Consorzi BIM"),
    "L34": Cat("hint", hint=(SAN, "Altre società private"), desc="ASP, fondazioni di assistenza"),
    "L36": Cat("hint", hint=("Società di servizi pubblici", PAL), desc="Consorzi di servizi"),
    "L39": Cat("hint", hint=(PAL, "Costruzioni"), desc="ATER/IACP"),
    "L40": Cat("hint", hint=(PAC, PAL, "Fornitura di acqua potabile"), desc="Autorità di bacino"),
    "L42": Cat("hint", hint=(PAL, "Infrastrutture"), desc="Consorzi ASI"),
    "L44": Cat("hint", hint=("Società di servizi pubblici", "Fornitura di acqua potabile", PAL), desc="ATO/ambiti"),
    "L46": Cat("hint", hint=(PAC,), desc="Altre agenzie/commissioni"),
    "L47": Cat("hint", hint=(PAC, PAL), desc="Commissari/soggetti attuatori"),
    "C17": Cat("hint", hint=("Servizi finanziari",), desc="Casse di previdenza (privatizzate)"),
    # --- società: vale l'ATECO
    "L37": Cat("societa", desc="Gestori di pubblici servizi"),
    "SAG": Cat("societa", desc="Gestori di pubblici servizi (stazioni appaltanti)"),
    "SA":  Cat("societa", desc="Stazioni appaltanti"),
    "S01": Cat("societa", desc="Società in conto economico consolidato"),
    "S01G": Cat("societa", desc="Società in conto economico consolidato"),
}

_PA_NOME = re.compile(r"^(comune|provincia|regione|citta metropolitana|ministero|azienda (sanitaria|ospedaliera|usl)|"
                      r"asl|universita|istituto comprensivo|liceo)\b")


def _cf(x: Any) -> str | None:
    s = re.sub(r"[^0-9A-Za-z]", "", str(x or "")).upper()
    if not s or s in ("NAN", "NONE"):
        return None
    return s.zfill(11) if s.isdigit() and 8 <= len(s) <= 11 else s


class IpaIndex:
    """Indice cf -> {categoria, ipa, nome, liquidazione}. Conserva anche i casi con categorie discordanti."""

    def __init__(self, rows: list[dict]):
        self.by_cf: dict[str, dict] = {}
        for r in rows:
            k = _cf(r.get("cf"))
            if not k:
                continue
            old = self.by_cf.get(k)
            if old and old["categoria"] != r["categoria"]:
                old["discordanti"] = sorted({*old.get("discordanti", {old["categoria"]}), r["categoria"]})
            elif not old:
                self.by_cf[k] = {**r, "cf": k}

    @classmethod
    def from_df(cls, df) -> "IpaIndex":
        rows = [{"cf": r.get("Codice_fiscale_ente"), "categoria": str(r.get("Codice_Categoria") or "").strip(),
                 "ipa": r.get("Codice_IPA"), "nome": r.get("Denominazione_ente"),
                 "liquidazione": str(r.get("Ente_in_liquidazione") or "").upper() == "S"}
                for r in df.to_dict("records")]
        return cls(rows)

    @classmethod
    def from_xlsx(cls, path: str) -> "IpaIndex":
        import pandas as pd
        df = pd.read_excel(path, dtype=str) if path.lower().endswith("xlsx") else pd.read_csv(path, sep=None, engine="python", dtype=str)
        return cls.from_df(df)

    def lookup(self, record: Mapping[str, Any], chiavi=( "codice_fiscale","partita_iva",)) -> dict | None:
        for c in chiavi:
            k = _cf(record.get(c))
            if k and k in self.by_cf:
                return self.by_cf[k]
        return None


def _decidi_ipa(hit: dict, nome: str) -> dict:
    """-> {azione, settore, conf, hint, flags, motivo} dalla sola categoria IPA, con gli accorgimenti."""
    cat = hit["categoria"]
    c = CATEGORIE.get(cat)
    flags = ["ente_ipa", f"ipa:{cat}"]
    if hit.get("liquidazione"):
        flags.append("ente_in_liquidazione")
    if hit.get("discordanti"):
        return dict(azione="hint", settore=None, conf=None, hint=list(PARTECIPATE),
                    flags=flags + ["ipa_categorie_discordanti"], motivo=f"IPA: categorie discordanti {hit['discordanti']}")
    if c is None:
        return dict(azione="hint", settore=None, conf=None, hint=[], flags=flags + ["ipa_categoria_sconosciuta"],
                    motivo=f"IPA: categoria {cat} non in tabella")
    societaria = bool(FORMA_SOCIETARIA.search(nome))
    if c.azione == "societa" or (c.azione == "risolvi" and societaria):
        return dict(azione="societa", settore=None, conf=None, hint=list(PARTECIPATE),
                    flags=flags + ["ente_ipa_societa"], motivo=f"IPA {cat}: società/gestore, decide l'ATECO")
    if c.azione == "hint":
        return dict(azione="hint", settore=None, conf=None, hint=list(c.hint), flags=flags,
                    motivo=f"IPA {cat} ({c.desc}): ente pubblico, settore da attività")
    if c.nome_ok and not re.search(c.nome_ok, nome):
        return dict(azione="hint", settore=None, conf=None, hint=[c.settore, *PARTECIPATE],
                    flags=flags + ["ipa_nome_non_coerente"], motivo=f"IPA {cat}: il nome non è un {c.desc.split(' (')[0]}")
    conf = "media" if (hit.get("liquidazione") and c.conf == "alta") else c.conf
    return dict(azione="risolvi", settore=c.settore, conf=conf, hint=[], flags=flags, motivo=f"IPA {cat} ({c.desc})")


def r0_con_ipa(record: Mapping[str, Any], ipa: IpaIndex | None = None, web_snippets: str | None = None,
               guardrail_critico: bool = False) -> dict:
    """Stessa struttura di r0_classifica, con in più la fonte IPA."""
    nm = r0_classifica(record, web_snippets, guardrail_critico)
    if ipa is None:
        return nm
    nome = norm(record.get("denominazione"))
    hit = ipa.lookup(record)
    if not hit:
        if nm.get("settore_target") and _PA_NOME.search(nome):
            nm["flags"] = [*nm["flags"], "pa_non_in_ipa"]
        return nm

    d = _decidi_ipa(hit, nome)
    flags = list(dict.fromkeys([*nm["flags"], *d["flags"]]))
    if d["azione"] != "risolvi":                       # hint/societa: decide altro, ma teniamo gli hint IPA
        nm["flags"] = flags
        nm["hint_settori"] = list(dict.fromkeys([*d["hint"], *nm["hint_settori"]]))
        nm["motivo"] = f"{d['motivo']}; {nm['motivo']}"
        if d["azione"] == "societa" and nm["stato"] == "risolto" and nm["settore_target"] in (PAC, PAL, SAN, IST, UNI):
            nm["stato"], nm["confidenza"] = "da_confermare", "bassa"      # il nome dice PA ma IPA dice società
            nm["flags"].append("nome_pa_ma_ipa_societa")
        return nm

    T, conf = d["settore"], d["conf"]
    nome_ok = nm["stato"] in ("risolto", "da_confermare") and nm["settore_target"]
    if nome_ok and nm["settore_target"] != T:          # IPA e nome discordano
        return {**nm, "stato": "da_confermare" if conf == "alta" else "escalation", "settore_target": T,
                "regola": f"IPA_{hit['categoria']}", "confidenza": "bassa",
                "flags": [*flags, "ipa_nome_discordi"], "hint_settori": [T, nm["settore_target"]],
                "motivo": f"{d['motivo']} ma il nome indica {nm['settore_target']} ({nm['regola']})",
                "fonte_decisionale": f"IPA:{hit['categoria']}", "altre_regole": [nm["regola"]]}
    concorde = bool(nome_ok)
    if conf == "alta":
        stato, conf_out = "risolto", "alta" if concorde else "media" if hit.get("liquidazione") else "alta"
    else:
        stato, conf_out = ("risolto", "media") if concorde else ("da_confermare", "media")
    if concorde:
        flags.append("ipa_e_nome_concordi")
    return {"stato": stato, "settore_target": T, "regola": f"IPA_{hit['categoria']}", "confidenza": conf_out,
            "flags": flags, "hint_settori": [], "motivo": d["motivo"] + ("; confermato dal nome" if concorde else ""),
            "fonte_decisionale": f"IPA:{hit['categoria']}", "altre_regole": [nm["regola"]] if nm.get("regola") else []}


# ----------------------------------------------------------------------------- self-test
def _selftest(xlsx: str | None = None) -> int:
    import pandas as pd
    righe = [
        ("L33", "ISTITUTO COMPRENSIVO POGGIO RUSCO", "80000000001"), ("L7", "Azienda USL Pescara", "01234567891"),
        ("L6", "Comune di Apice", "00000000002"), ("L6", "Consorzio per l'Amministrazione del Complesso", "00000000003"),
        ("L37", "Afc Torino S.p.A.", "00000000004"), ("L6", "Comune Servizi S.r.l.", "00000000005"),
        ("L17", "Universita degli Studi di Foggia", "00000000006"), ("C1", "Ministero della Salute", "00000000007"),
        ("L8", "Azienda Ospedaliera Universitaria Policlinico", "00000000008"), ("C14", "Ordine degli Ingegneri di Terni", "00000000009"),
        ("L33", "Scuola strana", "00000000010"), ("L35", "Camera di Commercio di Verona", "00000000011"),
        ("L34", "Asilo Infantile San Damiano", "00000000012"),
    ]
    df = pd.DataFrame([{"Codice_Categoria": c, "Denominazione_ente": n, "Codice_fiscale_ente": f, "Codice_IPA": f"x{i}"}
                       for i, (c, n, f) in enumerate(righe)])
    df.loc[10, "Ente_in_liquidazione"] = "S"

    ipa = IpaIndex.from_df(df)
    ipa = IpaIndex.from_xlsx("data/enti.xlsx")
    ko = 0

    def t(nome, cf, atteso_stato, atteso_sett, flag=None, **extra):
        nonlocal ko
        r = r0_con_ipa({"denominazione": nome, "partita_iva": cf, **extra}, ipa)
        ok = r["stato"] == atteso_stato and r["settore_target"] == atteso_sett and (flag is None or flag in r["flags"])
        ko += not ok
        print(("OK " if ok else "KO "), nome[:40].ljust(40), r["stato"], r["settore_target"], r["regola"], r["flags"][:4])

    t("ISTITUTO COMPRENSIVO POGGIO RUSCO", "80000000001", "risolto", IST)
    t("AZIENDA USL PESCARA", "01234567891", "risolto", SAN)
    t("Comune di Apice", "00000000002", "risolto", PAL, "ipa_e_nome_concordi")
    t("Consorzio per l'Amministrazione del Complesso", "00000000003", "escalation", None, "ipa_nome_non_coerente")
    t("Afc Torino S.p.A.", "00000000004", "escalation", None, "ente_ipa_societa")
    t("Comune Servizi S.r.l.", "00000000005", "escalation", None, "ente_ipa_societa")
    t("Universita degli Studi di Foggia", "00000000006", "risolto", UNI)
    t("Ministero della Salute", "00000000007", "risolto", PAC)
    t("Azienda Ospedaliera Universitaria Policlinico", "00000000008", "risolto", SAN)      # IPA vince sul nome "università"
    t("Ordine degli Ingegneri di Terni", "00000000009", "risolto", ORG)
    t("Scuola strana", "00000000010", "risolto", IST, "ente_in_liquidazione")
    t("Camera di Commercio di Verona", "00000000011", "da_confermare", PAL)               # media -> da confermare
    t("Asilo Infantile San Damiano", "00000000012", "escalation", None, "ipa:L34")
    t("Comune di Nowhere", "99999999999", "risolto", PAL, "pa_non_in_ipa")                # fuori IPA: solo nome + flag
    t("ACME S.r.l.", "11111111111", "escalation", None)
    # CF con zeri iniziali persi nel file del cliente
    t("Ministero della Salute", "7", "risolto", PAC)
    print("self-test:", "TUTTO OK" if not ko else f"{ko} KO")

    if xlsx:                                          # verifica sul file vero
        import collections
        real = IpaIndex.from_xlsx(xlsx)
        df = pd.read_excel(xlsx, dtype=str)
        cnt, diss = collections.Counter(), []
        for r in df.to_dict("records"):
            res = r0_con_ipa({"denominazione": r["Denominazione_ente"], "partita_iva": r["Codice_fiscale_ente"]}, real)
            cnt[(r["Codice_Categoria"] in CATEGORIE and CATEGORIE[r["Codice_Categoria"]].azione, res["stato"])] += 1
            if "ipa_nome_discordi" in res["flags"]:
                diss.append((r["Codice_Categoria"], r["Denominazione_ente"][:60], res["settore_target"], res["altre_regole"]))
        print("\n(azione, stato) sugli enti IPA veri:")
        for k, v in sorted(cnt.items(), key=lambda x: -x[1]):
            print("  ", k, v)
        print(f"\nIPA e nome discordi: {len(diss)}")
        for d in diss[:25]:
            print("  ", d)
    return ko


if __name__ == "__main__":
    import sys
    raise SystemExit(_selftest(sys.argv[1] if len(sys.argv) > 1 else None) and 1)
