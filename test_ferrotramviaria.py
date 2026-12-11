import json
from sector_resolver import cerca_ateco_serper
from ateco_sector_map import Ateco25SectorMapper

# 1. Leggi la traccia già salvata nel checkpoint per FERROTRAMVIARIA S.P.A.
guid = "07fcde26-47ac-4ea8-9cad-9097b91d7d04"
with open("temp/pipeline/checkpoint.jsonl", encoding="utf-8") as f:
    for line in f:
        obj = json.loads(line)
        if obj.get("id") == guid:
            print("=== TRACCIA CODICI DAL CHECKPOINT ===")
            print(json.dumps(obj["traccia"]["codici"], indent=2, ensure_ascii=False))
            break

# 2. Vedi lo snippet esatto di Google da cui è stato estratto 49.00.00
res_serper = cerca_ateco_serper("FERROTRAMVIARIA S.P.A.")
print("\n=== SNIPPET GOOGLE SERPER ===")
print("Estratti:", res_serper["ateco_estratti"])
print(res_serper["snippets"])

# 3. Controlla cosa c'è dentro map_2025 per '49'
mp = Ateco25SectorMapper(
    "temp/ateco_settori_corretto_bonificato.xlsx",
    "temp/Aggiornamento-2026-Tavola-raccordo-bidirezionale-ATECO-2025-ATECO-2022-italiano.xlsx"
)
print("\n=== MAPPING 2025 PER '49' ===")
print("map_2025.get('49'):", mp.map_2025.get("49"))
print("map_scraped_2025_candidates('49.00.00'):", mp.map_scraped_2025_candidates("49.00.00"))