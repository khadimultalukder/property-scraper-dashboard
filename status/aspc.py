"""
ASPC Status Checker — API-based (api.aspc.co.uk)

Used by app.py (web UI):   status.aspc.run_aspc(bedrooms, log)
Or run standalone:         python -m status.aspc
"""

import os
import re
import time

import gspread
import requests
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


def get_final_property_id(link):
    """Open the property page link and follow redirects.
    ASPC redirects old IDs to the new listing URL — capture the final ID."""
    try:
        r = requests.get(link, headers=HEADERS, timeout=15, allow_redirects=True)
        m = re.search(r"/search/property/(\d+)", r.url)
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
# CORE
# ==============================
def process_sheet(workbook, sheet_name, log, should_stop=None):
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

    batch_updates = []

    for n, (idx, link, row) in enumerate(links, start=1):
        if should_stop and should_stop():
            log(f"🛑 Stopped by user — halting {sheet_name}")
            break
        prop_id = extract_id_from_url(link)
        api_url = f"https://api.aspc.co.uk/Property/GetProperty/{prop_id}"
        log(f"[{n}/{total}] Fetching ID {prop_id}...")

        old_status = row[status_col_index - 1].strip() if len(row) >= status_col_index else ""

        price_cell  = rowcol_to_a1(idx, price_col_index)
        status_cell = rowcol_to_a1(idx, status_col_index)
        track_cell  = rowcol_to_a1(idx, tracking_col_index)

        try:
            response = requests.get(api_url, headers=HEADERS, timeout=15)

            if response.status_code == 200:
                data = response.json()

                # 🔁 Null data? The ID may have changed (old link redirects
                # to a new listing). Capture the final ID and retry once.
                if not data:
                    final_id = get_final_property_id(link)
                    if final_id and final_id != prop_id:
                        log(f"🔁 [Row-{idx}] ID changed: {prop_id} → {final_id} — retrying with new ID")
                        prop_id = final_id
                        retry_url = f"https://api.aspc.co.uk/Property/GetProperty/{final_id}"
                        retry_resp = requests.get(retry_url, headers=HEADERS, timeout=15)
                        if retry_resp.status_code == 200:
                            data = retry_resp.json()

                if not data:
                    # API returned null/empty — don't overwrite existing status
                    if not old_status:
                        batch_updates.append({"range": status_cell, "values": [["Not available."]]})
                    batch_updates.append({"range": track_cell, "values": [["1"]]})
                    log(f"⚠️ [Row-{idx}] No data returned for ID {prop_id}")
                else:
                    sold_date   = data.get("FormattedClosedDate")
                    price       = data.get("Price")
                    under_offer = data.get("UnderOffer")

                    batch_updates.append({"range": price_cell, "values": [[price if price else ""]]})

                    if sold_date:
                        status_val = sold_date
                    elif under_offer is True:
                        status_val = "Under offer"
                    else:
                        status_val = ""
                    batch_updates.append({"range": status_cell, "values": [[status_val]]})

                    batch_updates.append({"range": track_cell, "values": [["1"]]})
                    log(f"✅ [Row-{idx}] Price: {price} | Status: {status_val}")
            else:
                batch_updates.append({"range": track_cell, "values": [["0"]]})
                log(f"❌ HTTP {response.status_code} for ID {prop_id}")

        except Exception as e:
            batch_updates.append({"range": track_cell, "values": [["0"]]})
            log(f"⚠️ Error ID {prop_id}: {e}")

        # Flush in batches to respect Sheets API quota
        if len(batch_updates) >= 100:
            sheet.batch_update(batch_updates)
            batch_updates.clear()
            time.sleep(3)

    if batch_updates:
        sheet.batch_update(batch_updates)

    log(f"✅ Finished sheet: {sheet_name}")


def run_aspc(bedrooms, log=print, should_stop=None):
    """Entry point used by app.py. `bedrooms` is a list like ['1','2']."""
    workbook = connect_workbook()

    for bed in bedrooms:
        if should_stop and should_stop():
            break
        sheet_name = f"bed_{bed}"
        try:
            process_sheet(workbook, sheet_name, log, should_stop)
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
    run_aspc(bedrooms)
