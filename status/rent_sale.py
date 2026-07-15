"""
Rent / Sale Status Checker — Playwright-based (Rightmove-style pages).

Used by app.py (web UI):   status.rent_sale.run_scraper(sheet_type, bedrooms, log, should_stop)
"""

import asyncio
import os
import random

import gspread
from oauth2client.service_account import ServiceAccountCredentials
from gspread.utils import rowcol_to_a1
from playwright.async_api import async_playwright

# ==============================
# CONFIGURATION
# ==============================
SHEET_URLS = {
    "rent": "https://docs.google.com/spreadsheets/d/1jKUjqAU4WD0k1l2j22Yqg1fzM5K0dnpscYnsuv6sO2M/edit",
    "sale": "https://docs.google.com/spreadsheets/d/18OxmOm3jVjnYLZ7O4DDiWaXXwqbp3jbDeFZbleZSwMA/edit",
}

# This file lives in status/, so the project root is one directory up,
# and credentials live in <project root>/config/.
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOOGLE_CREDENTIAL_FILE = os.path.join(BASE_DIR, "config", "service_account.json")

COLUMN_NAME_URL      = "Property_link"
COLUMN_NAME_PRICE    = "Price"
COLUMN_NAME_STATUS   = "Status"
COLUMN_NAME_TRACKING = "Tracking"


# ==============================
# GOOGLE SHEET HELPERS
# ==============================
def connect_sheet(sheet_url, sheet_name):
    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = ServiceAccountCredentials.from_json_keyfile_name(GOOGLE_CREDENTIAL_FILE, scope)
    client = gspread.authorize(creds)
    return client.open_by_url(sheet_url).worksheet(sheet_name)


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


def clear_tracking_column(sheet, tracking_col_index, log):
    all_vals = sheet.get_all_values()
    total_rows = len(all_vals)
    if total_rows > 1:
        clear_range = (
            f"{rowcol_to_a1(2, tracking_col_index)}:"
            f"{rowcol_to_a1(total_rows, tracking_col_index)}"
        )
        sheet.batch_clear([clear_range])
        log(f"🧹 Cleared Tracking column ({sheet.title})")
    else:
        log(f"ℹ️ No rows to clear in {sheet.title}.")


# ==============================
# PLAYWRIGHT SCRAPER
# ==============================
async def scrape_property(context, row_index, link, old_price, old_status, idx, total, log):
    page = await context.new_page()
    result = {"Price": old_price, "Status": old_status, "Success": False}

    try:
        log(f"[{idx}/{total}] Opening: {link}")

        try:
            await page.goto(link, timeout=60000, wait_until="domcontentloaded")
        except Exception:
            log(f"⚠️ Timeout on first attempt, retrying in 5s...")
            await asyncio.sleep(5)
            await page.goto(link, timeout=90000, wait_until="domcontentloaded")

        await page.wait_for_timeout(random.randint(1500, 2500))

        # --- Extract Price ---
        try:
            price_el = page.locator(
                "//div[@data-monitor-testid='primaryPrice']//span[contains(.,'£')]"
            )
            if await price_el.is_visible():
                result["Price"] = (await price_el.inner_text()).strip()
        except:
            pass

        # --- Extract Listing Status (always check, fill if found) ---
        try:
            status_el = page.locator("//div[@style='padding-bottom:0px']/span[1]")
            if await status_el.is_visible():
                result["Status"] = (await status_el.inner_text()).strip()
        except:
            pass

        log(f"✅ [Row-{row_index}] Price: {result['Price']} | Status: {result['Status']}")
        result["Success"] = True

    except Exception as e:
        log(f"❌ Error scraping {link}: {e}")
    finally:
        await page.close()

    return row_index, result


async def process_sheet(sheet_url, sheet_name, context, log, should_stop=None):
    sheet = connect_sheet(sheet_url, sheet_name)
    log(f"📘 Processing sheet: {sheet_name}")

    url_col_index      = get_col_index(sheet, COLUMN_NAME_URL)
    price_col_index    = get_col_index(sheet, COLUMN_NAME_PRICE,    create_if_missing=True)
    status_col_index   = get_col_index(sheet, COLUMN_NAME_STATUS,   create_if_missing=True)
    tracking_col_index = get_col_index(sheet, COLUMN_NAME_TRACKING, create_if_missing=True)

    clear_tracking_column(sheet, tracking_col_index, log)

    links = get_links(sheet, url_col_index)
    total_urls = len(links)
    log(f"🔗 Found {total_urls} property link(s) in {sheet_name}")

    sem = asyncio.Semaphore(3)

    async def bound_scrape(row_index, link, old_price, old_status, idx, total):
        async with sem:
            return await scrape_property(context, row_index, link, old_price, old_status, idx, total, log)

    tasks = []
    for idx, (row_index, link, row) in enumerate(links, start=1):
        old_price  = row[price_col_index - 1]  if len(row) >= price_col_index  else ""
        old_status = row[status_col_index - 1] if len(row) >= status_col_index else ""
        tasks.append(bound_scrape(row_index, link, old_price, old_status, idx, total_urls))

    for batch_start in range(0, len(tasks), 3):
        if should_stop and should_stop():
            log(f"🛑 Stopped by user — halting {sheet_name}")
            break
        batch = tasks[batch_start: batch_start + 3]
        results = await asyncio.gather(*batch)

        updates = []
        for row_index, result in results:
            updates.extend([
                {"range": rowcol_to_a1(row_index, price_col_index),    "values": [[result["Price"]]]},
                {"range": rowcol_to_a1(row_index, status_col_index),   "values": [[result["Status"]]]},
                {"range": rowcol_to_a1(row_index, tracking_col_index), "values": [["1" if result["Success"] else ""]]},
            ])

        sheet.batch_update(updates)
        log(f"✅ Updated rows {batch_start + 1}–{batch_start + len(batch)} in {sheet_name}")
        await asyncio.sleep(1.5)


async def run_scraper(sheet_type, bedrooms, log, should_stop=None):
    """Entry point used by app.py. `bedrooms` is a list like ['1','2']."""
    sheet_url = SHEET_URLS[sheet_type]
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context()

        for b in bedrooms:
            if should_stop and should_stop():
                break
            sheet_name = f"bed_{b}"
            try:
                await process_sheet(sheet_url, sheet_name, context, log, should_stop)
            except Exception as e:
                log(f"⚠️ Skipping {sheet_name}: {e}")

        await browser.close()
    if should_stop and should_stop():
        log("🛑 Stopped by user.")
    else:
        log("🎉 DONE — All sheets processed successfully!")
