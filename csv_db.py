from __future__ import annotations

import os
import pandas as pd


class CsvDB:
    """Wrapper flessibile su CSV/Excel: preserva tutte le colonne e risolve gli alias standard."""

    # Mappa: nome_standard_pipeline -> tupla di colonne candidate in ordine di priorità
    ALIASES: dict[str, tuple[str, ...]] = {
        "guid": ("guid", "guid_holistic", "id"),
        "denominazione": ("denominazione", "soggetto_holistic", "name", "ragione_sociale"),
        "codice_fiscale": ("codice_fiscale", "fiscal_code"),
        "partita_iva": ("partita_iva", "vat_code"),
        "comune": ("comune", "city", "provincia"),
        "settore_originario": ("settore_originario", "settore_holistic", "settore"),
        "settori_nis_autodichiarati": ("settori_nis_autodichiarati", "settori"),
        "codice_ateco": ("codice_ateco", "atecos", "lista_ateco"),
    }

    def __init__(self, filepath: str):
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"File non trovato: {filepath}")
        self.filepath = filepath
        if filepath.lower().endswith((".xlsx", ".xls")):
            df = pd.read_excel(filepath, dtype=str)
        else:
            with open(filepath, encoding="utf-8-sig") as f:
                header = f.readline()
            sep = ";" if header.count(";") >= header.count(",") else ","
            df = pd.read_csv(filepath, sep=sep, dtype=str)


        # Pulisce eventuali spazi nelle intestazioni e valori "nan"/"None"
        df.columns = [str(c).strip() for c in df.columns]
        df = df.where(pd.notna(df), None)

        # Risolve gli alias senza sovrascrivere colonne già popolate
        for target, candidates in self.ALIASES.items():
            present = [c for c in candidates if c in df.columns]
            if not present:
                continue
            s = df[present[0]].replace({"": None, "nan": None, "None": None, "N/D": None})
            for alt in present[1:]:
                s_alt = df[alt].replace({"": None, "nan": None, "None": None, "N/D": None})
                s = s.fillna(s_alt)
            df[target] = s

        if "guid" not in df.columns:
            df["guid"] = [f"row_{i}" for i in range(len(df))]

        self.df = df
        self._records: dict[str, dict] = {
            str(row["guid"]): row for row in df.to_dict("records") if row.get("guid") is not None
        }

    def all_ids(self) -> list[str]:
        return list(self._records.keys())

    def get(self, record_id: str) -> dict | None:
        return self._records.get(str(record_id))

    def to_dataframe(self) -> pd.DataFrame:
        return self.df.copy()