import json
import os
import re
import chromadb
from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
import pandas as pd

BONIFICATO_XLSX = "data/ateco_settori_corretto_bonificato.xlsx"
STRUTTURA_2022_XLSX = "data/Struttura-ATECO-2007-aggiornamento-2022.xlsx"
RACCORDO_2025_XLSX = "data/Aggiornamento-2026-Tavola-raccordo-bidirezionale-ATECO-2025-ATECO-2022-italiano.xlsx"

OUT_JSONL = "data/ateco_rag_ready.jsonl"
OUT_TRANSCODIFICA = "data/ateco_2025_2022_map.json"
CHROMA_DIR = "data/chroma_ateco_db"
COLLECTION_NAME = "ateco_settori"
EMBED_MODEL_NAME = "BAAI/bge-m3"


def get_livello(code: str) -> str:
    c = code.strip()
    if re.fullmatch(r"[A-Z]", c):
        return "Sezione"
    if re.fullmatch(r"\d{2}", c):
        return "Divisione"
    if re.fullmatch(r"\d{2}\.\d", c):
        return "Gruppo"
    if re.fullmatch(r"\d{2}\.\d{2}", c):
        return "Classe"
    if re.fullmatch(r"\d{2}\.\d{2}\.\d", c):
        return "Categoria"
    if re.fullmatch(r"\d{2}\.\d{2}\.\d{2}", c):
        return "Sottocategoria"
    return "Altro"


def infer_sector_from_ancestors(code: str, sector_map: dict[str, str]) -> str | None:
    if not code or code == "nan":
        return None
    c = str(code).strip()
    if c in sector_map:
        return sector_map[c]
    curr = c
    while len(curr) > 2:
        curr = curr[:-1].rstrip(".")
        if curr in sector_map:
            return sector_map[curr]
    return None


def _normalizza_titolo(txt: str) -> str:
    t = re.sub(r"\s+", " ", str(txt or "")).strip()
    if t.isupper():
        t = t.capitalize()
    return t


def _costruisci_contesto_gerarchico(c22: str, tit_map: dict[str, str]) -> str:
    """Costruisce la catena semantica Divisione > Gruppo > Classe > Foglia senza codici numerici."""
    antenati = [c22[:2]]
    if len(c22) >= 4:
        antenati.append(c22[:4])
    if len(c22) >= 5:
        antenati.append(c22[:5])
    if len(c22) >= 7:
        antenati.append(c22[:7])
    antenati.append(c22)

    parti: list[str] = []
    for cod in dict.fromkeys(antenati):
        tit = tit_map.get(cod)
        if tit and tit.lower() not in [p.lower() for p in parti]:
            parti.append(tit)
    return " | ".join(parti)


def build_all(version: str = "2022", solo_foglie: bool = True):
    # 1. Carica mapping base ATECO 2022 -> Settori
    df_bon = pd.read_excel(BONIFICATO_XLSX)
    df_bon["c22"] = df_bon["codice_ateco"].astype(str).str.strip()
    df_bon["settore"] = df_bon["settore"].astype(str).str.strip()
    df_bon["descrizione"] = df_bon["descrizione"].astype(str).str.strip()

    valid_bon = df_bon[df_bon["c22"].str.match(r"^\d{2}(\.\d{1,2}(\.\d{1,2})?)?$")].copy()
    base_sec_22 = dict(zip(valid_bon["c22"], valid_bon["settore"]))
    bon_desc_22 = {k: _normalizza_titolo(v) for k, v in zip(valid_bon["c22"], valid_bon["descrizione"])}

    # 2. Carica SEMPRE anche la Struttura Ufficiale ISTAT 2022 per titoli gerarchici e sottocategorie complete
    df_str = pd.read_excel(STRUTTURA_2022_XLSX)
    df_str = df_str.iloc[:, :2].copy()
    df_str.columns = ["c22", "titolo22"]
    df_str["c22"] = df_str["c22"].astype(str).str.strip()
    df_str["titolo22"] = df_str["titolo22"].apply(_normalizza_titolo)

    tit_map_22: dict[str, str] = dict(bon_desc_22)
    full_sec_22: dict[str, str] = dict(base_sec_22)

    for _, row in df_str.iterrows():
        c22 = row["c22"]
        liv = get_livello(c22)
        if liv in ("Sezione", "Altro"):
            continue
        if row["titolo22"]:
            tit_map_22[c22] = row["titolo22"]
        sett = infer_sector_from_ancestors(c22, base_sec_22)
        if sett:
            full_sec_22[c22] = sett

    # Individua quali codici 2022 hanno figli più specifici (per indicizzare solo le foglie)
    tutti_codici_22 = sorted(full_sec_22.keys())
    ha_figli = set()
    for c in tutti_codici_22:
        for altro in tutti_codici_22:
            if len(altro) > len(c) and altro.startswith(c):
                ha_figli.add(c)
                break

    rag_records = []
    seen_ids = set()

    for c22 in tutti_codici_22:
        liv = get_livello(c22)
        if liv in ("Sezione", "Divisione", "Altro"):
            continue
        if solo_foglie and c22 in ha_figli:
            continue

        sett = full_sec_22[c22]
        desc_foglia = tit_map_22.get(c22, "")
        if not desc_foglia:
            continue

        testo_gerarchico = _costruisci_contesto_gerarchico(c22, tit_map_22)
        doc_id = f"2022_{c22}"
        seen_ids.add(doc_id)
        rag_records.append({
            "id": doc_id,
            "versione": "ATECO_2022",
            "codice_ateco": c22,
            "divisione": c22[:2],
            "livello": liv,
            "settore": sett,
            "descrizione": f"{c22} - {desc_foglia}",
            "text_to_embed": testo_gerarchico,
        })

    # 3. Tavola di raccordo 2025 -> 2022 (aggiorna sempre la transcodifica per il mapper)
    c25_map: dict[str, dict] = {}
    if os.path.exists(RACCORDO_2025_XLSX):
        df_racc = pd.read_excel(RACCORDO_2025_XLSX, sheet_name="ATECO 2025 vs ATECO 2022")
        df_racc["c25"] = df_racc["CODICE_ATECO_2025"].astype(str).str.strip()
        df_racc["c22"] = df_racc["CODICE_ATECO_2022"].astype(str).str.strip()
        df_racc["tit25"] = df_racc["TITOLO_ITALIANO_ATECO_2025"].apply(_normalizza_titolo)
        df_racc["settore"] = df_racc["c22"].apply(lambda x: infer_sector_from_ancestors(x, full_sec_22))

        for c25, grp in df_racc.groupby("c25"):
            liv = get_livello(c25)
            if liv in ("Sezione", "Divisione", "Altro"):
                continue
            settori = list(dict.fromkeys(grp["settore"].dropna().tolist()))
            codici_22 = list(dict.fromkeys([c for c in grp["c22"].tolist() if c and c != "nan"]))
            tit25 = grp["tit25"].iloc[0]

            c25_map[c25] = {
                "titolo_2025": tit25,
                "settori": settori,
                "codici_22": codici_22,
            }

            if version == "2025" and len(settori) == 1:
                doc_id = f"2025_{c25}"
                if doc_id not in seen_ids:
                    seen_ids.add(doc_id)
                    rag_records.append({
                        "id": doc_id,
                        "versione": "ATECO_2025",
                        "codice_ateco": c25,
                        "divisione": c25[:2],
                        "livello": liv,
                        "settore": settori[0],
                        "descrizione": f"{c25} - {tit25}",
                        "text_to_embed": tit25,
                    })

    os.makedirs(os.path.dirname(OUT_TRANSCODIFICA), exist_ok=True)
    with open(OUT_TRANSCODIFICA, "w", encoding="utf-8") as f:
        json.dump(
            {"ateco_2022": full_sec_22, "ateco_2025": c25_map},
            f,
            ensure_ascii=False,
            indent=2,
        )

    df_out = pd.DataFrame(rag_records)
    df_out.to_json(OUT_JSONL, orient="records", lines=True, force_ascii=False)
    print(f"Esportati {len(df_out)} chunk semantici (version={version}, solo_foglie={solo_foglie}) in {OUT_JSONL}.")
    print(f"Salvata mappa transcodifica ({len(full_sec_22)} codici 2022, {len(c25_map)} codici 2025) in {OUT_TRANSCODIFICA}.")

    # 4. Ricostruisci collezione ChromaDB
    client = chromadb.PersistentClient(path=CHROMA_DIR)
    try:
        client.delete_collection(COLLECTION_NAME)
    except Exception:
        pass

    emb_fn = SentenceTransformerEmbeddingFunction(model_name=EMBED_MODEL_NAME)
    collection = client.create_collection(
        name=COLLECTION_NAME,
        embedding_function=emb_fn,
        metadata={"hnsw:space": "cosine"},
    )

    batch_size = 256
    for i in range(0, len(df_out), batch_size):
        chunk = df_out.iloc[i : i + batch_size]
        collection.add(
            ids=chunk["id"].tolist(),
            documents=chunk["text_to_embed"].tolist(),
            metadatas=chunk[
                [
                    "versione",
                    "codice_ateco",
                    "divisione",
                    "livello",
                    "settore",
                    "descrizione",
                ]
            ].to_dict(orient="records"),
        )
    print(f"Indicizzati {collection.count()} nodi totali in ChromaDB ({CHROMA_DIR}).")


if __name__ == "__main__":
    build_all("2022", solo_foglie=True)