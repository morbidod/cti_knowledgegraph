import numpy as np
import pandas as pd
import os
from sentence_transformers import SentenceTransformer
import json


class Ateco25SectorMapper:

  def __init__(self, map_json_path: str = "temp/ateco_2025_2022_map.json"):
    with open(map_json_path, "r", encoding="utf-8") as f:
      data = json.load(f)
    self.map_2022: dict[str, str] = data.get("ateco_2022", {})
    self.map_2025: dict[str, dict] = data.get("ateco_2025", {})

  def unique_sectors(self) -> list[str]:
    return sorted(set(self.map_2022.values()))

  def map_sector_candidates(self, code: str) -> list[str]:
    """Restituisce la lista ordinata dei settori NIS2 compatibili con il codice (2022 o 2025)."""
    if not code:
      return []
    c = re.sub(r"[^0-9.]", "", str(code).strip()).strip(".")
    if not c:
      return []

    # 1. Lookup diretto su ATECO 2022
    if c in self.map_2022:
      return [self.map_2022[c]]

    # 2. Lookup diretto su Tavola di Raccordo ATECO 2025
    if c in self.map_2025 and self.map_2025[c].get("settori"):
      return self.map_2025[c]["settori"]

    # 3. Risalita gerarchica (es. 47.10.00 -> 47.10 -> 47.1 -> 47; 10.8 -> 10)
    curr = c
    while len(curr) > 2:
      curr = curr[:-1].rstrip(".")
      if curr in self.map_2025 and self.map_2025[curr].get("settori"):
        return self.map_2025[curr]["settori"]
      if curr in self.map_2022:
        return [self.map_2022[curr]]

    return []

  def map_sector(self, code: str) -> str | None:
    """Restituisce il settore univoco o prevalente per compatibilità con le firme esistenti."""
    cands = self.map_sector_candidates(code)
    return cands[0] if cands else None

if __name__ == "__main__":
   file_path="temp/ateco_settori_corretto_bonificato.xlsx"
   ragMatcher=Ateco25SectorMapper()
   attivita="Sviluppo software"
   res = ragMatcher.get_top_matches(query_attivita=attivita,top_k=3)
   print(res)
  