"""
Restart (stop then start in background):

    taskkill /f /im pythonw.exe
    pythonw C:\\Users\\Administrator\\Desktop\\app\\app.py

Folder layout:
    app.py            - Flask app / routes (this file)
    config/           - service_account.json, last_run.json
    status/           - "Status Check" scrapers (aspc.py, rent_sale.py)
    scraper/          - "Scraper" scripts (aspc_automation_bot.py, rightmove_rent_bot.py, rightmove_sale_bot.py; add new ones, see scraper/_template.py)
    templates/         - HTML
"""

import asyncio
import importlib
import os
import threading
import queue
import json
from datetime import datetime

from flask import Flask, render_template, request, Response, stream_with_context

from status import aspc
from status import rent_sale

# ==============================
# CONFIGURATION
# ==============================

# Registry for scraper scripts (the "Scraper" dropdown on the dashboard).
# Each entry needs:
#   key       - unique id, used as the URL/dropdown value
#   label     - text shown in the dropdown
#   module    - filename (without .py) inside the scraper/ folder;
#               that module must expose run(bedrooms, log, should_stop=None)
#   sheet_url - (optional) Google Sheet link shown under the dropdown
# Example:
#   {"key": "rightmove_new", "label": "Rightmove — New Listings", "module": "rightmove_new", "sheet_url": "..."}
SCRAPER_OPTIONS = [
    {
        "key": "aspc_automation_bot",
        "label": "ASPC — Automation Bot (Home Reports)",
        "module": "aspc_automation_bot",
        "sheet_url": aspc.GOOGLE_SHEET_URL,
    },
    {
        "key": "rightmove_rent_bot",
        "label": "Rightmove Rent Bot",
        "module": "rightmove_rent_bot",
        "sheet_url": rent_sale.SHEET_URLS["rent"],
    },
    {
        "key": "rightmove_sale_bot",
        "label": "Rightmove Sale Bot",
        "module": "rightmove_sale_bot",
        "sheet_url": rent_sale.SHEET_URLS["sale"],
    },
]

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.path.join(BASE_DIR, "config")
LAST_RUN_FILE = os.path.join(CONFIG_DIR, "last_run.json")
os.makedirs(CONFIG_DIR, exist_ok=True)

app = Flask(__name__)

# Global state
scraper_running = False
stop_requested  = False
log_buffer      = []          # stores all messages from current run
log_subscribers = []          # queues for each connected tab

# ==============================
# LAST RUN TRACKING
# ==============================
def load_last_run():
    try:
        with open(LAST_RUN_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_last_run(sheet_type, bedrooms=None):
    data = load_last_run()
    data[sheet_type] = {
        "time": datetime.now().strftime("%d %b %Y, %I:%M %p"),
        "beds": ",".join(bedrooms) if bedrooms else "",
    }
    try:
        with open(LAST_RUN_FILE, "w") as f:
            json.dump(data, f)
    except Exception:
        pass


# ==============================
# FLASK ROUTES
# ==============================
@app.route("/")
def index():
    sheet_urls = dict(rent_sale.SHEET_URLS)
    sheet_urls["aspc"] = aspc.GOOGLE_SHEET_URL
    scraper_urls = {o["key"]: o.get("sheet_url", "") for o in SCRAPER_OPTIONS}
    return render_template(
        "index.html",
        sheet_urls=sheet_urls,
        scraper_options=SCRAPER_OPTIONS,
        scraper_urls=scraper_urls,
    )


@app.route("/status")
def status():
    return {"running": scraper_running}


@app.route("/logs")
def logs():
    """Any tab can connect here to receive live + past log messages."""
    q = queue.Queue()
    # Replay existing messages so late-joining tabs see full history
    for msg in log_buffer:
        q.put(msg)
    if scraper_running:
        log_subscribers.append(q)

    def generate():
        try:
            while True:
                try:
                    msg = q.get(timeout=30)
                except queue.Empty:
                    yield f"data: {json.dumps({'msg': '__PING__'})}\n\n"
                    continue
                yield f"data: {json.dumps({'msg': msg})}\n\n"
                if msg == "__DONE__":
                    break
        finally:
            if q in log_subscribers:
                log_subscribers.remove(q)

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _start_job(target_fn):
    """Shared bookkeeping for kicking off a background job (status check or scraper)."""
    global scraper_running, log_buffer, log_subscribers, stop_requested

    log_buffer      = []
    log_subscribers = []
    scraper_running = True
    stop_requested  = False

    def log(msg):
        log_buffer.append(msg)
        for q in list(log_subscribers):
            q.put(msg)

    def thread_body():
        global scraper_running
        try:
            target_fn(log, lambda: stop_requested)
        except Exception as e:
            log(f"❌ Fatal error: {e}")
        scraper_running = False
        log("__DONE__")

    threading.Thread(target=thread_body, daemon=True).start()


@app.route("/run")
def run():
    """Runs a Status Check (rent / sale / aspc)."""
    if scraper_running:
        return Response("Already running", status=409)

    sheet_type = request.args.get("type", "").lower()
    beds_raw   = request.args.get("beds", "")

    if sheet_type not in rent_sale.SHEET_URLS and sheet_type != "aspc":
        return Response("Invalid sheet type", status=400)

    bedrooms = [b.strip() for b in beds_raw.split(",") if b.strip().isdigit()]
    if not bedrooms:
        return Response("Invalid bedrooms", status=400)

    save_last_run(sheet_type, bedrooms)

    def target(log, should_stop):
        if sheet_type == "aspc":
            asyncio.run(aspc.run_aspc(bedrooms, log, should_stop=should_stop))
        else:
            asyncio.run(rent_sale.run_scraper(sheet_type, bedrooms, log, should_stop=should_stop))

    _start_job(target)

    # The tab that starts the run also subscribes via /logs
    return Response(json.dumps({"ok": True}), mimetype="application/json")


@app.route("/run-scraper")
def run_scraper_route():
    """Runs one of the scripts registered in SCRAPER_OPTIONS / the scraper/ folder."""
    if scraper_running:
        return Response("Already running", status=409)

    key = request.args.get("key", "")
    opt = next((o for o in SCRAPER_OPTIONS if o["key"] == key), None)
    if not opt:
        return Response("Unknown scraper", status=400)

    beds_raw = request.args.get("beds", "")
    bedrooms = [b.strip() for b in beds_raw.split(",") if b.strip().isdigit()]

    save_last_run(key, bedrooms)

    def target(log, should_stop):
        module = importlib.import_module(f"scraper.{opt['module']}")
        module.run(bedrooms, log, should_stop=should_stop)

    _start_job(target)

    return Response(json.dumps({"ok": True}), mimetype="application/json")


@app.route("/last_run")
def last_run():
    return Response(json.dumps(load_last_run()), mimetype="application/json")


@app.route("/stop")
def stop():
    global stop_requested
    if not scraper_running:
        return Response(json.dumps({"ok": False, "msg": "Not running"}), mimetype="application/json")
    stop_requested = True
    return Response(json.dumps({"ok": True}), mimetype="application/json")


if __name__ == "__main__":
    print("🚀 Server running on http://0.0.0.0:8080")
    app.run(debug=False, host="0.0.0.0", port=8080, threaded=True)
