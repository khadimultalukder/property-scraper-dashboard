"""
ASPC Home Report Automation Bot

For each property found via api.aspc.co.uk it:
  - pulls EPC / council tax / floorplans / coordinates / solicitor info,
  - uploads listing photos + floorplans to a per-property Google Drive folder,
  - takes a full-page screenshot of the listing and uploads it,
  - logs into aspc.co.uk, downloads every Home Report PDF, uploads it,
    and (for the "single survey" PDF) extracts seller/surveyor/valuation
    details straight out of the PDF text,
  - appends one full row per property to the ASPC Google Sheet.

Registered as a scraper — see app.py SCRAPER_OPTIONS.
Entry point used by app.py:  scraper.aspc_automation_bot.run(bedrooms, log, should_stop)

Converted from the standalone script 1784118209456_aspc_automation_bot.py:
  - input() replaced with the `bedrooms` argument passed in from the UI
  - print() replaced with log() so output streams to the dashboard's live log
  - should_stop() checks added so the Stop button can halt a run early
  - credential path now points at config/service_account.json (shared with
    the rest of the app) instead of SheetAPI/sheet.json + SheetAPI/service_account.json
  - aspc.co.uk login (email/password) is no longer hardcoded — it's read from
    config/aspc_credentials.json (gitignored, see config/README.md), or from
    the ASPC_LOGIN_EMAIL / ASPC_LOGIN_PASSWORD environment variables if set

Skipping already-scraped properties:
  For each bedroom worksheet, the Property_link column already written to
  the Google Sheet is read FIRST (get_existing_sheet_links) and used as the
  skip list — the sheet is the sole source of truth, there's no separate
  local dedup file to keep in sync. Manually deleting a row from the sheet
  makes that property eligible to be re-scraped on the next run.
"""

import json
import os
import time
import re
import shutil
import mimetypes
from datetime import datetime, timedelta

import requests
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError
from google.oauth2 import service_account
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from playwright.sync_api import sync_playwright
import pdfplumber

# ==============================
# CONFIGURATION
# ==============================
# This file lives in scraper/, so the project root is one directory up.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SPREADSHEET_ID = "1dgpkcgbZS9L8QJKZ987Nnjn1ZDtMWTrqltfpuHjG1bA"

# Same service account file used elsewhere in the app (config/) — it already
# carries the Drive scope, so it's reused for both Sheets and Drive access.
SERVICE_ACCOUNT_FILE       = os.path.join(PROJECT_ROOT, "config", "service_account.json")
SERVICE_ACCOUNT_FILE_DRIVE = SERVICE_ACCOUNT_FILE
SCOPES_DRIVE = ["https://www.googleapis.com/auth/drive"]
MAIN_FOLDER_ID = "0AENydwQTDa9oUk9PVA"

# Working folders for downloads / screenshots / temp files.
# Kept under scraper/_runtime/ to keep them out of the way of everything else.
RUNTIME_DIR    = os.path.join(PROJECT_ROOT, "scraper", "_runtime", "aspc_automation_bot")
DOWNLOAD_DIR   = os.path.join(RUNTIME_DIR, "downloads")
SCREENSHOT_DIR = os.path.join(RUNTIME_DIR, "screenshots")
TEMP_DIR       = os.path.join(RUNTIME_DIR, "temp")

os.makedirs(DOWNLOAD_DIR, exist_ok=True)
os.makedirs(SCREENSHOT_DIR, exist_ok=True)
os.makedirs(TEMP_DIR, exist_ok=True)

MAX_PAGES = 1000
API_BASE_URL = "https://api.aspc.co.uk/Property/GetProperties"
API_HEADERS = {
    "sec-ch-ua-platform": '"Windows"',
    "Referer": "https://www.aspc.co.uk/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
    ),
}

START_URL = "https://www.aspc.co.uk/"
ASPC_CREDENTIALS_FILE = os.path.join(PROJECT_ROOT, "config", "aspc_credentials.json")


def get_login_credentials(log=print):
    """
    aspc.co.uk login, read from (in priority order):
      1. ASPC_LOGIN_EMAIL / ASPC_LOGIN_PASSWORD environment variables
      2. config/aspc_credentials.json (gitignored — see config/README.md)
    Never hardcoded in source so this file is safe to commit / push to GitHub.
    """
    email = os.environ.get("ASPC_LOGIN_EMAIL", "").strip()
    password = os.environ.get("ASPC_LOGIN_PASSWORD", "").strip()
    if email and password:
        return email, password

    if os.path.exists(ASPC_CREDENTIALS_FILE):
        try:
            with open(ASPC_CREDENTIALS_FILE, encoding="utf-8") as f:
                data = json.load(f)
            email = str(data.get("email", "")).strip()
            password = str(data.get("password", "")).strip()
            if email and password:
                return email, password
        except Exception as e:
            log(f"⚠️ Could not read {ASPC_CREDENTIALS_FILE}: {e}")

    log(
        "⚠️ No aspc.co.uk login found — set ASPC_LOGIN_EMAIL/ASPC_LOGIN_PASSWORD "
        "env vars or create config/aspc_credentials.json (see config/README.md). "
        "Continuing without login; Home Report downloads will likely fail."
    )
    return "", ""

EPC_MAP = {str(i): c for i, c in enumerate("ABCDEFGHIJKL", 1)}
EPC_MAP.update({c: c for c in "ABCDEFGHIJKL"})
EPC_MAP.update({c.lower(): c for c in "ABCDEFGHIJKL"})

SHEET_HEADERS = [
    "Property_link", "Valuation", "Price", "Date of Survey", "Number_of_Bedrooms", "Number_of_Bathrooms",
    "Size", "EPC", "Type_Of_Property", "Council_Tax",
    "Address", "Postcode", "Report", "Seller name", "Seller address", "Surveyor name", "Status", "Tracking",
    "Structural movement", "Dampness_rot_infestation", "Company_Name", "Company_Email", "Company_Phone",
    "Latitude", "Longitude",
]


# ==============================
# SMALL HELPERS
# ==============================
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


def clean_extracted_value(value: str) -> str:
    if not value:
        return ""
    value = re.sub(r',\s*,+', ', ', value)
    value = re.sub(r'\s+,', ',', value)
    value = re.sub(r',\s+', ', ', value)
    value = re.sub(r'\s{2,}', ' ', value)
    value = value.strip(' ,\n\t')
    return value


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


def get_existing_sheet_links(worksheet_name, log):
    """
    Read the Property_link column already written to this worksheet and
    return it as a set — the "already scraped" skip list. The sheet is the
    sole source of truth: no separate local file to lose or fall out of
    sync, and if a row is ever deleted from the sheet it'll simply get
    re-scraped next run.
    """
    try:
        client = get_gspread_client()
        worksheet = get_or_create_worksheet(client, worksheet_name)
        all_vals = worksheet.get_all_values()
    except Exception as e:
        log(f"⚠️ Could not read existing links from sheet: {e}")
        return set()

    if not all_vals:
        return set()

    header = all_vals[0]
    try:
        link_col = header.index("Property_link")
    except ValueError:
        return set()

    links = {
        row[link_col].strip()
        for row in all_vals[1:]
        if len(row) > link_col and row[link_col].strip()
    }
    log(f"📄 Found {len(links)} already-scraped link(s) already in the sheet.")
    return links


def append_row_to_sheet(worksheet_name, row_data, log):
    client = get_gspread_client()
    worksheet = get_or_create_worksheet(client, worksheet_name)

    existing_values = worksheet.get_all_values()
    if not existing_values or not existing_values[0][0].strip().lower().startswith("timestamp"):
        worksheet.insert_row(["Timestamp"] + SHEET_HEADERS, 1)

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if "Date of Survey" in row_data:
        row_data["Date of Survey"] = format_date_string(row_data["Date of Survey"])

    values = [timestamp] + [row_data.get(k, "") for k in SHEET_HEADERS]
    worksheet.append_row(values, value_input_option="USER_ENTERED")
    log(f"✅ Sheet updated: {row_data.get('Address')}")


# ==============================
# GOOGLE DRIVE
# ==============================
def get_drive_service():
    creds = service_account.Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE_DRIVE, scopes=SCOPES_DRIVE
    )
    return build("drive", "v3", credentials=creds)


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
        log(f"📁 Existing folder found: {subfolder_name}")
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


def file_exists_in_folder(service, folder_id, file_name):
    query = (
        f"'{folder_id}' in parents and "
        f"name='{file_name}' and "
        "trashed=false"
    )
    response = service.files().list(
        q=query,
        spaces='drive',
        fields="files(id)",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True
    ).execute()
    return len(response.get("files", [])) > 0


def upload_file_to_folder(service, folder_id, file_path, log, index=None, total=None, max_retries=5):
    file_name = os.path.basename(file_path)

    if file_exists_in_folder(service, folder_id, file_name):
        log(f"⏭ Skipped (already exists): {file_name}")
        return True

    mime_type = mimetypes.guess_type(file_path)[0] or 'application/octet-stream'
    file_metadata = {'name': file_name, 'parents': [folder_id]}
    media = MediaFileUpload(file_path, mimetype=mime_type, resumable=True)

    for attempt in range(1, max_retries + 1):
        try:
            service.files().create(
                body=file_metadata,
                media_body=media,
                fields='id',
                supportsAllDrives=True
            ).execute()
            if index and total:
                log(f"☁️ [{index}/{total}] Uploaded {file_name}")
            else:
                log(f"☁️ Uploaded {file_name}")
            return True
        except HttpError as e:
            if e.resp.status in [500, 502, 503, 504]:
                wait_time = 2 ** attempt
                log(f"⚠️ Google Drive 500 error while uploading {file_name}. Retrying in {wait_time}s (attempt {attempt}/{max_retries})...")
                time.sleep(wait_time)
            else:
                log(f"❌ Failed to upload {file_name}: {e}")
                return False
        except Exception as ex:
            log(f"❌ Unexpected upload error for {file_name}: {ex}")
            return False

    log(f"❌ Max retries reached for {file_name}. Skipping upload.")
    return False


# ==============================
# PDF EXTRACTION
# ==============================
def extract_survey_details(pdf_path):
    text = ""
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            page_text = page.extract_text()
            if page_text:
                text += page_text + "\n"

    def clean_multiline(value):
        if not value:
            return ""
        return ", ".join([line.strip() for line in value.strip().split("\n") if line.strip()])

    # --- Seller Address (Customer or Selling address) ---
    customer_address_match = re.search(
        r'Customer address\s+([\s\S]+?)(?:\n\s*Report author|\n\s*Prepared by|\n\s*Customer|\n\s*Date|$)',
        text, re.IGNORECASE
    )
    selling_address_match = re.search(
        r'Selling address\s+([\s\S]+?)(?:\n\s*Report author|\n\s*Prepared by|\n\s*Customer|\n\s*Date|$)',
        text, re.IGNORECASE
    )
    seller_address = clean_multiline(
        customer_address_match.group(1) if customer_address_match else
        (selling_address_match.group(1) if selling_address_match else "")
    )
    seller_address = re.sub(r',?\s*Prepared by.*', '', seller_address, flags=re.IGNORECASE).strip()

    # --- Seller Name ---
    customer_match = re.search(r'Customer\s+([^\n]+)', text, re.IGNORECASE)
    customer_match_alt = re.search(r'Customer Name\s+([^\n]+)', text, re.IGNORECASE)
    name_only_match = re.search(r'^\s*name\s+([^\n]+)', text, re.IGNORECASE | re.MULTILINE)

    seller_name = ""
    if customer_match:
        seller_name = customer_match.group(1).strip()
    elif customer_match_alt:
        seller_name = customer_match_alt.group(1).strip()
    elif name_only_match:
        seller_name = name_only_match.group(1).strip()
    seller_name = re.sub(r'^\s*name\s+', '', seller_name, flags=re.IGNORECASE).strip()

    # --- Surveyor Name (Report author or Prepared by) ---
    report_author_match = re.search(r'Report author\s*:?\s*([^\n]+)', text, re.IGNORECASE)
    report_author_next_line_match = re.search(r'Report author\s*:?\s*\n\s*([^\n]+)', text, re.IGNORECASE)
    prepared_by_match = re.search(r'Prepared by\s*:?\s*([^\n]+)', text, re.IGNORECASE)
    surveyor_match_alt = re.search(r"Surveyor's name.*?\n([\s\S]+?)(?:\n\n|Date|$)", text, re.IGNORECASE)

    surveyor_name = ""
    if report_author_match:
        surveyor_name = clean_multiline(report_author_match.group(1))
    elif report_author_next_line_match:
        surveyor_name = clean_multiline(report_author_next_line_match.group(1))
    elif prepared_by_match:
        surveyor_name = clean_multiline(prepared_by_match.group(1))
    elif surveyor_match_alt:
        surveyor_name = clean_multiline(surveyor_match_alt.group(1))

    # --- Date of Survey ---
    date_match = re.search(r'Date of (?:Inspection|inspection|Survey)\s+([^\n]+)', text, re.IGNORECASE)
    date_of_survey = ""
    if date_match:
        date_raw = date_match.group(1).strip()
        date_raw = re.sub(r'(\d+)(st|nd|rd|th)', r'\1', date_raw)
        try:
            date_obj = datetime.strptime(date_raw, "%d %B %Y")
            date_of_survey = date_obj.strftime("%d/%m/%Y")
        except Exception:
            try:
                date_obj = datetime.strptime(date_raw, "%d/%m/%Y")
                date_of_survey = date_obj.strftime("%d/%m/%Y")
            except Exception:
                date_of_survey = date_raw

    # --- Valuation extraction (Market Comments / stated value) ---
    valuation = ""
    heading = re.search(r'market\s*comments', text, re.IGNORECASE)
    if heading:
        block = text[heading.end(): heading.end() + 800]
        near_numbers = list(re.finditer(r'(£?\s*[0-9]{2,3}(?:,[0-9]{3})+|£?\s*[1-9][0-9]{4,})', block))
        if near_numbers:
            for m in near_numbers:
                val_str = m.group(0).strip()
                num = int(re.sub(r'[^\d]', '', val_str))
                if num >= 10000 and not (1800 <= num <= 2099):
                    valuation = val_str
                    break
            if not valuation and near_numbers:
                valuation = near_numbers[0].group(0).strip()

    if not valuation:
        phrase_match = re.search(
            r'(?:stated in the sum of|in the region of|around|approximately)\s*(£?\s*[0-9]{2,3}(?:,[0-9]{3})+|£?\s*[1-9][0-9]{4,})',
            text, re.IGNORECASE
        )
        if phrase_match:
            valuation = phrase_match.group(1).strip()

    if not valuation:
        all_nums = list(re.finditer(r'(£?\s*[0-9]{2,3}(?:,[0-9]{3})+|£?\s*[1-9][0-9]{4,})', text))
        candidates = []
        for m in all_nums:
            val_str = m.group(0).strip()
            num = int(re.sub(r'[^\d]', '', val_str))
            if 1800 <= num <= 2099:
                continue
            if num >= 10000:
                candidates.append((m.start(), val_str))
        if candidates:
            if heading:
                after = [(pos, val_str) for pos, val_str in candidates if pos >= heading.end()]
                valuation = (sorted(after, key=lambda t: t[0])[0][1] if after
                             else sorted(candidates, key=lambda t: t[0])[0][1])
            else:
                valuation = max(candidates, key=lambda t: int(re.sub(r'[^\d]', '', t[1])))[1]

    # --- Condition Ratings Extraction ---
    normalized_text = re.sub(r'\s+', ' ', text)
    structural_match = re.search(r'Structural movement\s*(\d)', normalized_text, re.IGNORECASE)
    dampness_match = re.search(r'Dampness,\s*rot\s*and\s*infestation\s*(\d)', normalized_text, re.IGNORECASE)

    structural_movement = structural_match.group(1) if structural_match else ""
    dampness_rot = dampness_match.group(1) if dampness_match else ""

    return {
        "Seller address": seller_address,
        "Seller name": seller_name,
        "Date of Survey": date_of_survey,
        "Surveyor name": surveyor_name,
        "Valuation": valuation,
        "Structural movement": structural_movement,
        "Dampness_rot_infestation": dampness_rot,
    }


# ==============================
# API / SCREENSHOT HELPERS
# ==============================
def get_property_details(prop_id):
    url = f"https://api.aspc.co.uk/Property/GetProperty/{prop_id}"
    r = requests.get(url, headers=API_HEADERS)
    if r.status_code != 200:
        return {}
    d = r.json()
    epc_val = str(d.get("Epc", "")).strip()
    epc_val = EPC_MAP.get(epc_val, epc_val)

    council_tax = d.get("CouncilTaxBand")
    office_id = d.get("OfficePropertyId")
    floorplans = []
    for fp in d.get("Floorplans", []):
        fp_id = fp.get("Id")
        ext = fp.get("Image", {}).get("Extension", "jpg")
        floorplans.append(f"https://cdn.aspc.co.uk/resources/office/Property/{office_id}/Floorplan/{fp_id}.{ext}")

    wkt = d["Location"]["Spatial"]["Geography"]["WellKnownText"]
    coords = wkt.replace("POINT (", "").replace(")", "")
    longitude, latitude = coords.split()
    lng = float(longitude)
    lat = float(latitude)

    company_name = ""
    email_address = ""
    phone_number = ""

    solicitor_account = d.get("SolicitorAccount", {})
    if solicitor_account:
        company_name = solicitor_account.get("Name", "")

    solicitor_branch = d.get("SolicitorBranch", {})
    if solicitor_branch:
        email_address = solicitor_branch.get("EmailAddress", "")
        phone_number = solicitor_branch.get("PhoneNumberLink", "")

    return {
        "EPC": epc_val, "Council_Tax": council_tax, "Floorplans": floorplans,
        "Company_Name": company_name, "Company_Email": email_address, "Company_Phone": phone_number,
        "Latitude": lat, "Longitude": lng,
    }


def capture_full_screenshot(url, filename, log, max_retries=3):
    filepath = os.path.join(SCREENSHOT_DIR, filename)
    for attempt in range(1, max_retries + 1):
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1920, "height": 1080})
                page = context.new_page()
                page.goto(url, wait_until="load", timeout=60000)
                page.screenshot(path=filepath, full_page=True)
                browser.close()
            log(f"📸 Screenshot successful: {filename}")
            return filepath
        except Exception as e:
            log(f"⚠️ Screenshot attempt {attempt}/{max_retries} failed: {e}")
            if attempt < max_retries:
                wait_time = 5 * attempt
                log(f"🔁 Retrying in {wait_time}s...")
                time.sleep(wait_time)
            else:
                log(f"❌ Screenshot failed after {max_retries} attempts: {url}")
    return None


def cleanup_folders(log):
    for folder in (DOWNLOAD_DIR, SCREENSHOT_DIR, TEMP_DIR):
        if os.path.exists(folder):
            for filename in os.listdir(folder):
                file_path = os.path.join(folder, filename)
                try:
                    if os.path.isfile(file_path) or os.path.islink(file_path):
                        os.unlink(file_path)
                    elif os.path.isdir(file_path):
                        shutil.rmtree(file_path)
                except Exception as e:
                    log(f"⚠️ Failed to delete {file_path}: {e}")
    log("🧹 All temporary folders cleaned up successfully!")


# ==============================
# PER-BEDROOM PROCESSING
# ==============================
def fetch_listing_links(bedroom, processed_links, log, should_stop):
    """Page through the ASPC API and collect property links for one bedroom count."""
    links = []
    page_num = 1
    total_properties = 0

    while True:
        if should_stop and should_stop():
            return links
        if page_num > MAX_PAGES:
            log(f"🛑 Reached MAX_PAGES = {MAX_PAGES}. Stopping API requests.")
            break
        log(f"🌐 Fetching page {page_num}...")

        params = {
            "PrimaryPropertyType": "Buy",
            "SortBy": "PublishedDesc",
            "LastUpdated": "AddedAnytime",
            "PropertyType": "None",
            "Bedrooms": bedroom,
            "OrMoreBedrooms": "false",
            "ExcludeUnderOffer": "false",
            "IncludeClosedProperties": "true",
            "ClosedDatesSearch": 14,
            "ByFixedPriceOnly": "false",
            "ResultMode": "NONE",
            "ResultView": "LIST",
            "search-origin": "search-results",
            "Sort": "PublishedDesc",
            "Page": page_num,
            "PageSize": 200,
        }

        r = requests.get(API_BASE_URL, headers=API_HEADERS, params=params)
        if r.status_code != 200:
            log(f"⚠️ Page {page_num} failed (status {r.status_code}). Stopping...")
            break

        data = r.json()
        properties = data.get("Properties", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        total_properties += len(properties)

        if not properties:
            log(f"✅ No more data found at page {page_num}. Stopping crawl.")
            break

        for prop in properties:
            if not prop.get("Bedrooms"):
                continue
            prop_id = prop.get("Id")
            prop_link = f"https://www.aspc.co.uk/search/property/{prop_id}"
            if prop_link in processed_links:
                continue

            images = []
            office_id = prop.get("OfficePropertyId")
            for photo in prop.get("Photos", []):
                pid = photo.get("Id")
                ext = photo.get("Image", {}).get("Extension", "jpg")
                if pid:
                    images.append(f"https://cdn.aspc.co.uk/resources/office/Property/{office_id}/Image/{pid}.{ext}")

            links.append({
                "Property_link": prop_link,
                "Price": prop.get("Price"),
                "Number_of_Bedrooms": prop.get("Bedrooms"),
                "Number_of_Bathrooms": prop.get("Bathrooms"),
                "Size": prop.get("FloorArea"),
                "EPC": "",
                "Type_Of_Property": prop.get("PropertyIconKey"),
                "Council_Tax": "",
                "Address": prop.get("Location", {}).get("AddressLine1"),
                "Postcode": prop.get("Location", {}).get("Postcode"),
                "Report": "",
                "Images": images,
                "Prop_ID": prop_id,
                "OfficePropertyId": office_id,
            })
        page_num += 1

    log(f"✅ Total properties found: {total_properties}")
    log(f"🏁 Total properties collected: {len(links)}")
    return links


def process_bedroom(bedroom, processed_links, log, should_stop):
    worksheet_name = f"bed_{bedroom}"
    log(f"\n📊 Processing worksheet: {worksheet_name}")

    # Collect every link already recorded in the sheet FIRST, then use that
    # to skip already-scraped properties below.
    sheet_links = get_existing_sheet_links(worksheet_name, log)
    processed_links.update(sheet_links)

    links = fetch_listing_links(bedroom, processed_links, log, should_stop)
    if should_stop and should_stop():
        log(f"🛑 Stopped by user — halting {worksheet_name}")
        return

    # --- Selenium login (needed to download Home Report PDFs) ---
    chrome_options = Options()
    chrome_options.add_argument("--start-maximized")
    chrome_options.add_argument("--window-size=1920,1080")
    prefs = {
        "plugins.always_open_pdf_externally": True,
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "download.default_directory": DOWNLOAD_DIR,
    }
    chrome_options.add_experimental_option("prefs", prefs)
    driver = webdriver.Chrome(service=Service(), options=chrome_options)
    wait = WebDriverWait(driver, 20)

    login_email, login_password = get_login_credentials(log)

    log("🌍 Opening website for login...")
    driver.get(START_URL)
    time.sleep(5)
    try:
        reject = wait.until(EC.element_to_be_clickable((By.XPATH, "//a[@id='close-cookie-button']")))
        reject.click()
    except Exception:
        pass

    try:
        sign = wait.until(EC.element_to_be_clickable((By.XPATH, "//a[@data-anchor='myAspc_signInButton']")))
        sign.click()
        time.sleep(2)
        driver.find_element(By.XPATH, "//input[@data-anchor='Email']").send_keys(login_email)
        driver.find_element(By.XPATH, "//input[@data-anchor='Password']").send_keys(login_password)
        driver.find_element(By.XPATH, "//button[@data-sign-in-action='loginPost']").click()
        time.sleep(5)
    except Exception:
        log("⚠️ Login failed or not required.")

    try:
        total_links = len(links)
        for idx, link in enumerate(links, start=1):
            if should_stop and should_stop():
                log(f"🛑 Stopped by user — halting {worksheet_name}")
                break
            if link["Property_link"] in processed_links:
                continue
            log(f"\n➡️ [{idx}/{total_links}] Processing: {link['Property_link']}")

            details = get_property_details(link["Prop_ID"])
            link["EPC"] = details.get("EPC", "")
            link["Council_Tax"] = details.get("Council_Tax", "")
            floorplans = details.get("Floorplans", [])
            link["Company_Name"] = details.get("Company_Name", "")
            link["Company_Email"] = details.get("Company_Email", "")
            link["Company_Phone"] = details.get("Company_Phone", "")
            link["Latitude"] = details.get("Latitude", "")
            link["Longitude"] = details.get("Longitude", "")

            service = get_drive_service()

            folder_name = f"{sanitize_folder_name(link['Address'])} - {link['Prop_ID']}"
            folder_id = get_or_create_subfolder(service, MAIN_FOLDER_ID, folder_name, log)
            link["Report"] = f"https://drive.google.com/drive/folders/{folder_id}"

            # Upload property images
            for i, img_url in enumerate(link["Images"], start=1):
                img_name = f"{link['Prop_ID']}_img_{i}.jpg"
                img_path = os.path.join(TEMP_DIR, img_name)
                r = requests.get(img_url, stream=True)
                if r.status_code == 200:
                    with open(img_path, "wb") as f:
                        for chunk in r.iter_content(1024):
                            f.write(chunk)
                    upload_file_to_folder(service, folder_id, img_path, log, i, len(link["Images"]))
                    os.remove(img_path)

            # Upload floorplans
            for i, fp_url in enumerate(floorplans, start=1):
                ext = fp_url.split(".")[-1]
                fp_name = f"{link['Prop_ID']}_floorplan_{i}.{ext}"
                fp_path = os.path.join(TEMP_DIR, fp_name)
                r = requests.get(fp_url, stream=True)
                if r.status_code == 200:
                    with open(fp_path, "wb") as f:
                        for chunk in r.iter_content(1024):
                            f.write(chunk)
                    upload_file_to_folder(service, folder_id, fp_path, log, i, len(floorplans))
                    os.remove(fp_path)

            # Full-page screenshot
            try:
                screenshot_name = f"{link['Prop_ID']}_full_screenshot.png"
                screenshot_path = capture_full_screenshot(link["Property_link"], screenshot_name, log)
                if screenshot_path:
                    upload_file_to_folder(service, folder_id, screenshot_path, log)
                    os.remove(screenshot_path)
            except Exception as e:
                log(f"⚠️ Screenshot failed: {e}")

            # Home report PDFs: download -> upload -> extract (if single survey)
            try:
                driver.get(link["Property_link"])
                time.sleep(3)
                home_btn = wait.until(EC.element_to_be_clickable((By.XPATH, "//button[contains(.,'Home report')]")))
                home_btn.click()
                time.sleep(2)
                pdf_count = len(driver.find_elements(By.XPATH, "//ul[contains(@class,'directory-listing__list')]//a"))

                for i in range(pdf_count):
                    pdf = driver.find_elements(By.XPATH, "//ul[contains(@class,'directory-listing__list')]//a")[i]
                    fname = (pdf.text or f"doc_{i + 1}").strip()
                    for ch in '<>:"/\\|?*':
                        fname = fname.replace(ch, "_")
                    if not fname.lower().endswith(".pdf"):
                        fname += ".pdf"

                    before = set(os.listdir(DOWNLOAD_DIR))
                    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", pdf)
                    time.sleep(0.5)
                    driver.execute_script("arguments[0].click();", pdf)

                    new_file_path = None
                    start_time = time.time()
                    timeout_sec = 500

                    while True:
                        current = set(os.listdir(DOWNLOAD_DIR))
                        added = [f for f in (current - before) if f.endswith(".pdf") or f.endswith(".crdownload")]
                        crs = [f for f in added if f.endswith(".crdownload")]
                        if crs:
                            if time.time() - start_time > timeout_sec:
                                raise TimeoutError(f"Download timeout for {fname}")
                            time.sleep(0.5)
                            continue
                        pdf_added = [f for f in added if f.endswith(".pdf")]
                        if pdf_added:
                            candidates = [os.path.join(DOWNLOAD_DIR, f) for f in pdf_added]
                            new_file_path = max(candidates, key=os.path.getctime)
                            break
                        if time.time() - start_time > timeout_sec:
                            raise TimeoutError(f"No PDF detected for link #{i + 1} within timeout")
                        time.sleep(0.5)

                    dest_path = os.path.join(DOWNLOAD_DIR, fname)
                    base, ext = os.path.splitext(dest_path)
                    n = 1
                    while os.path.exists(dest_path):
                        dest_path = f"{base} ({n}){ext}"
                        n += 1

                    os.rename(new_file_path, dest_path)
                    upload_file_to_folder(service, folder_id, dest_path, log, i + 1, pdf_count)

                    if "single survey" in fname.lower():
                        try:
                            survey_data = extract_survey_details(dest_path)
                            link.update(survey_data)
                            log(f"📄 Extracted Survey Info: {survey_data}")
                        except Exception as ex:
                            log(f"⚠️ Failed to extract survey info from {fname}: {ex}")

                    os.remove(dest_path)

            except Exception as e:
                log(f"⚠️ Home report PDFs step failed: {e}")

            append_row_to_sheet(worksheet_name, link, log)
            processed_links.add(link["Property_link"])

    except Exception as e:
        log(f"❌ Unexpected error occurred during processing: {e}")

    finally:
        try:
            driver.quit()
        except Exception:
            pass
        cleanup_folders(log)
        log("✅ Bedroom batch finished. All temporary files cleaned up.")


# ==============================
# ENTRY POINT
# ==============================
def run(bedrooms, log=print, should_stop=None):
    """
    Entry point called by app.py's /run-scraper route.
    bedrooms: list like ['1', '2'].
    """
    # Populated per-bedroom from each worksheet's Property_link column
    # (see process_bedroom / get_existing_sheet_links) — no local dedup file.
    processed_links = set()

    for bedroom in bedrooms:
        if should_stop and should_stop():
            break
        try:
            process_bedroom(int(bedroom), processed_links, log, should_stop)
        except Exception as e:
            log(f"⚠️ Skipping bed_{bedroom}: {e}")

    if should_stop and should_stop():
        log("🛑 Stopped by user.")
    else:
        log("🎉 DONE — ASPC automation bot finished all bedrooms!")
