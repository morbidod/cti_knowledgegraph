#!/usr/bin/env python3
"""
pipeline_finale.py — esegue la classificazione del settore su un intero dataset.

  python pipeline_finale.py --input soggetti.csv --out risultati/ \
      --mapping ateco_settori_corretto_bonificato.xlsx --sintesi Sintesi-modifiche-struttura-ATECO-2025.xlsx \
      --chroma-path ./chroma_db --collection ateco_settori --embedding intfloat/multilingual-e5-base \
      --ateco-web mio_modulo:ateco_da_serper --campi '{"comune": "provincia"}' --model qwen2.5:3b

Prima di partire con la NIS:   python pipeline_finale.py --input soggetti.csv --out risultati/ --elenca-nis
(scrive risultati/nis_template.csv: compila `settori_compatibili` e passalo con --nis-map)

Cosa fa
  - un record alla volta: R0 -> codici -> web -> RAG -> decisione (costruisci_segnali + decisione_settore)
  - CHECKPOINT: ogni record finito è scritto in out/checkpoint.jsonl; se il processo si interrompe, rilanciando lo
    stesso comando riprende da dove era arrivato (usa --ricomincia per azzerare)
  - un errore su un record non ferma il batch (finisce nel foglio `errori`)
  - Excel finale out/classificazione_settori.xlsx con i fogli:
      risultati, revisione (priorità alta per prima), riepilogo (regola x stato), storico_vs_finale,
      errori, valutazione (solo con --gold)
  - traccia completa delle evidenze per ogni record in checkpoint.jsonl (riproducibilità)

Funzioni personalizzabili (formato "modulo:funzione", il modulo deve essere importabile):
  --ateco-web   f(record) -> lista di codici ATECO (il primo è il primario) | {"primario":..,"secondari":[..]} | None
  --arbitro     f(record, risultato, traccia) -> {"settore": ..., "motivo": ...}   solo per i record R11;
                il settore proposto va in `settore_proposto_arbitro`, lo stato resta "revisione"
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
import time
from collections import Counter
from typing import Any, Callable

import pandas as pd

from costruisci_segnali import Contesto, _vuoto, classifica_record, parse_nis
from r0_denominazione import TARGET_SECTORS

import logging

# Configura il logger (scrive sia a console sia su un file persistente nella cartella out)
def _setup_logger(out_dir: str) -> logging.Logger:
    logger = logging.getLogger("pipeline_settori")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s | %(levelname)-5s | %(message)s", datefmt="%H:%M:%S")

    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    fh = logging.FileHandler(os.path.join(out_dir, "esecuzione.log"), encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


# ----------------------------------------------------------------------------- caricamenti
def leggi_input(path: str) -> pd.DataFrame:
    if path.lower().endswith((".xlsx", ".xls")):
        return pd.read_excel(path, dtype=str)
    return pd.read_csv(path, sep=None, engine="python", dtype=str)


def carica_funzione(spec: str | None) -> Callable | None:
    if not spec:
        return None
    mod, _, fn = spec.partition(":")
    return getattr(importlib.import_module(mod), fn)


def carica_collection(path: str, name: str, embedding: str | None):
    import chromadb
    client = chromadb.PersistentClient(path=path)
    if embedding and embedding != "default":
        from chromadb.utils import embedding_functions
        ef = embedding_functions.SentenceTransformerEmbeddingFunction(model_name=embedding)
        col = client.get_collection(name, embedding_function=ef)
    else:
        col = client.get_collection(name)
    meta = col.metadata or {}
    if meta.get("hnsw:space") not in (None, "cosine"):
        print(f"[ATTENZIONE] la collezione usa la metrica {meta.get('hnsw:space')}: la similarità = 1 - distanza "
              "vale solo per 'cosine'", file=sys.stderr)
    return col


def carica_nis_map(path: str | None, validi: set[str]) -> dict[str, set[str]] | None:
    """Accetta il formato 'lungo' (etichetta_nis, settore_compatibile) o il template (settori_compatibili con ';')."""
    if not path:
        return None
    df = pd.read_excel(path, dtype=str) if path.lower().endswith("xlsx") else pd.read_csv(path, sep=None, engine="python", dtype=str)
    m: dict[str, set[str]] = {}
    for _, r in df.iterrows():
        lab = r.get("etichetta_nis")
        if _vuoto(lab):
            continue
        vals = [r.get("settore_compatibile")] if "settore_compatibile" in df.columns else str(r.get("settori_compatibili") or "").split(";")
        for v in vals:
            if not _vuoto(v):
                m.setdefault(str(lab).strip(), set()).add(str(v).strip())
    ignoti = {v for s in m.values() for v in s} - validi
    if ignoti:
        print(f"[ATTENZIONE] settori nella tabella NIS non presenti tra quelli ammessi: {sorted(ignoti)}", file=sys.stderr)
    return m or None


def elenca_nis(df: pd.DataFrame, campo: str, out_dir: str) -> str:
    cnt = Counter(lab for v in df[campo] for lab in parse_nis(v)) if campo in df.columns else Counter()
    path = os.path.join(out_dir, "nis_template.csv")
    os.makedirs(out_dir, exist_ok=True)
    pd.DataFrame([{"etichetta_nis": k, "n_record": n, "settori_compatibili": ""} for k, n in cnt.most_common()]
                 ).to_csv(path, index=False, sep=";")
    return path


# ----------------------------------------------------------------------------- esecuzione
def _id(rec: dict, id_col: str | None, i: int) -> str:
    for k in ([id_col] if id_col else []) + ["guid", "id"]:
        if k and not _vuoto(rec.get(k)):
            return str(rec[k])
    return f"riga_{i}"


def appiattisci(res: dict) -> dict:
    tr = res["traccia"]
    cod = (tr.get("codici") or {}).get("scelto") or {}
    web, rag, riass = tr.get("web") or {}, tr.get("rag") or {}, tr.get("riassunto") or {}
    return {
        "settore_finale": res["settore"], "regola": res["regola"], "stato": res["stato"],
        "confidenza": res["confidenza"], "priorita_revisione": res["priorita_revisione"],
        "esito_vs_storico": res["esito_vs_storico"], "coerenza_nis": res["coerenza_nis"],
        "richiede_llm": res["richiede_llm"], "candidati": "; ".join(res["candidati"]),
        "flags": "; ".join(res["flags"]), "motivo": res["motivo"],
        "codice_riferimento": cod.get("codice"), "settore_codice": cod.get("settore"), "conf_codice": cod.get("conf"),
        "qualita_web": tr.get("qualita_web"), "settore_web": next(iter(rag.get("scores") or {}), None),
        "margine_rag": rag.get("margin"), "sito": web.get("website"),
        "identita": (web.get("identita") or {}).get("livello"), "attivita_reale": riass.get("attivita_reale"),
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
                    continue                      # riga troncata da un'interruzione: il record verrà rifatto
    return done


def esegui_pipeline(df: pd.DataFrame, ctx: Contesto, out_dir: str, policy: str = "entita", id_col: str | None = None,
           arbitro_fn: Callable | None = None, limit: int | None = None, ricomincia: bool = False,
           gold: pd.DataFrame | None = None, ogni: int = 10) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    print("debug campi:",ctx.campi)
    ck_path = os.path.join(out_dir, "checkpoint.jsonl")
    if ricomincia and os.path.exists(ck_path):
        os.remove(ck_path)
    done = _carica_checkpoint(ck_path)
    df = df.copy().reset_index(drop=True)
    df["_id"] = [_id(r, id_col, i) for i, r in enumerate(df.to_dict("records"))]
    if df["_id"].duplicated().any():
        raise ValueError("ID duplicati nel dataset: servono identificativi univoci (usa --id-col)")
    todo = [(i, r) for i, r in enumerate(df.to_dict("records")) if r["_id"] not in done]
    if limit:
        todo = todo[:limit]
    print(f"{len(df)} record, {len(done)} già nel checkpoint, {len(todo)} da elaborare", file=sys.stderr)

    log = _setup_logger(out_dir)
    log.info(f"Avvio batch: {len(df)} totali | {len(done)} già completati | {len(todo)} da elaborare")
    print("ctx campi:",ctx.campi)


    t0 = time.time()
    with open(ck_path, "a", encoding="utf-8") as ck:
        for n, (i, rec) in enumerate(todo, 1):

            rid = rec["_id"]
            nome = str(rec.get(ctx.campi["denominazione"]) or "")[:38]
            t_rec = time.time()
            try:
                res = classifica_record(rec, ctx, policy)
                flat = appiattisci(res)
                if res["richiede_llm"] and arbitro_fn:
                    try:
                        a = arbitro_fn(rec, res, res["traccia"]) or {}
                        flat["settore_proposto_arbitro"], flat["motivo_arbitro"] = a.get("settore"), a.get("motivo")
                    except Exception as e:
                        flat["motivo_arbitro"] = f"arbitro in errore: {type(e).__name__}: {e}"
                obj = {"id": rid, "risultato": flat, "traccia": res["traccia"]}

                # --- Evidenza dettagliata in console e su log ---
                tr = res["traccia"]
                r0_stato = (tr.get("r0") or {}).get("stato", "-")
                cod_info = (tr.get("codici") or {}).get("scelto") or {}
                cod_str = f"{cod_info.get('codice')}->{cod_info.get('settore')}" if cod_info else "nessuno"
                web_q = tr.get("qualita_web") or "saltato"
                rag_top = flat.get("settore_web") or "-"
                dt = time.time() - t_rec

                log.info(
                    f"[{n}/{len(todo)}] ({dt:.1f}s) {rid} | {nome:<38} | "
                    f"R0:{r0_stato:<11} | ATECO:{cod_str:<28} | Web:{web_q:<7} (RAG:{rag_top}) | "
                    f"=> {flat['regola']} [{flat['stato']}] -> {flat['settore_finale']}"
                )
                if flat["flags"]:
                    log.info(f"         └─ flags: {flat['flags']}")

            except Exception as e:
                obj = {"id": rid, "errore": f"{type(e).__name__}: {e}"}
                log.error(f"[{n}/{len(todo)}] {rid} | {nome} | ERRORE: {type(e).__name__}: {e}")

            ck.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
            ck.flush()
            done[rid] = obj

            if n % ogni == 0 or n == len(todo):
                el = time.time() - t0
                log.info(f"--- Avanzamento: {n}/{len(todo)} | media {el / n:.1f}s/rec | ~{el / n * (len(todo) - n) / 60:.1f} min rimanenti ---")
    return _report(df, done, out_dir, id_col, gold)


# ----------------------------------------------------------------------------- report
def _report(df: pd.DataFrame, done: dict, out_dir: str, id_col: str | None, gold: pd.DataFrame | None) -> dict:
    ok = [{"_id": k, **v["risultato"]} for k, v in done.items() if "risultato" in v]
    err = pd.DataFrame([{"_id": k, "errore": v["errore"]} for k, v in done.items() if "errore" in v])
    res = pd.DataFrame(ok)
    base = [c for c in ("_id", "denominazione", "partita_iva", "provincia", "settore_originario") if c in df.columns]
    out = df[base].merge(res, on="_id", how="inner") if len(res) else pd.DataFrame(columns=base)

    riepilogo = pd.DataFrame()
    if len(out):
        riepilogo = pd.crosstab(out["regola"], out["stato"], margins=True, margins_name="totale")
    rev = out[out["stato"] == "revisione"].copy() if len(out) else out
    if len(rev):
        rev["_o"] = rev["priorita_revisione"].map({"alta": 0, "normale": 1}).fillna(2)
        rev = rev.sort_values(["_o", "regola"]).drop(columns="_o")
    sto = pd.DataFrame()
    if len(out) and "settore_originario" in out.columns:
        sto = pd.crosstab(out["settore_originario"].fillna("(assente)"), out["settore_finale"].fillna("(nessuno)"))

    val = pd.DataFrame()
    if gold is not None and len(out):
        gcol = id_col if id_col and id_col in gold.columns else next((c for c in ("guid", "id") if c in gold.columns), None)
        if gcol and "settore_atteso" in gold.columns:
            g = gold[[gcol, "settore_atteso"]].rename(columns={gcol: "_gid"}).astype({"_gid": str})
            key = df[["_id"] + ([id_col] if id_col and id_col in df.columns else [c for c in ("guid", "id") if c in df.columns][:1])]
            kcol = key.columns[1] if len(key.columns) > 1 else "_id"
            m = out.merge(key.astype({kcol: str}).rename(columns={kcol: "_gid"})[["_id", "_gid"]], on="_id").merge(g, on="_gid")
            m["corretto"] = m["settore_finale"] == m["settore_atteso"]
            dec = m[m["settore_finale"].notna()]
            righe = [{"gruppo": "TOTALE", "n": len(m), "con_settore": len(dec), "copertura": len(dec) / max(len(m), 1),
                      "accuratezza_su_decisi": dec["corretto"].mean() if len(dec) else None}]
            if "settore_originario" in m.columns:
                righe.append({"gruppo": "baseline: storico", "n": len(m), "con_settore": int(m["settore_originario"].notna().sum()),
                              "accuratezza_su_decisi": (m["settore_originario"] == m["settore_atteso"]).mean()})
            for col in ("regola", "stato"):
                for k, grp in dec.groupby(col):
                    righe.append({"gruppo": f"{col}={k}", "n": int((m[col] == k).sum()), "con_settore": len(grp),
                                  "accuratezza_su_decisi": grp["corretto"].mean()})
            val = pd.DataFrame(righe)

    xlsx = os.path.join(out_dir, "classificazione_settori.xlsx")
    with pd.ExcelWriter(xlsx, engine="openpyxl") as w:
        out.to_excel(w, sheet_name="risultati", index=False)
        rev.to_excel(w, sheet_name="revisione", index=False)
        riepilogo.to_excel(w, sheet_name="riepilogo")
        sto.to_excel(w, sheet_name="storico_vs_finale")
        err.to_excel(w, sheet_name="errori", index=False)
        if len(val):
            val.to_excel(w, sheet_name="valutazione", index=False)
    if len(riepilogo):
        print("\n" + riepilogo.to_string(), file=sys.stderr)
    print(f"\nrisultati: {xlsx}  (errori: {len(err)})", file=sys.stderr)
    return {"xlsx": xlsx, "risultati": out, "revisione": rev, "riepilogo": riepilogo, "errori": err, "valutazione": val}


# ----------------------------------------------------------------------------- CLI
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--mapping"); ap.add_argument("--sintesi")
    ap.add_argument("--chroma-path"); ap.add_argument("--collection", default="ateco_settori")
    ap.add_argument("--embedding", default="default", help="stesso modello usato per costruire l'indice")
    ap.add_argument("--model", default="qwen2.5:3b")
    ap.add_argument("--ateco-web"); ap.add_argument("--arbitro")
    ap.add_argument("--nis-map"); ap.add_argument("--elenca-nis", action="store_true")
    ap.add_argument("--campi", help='JSON per rinominare i campi, es. {"comune": "provincia"}')
    ap.add_argument("--id-col"); ap.add_argument("--policy", choices=["entita", "gruppo"], default="entita")
    ap.add_argument("--identita-minima", choices=["piva", "nome", "nessuna"], default="nome")
    ap.add_argument("--min-margin", type=float, default=0.15)
    ap.add_argument("--storico-indipendente", action="store_true")
    ap.add_argument("--no-web", action="store_true", help="solo R0 e codici, senza ricerca web (per provare il flusso)")
    ap.add_argument("--limit", type=int); ap.add_argument("--gold"); ap.add_argument("--ricomincia", action="store_true")
    a = ap.parse_args(argv)

    df = leggi_input(a.input)
    campi = {"denominazione": "denominazione", "partita_iva": "partita_iva", "codice_fiscale": "codice_fiscale",
             "ateco_input": "codice_ateco", "comune": "comune", "sito": "sito",
             "nis": "settori_nis_autodichiarati", "storico": "settore_originario"}
    campi.update(json.loads(a.campi or "{}"))
    if a.elenca_nis:
        print("template NIS:", elenca_nis(df, campi["nis"], a.out))
        return 0

    if not (a.mapping and a.sintesi):
        ap.error("servono --mapping e --sintesi")
    from ateco_sector_map import Ateco25SectorMapper
    mp = Ateco25SectorMapper(a.mapping, a.sintesi)
    col = carica_collection(a.chroma_path, a.collection, a.embedding) if a.chroma_path and not a.no_web else None
    if not a.no_web and col is None:
        ap.error("serve --chroma-path (oppure --no-web)")
    ctx = Contesto(mapper=mp, collection=col, serper_key=os.getenv("SERPER_API_KEY"), model=a.model,
                   ateco_web_fn=carica_funzione(a.ateco_web),
                   nis_map=carica_nis_map(a.nis_map, set(mp.sectors) | set(TARGET_SECTORS)),
                   identita_minima=a.identita_minima, min_margin=a.min_margin, campi=campi,
                   usa_web=not a.no_web, storico_indipendente=a.storico_indipendente)
    if ctx.usa_web and not ctx.serper_key:
        ap.error("imposta SERPER_API_KEY (oppure --no-web)")
    gold = leggi_input(a.gold) if a.gold else None
    esegui(df, ctx, a.out, a.policy, a.id_col, carica_funzione(a.arbitro), a.limit, a.ricomincia, gold)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
