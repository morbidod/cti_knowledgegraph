#!/usr/bin/env python3
"""
rag_evidence.py — evidenza sul settore dal tuo RAG ChromaDB (ATECO -> settore).

Il testo del sito è lungo e i modelli di embedding troncano (~256-512 token): una query sola sul
testo intero guarda in pratica solo l'inizio. Qui il testo è diviso in blocchi, ogni blocco
interroga il RAG (una sola chiamata batch) e le similarità vengono aggregate per settore.

Uso:
    ev = rag_evidence(site_text, collection=collection, top_k=5)
    # oppure, con la tua funzione (una chiamata per blocco, più lenta):
    ev = rag_evidence(site_text, query_fn=query_ateco)

    ev["top"], ev["margin"], ev["scores"], ev["codes"]
"""
from __future__ import annotations

from collections import defaultdict


def chunk_text(text: str, words_per_chunk: int = 90, max_chunks: int = 12, min_words: int = 8) -> list[str]:
    w = text.split()
    chunks = [" ".join(w[i:i + words_per_chunk]) for i in range(0, len(w), words_per_chunk)]
    return [c for c in chunks if len(c.split()) >= min_words][:max_chunks]


def rag_evidence(site_text: str = "", collection=None, query_fn=None, top_k: int = 5,
                 solo_dettaglio: bool = True, min_sim: float = 0.30,
                 queries: list[str] | None = None, **chunk_kw) -> dict:
    """
    Ritorna:
      scores : {settore: quota 0-1} (somma delle similarità sopra min_sim, normalizzata)
      top, margin : settore migliore e distacco dal secondo (margin alto = evidenza netta)
      codes  : migliori codici (ATECO 2022, come nel tuo file) con settore e similarità
      n_chunks, n_hits
    """
    # queries=[...]: testi brevi già pronti (es. descrizioni "in stile ATECO"), niente chunking
    chunks = [q for q in (queries or []) if q.strip()] or chunk_text(site_text, **chunk_kw)
    hits: list[dict] = []

    if collection is not None:                       # una sola chiamata batch
        where = {"livello": {"$ne": "Divisione"}} if solo_dettaglio else None
        res = collection.query(query_texts=chunks, n_results=top_k, where=where,
                               include=["metadatas", "distances"])
        for metas, dists in zip(res["metadatas"], res["distances"]):
            for m, d in zip(metas, dists):
                hits.append({**m, "similarita": 1.0 - d})
    elif query_fn is not None:                       # la tua query_ateco, un blocco alla volta
        for c in chunks:
            for r in query_fn(c, top_k=top_k, solo_dettaglio=solo_dettaglio).to_dict("records"):
                hits.append(r)
    else:
        raise ValueError("serve collection oppure query_fn")

    hits = [h for h in hits if h["similarita"] >= min_sim]
    raw: dict[str, float] = defaultdict(float)
    best_code: dict[str, dict] = {}
    for h in hits:
        raw[h["settore"]] += h["similarita"]
        k = h["codice_ateco"]
        if k not in best_code or h["similarita"] > best_code[k]["similarita"]:
            best_code[k] = {"codice_ateco": k, "settore": h["settore"], "descrizione": h.get("descrizione", ""),
                            "similarita": round(h["similarita"], 4)}
    tot = sum(raw.values()) or 1.0
    scores = {s: round(v / tot, 4) for s, v in sorted(raw.items(), key=lambda x: -x[1])}
    vals = list(scores.values())
    return {
        "scores": scores,
        "top": next(iter(scores), None),
        "margin": round(vals[0] - (vals[1] if len(vals) > 1 else 0.0), 4) if vals else 0.0,
        "codes": sorted(best_code.values(), key=lambda x: -x["similarita"])[:8],
        "n_chunks": len(chunks),
        "n_hits": len(hits),
    }
