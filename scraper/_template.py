"""
Template for a new scraper script — copy, don't edit in place.

How to add a new scraper:
  1. Copy this file to scraper/<your_scraper_name>.py
  2. Implement run() below with your scraping logic.
  3. Register it in app.py's SCRAPER_OPTIONS list:
         {"key": "<your_scraper_name>", "label": "My Scraper", "module": "<your_scraper_name>"}
  4. Restart the app — it shows up in the "Scraper" dropdown automatically
     and runs through the existing Run / Stop / Bedrooms / live-log UI.
"""


def run(bedrooms, log=print, should_stop=None):
    """
    Entry point called by app.py's /run-scraper route.

    bedrooms       - list of strings from the "Bedrooms" field, e.g. ['1', '2'].
                      Ignore this if your scraper doesn't need it.
    log(msg)       - call this to stream a line to the live log box in the UI
                      (same convention as status/aspc.py and status/rent_sale.py)
    should_stop()  - callable; check periodically and stop early if it returns True
    """
    log("🚀 Starting scraper...")

    # TODO: your scraping logic here.
    # Check `if should_stop and should_stop():` inside any loop so the
    # Stop button in the UI can actually halt a long-running job.

    log("🎉 DONE!")
