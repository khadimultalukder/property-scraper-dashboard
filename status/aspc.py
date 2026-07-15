"""
ASPC Status Checker — API-based (api.aspc.co.uk), async with capped concurrency.

Used by app.py (web UI):   asyncio.run(status.aspc.run_aspc(bedrooms, log, should_stop))
Or run standalone:         python -m status.aspc
"""

import asyncio
import os
import re
import time

import aiohttp
import gspread
from gspread.utils import rowcol_to_a1
from oauth2client.service_account import ServiceAccountCredentials

# ==============================
# CONFIGURATION
# ==============================
GOOGLE_SHEET_URL = "https://docs.google.com/spreadsheets/d/1dgpkcgbZS9L8QJKZ987Nnjn1ZDtMWTrqltfpuHjG1bA/edit"

# This file lives in status/, so the project root is one directory up,
# and credentials live in <project root>/config/.
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOOGLE_CREDENTIAL_FILE = os.path.join(BASE_DIR, "config", "service_account.json")

COLUMN_NAME_URL      = "Property_link"
COLUMN_NAME_PRICE    = "Price"
COLUMN_NAME_STATUS   = "Status"
COLUMN_NAME_TRACKING = "Tracking"

HEADERS = {
    "sec-ch-ua-platform": '"macOS"',
    "Referer": "https://www.aspc.co.uk/",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/141.0.0.0 Safari/537.36"
    ),
    "sec-ch-ua": '"Google Chrome";v="141", "Not?A_Brand";v="8", "Chromium";v="141"',
    "sec-ch-ua-mobile": "?0",
}

MAX_CONCURRENCY = 3
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)

# ==============================
# GOOGLE SHEET HELPERS
# ==============================
def connect_workbook():
    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = ServiceAccountCredentials.from_json_keyfile_name(GOOGLE_CREDENTIAL_FILE, scope)
    client = gspread.authorize(creds)
    return client.open_by_url(GOOGLE_SHEET_URL)


def get_col_index(sheet, col_name, create_if_missing=False):
    headers = sheet.row_values(1)
    for idx, name in enumerate(headers, start=1):
        if name.strip() == col_name:
            return idx
    if create_if_missing:
        sheet.update_cell(1, len(headers) + 1, col_name)
        return len(headers) + 1
    raise Exception(f"Column '{col_name}' not found in sheet '{sheet.title}'")


def get_links(sheet, url_col_index):
    all_vals = sheet.get_all_values()
    links = []
    for idx, row in enumerate(all_vals[1:], start=2):
        if len(row) >= url_col_index and row[url_col_index - 1].strip():
            links.append((idx, row[url_col_index - 1].strip(), row))
    return links


def extract_id_from_url(url):
    m = re.search(r"/search/property/(\d+)", url)
    if m:
        return m.group(1)
    return url.rstrip("/").split("/")[-1]


async def get_final_property_id(session, link):
    """Open the property page link and follow redirects.
    ASPC redirects old IDs to the new listing URL — capture the final ID."""
    try:
        async with session.get(link, headers=HEADERS, timeout=REQUEST_TIMEOUT, allow_redirects=True) as r:
            m = re.search(r"/search/property/(\d+)", str(r.url))
            if m:
                return m.group(1)
    except Exception:
        pass
    return None


def clear_tracking_column(sheet, tracking_col_index, log):
    total_rows = len(sheet.get_all_values())
    if total_rows > 1:
        sheet.batch_clear([
            rowcol_to_a1(2, tracking_col_index) + ":" +
            rowcol_to_a1(total_rows, tracking_col_index)
        ])
        log(f"🧹 Cleared Tracking column (rows 2–{total_rows})")


# ==============================
# CORE (async fetch, capped at MAX_CONCURRENCY concurrent requests)
# ==============================
async def fetch_property(session, idx, total, row_index, link, old_status, log):
    """Fetch one property's status from the ASPC API. Returns (row_index, result_dict)."""
    prop_id = extract_id_from_url(link)
    api_url = f"https://api.aspc.co.uk/Property/GetProperty/{prop_id}"
    log(f"[{idx}/{total}] Fetching ID {prop_id}...")

    result = {"price": None, "status_val": None, "has_data": False, "ok": False, "old_status": old_status}

    try:
        async with session.get(api_url, headers=HEADERS, timeout=REQUEST_TIMEOUT) as response:
            if response.status == 200:
                data = await response.json(content_type=None)

                # 🔁 Null data? The ID may have changed (old link redirects
                # to a new listing). Capture the final ID and retry once.
                if not data:
                    final_id = await get_final_property_id(session, link)
                    if final_id and final_id != prop_id:
                        log(f"🔁 [Row-{row_index}] ID changed: {prop_id} → {final_id} — retrying with new ID")
                        prop_id = final_id
                        retry_url = f"https://api.aspc.co.uk/Property/GetProperty/{final_id}"
                        async with session.get(retry_url, headers=HEADERS, timeout=REQUEST_TIMEOUT) as retry_resp:
                            if retry_resp.status == 200:
                                data = await retry_resp.json(content_type=None)

                if not data:
                    # API returned null/empty — don't overwrite existing status
                    result["ok"] = True
                    log(f"⚠️ [Row-{row_index}] No data returned for ID {prop_id}")
                else:
                    sold_date   = data.get("FormattedClosedDate")
                    price       = data.get("Price")
                    under_offer = data.get("UnderOffer")

                    if sold_date:
                        status_val = sold_date
                    elif under_offer is True:
                        status_val = "Under offer"
                    else:
                        status_val = ""

                    result.update(price=price, status_val=status_val, has_data=True, ok=True)
                    log(f"✅ [Row-{row_index}] Price: {price} | Status: {status_val}")
            else:
                log(f"❌ HTTP {response.status} for ID {prop_id}")

    except Exception as e:
        log(f"⚠️ Error ID {prop_id}: {e}")

    return row_index, result


async def process_sheet(workbook, sheet_name, log, should_stop=None):
    sheet = workbook.worksheet(sheet_name)
    log(f"📘 Processing sheet: {sheet_name}")

    url_col_index      = get_col_index(sheet, COLUMN_NAME_URL)
    price_col_index    = get_col_index(sheet, COLUMN_NAME_PRICE,    create_if_missing=True)
    status_col_index   = get_col_index(sheet, COLUMN_NAME_STATUS,   create_if_missing=True)
    tracking_col_index = get_col_index(sheet, COLUMN_NAME_TRACKING, create_if_missing=True)

    clear_tracking_column(sheet, tracking_col_index, log)

    links = get_links(sheet, url_col_index)
    total = len(links)
    log(f"🔗 Total Property_link found: {total}")

    sem = asyncio.Semaphore(MAX_CONCURRENCY)

    async def bound_fetch(session, idx, row_index, link, old_status):
        async with sem:
            return await fetch_property(session, idx, total, row_index, link, old_status, log)

    batch_updates = []

    async with aiohttp.ClientSession() as session:
        tasks = []
        for n, (row_index, link, row) in enumerate(links, start=1):
            old_status = row[status_col_index - 1].strip() if len(row) >= status_col_index else ""
            tasks.append(bound_fetch(session, n, row_index, link, old_status))

        # Process in chunks so should_stop is honoured and Sheets writes are batched.
        for chunk_start in range(0, len(tasks), 100):
            if should_stop and should_stop():
                log(f"🛑 Stopped by user — halting {sheet_name}")
                break

            chunk = tasks[chunk_start: chunk_start + 100]
            results = await asyncio.gather(*chunk)

            for row_index, result in results:
                price_cell  = rowcol_to_a1(row_index, price_col_index)
                status_cell = rowcol_to_a1(row_index, status_col_index)
                track_cell  = rowcol_to_a1(row_index, tracking_col_index)

                if not result["ok"]:
                    batch_updates.append({"range": track_cell, "values": [["0"]]})
                    continue

                if not result["has_data"]:
                    # API returned null/empty — don't overwrite an existing status
                    if not result["old_status"]:
                        batch_updates.append({"range": status_cell, "values": [["Not available."]]})
                    batch_updates.append({"range": track_cell, "values": [["1"]]})
                    continue

                price = result["price"]
                batch_updates.append({"range": price_cell, "values": [[price if price else ""]]})
                batch_updates.append({"range": status_cell, "values": [[result["status_val"]]]})
                batch_updates.append({"range": track_cell, "values": [["1"]]})

            if batch_updates:
                sheet.batch_update(batch_updates)
                batch_updates.clear()
                time.sleep(3)

    log(f"✅ Finished sheet: {sheet_name}")


async def run_aspc(bedrooms, log=print, should_stop=None):
    """Entry point used by app.py. `bedrooms` is a list like ['1','2']."""
    workbook = connect_workbook()

    for bed in bedrooms:
        if should_stop and should_stop():
            break
        sheet_name = f"bed_{bed}"
        try:
            await process_sheet(workbook, sheet_name, log, should_stop)
        except gspread.exceptions.WorksheetNotFound:
            log(f"❌ Worksheet not found: {sheet_name}")
        except Exception as e:
            log(f"⚠️ Skipping {sheet_name}: {e}")

    if should_stop and should_stop():
        log("🛑 Stopped by user.")
    else:
        log("🎉 DONE — All ASPC sheets processed successfully!")


# ==============================
# STANDALONE MODE
# ==============================
if __name__ == "__main__":
    beds_input = input("🏡 Enter bedrooms to crawl (comma-separated, e.g. 1,2,3): ").strip()
    bedrooms = [b.strip() for b in beds_input.split(",") if b.strip().isdigit()]
    if not bedrooms:
        print("❌ Invalid input — using default [1].")
        bedrooms = ["1"]
    print(f"📊 Selected sheets: {', '.join(f'bed_{b}' for b in bedrooms)}")
    asyncio.run(run_aspc(bedrooms))
