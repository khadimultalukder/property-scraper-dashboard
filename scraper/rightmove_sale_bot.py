"""
Rightmove Sale Automation Bot

For each for-sale property found via rightmove.co.uk's listing-search API it:
  - uploads listing photos to a per-property Google Drive folder,
  - captures the listing status (Available / Under offer / etc.), the
    "Added on" / "Reduced on" dates, and a full-page screenshot,
  - uploads any floorplan images,
  - appends one full row per property to the shared Sale Google Sheet
    (the same sheet the "Status Check" → Sale tab reads from).

Registered as a scraper — see app.py SCRAPER_OPTIONS.
Entry point used by app.py:  scraper.rightmove_sale_bot.run(bedrooms, log, should_stop)

Converted from the standalone script pasted in chat ("this is sales rightmove script"),
a sibling of scraper/rightmove_rent_bot.py with channel=BUY/transactionType=BUY
instead of RENT/LETTING and pointed at the Sale spreadsheet:
  - input() replaced with the `bedrooms` argument passed in from the UI
  - print() replaced with log() so output streams to the dashboard's live log
  - should_stop() checks added so the Stop button can halt a run early
  - credential path now points at config/service_account.json (shared with
    the rest of the app) instead of SheetAPI/sheet.json + SheetAPI/service_account.json

Skipping already-scraped properties:
  Same approach as scraper/aspc_automation_bot.py — before crawling, every
  Property_link already recorded across ALL bed_* worksheets in the sheet is
  read (load_all_processed_links) and used as the skip list. The sheet is
  the sole source of truth, no local dedup file.

Note: a listing's *actual* bedroom count (from Rightmove) decides which
bed_N worksheet it's written to, not the bedroom count you searched with —
Rightmove's "max bedrooms" filter can return properties with fewer bedrooms
than requested. This matches the original script's behavior.
"""

import uuid
import os
import time
import re
import mimetypes
from datetime import datetime, timedelta

import requests
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError
from google.oauth2 import service_account
from playwright.sync_api import sync_playwright

# ==============================
# CONFIGURATION
# ==============================
# This file lives in scraper/, so the project root is one directory up.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Same spreadsheet the "Status Check" → Sale tab uses.
SPREADSHEET_ID = "18OxmOm3jVjnYLZ7O4DDiWaXXwqbp3jbDeFZbleZSwMA"

# Same service account file used elsewhere in the app (config/) — it already
# carries the Drive scope, so it's reused for both Sheets and Drive access.
SERVICE_ACCOUNT_FILE       = os.path.join(PROJECT_ROOT, "config", "service_account.json")
SERVICE_ACCOUNT_FILE_DRIVE = SERVICE_ACCOUNT_FILE
SCOPES_DRIVE = ["https://www.googleapis.com/auth/drive"]
MAIN_FOLDER_ID = "1ler_34gf8wIxh5wUK_4FHysf6BOQrTbo"

# Working folders for downloads / screenshots / temp files.
RUNTIME_DIR    = os.path.join(PROJECT_ROOT, "scraper", "_runtime", "rightmove_sale_bot")
DOWNLOAD_DIR   = os.path.join(RUNTIME_DIR, "downloads")
SCREENSHOT_DIR = os.path.join(RUNTIME_DIR, "screenshots")
TEMP_DIR       = os.path.join(RUNTIME_DIR, "temp")

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
os.makedirs(SCREENSHOT_DIR, exist_ok=True)
os.makedirs(TEMP_DIR, exist_ok=True)

BASE_URL    = "https://www.rightmove.co.uk/api/property-search/listing/search"
LOCATION    = "Aberdeenshire"
LOCATION_ID = "REGION^61335"
MAX_INDEX   = 24000  # safety cap on API pagination (24 results/page)

SHEET_HEADERS = [
    "Property_link", "Price", "Number_of_Bedrooms", "Number_of_Bathrooms",
    "Size", "Type_Of_Property", "Added Date", "Reduced Date",
    "Address", "Postcode", "Report", "Status", "Tracking",
]


# ==============================
# SMALL HELPERS
# ==============================
def extract_bucket_id(img_url: str) -> str:
    """Extract Rightmove image bucket id (e.g. 631ec24dd)."""
    m = re.search(r"/property-photo/([^/]+)/", img_url)
    return m.group(1) if m else "unknown"


def sanitize_folder_name(name):
    if not name:
        return "Unknown_Address"
    name = name.strip()
    name = re.sub(r"[\\/:*?\"<>|',]", "_", name)
    name = re.sub(r"\s+", " ", name)
    return name


def format_date_string(date_str):
    if not date_str or not str(date_str).strip():
        return ""
    date_str = str(date_str).strip()
    try:
        date_obj = datetime.strptime(date_str, "%d/%m/%Y")
        return date_obj.strftime("%d/%m/%Y")
    except ValueError:
        try:
            excel_base = datetime(1899, 12, 30)
            converted = excel_base + timedelta(days=int(float(date_str)))
            return converted.strftime("%d/%m/%Y")
        except Exception:
            return date_str


def extract_postcode_from_address(address: str) -> str:
    if not address:
        return ""
    address = address.upper()
    pattern = re.compile(r"\b([A-Z]{1,2}\d{1,2}[A-Z]?\s?\d?[A-Z]{0,2})\b")
    matches = pattern.findall(address)
    if not matches:
        return ""
    postcode = matches[-1].strip()
    if len(postcode) > 4 and " " not in postcode and not postcode[-3:].isalpha():
        postcode = postcode[:-3] + " " + postcode[-3:]
    return postcode.strip()


# ==============================
# GOOGLE SHEETS
# ==============================
def get_gspread_client():
    scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
    creds = ServiceAccountCredentials.from_json_keyfile_name(SERVICE_ACCOUNT_FILE, scope)
    return gspread.authorize(creds)


def get_or_create_worksheet(client, worksheet_name):
    sheet = client.open_by_url(f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}")
    try:
        return sheet.worksheet(worksheet_name)
    except gspread.exceptions.WorksheetNotFound:
        return sheet.add_worksheet(title=worksheet_name, rows="1000", cols="20")


def load_all_processed_links(log):
    """
    Load Property_link from ALL worksheets that start with 'bed_' — the
    sheet is the sole source of truth for "already scraped", same approach
    as scraper/aspc_automation_bot.py.
    """
    try:
        client = get_gspread_client()
        sheet = client.open_by_url(f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}")

        processed = set()
        for worksheet in sheet.worksheets():
            title = worksheet.title.strip().lower()
            if not title.startswith("bed_"):
                continue

            rows = worksheet.get_all_values()
            if not rows or len(rows) < 2:
                continue

            header = rows[0]
            if "Property_link" not in header:
                continue

            link_col = header.index("Property_link")
            for row in rows[1:]:
                if len(row) > link_col:
                    url = row[link_col].strip()
                    if url:
                        processed.add(url)

        log(f"📄 Loaded {len(processed)} globally processed links (all bed sheets)")
        return processed

    except Exception as e:
        log(f"❌ Failed to load processed links from sheets: {e}")
        return set()


def append_row_to_sheet(worksheet_name, row_data, log):
    client = get_gspread_client()
    worksheet = get_or_create_worksheet(client, worksheet_name)

    existing_values = worksheet.get_all_values()
    if not existing_values or not existing_values[0] or not existing_values[0][0].strip().lower().startswith("timestamp"):
        worksheet.insert_row(["Timestamp"] + SHEET_HEADERS, 1)

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    values = [timestamp] + [row_data.get(k, "") for k in SHEET_HEADERS]
    worksheet.append_row(values, value_input_option="USER_ENTERED")
    log(f"✅ Sheet updated: {row_data.get('Address')}")


def append_to_dynamic_bed_sheet(base_worksheet_name, row_data, log):
    """Write to the bed_N sheet matching the property's ACTUAL bedroom
    count (Rightmove's maxBedrooms filter can return smaller properties
    than the searched count), falling back to the searched sheet on error."""
    bed_count = str(row_data.get("Number_of_Bedrooms") or "").strip()
    if not bed_count.isdigit() or int(bed_count) == 0:
        bed_count = "1"
    target_sheet = f"bed_{bed_count}"
    try:
        log(f"🧩 Target sheet selected: {target_sheet}")
        append_row_to_sheet(target_sheet, row_data, log)
    except Exception as e:
        log(f"⚠️ Error appending to {target_sheet}: {e}")
        log(f"➡️ Falling back to default sheet: {base_worksheet_name}")
        append_row_to_sheet(base_worksheet_name, row_data, log)


# ==============================
# GOOGLE DRIVE
# ==============================
def get_drive_service():
    creds = service_account.Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE_DRIVE, scopes=SCOPES_DRIVE
    )
    return build("drive", "v3", credentials=creds)


def list_drive_filenames(service, folder_id):
    existing = set()
    page_token = None
    while True:
        response = service.files().list(
            q=f"'{folder_id}' in parents and trashed=false",
            fields="nextPageToken, files(name)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
            pageToken=page_token,
        ).execute()
        for f in response.get("files", []):
            existing.add(f["name"])
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return existing


def get_or_create_subfolder(service, parent_folder_id, subfolder_name, log):
    query = (
        f"'{parent_folder_id}' in parents and "
        f"name='{subfolder_name}' and "
        "mimeType='application/vnd.google-apps.folder' and trashed=false"
    )
    response = service.files().list(
        q=query, spaces='drive', fields="files(id)",
        supportsAllDrives=True, includeItemsFromAllDrives=True
    ).execute()
    items = response.get('files', [])
    if items:
        return items[0]['id']
    folder_metadata = {
        'name': subfolder_name,
        'mimeType': 'application/vnd.google-apps.folder',
        'parents': [parent_folder_id]
    }
    folder = service.files().create(
        body=folder_metadata, fields='id', supportsAllDrives=True
    ).execute()
    log(f"📂 New folder created: {subfolder_name}")
    return folder['id']


def upload_file_to_folder(service, folder_id, file_path, existing_files, log, index=None, total=None):
    file_name = os.path.basename(file_path)
    if file_name in existing_files:
        log(f"⏭️ Already exists on Drive, skipping: {file_name}")
        return False

    mime_type = mimetypes.guess_type(file_path)[0] or 'application/octet-stream'
    file_metadata = {'name': file_name, 'parents': [folder_id]}
    media = MediaFileUpload(file_path, mimetype=mime_type, resumable=False)

    for attempt in range(3):
        try:
            service.files().create(
                body=file_metadata,
                media_body=media,
                fields='id',
                supportsAllDrives=True
            ).execute()
            time.sleep(0.3)
            if index and total:
                log(f"☁️ [{index}/{total}] Uploaded {file_name}")
            else:
                log(f"☁️ Uploaded {file_name}")
            return True
        except HttpError as e:
            if e.resp.status in [400, 403, 429, 500, 503]:
                wait_time = 2 ** attempt
                log(f"⚠️ Upload failed ({e.resp.status}) — retrying in {wait_time}s...")
                time.sleep(wait_time)
            else:
                log(f"❌ Fatal upload error ({file_name}): {e}")
                return False
        except Exception as e:
            log(f"⚠️ Unexpected upload error ({file_name}): {e}")
            time.sleep(1)

    log(f"🚫 Skipped after 3 failed attempts: {file_name}")
    return False


# ==============================
# LISTING SEARCH (rightmove API)
# ==============================
def fetch_listing_links(bedroom, processed_links, log, should_stop):
    headers = {
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0",
        "Referer": f"https://www.rightmove.co.uk/property-for-sale/find.html?locationIdentifier={LOCATION_ID}&searchLocation={LOCATION}",
        "x-rightmove-request-id": str(uuid.uuid4()),
    }

    links = []
    index = 0
    seen_ids = set()

    while True:
        if should_stop and should_stop():
            return links
        if index > MAX_INDEX:
            log(f"🛑 Reached MAX_INDEX = {MAX_INDEX}. Stopping API requests.")
            break

        params = {
            "locationIdentifier": LOCATION_ID,
            "searchLocation": LOCATION,
            "radius": "0.0",
            "sortType": "2",
            "index": index,
            "includeSSTC": "true",
            "useLocationIdentifier": "true",
            "channel": "BUY",
            "transactionType": "BUY",
            "maxBedrooms": bedroom,
        }
        log(f"📡 Fetching index {index} for {bedroom}-bedroom...")
        resp = requests.get(BASE_URL, headers=headers, params=params)
        if resp.status_code != 200:
            break
        data = resp.json()
        props = data.get("properties", [])
        if not props:
            break

        for p in props:
            prop_id = p.get("id")
            if prop_id in seen_ids:
                continue
            seen_ids.add(prop_id)
            prop_link = f"https://www.rightmove.co.uk/properties/{p.get('id')}"
            if prop_link in processed_links:
                continue

            images = [f"https://media.rightmove.co.uk/{i.get('url')}" for i in p.get("images", [])]
            address = p.get("displayAddress")
            postcode = extract_postcode_from_address(address)
            links.append({
                "Property_link": prop_link,
                "Price": p.get("price", {}).get("amount"),
                "Number_of_Bedrooms": p.get("bedrooms"),
                "Number_of_Bathrooms": p.get("bathrooms"),
                "Size": p.get("displaySize"),
                "Type_Of_Property": p.get("propertySubType"),
                "Added Date": "",
                "Reduced Date": "",
                "Address": address,
                "Postcode": postcode,
                "Images": images,
                "Prop_ID": p.get("id"),
                "Report": "",
                "Status": "",
            })
        index += 24
        time.sleep(0.2)

    log(f"🏠 Total properties fetched for {bedroom}-bedroom: {len(links)}")
    return links


# ==============================
# PER-PROPERTY PROCESSING
# ==============================
def process_property(service, link, base_worksheet_name, processed_links, log):
    start_time = time.time()

    folder_name = f"{sanitize_folder_name(link['Address'])} - {link['Prop_ID']}"
    folder_id = get_or_create_subfolder(service, MAIN_FOLDER_ID, folder_name, log)
    link["Report"] = f"https://drive.google.com/drive/folders/{folder_id}"

    total_images = len(link["Images"])
    existing_files = list_drive_filenames(service, folder_id)
    for i, img_url in enumerate(link["Images"], start=1):
        bucket_id = extract_bucket_id(img_url)
        img_name = f"{link['Prop_ID']}_img_{bucket_id}.jpg"
        img_path = os.path.join(TEMP_DIR, img_name)
        r = requests.get(img_url, stream=True)
        if r.status_code == 200:
            with open(img_path, "wb") as f:
                for chunk in r.iter_content(1024):
                    f.write(chunk)
            upload_file_to_folder(service, folder_id, img_path, existing_files, log, i, total_images)
            os.remove(img_path)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1920, "height": 1080})
        page = context.new_page()
        page.goto(link["Property_link"], wait_until="load", timeout=120000)

        try:
            page.wait_for_selector("//button[@id='onetrust-accept-btn-handler']", timeout=50000)
            page.locator("//button[@id='onetrust-accept-btn-handler']").click()
            time.sleep(3)
            log("🍪 Cookies accepted")
        except Exception:
            log("⚠️ No cookie banner")

        try:
            status_el = page.locator("//span[@class='ksc_lozenge berry _2WqVSGdiq2H4orAZsyHHgz']")
            link["Status"] = status_el.inner_text().strip() if status_el.is_visible() else "Available"
        except Exception:
            link["Status"] = "Available"

        try:
            reduced_el = page.locator("//div[contains(text(),'Reduced on')]")
            link["Reduced Date"] = reduced_el.inner_text().replace("Reduced on", "").strip() if reduced_el.is_visible() else ""
        except Exception:
            link["Reduced Date"] = ""

        try:
            added_el = page.locator("//div[contains(text(),'Added on')]")
            link["Added Date"] = added_el.inner_text().replace("Added on", "").strip() if added_el.is_visible() else ""
        except Exception:
            link["Added Date"] = ""

        log("📸 Capturing screenshot...")
        screenshot_path = os.path.join(SCREENSHOT_DIR, f"{link['Prop_ID']}_screenshot.png")
        page.screenshot(path=screenshot_path, full_page=True)
        upload_file_to_folder(service, folder_id, screenshot_path, existing_files, log)
        os.remove(screenshot_path)

        floor_link = f"{link['Property_link']}#/floorplan"
        page.goto(floor_link, wait_until="load", timeout=120000)
        time.sleep(5)
        img_elements = page.locator("//div[@data-testid='floorplan-page']/div[2]/div[2]//img").all()
        total_floors = len(img_elements)
        if not img_elements:
            log("⚠️ No floorplan images found.")
        else:
            for i, img_el in enumerate(img_elements, start=1):
                try:
                    img_url = img_el.get_attribute("src")
                    if not img_url:
                        continue
                    img_name = f"{link['Prop_ID']}_floorplan_{i}.jpg"
                    img_path = os.path.join(TEMP_DIR, img_name)
                    r = requests.get(img_url, stream=True)
                    if r.status_code == 200:
                        with open(img_path, "wb") as f:
                            for chunk in r.iter_content(1024):
                                f.write(chunk)
                        upload_file_to_folder(service, folder_id, img_path, existing_files, log, i, total_floors)
                        os.remove(img_path)
                except Exception as e:
                    log(f"⚠️ Error saving floorplan {i}: {e}")

        browser.close()

        # Prevent duplicates within the same run
        processed_links.add(link["Property_link"])
        append_to_dynamic_bed_sheet(base_worksheet_name, link, log)

    elapsed = round(time.time() - start_time, 1)
    log(f"✅ Done {link['Prop_ID']} in {elapsed}s")


# ==============================
# PER-BEDROOM PROCESSING
# ==============================
def process_bedroom(bedroom, log, should_stop):
    worksheet_name = f"bed_{bedroom}"
    processed_links = load_all_processed_links(log)

    log(f"=============================")
    log(f"⏭️ Skipping {len(processed_links)} already-scraped properties")
    log(f"🏠 Starting crawl for {bedroom}-bedroom properties")
    log(f"📊 Target worksheet: {worksheet_name}")
    log(f"=============================")

    links = fetch_listing_links(bedroom, processed_links, log, should_stop)
    if should_stop and should_stop():
        log(f"🛑 Stopped by user — halting {worksheet_name}")
        return

    service = get_drive_service()
    for idx, link in enumerate(links, start=1):
        if should_stop and should_stop():
            log(f"🛑 Stopped by user — halting {worksheet_name}")
            break
        if link["Property_link"] in processed_links:
            continue
        log(f"\n➡️ [{idx}/{len(links)}] Processing: {link['Property_link']}")
        try:
            process_property(service, link, worksheet_name, processed_links, log)
        except Exception as e:
            log(f"❌ Unexpected error processing {link['Property_link']}: {e}")


# ==============================
# ENTRY POINT
# ==============================
def run(bedrooms, log=print, should_stop=None):
    """
    Entry point called by app.py's /run-scraper route.
    bedrooms: list like ['1', '2'].
    """
    for bedroom in bedrooms:
        if should_stop and should_stop():
            break
        try:
            process_bedroom(int(bedroom), log, should_stop)
        except Exception as e:
            log(f"⚠️ Skipping bed_{bedroom}: {e}")

    if should_stop and should_stop():
        log("🛑 Stopped by user.")
    else:
        log(f"🎉 DONE — Rightmove Sale Bot finished all bedrooms!")
