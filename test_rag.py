from __future__ import annotations

from collections import defaultdict
import chromadb
from dotenv import load_dotenv

from sector_resolver import (
    CHROMA_DIR,
    COLLECTION_NAME,
    EMBED_MODEL_NAME,
    ChromaAdapter,
)

load_dotenv()

CASI_TEST = [
    {
        "azienda": "Mse Solar Energy Italia S.r.l.",
        "atteso": "Energia",
        "query": "Gestione di progetti di ingegneria integrata per impianti fotovoltaici, eolici e sistemi di accumulo a batteria.",
    },
    {
        "azienda": "Mse Solar (query produttiva)",
        "atteso": "Energia",
        "query": "Sviluppo, costruzione e gestione di parchi fotovoltaici, impianti eolici e sistemi di accumulo energetico.",
    },
    {
        "azienda": "Cedacri S.p.A.",
        "atteso": "Tecnologico",
        "query": "Erogazione di servizi di outsourcing tecnologico specializzati nei settori bancario, finanziario e dei servizi, compresi core banking, facility management e soluzioni di antiriciclaggio.",
    },
    {
        "azienda": "E.p. - S.p.A.",
        "atteso": "Altre società private",
        "query": "Erogazione di servizi di ristorazione collettiva, fornitura di buoni pasto e gestione di impianti produttivi in ambito alimentare.",
    },
    {
        "azienda": "Eco Eridania S.p.A.",
        "atteso": "Società di servizi pubblici",
        "query": "Erogazione di servizi di raccolta, trasporto, stoccaggio e smaltimento di rifiuti speciali di origine sanitaria e industriale.",
    },
    {
        "azienda": "Hkstylecorp. S.r.l.",
        "atteso": "Tecnologico",
        "query": "Progettazione, realizzazione e gestione di infrastrutture IT, cybersecurity, cloud computing e assistenza tecnica.",
    },
    {
        "azienda": "Cse Consorzio Servizi Bancari",
        "atteso": "Tecnologico",
        "query": "Erogazione di servizi informatici, digitali e di full outsourcing per il settore finanziario.",
    },
    {
        "azienda": "Cineca Consorzio Interuniversitario",
        "atteso": "Tecnologico",
        "query": "Gestione di infrastrutture di supercalcolo e sviluppo di sistemi informativi per enti e università.",
    },
    {
        "azienda": "Cna Servizi Forlì - Cesena",
        "atteso": "Altre società private",
        "query": "Erogazione di servizi amministrativi, contabili, fiscali e di consulenza gestionale alle imprese.",
    },
]


def valuta_query_rag(adapter, query: str, top_k: int = 5, min_sim: float = 0.45) -> dict:
    """Interroga l'adapter RAG e aggrega i punteggi normalizzati per settore."""
    # Supporta sia metodo .search/.query dell'adapter sia la collection ChromaDB nativa
    if hasattr(adapter, "search"):
        hits = adapter.search(query, top_k=top_k)
    elif hasattr(adapter, "query"):
        hits = adapter.query(query, top_k=top_k)
    else:
        raw = adapter.collection.query(query_texts=[query], n_results=top_k)
        hits = []
        for meta, dist in zip(raw["metadatas"][0], raw["distances"][0]):
            hits.append({
                "codice_ateco": meta.get("codice_ateco") or meta.get("codice"),
                "settore": meta.get("settore"),
                "descrizione": meta.get("descrizione", ""),
                "similarita": round(1.0 - float(dist), 4),
            })

    pesi = defaultdict(float)
    codici_filtrati = []
    for h in hits:
        sim = float(h.get("similarita") or h.get("score") or 0.0)
        sett = h.get("settore")
        codici_filtrati.append({
            "codice_ateco": h.get("codice_ateco") or h.get("codice") or "",
            "settore": sett or "",
            "descrizione": h.get("descrizione") or "",
            "similarita": sim,
        })
        if sett and sim >= min_sim:
            pesi[sett] += sim

    tot = sum(pesi.values())
    scores = {
        k: round(v / tot, 4)
        for k, v in sorted(pesi.items(), key=lambda x: x[1], reverse=True)
    } if tot > 0 else {}

    ordinati = list(scores.items())
    top_settore = ordinati[0][0] if ordinati else None
    margine = round(ordinati[0][1] - (ordinati[1][1] if len(ordinati) > 1 else 0.0), 4) if ordinati else 0.0

    return {
        "top": top_settore,
        "margin": margine,
        "scores": scores,
        "codes": codici_filtrati,
    }


def main():
    client = chromadb.PersistentClient(path=str(CHROMA_DIR))
    collection = client.get_collection(name=COLLECTION_NAME)
    adapter = ChromaAdapter(collection, EMBED_MODEL_NAME)

    print(f"Totale documenti nella collection '{COLLECTION_NAME}': {collection.count()}\n")
    print("=" * 100)

    ok_count = 0
    for caso in CASI_TEST:
        res = valuta_query_rag(adapter, caso["query"], top_k=5, min_sim=0.45)

        top_settore = res["top"]
        margine = res["margin"]
        scores = res["scores"]
        codes = res["codes"]

        esito = "OK" if top_settore == caso["atteso"] else "DIFF"
        if esito == "OK":
            ok_count += 1

        print(f"[{esito}] {caso['azienda']}")
        print(f"  Atteso : {caso['atteso']} | RAG Top: {top_settore} (margine: {margine:.4f})")
        print(f"  Scores : {scores}")
        print("  Top 5 codici:")
        for c in codes:
            print(
                f"    - {c['codice_ateco']:<10} | {c['settore']:<36} | "
                f"sim={c['similarita']:.4f} | {c['descrizione'][:65]}"
            )
        print("-" * 100)

    print(f"\nRiepilogo: {ok_count}/{len(CASI_TEST)} query allineate al settore atteso.")


if __name__ == "__main__":
    main()