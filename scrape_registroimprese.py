import re
from typing import Any
from playwright.sync_api import sync_playwright


def scrape_registro_imprese_pubblico(
    query: str, headless: bool = False
) -> dict[str, Any]:
  q = re.sub(
      r'\s*["(]\s*IN FORMA ABBREVIATA.*$', "", str(query), flags=re.IGNORECASE
  ).strip()
  if not q:
    return {"ok": False, "error": "query_vuota"}

  xhr_hits: list[dict] = []

  with sync_playwright() as p:
    browser = p.chromium.launch(headless=headless)
    context = browser.new_context(
        locale="it-IT",
        viewport={"width": 1366, "height": 900},
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    )
    page = context.new_page()

    def handle_response(resp):
      if "json" in (resp.headers.get("content-type") or "").lower():
        if any(
            k in resp.url.lower()
            for k in ["ricerca", "impresa", "imprese", "search", "ateco"]
        ):
          try:
            xhr_hits.append({"url": resp.url, "data": resp.json()})
          except Exception:
            pass

    page.on("response", handle_response)

    try:
      page.goto(
          "https://www.registroimprese.it/",
          wait_until="domcontentloaded",
          timeout=30000,
      )
      page.wait_for_timeout(2000)

      # 1. Cookie banner (se presente)
      for label in ["Accetta tutti", "Accetta", "Accetto"]:
        btn = page.get_by_role("button", name=re.compile(label, re.I)).first
        if btn.is_visible(timeout=1500):
          btn.click()
          page.wait_for_timeout(800)
          break

      # 2. Seleziona SOLO l'input desktop visibile (esclude #inputSearchFieldMob nascosto)
      search_input = page.locator(
          "input[placeholder='Nome Impresa o Attività']:visible"
      ).first
      search_input.click()
      search_input.fill("")
      search_input.press_sequentially(q, delay=60)
      page.wait_for_timeout(1000)

      # 3. Clicca direttamente il pulsante rosso "CERCA" visibile
      cerca_btn = page.locator(
          "button:has-text('CERCA'):visible, input[value='CERCA']:visible,"
          " a:has-text('CERCA'):visible"
      ).first
      if cerca_btn.is_visible(timeout=2000):
        cerca_btn.click()
      else:
        search_input.press("Enter")

      page.wait_for_timeout(4500)

      # 4. Se apre una lista risultati, prova a cliccare sul primo risultato o pulsante dettaglio
      detail_trigger = page.locator(
          "button:has-text('Dettagli'):visible, a:has-text('Dettagli'):visible, "
          "tr:has-text('S.P.A.'):visible, tr:has-text('S.R.L.'):visible, "
          "a:has-text('S.P.A.'):visible, a:has-text('S.R.L.'):visible"
      ).first
      if detail_trigger.is_visible(timeout=3000):
        detail_trigger.click()
        page.wait_for_timeout(4000)

      body_text = page.inner_text("body")
      ateco_codes = list(
          dict.fromkeys(re.findall(r"\b\d{2}\.\d{2}(?:\.\d{1,2})?\b", body_text))
      )

      return {
          "ok": len(ateco_codes) > 0 or len(xhr_hits) > 0,
          "url_finale": page.url,
          "query": q,
          "ateco_codes": ateco_codes,
          "xhr_urls": [x["url"] for x in xhr_hits],
          "xhr_data": xhr_hits,
          "testo_visibile": "\n".join(
              [ln.strip() for ln in body_text.splitlines() if ln.strip()][:35]
          ),
      }
    except Exception as exc:
      return {"ok": False, "query": q, "error": str(exc)}
    finally:
      browser.close()


if __name__ == "__main__":
  print(scrape_registro_imprese_pubblico("00255510725", headless=False))