#!/usr/bin/env python3
"""
run_pipeline.py — Unico entrypoint per classificazione, checkpoint ed export Excel.

Esempio:
  python run_pipeline.py --input soggetti.csv --out risultati/ \
      --mapping ateco_settori_corretto_bonificato.xlsx \
      --chroma-path ./chroma_db --collection ateco_settori
"""
from __future__ import annotations

import argparse
from functools import partial
import importlib
import json
import logging
import os
import sys
import time
from typing import Callable

import pandas as pd

from motore import Contesto, classifica_record, txt, vuoto
from r0_ipa import IpaIndex, r0_con_ipa
from tassonomia import TassonomiaIndex, build_nis_mapper, TARGET_SECTORS


def _setup_logger(out_dir: str) -> logging.Logger:
    logger = logging.getLogger("pipeline_settori")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s | %(levelname)-5s | %(message)s", datefmt="%H:%M:%S")
    for h in (logging.StreamHandler(sys.stderr), logging.FileHandler(os.path.join(out_dir, "esecuzione.log"), encoding="utf-8")):
        h.setFormatter(fmt)
        logger.addHandler(h)
    return logger


def leggi_input(path: str) -> pd.DataFrame:
    if path.lower().endswith((".xlsx", ".xls")):
        return pd.read_excel(path, dtype=str)
    return pd.read_csv(path, sep=None, engine="python", dtype=str)


def carica_funzione(spec: str | None) -> Callable | None:
    if not spec:
        return None
    mod, _, fn = spec.partition(":")
    return getattr(importlib.import_module(mod), fn)


def _id(rec: dict, id_col: str | None, i: int) -> str:
    for k in ([id_col] if id_col else []) + ["guid", "id"]:
        if k and not vuoto(rec.get(k)):
            return str(rec[k])
    return f"riga_{i}"


def appiattisci(res: dict) -> dict:
    tr = res["traccia"]
    cod = (tr.get("codici") or {}).get("scelto") or {}
    web, rag, riass = tr.get("web") or {}, tr.get("rag") or {}, tr.get("riassunto") or {}
    return {
        "settore_originale": tr.get("settore_originale"),
        "settore_finale": res["settore"],
        "esito_vs_storico": res["esito_vs_storico"],
        "regola": res["regola"],
        "stato": res["stato"],
        "confidenza": res["confidenza"],
        "priorita_revisione": res["priorita_revisione"],
        "coerenza_nis": res["coerenza_nis"],
        "richiede_llm": res["richiede_llm"],
        "candidati": "; ".join(res["candidati"]),
        "flags": "; ".join(res["flags"]),
        "motivo": res["motivo"],
        "codice_riferimento": cod.get("codice"),
        "settore_codice": cod.get("settore"),
        "conf_codice": cod.get("conf"),
        "qualita_web": tr.get("qualita_web"),
        "settore_web": next(iter(rag.get("scores") or {}), None),
        "margine_rag": rag.get("margin"),
        "sito": web.get("website"),
        "identita": (web.get("identita") or {}).get("livello"),
        "attivita_reale": riass.get("attivita_reale"),
    }


def _carica_checkpoint(path: str) -> dict[str, dict]:
    done: dict[str, dict] = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for riga in f:
                try:
                    o = json.loads(riga)
                    done[o["id"]] = o
                except Exception:
                    continue
    return done


def esegui_pipeline(
    df: pd.DataFrame,
    ctx: Contesto,
    out_dir: str,
    policy: str = "entita",
    id_col: str | None = None,
    arbitro_fn: Callable | None = None,
    limit: int | None = None,
    ricomincia: bool = False,
    ogni: int = 10,
) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    ck_path = os.path.join(out_dir, "checkpoint.jsonl")
    if ricomincia and os.path.exists(ck_path):
        os.remove(ck_path)

    done = _carica_checkpoint(ck_path)
    df = df.copy().reset_index(drop=True)
    df["_id"] = [_id(r, id_col, i) for i, r in enumerate(df.to_dict("records"))]
    if df["_id"].duplicated().any():
        raise ValueError("ID duplicati nel dataset: usa --id-col")

    todo = [(i, r) for i, r in enumerate(df.to_dict("records")) if r["_id"] not in done]
    if limit:
        todo = todo[:limit]

    log = _setup_logger(out_dir)
    log.info(f"Batch: {len(df)} totali | {len(done)} già completati | {len(todo)} da elaborare")

    t0 = time.time()
    with open(ck_path, "a", encoding="utf-8") as ck:
        for n, (_, rec) in enumerate(todo, 1):
            rid = rec["_id"]
            nome = txt(rec.get(ctx.campi["denominazione"]))[:38]
            t_rec = time.time()
            try:
                res = classifica_record(rec, ctx, policy=policy)
                flat = appiattisci(res)
                if res["richiede_llm"] and arbitro_fn:
                    try:
                        a = arbitro_fn(rec, res, res["traccia"]) or {}
                        flat["settore_proposto_arbitro"] = a.get("settore")
                        flat["motivo_arbitro"] = a.get("motivo")
                    except Exception as e:
                        flat["motivo_arbitro"] = f"arbitro in errore: {type(e).__name__}: {e}"

                obj = {"id": rid, "risultato": flat, "traccia": res["traccia"]}
                dt = time.time() - t_rec
                log.info(
                    f"[{n}/{len(todo)}] ({dt:.1f}s) {rid} | {nome:<38} | "
                    f"Orig:{str(flat['settore_originale']):<24} => {flat['regola']} [{flat['stato']}] -> {flat['settore_finale']}"
                )
            except Exception as e:
                obj = {"id": rid, "errore": f"{type(e).__name__}: {e}"}
                log.error(f"[{n}/{len(todo)}] {rid} | {nome} | ERRORE: {type(e).__name__}: {e}")

            ck.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
            ck.flush()
            done[rid] = obj

            if n % ogni == 0 or n == len(todo):
                el = time.time() - t0
                log.info(f"--- Avanzamento: {n}/{len(todo)} | media {el / n:.1f}s/rec ---")

    return esporta_report(df, done, out_dir)


def esporta_report(df: pd.DataFrame, done: dict, out_dir: str) -> dict:
    ok = [{"_id": k, **v["risultato"]} for k, v in done.items() if "risultato" in v]
    err = pd.DataFrame([{"_id": k, "errore": v["errore"]} for k, v in done.items() if "errore" in v])
    res = pd.DataFrame(ok)

    base = [c for c in ("_id", "denominazione", "partita_iva", "provincia") if c in df.columns]
    out = df[base].merge(res, on="_id", how="inner") if len(res) else pd.DataFrame(columns=base)

    riepilogo = pd.crosstab(out["regola"], out["stato"], margins=True, margins_name="totale") if len(out) else pd.DataFrame()
    rev = out[out["richiede_llm"] == True].copy() if len(out) else out  # noqa: E712
    sto = (
        pd.crosstab(out["settore_originale"].fillna("(assente)"), out["settore_finale"].fillna("(nessuno)"))
        if len(out) and "settore_originale" in out.columns
        else pd.DataFrame()
    )

    xlsx = os.path.join(out_dir, "classificazione_settori.xlsx")
    with pd.ExcelWriter(xlsx, engine="openpyxl") as w:
        out.to_excel(w, sheet_name="risultati", index=False)
        rev.to_excel(w, sheet_name="revisione_llm", index=False)
        riepilogo.to_excel(w, sheet_name="riepilogo")
        sto.to_excel(w, sheet_name="storico_vs_finale")
        if len(err):
            err.to_excel(w, sheet_name="errori", index=False)

    print(f"\nReport salvato in: {xlsx} (totale: {len(out)}, revisione_llm: {len(rev)}, errori: {len(err)})", file=sys.stderr)
    return {"xlsx": xlsx, "risultati": out, "revisione": rev, "riepilogo": riepilogo, "errori": err}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--mapping", required=True, help="Excel ATECO 2022 (es. ateco_settori_corretto_bonificato.xlsx)")
    ap.add_argument("--chroma-path", help="Cartella ChromaDB")
    ap.add_argument("--collection", default="ateco_settori")
    ap.add_argument("--embedding", default="intfloat/multilingual-e5-base")
    ap.add_argument("--arbitro", help="modulo:funzione opzionale per arbitrato LLM")
    ap.add_argument("--campi", help='JSON per rinominare colonne input, es. {"storico": "settore"}')
    ap.add_argument("--id-col")
    ap.add_argument("--policy", choices=["entita", "gruppo"], default="entita")
    ap.add_argument("--no-web", action="store_true")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--ricomincia", action="store_true")
    a = ap.parse_args(argv)

    df = leggi_input(a.input)
    index = TassonomiaIndex(
        mapping_xlsx=a.mapping,
        chroma_path=None if a.no_web else a.chroma_path,
        collection_name=a.collection,
        embedding_model=a.embedding,
    )
    nis_map = build_nis_mapper(index.sectors | set(TARGET_SECTORS))
    r0_fn = partial(r0_con_ipa, settori_validi=index.sectors)

    ctx = Contesto(
        index=index,
        r0_fn=r0_fn,
        nis_map=nis_map,
        usa_adk_researcher=not a.no_web,
        storico_indipendente=True,
    )
    if a.campi:
        ctx.campi.update(json.loads(a.campi))

    esegui_pipeline(
        df=df,
        ctx=ctx,
        out_dir=a.out,
        policy=a.policy,
        id_col=a.id_col,
        arbitro_fn=carica_funzione(a.arbitro),
        limit=a.limit,
        ricomincia=a.ricomincia,
    )
    return 0

INPUT_FILE = "data/novembre_sanitario_nis.csv"
ENTI = "data/enti.xlsx"
if __name__ == "__main__":
    from build_rag import BONIFICATO_XLSX, CHROMA_DIR,COLLECTION_NAME,EMBED_MODEL_NAME

    def leggi_tabella_sicura(path: str, **kwargs) -> pd.DataFrame:
        if path.lower().endswith((".xlsx", ".xls")):
            return pd.read_excel(path, **kwargs)

        for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
            try:
                return pd.read_csv(path, encoding=enc,sep=";", **kwargs)
            except UnicodeDecodeError:
                continue

        return pd.read_csv(path, encoding="latin-1", encoding_errors="replace",sep=";", **kwargs)
    
    df = leggi_tabella_sicura(INPUT_FILE)


    index = TassonomiaIndex(
        mapping_xlsx= BONIFICATO_XLSX,
        chroma_path=CHROMA_DIR,
        collection_name=COLLECTION_NAME,
        embedding_model=EMBED_MODEL_NAME,
    )

    ipa = IpaIndex.from_xlsx(ENTI) if (ENTI and os.path.exists(ENTI)) else None
    r0_fn = partial(r0_con_ipa, ipa=ipa)

    ctx = Contesto(
        index=index,
        r0_fn=partial(r0_con_ipa, settori_validi=index.sectors),
        nis_map=build_nis_mapper(index.sectors | set(TARGET_SECTORS)),
        usa_adk_researcher=True,
        storico_indipendente=True,
    )
    

    # Per un test rapido aggiungi limit=5; per l'intero dataset lascia limit=None
    report = esegui_pipeline(df, ctx, out_dir="risultati", limit=None, ricomincia=False)
    #    raise SystemExit(main())