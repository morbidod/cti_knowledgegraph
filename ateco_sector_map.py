from __future__ import annotations

import os
import re
import pandas as pd


class Ateco25SectorMapper:
  """Mappa codici ATECO 2022 (dichiarati) e ATECO 2025 (scraped) verso i settori NIS2/ACN."""

  def __init__(
      self,
      file_ateco_2022: str = "ateco_settori_corretto_bonificato.xlsx",
      file_raccordo_2025: str = (
          "Aggiornamento-2026-Tavola-raccordo-bidirezionale-ATECO-2025-ATECO-2022-italiano.xlsx"
      ),
      file_struttura_2022: str | None = (
          "Struttura-ATECO-2007-aggiornamento-2022.xlsx"
      ),
  ):
    self.map_2022: dict[str, str] = {}
    self.titles_2022: dict[str, str] = {}
    self.map_2025: dict[str, list[str]] = {}
    self.titles_2025: dict[str, str] = {}

    # 1. Carica mapping base ATECO 2022 -> Settore NIS2
    df_bon = pd.read_excel(file_ateco_2022, dtype=str)
    df_bon["c22"] = df_bon["codice_ateco"].fillna("").str.strip()
    df_bon["settore"] = df_bon["settore"].fillna("").str.strip()
    df_bon["descrizione"] = df_bon["descrizione"].fillna("").str.strip()

    valid_bon = df_bon[
        df_bon["c22"].str.match(r"^\d{2}(\.\d{1,2}(\.\d{1,2})?)?$")
    ].copy()
    self.map_2022 = dict(zip(valid_bon["c22"], valid_bon["settore"]))
    self.titles_2022 = dict(zip(valid_bon["c22"], valid_bon["descrizione"]))

    # 2. Integra titoli integrali e codici foglia dalla Struttura Istat 2022
    if file_struttura_2022 and os.path.exists(file_struttura_2022):
      df_str = pd.read_excel(file_struttura_2022, dtype=str)
      df_str.columns = ["c22", "titolo22"]
      df_str["c22"] = df_str["c22"].fillna("").str.strip()
      df_str["titolo22"] = df_str["titolo22"].fillna("").str.strip()
      for _, row in df_str.iterrows():
        c22 = row["c22"]
        if not re.match(r"^\d{2}(\.\d{1,2}(\.\d{1,2})?)?$", c22):
          continue
        self.titles_2022[c22] = row["titolo22"]
        if c22 not in self.map_2022:
          anc = self._lookup_ancestor(c22, self.map_2022)
          if anc:
            self.map_2022[c22] = anc

    # 3. Carica Tavola di Raccordo Ufficiale Istat ATECO 2025 <-> ATECO 2022
    if file_raccordo_2025 and os.path.exists(file_raccordo_2025):
      xls = pd.ExcelFile(file_raccordo_2025)
      sheet = (
          "ATECO 2025 vs ATECO 2022"
          if "ATECO 2025 vs ATECO 2022" in xls.sheet_names
          else xls.sheet_names[0]
      )
      df_racc = pd.read_excel(file_raccordo_2025, sheet_name=sheet, dtype=str)
      df_racc["c25"] = df_racc["CODICE_ATECO_2025"].fillna("").str.strip()
      df_racc["c22"] = df_racc["CODICE_ATECO_2022"].fillna("").str.strip()
      df_racc["tit25"] = (
          df_racc["TITOLO_ITALIANO_ATECO_2025"].fillna("").str.strip()
      )

      for c25, grp in df_racc.groupby("c25"):
        if not re.match(r"^\d{2}(\.\d{1,2}(\.\d{1,2})?)?$", c25):
          continue
        self.titles_2025[c25] = grp["tit25"].iloc[0]
        settori = []
        for c22 in grp["c22"]:
          if not c22 or c22 == "nan":
            continue
          s = self.map_2022.get(c22) or self._lookup_ancestor(
              c22, self.map_2022
          )
          if s and s not in settori:
            settori.append(s)
        if settori:
          self.map_2025[c25] = settori

    self.sectors: list[str] = sorted(set(self.map_2022.values()))

  @staticmethod
  def _normalize_code(code: str) -> str:
    if not code or not isinstance(code, str):
      return ""
    c = re.sub(r"[^0-9.]", "", code.strip()).strip(".")
    if "." not in c and len(c) == 6:
      c = f"{c[:2]}.{c[2:4]}.{c[4:6]}"
    return c

  @staticmethod
  def _lookup_ancestor(code: str, mapping: dict[str, str]) -> str | None:
    if not isinstance(code, str) or not code.strip():
      return None
    curr = code.strip()
    while len(curr) > 2:
      curr = curr[:-1].rstrip(".")
      if curr in mapping:
        return mapping[curr]
    return None

  def map_declared_2022(self, code: str) -> str | None:
    """Mappa esclusivamente codici ATECO 2007 agg. 2022 (DB storico / anagrafica)."""
    c = self._normalize_code(code)
    if not c:
      return None
    if c in self.map_2022:
      return self.map_2022[c]
    return self._lookup_ancestor(c, self.map_2022)

  def map_scraped_2025_candidates(self, code: str) -> list[str]:
    """Mappa codici ATECO 2025 (estratti dallo scraping) tramite Tavola di Raccordo 2025 -> 2022."""
    c = self._normalize_code(code)
    if not c:
      return []

    # 1. Codici generici di divisione (es. 49.00.00 -> 49): usa direttamente la divisione bonificata
    if re.match(r"^\d{2}(\.00){1,2}$", c):
      div = c[:2]
      if div in self.map_2022:
        return [self.map_2022[div]]

    # 2. Ricerca puntuale nella Tavola di Raccordo 2025 -> 2022
    if c in self.map_2025:
      return self.map_2025[c]

    # 3. Risalita gerarchica: se arrivi alla divisione a 2 cifre, usa map_2022 (più pulito del raccordo 1:N di divisione)
    curr = c
    while len(curr) > 2:
      curr = curr[:-1].rstrip(".")
      if len(curr) == 2 and curr in self.map_2022:
        return [self.map_2022[curr]]
      if curr in self.map_2025:
        return self.map_2025[curr]

    if c in self.map_2022:
      return [self.map_2022[c]]
    anc22 = self._lookup_ancestor(c, self.map_2022)
    return [anc22] if anc22 else []

  def map_sector_candidates(self, code: str) -> list[str]:
    """Alias di compatibilità verso map_scraped_2025_candidates."""
    return self.map_scraped_2025_candidates(code)

  def map_sector(self, code: str) -> str | None:
    """Firma standard compatibile con rag_retriever."""
    cands = self.map_scraped_2025_candidates(code)
    return cands[0] if cands else None

  def title_of_2022(self, code: str) -> str:
    c = self._normalize_code(code)
    return self.titles_2022.get(c, "")

  def title_of_2025(self, code: str) -> str:
    c = self._normalize_code(code)
    return self.titles_2025.get(c, "")

  def title_of(self, code: str) -> str:
    c = self._normalize_code(code)
    return self.titles_2025.get(c) or self.titles_2022.get(c) or ""