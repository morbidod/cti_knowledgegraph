import html
import re
import chromadb
from sentence_transformers import SentenceTransformer

from build_rag import CHROMA_DIR, COLLECTION_NAME, EMBED_MODEL_NAME


class AtecoRagRetriever:

  def __init__(
      self,
      chroma_dir: str = CHROMA_DIR,
      collection_name: str = COLLECTION_NAME,
      model_name: str = EMBED_MODEL_NAME,
  ):
    self.client = chromadb.PersistentClient(path=chroma_dir)
    self.collection = self.client.get_collection(name=collection_name)
    self.model = SentenceTransformer(model_name)

  def evidence(
      self,
      text: str,
      top_k: int = 8,
      solo_dettaglio: bool = True,
      map_sector=None,
  ) -> dict | None:
    if not text or not text.strip():
      return None

    clean_text = re.sub(r"\s+", " ", text[:2500]).strip()
    where_filter = (
        {"livello": {"$nin": ["Sezione", "Divisione"]}}
        if solo_dettaglio
        else None
    )

    # Usa direttamente self.model (evita che ChromaDB ricarichi i pesi una seconda volta)
    q_emb = self.model.encode(
        [clean_text], normalize_embeddings=True
    ).tolist()

    res = self.collection.query(
        query_embeddings=q_emb,
        n_results=top_k,
        where=where_filter,
        include=["metadatas", "distances"],
    )

    metas = (res.get("metadatas") or [[]])[0]
    dists = (res.get("distances") or [[]])[0]

    codes = []
    sector_sims: dict[str, list[float]] = {}
    seen_descriptions = set()

    for meta, dist in zip(metas, dists):
      sim = round(max(0.0, 1.0 - float(dist)), 4)
      code = str(meta.get("codice_ateco") or "").strip()
      versione = str(meta.get("versione") or "ATECO_2022").strip()
      desc = html.unescape(str(meta.get("descrizione") or "")).strip()
      settore = str(meta.get("settore") or "").strip()

      if not settore and map_sector and code:
        settore = map_sector(code)
      if not settore:
        continue

      # Evita che identiche declaratorie 2022/2025 saturino tutti gli slot della Top-K
      dedup_key = (settore, desc.lower())
      if dedup_key in seen_descriptions:
        continue
      seen_descriptions.add(dedup_key)

      codes.append({
          "code": code,
          "versione": versione,
          "descrizione": f"{code} - {desc}" if code else desc,
          "settore": settore,
          "similarita": sim,
      })

      sector_sims.setdefault(settore, []).append(sim)

    if not sector_sims:
      return None

    # Score composito: max similarity + lieve bonus per consenso multiplo nei Top-K
    sector_weighted = {
        s: round(max(sims) + 0.015 * (len(sims) - 1), 4)
        for s, sims in sector_sims.items()
    }

    sorted_sectors = sorted(
        sector_weighted.items(), key=lambda x: x[1], reverse=True
    )
    scores = dict(sorted_sectors)
    top_sector = sorted_sectors[0][0]
    margin = round(
        sorted_sectors[0][1]
        - (sorted_sectors[1][1] if len(sorted_sectors) > 1 else 0.0),
        4,
    )

    return {
        "codes": codes,
        "scores": scores,
        "top": top_sector,
        "margin": margin,
    }
  
# if __name__=="__main__":
#   CASI_TEST = [
#     {
#         "azienda": "Mse Solar Energy Italia S.r.l.",
#         "atteso": "Energia",
#         "query": "Gestione di progetti di ingegneria integrata per impianti fotovoltaici, eolici e sistemi di accumulo a batteria.",
#     },
#     {
#         "azienda": "Mse Solar (query produttiva)",
#         "atteso": "Energia",
#         "query": "Sviluppo, costruzione e gestione di parchi fotovoltaici, impianti eolici e sistemi di accumulo energetico.",
#     },
#     {
#         "azienda": "Cedacri S.p.A.",
#         "atteso": "Tecnologico",
#         "query": "Erogazione di servizi di outsourcing tecnologico specializzati nei settori bancario, finanziario e dei servizi, compresi core banking, facility management e soluzioni di antiriciclaggio.",
#     },
#     {
#         "azienda": "E.p. - S.p.A.",
#         "atteso": "Altre società private",
#         "query": "Erogazione di servizi di ristorazione collettiva, fornitura di buoni pasto e gestione di impianti produttivi in ambito alimentare.",
#     },
#     {
#         "azienda": "Eco Eridania S.p.A.",
#         "atteso": "Società di servizi pubblici",
#         "query": "Erogazione di servizi di raccolta, trasporto, stoccaggio e smaltimento di rifiuti speciali di origine sanitaria e industriale.",
#     },
#     {
#         "azienda": "Hkstylecorp. S.r.l.",
#         "atteso": "Tecnologico",
#         "query": "Progettazione, realizzazione e gestione di infrastrutture IT, cybersecurity, cloud computing e assistenza tecnica.",
#     },
#     {
#         "azienda": "Cse Consorzio Servizi Bancari",
#         "atteso": "Tecnologico",
#         "query": "Erogazione di servizi informatici, digitali e di full outsourcing per il settore finanziario.",
#     },
#     {
#         "azienda": "Cineca Consorzio Interuniversitario",
#         "atteso": "Tecnologico",
#         "query": "Gestione di infrastrutture di supercalcolo e sviluppo di sistemi informativi per enti e università.",
#     },
#     {
#         "azienda": "Cna Servizi Forlì - Cesena",
#         "atteso": "Altre società private",
#         "query": "Erogazione di servizi amministrativi, contabili, fiscali e di consulenza gestionale alle imprese.",
#     },
# ]

# retriever = AtecoRagRetriever()
# for caso in CASI_TEST:
#   print(f"caso:{caso['azienda']} atteso:{caso['atteso']} top_k:{retriever.evidence(text=caso['query'],top_k=3)}\n\n")
  