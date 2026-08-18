#!/usr/bin/env python3
"""CarrierHive VPS Scraper — headless CLI lead pipeline for Ubuntu 22.04 VPS."""
import argparse
import csv
import glob
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
import requests
from playwright_stealth import Stealth

os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/root/.cache/ms-playwright")
logging.getLogger("playwright").setLevel(logging.ERROR)

# ═════════════════════════════════════════════════════════════
# PATHS
# ═════════════════════════════════════════════════════════════
BASE_DIR    = "/root/outreach_pipeline"
SCRAPER_DIR = f"{BASE_DIR}/scraper"
EXPORT_DIR  = f"{BASE_DIR}/exports"
BACKUP_DIR  = f"{BASE_DIR}/backups"
DB_PATH     = f"{SCRAPER_DIR}/master_leads.db"
LOG_PATH    = f"{SCRAPER_DIR}/scraper.log"
LOCK_FILE   = "/tmp/carrierhive.lock"

for d in (SCRAPER_DIR, EXPORT_DIR, BACKUP_DIR):
    os.makedirs(d, exist_ok=True)

# ═════════════════════════════════════════════════════════════
# EMAIL CONFIG
# ═════════════════════════════════════════════════════════════
EMAIL_RECIPIENT = "harveyrichard2025@gmail.com"
EMAIL_FROM      = "harveyrichard2025@gmail.com"
# msmtp must be configured at ~/.msmtprc before this works.
# Test: echo "Subject: test" | msmtp $EMAIL_RECIPIENT

# ═════════════════════════════════════════════════════════════
# WEBSHARE PROXIES — UCC portals + SAFER (VPS IP blocked by SAFER)
# ═════════════════════════════════════════════════════════════
_RAW_PROXIES = [
    "fzxjsoui-US-1:tktu2b9uv8rm@p.webshare.io:80",
    "fzxjsoui-US-2:tktu2b9uv8rm@p.webshare.io:80",
    "fzxjsoui-US-3:tktu2b9uv8rm@p.webshare.io:80",
    "fzxjsoui-US-4:tktu2b9uv8rm@p.webshare.io:80",
    "fzxjsoui-US-5:tktu2b9uv8rm@p.webshare.io:80",
    "fzxjsoui-US-6:tktu2b9uv8rm@p.webshare.io:80",
    "fzxjsoui-US-7:tktu2b9uv8rm@p.webshare.io:80",
    "fzxjsoui-US-8:tktu2b9uv8rm@p.webshare.io:80",
    "fzxjsoui-US-9:tktu2b9uv8rm@p.webshare.io:80",
    "fzxjsoui-US-10:tktu2b9uv8rm@p.webshare.io:80",
]


def _parse_proxy(raw):
    """Split user:pass@ip:port into Playwright proxy dict."""
    user_pass, host_port = raw.split("@", 1)
    username, password = user_pass.split(":", 1)
    host, port_str = host_port.rsplit(":", 1)
    try:
        port = int(port_str)
    except ValueError:
        raise ValueError(f"Invalid proxy port: {port_str} in {raw}")
    if port < 1 or port > 65535:
        raise ValueError(f"Proxy port out of range: {port} in {raw}")
    return {
        "server": f"http://{host}:{port_str}",
        "username": username,
        "password": password,
    }


PROXIES = [_parse_proxy(r) for r in _RAW_PROXIES]
_proxy_index = 0
_proxy_failures = {}


def _validate_proxies():
    """Abort early if proxy credentials are still placeholders."""
    placeholder_keywords = ["USER", "PASS", "PORT", "your_", "example"]
    for raw in _RAW_PROXIES:
        for kw in placeholder_keywords:
            if kw in raw:
                print(f"FATAL: Proxy contains placeholder text '{kw}': {raw}", file=sys.stderr)
                print("Update _RAW_PROXIES in scraper_vps.py with real Webshare credentials.", file=sys.stderr)
                sys.exit(1)
    log(f"Proxy validation passed: {len(PROXIES)} proxies configured.")

# ═════════════════════════════════════════════════════════════
# LOGGING
# ═════════════════════════════════════════════════════════════
logger = logging.getLogger("carrierhive")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _fh = RotatingFileHandler(LOG_PATH, maxBytes=50 * 1024 * 1024, backupCount=3)
    _fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(_fh)
    _ch = logging.StreamHandler(sys.stdout)
    _ch.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))
    logger.addHandler(_ch)


def log(msg, level="INFO"):
    getattr(logger, level.lower(), logger.info)(msg)


# ═════════════════════════════════════════════════════════════
# DATA SOURCE ENDPOINTS
# ═════════════════════════════════════════════════════════════
MOTUS_ENDPOINT  = "https://data.transportation.gov/resource/nakq-58th.json"
CENSUS_ENDPOINT = "https://data.transportation.gov/resource/az4n-8mr2.json"
LI_ENDPOINT     = "https://data.transportation.gov/resource/x96h-evps.json"
FMCSA_API_KEY   = "395329a577c907dbc671d83f9f552dd685a1f91a"
FMCSA_CARRIER_URL = "https://mobile.fmcsa.dot.gov/qc/services/carriers/{usdot}?webKey=" + FMCSA_API_KEY
FMCSA_NAME_URL    = "https://mobile.fmcsa.dot.gov/qc/services/carriers/name/{name}?webKey=" + FMCSA_API_KEY

BOC3_ENDPOINT = "https://data.transportation.gov/resource/2emp-mxtb.json"

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_1) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4.1 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36 Edg/122.0.0.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
]

# UCC portal map — formation state routes here (UCC §9-307)
UCC_PORTALS = {
    "FL": "FL_API",
    "NY": "https://appext20.dos.ny.gov/ucc_public/f?p=2010:1",
    "VA": "https://cis.scc.virginia.gov/",
    "GA": "https://search.gsccca.org/UCC_Search/default.asp",
    "NC": "https://www.sosnc.gov/online_services/search/by_title/_Uniform_Commercial_Code",
    "OH": "https://www.ohiosos.gov/businesses/uniform-commercial-code/",
    "PA": "https://www.corporations.pa.gov/search/uccsearch",
    "IL": "https://apps.ilsos.gov/UCC/",
    "MN": "https://mblsportal.sos.state.mn.us/Business/Search",
    "MO": "https://bsd.sos.mo.gov/BusinessEntity/BESearch.aspx",
    "CA": "https://bizfileonline.sos.ca.gov/search/ucc",
    "CO": "https://www.sos.state.co.us/pubs/UCC/uccSearch.html",
    "NE": "https://sos.nebraska.gov/business-services/uccefs-search-and-filing-center",
    "AR": "https://www.sos.arkansas.gov/ucc-search/",
    "MS": "https://www.sos.ms.gov/ucc-search",
    "MI": "https://cofs.lara.state.mi.us/CorpWeb/UCCSearch/SearchUCC.aspx",
    "IN": "SKIP",
    "OR": "https://secure.sos.state.or.us/ucc/searchUCC.do",
    "UT": "https://ucc.utah.gov/search",
    "SD": "https://sosenterprise.sd.gov/BusinessServices/UCC/UCCSearch.aspx",
    "ND": "https://sos.nd.gov/central-indexing/search-our-database",
    "WY": "https://wyobiz.wyo.gov/Business/FilingSearch.aspx",
    "KS": "https://www.kssos.org/other/UCC_search.aspx",
    "WV": "https://apps.wv.gov/sos/ucc/",
    "SC": "https://sos.sc.gov/online-filings/uniform-commercial-code/ucc-file-and-search-online",
    "TX": "SKIP",
    "WI": "SKIP",
    "TN": "SKIP",
}
TIER2_UCC_STATES = {"NJ", "MD", "MA", "CT", "RI", "NH", "VT", "ME", "AL", "LA", "KY"}
EXPIRED_STATUSES = ["terminated", "released", "lapsed", "discharged"]
EXPIRED_LIEN_STATES = ["NY", "VA", "MN", "MO", "WV", "GA", "NC", "OH", "PA", "AR", "ND", "WY", "KS"]
EXPIRED_LIEN_SEARCH_TERMS = ["LLC", "TRANSPORT", "TRUCKING", "LOGISTICS", "FREIGHT"]

PLAYWRIGHT_RESTART_EVERY = 10


# ═════════════════════════════════════════════════════════════
# VPS SAFETY — LOCK FILE
# ═════════════════════════════════════════════════════════════
def acquire_lock():
    if os.path.exists(LOCK_FILE):
        with open(LOCK_FILE) as f:
            pid = f.read().strip()
        if pid and os.path.exists(f"/proc/{pid}"):
            log(f"ABORT: Previous run still active (PID {pid}). Exiting.", "ERROR")
            sys.exit(1)
        os.remove(LOCK_FILE)
    with open(LOCK_FILE, "w") as f:
        f.write(str(os.getpid()))


def release_lock():
    if os.path.exists(LOCK_FILE):
        os.remove(LOCK_FILE)


# ═════════════════════════════════════════════════════════════
# VPS SAFETY — DISK SPACE
# ═════════════════════════════════════════════════════════════
def check_disk_space(threshold_pct=80):
    total, used, free = shutil.disk_usage("/")
    pct = (used / total) * 100
    if pct > threshold_pct:
        msg = f"DISK {pct:.1f}% full — aborting run"
        log(msg, "ERROR")
        send_alert_email(msg)
        sys.exit(1)


# ═════════════════════════════════════════════════════════════
# VPS SAFETY — DB BACKUP
# ═════════════════════════════════════════════════════════════
def backup_db():
    if not os.path.exists(DB_PATH):
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = f"{BACKUP_DIR}/master_leads_{ts}.db"
    shutil.copy2(DB_PATH, dest)
    backups = sorted(glob.glob(f"{BACKUP_DIR}/*.db"))
    for old in backups[:-7]:
        os.remove(old)
    log(f"DB backed up to {dest}")


# ═════════════════════════════════════════════════════════════
# ALERT / EXPORT EMAIL
# ═════════════════════════════════════════════════════════════
def send_alert_email(message):
    try:
        subprocess.run(
            ["msmtp", EMAIL_RECIPIENT],
            input=f"Subject: CarrierHive ALERT\n\n{message}".encode(),
            capture_output=True,
            timeout=30,
        )
    except Exception as e:
        log(f"Alert email failed: {e}", "WARNING")


def email_csv_with_retry(filepath, recipient, max_retries=3):
    subject = f"CarrierHive Leads {datetime.now().strftime('%Y-%m-%d')}"
    for attempt in range(max_retries):
        try:
            result = subprocess.run(
                ["mutt", "-s", subject, "-a", filepath, "--", recipient],
                input=b"Daily leads attached.",
                capture_output=True,
            )
            if result.returncode == 0:
                log(f"Email sent to {recipient}")
                return True
            log(f"Email attempt {attempt + 1}/{max_retries} failed: {result.stderr[:200]}", "WARNING")
        except OSError as e:
            log(f"Email attempt {attempt + 1}/{max_retries} failed: {e}", "WARNING")
        if attempt < max_retries - 1:
            time.sleep(30)
    log(f"ERROR: Email failed after {max_retries} attempts. CSV saved at: {filepath}", "ERROR")
    return False


# ═════════════════════════════════════════════════════════════
# DATABASE
# ═════════════════════════════════════════════════════════════
LEAD_COLUMNS = """
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_name TEXT, usdot TEXT UNIQUE, mc_number TEXT,
    phone TEXT, email TEXT, address TEXT,
    formation_state TEXT, physical_state TEXT, fleet_size INTEGER,
    authority_grant_date TEXT, safety_rating TEXT,
    property_authority TEXT DEFAULT 'UNKNOWN', authority_check_after TEXT,
    ucc_status TEXT DEFAULT 'PENDING', ucc_checked_date TEXT,
    lead_status TEXT DEFAULT 'NEW', lead_tier TEXT,
    contact_method TEXT, best_contact_date TEXT, best_contact_time TEXT,
    contact_priority TEXT, pitch_type TEXT,
    early_warning_signal TEXT DEFAULT 'NONE',
    date_added TEXT, scrape_session TEXT
"""

CSV_COLUMNS = [
    "company_name", "usdot", "mc_number", "phone", "email",
    "address", "formation_state", "physical_state", "fleet_size",
    "authority_grant_date", "safety_rating", "property_authority",
    "authority_check_after", "ucc_status", "ucc_checked_date",
    "lead_status", "lead_tier", "contact_method",
    "best_contact_date", "best_contact_time", "contact_priority",
    "pitch_type", "early_warning_signal", "date_added", "scrape_session",
]


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = db()
    c = conn.cursor()
    c.execute(f"CREATE TABLE IF NOT EXISTS leads_tier1_new ({LEAD_COLUMNS})")
    c.execute(f"CREATE TABLE IF NOT EXISTS leads_tier2_recent ({LEAD_COLUMNS})")
    c.execute(f"""
        CREATE TABLE IF NOT EXISTS leads_expired_lien (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_name TEXT, usdot TEXT UNIQUE, mc_number TEXT,
            phone TEXT, email TEXT, address TEXT,
            formation_state TEXT, physical_state TEXT, fleet_size INTEGER,
            lien_filing_date TEXT, lien_status TEXT, lien_state TEXT,
            safety_rating TEXT, property_authority TEXT,
            lead_status TEXT DEFAULT 'NEW',
            contact_method TEXT, best_contact_date TEXT, best_contact_time TEXT,
            contact_priority TEXT DEFAULT 'HOT', pitch_type TEXT DEFAULT 'RE_ENGAGEMENT',
            date_added TEXT, scrape_session TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS scrape_state (
            tier TEXT PRIMARY KEY,
            last_add_date TEXT,
            last_run_date TEXT,
            total_pulled INTEGER DEFAULT 0
        )
    """)
    for tier in ("TIER1_NEW", "TIER2_RECENT"):
        c.execute("INSERT OR IGNORE INTO scrape_state (tier, total_pulled) VALUES (?, 0)", (tier,))
    c.execute("""
        CREATE TABLE IF NOT EXISTS expired_lien_state (
            id INTEGER PRIMARY KEY,
            current_month TEXT DEFAULT '2023-01',
            last_run_date TEXT
        )
    """)
    c.execute("INSERT OR IGNORE INTO expired_lien_state (id, current_month) VALUES (1, '2023-01')")
    c.execute("""
        CREATE TABLE IF NOT EXISTS scrape_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_date TEXT, mode TEXT,
            records_pulled INTEGER, records_saved INTEGER,
            duration_seconds INTEGER, status TEXT
        )
    """)
    conn.commit()
    conn.close()


def log_scrape_run(mode, pulled, saved, duration, status):
    conn = db()
    conn.execute(
        "INSERT INTO scrape_log (run_date, mode, records_pulled, records_saved, duration_seconds, status) "
        "VALUES (?,?,?,?,?,?)",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), mode, pulled, saved, duration, status),
    )
    conn.commit()
    conn.close()


def _fmt_phone(phone):
    if not phone:
        return ""
    digits = re.sub(r"\D", "", str(phone))
    if len(digits) == 10:
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    if len(digits) == 11 and digits[0] == "1":
        return f"({digits[1:4]}) {digits[4:7]}-{digits[7:]}"
    return str(phone).strip()


ALL_LEAD_TABLES = ["leads_tier1_new", "leads_tier2_recent", "leads_expired_lien"]


def usdot_exists(usdot):
    if not usdot:
        return False
    conn = db()
    c = conn.cursor()
    for table in ALL_LEAD_TABLES:
        c.execute(f"SELECT 1 FROM {table} WHERE usdot=?", (usdot,))
        if c.fetchone():
            conn.close()
            return True
    conn.close()
    return False


def email_exists(email):
    if not email or "@" not in email:
        return False
    email = email.lower().strip()
    conn = db()
    c = conn.cursor()
    for table in ALL_LEAD_TABLES:
        c.execute(f"SELECT 1 FROM {table} WHERE email=?", (email,))
        if c.fetchone():
            conn.close()
            return True
    conn.close()
    return False


def phone_exists(phone):
    phone = _fmt_phone(phone)
    if not phone:
        return False
    conn = db()
    c = conn.cursor()
    for table in ALL_LEAD_TABLES:
        c.execute(f"SELECT 1 FROM {table} WHERE phone=?", (phone,))
        if c.fetchone():
            conn.close()
            return True
    conn.close()
    return False


def is_duplicate(carrier):
    if usdot_exists(carrier.get("usdot")):
        return True
    if carrier.get("email") and email_exists(carrier["email"]):
        return True
    if carrier.get("phone") and phone_exists(carrier["phone"]):
        return True
    return False


def save_lead(carrier, tier, session_id):
    table = {"TIER1_NEW": "leads_tier1_new", "TIER2_RECENT": "leads_tier2_recent"}.get(tier)
    if not table or is_duplicate(carrier):
        return False
    conn = db()
    try:
        conn.execute(
            f"""INSERT OR IGNORE INTO {table}
            (company_name, usdot, mc_number, phone, email, address,
             formation_state, physical_state, fleet_size,
             authority_grant_date, safety_rating, property_authority, authority_check_after,
             lead_status, lead_tier, contact_method,
             best_contact_date, best_contact_time, contact_priority, pitch_type,
             early_warning_signal, date_added, scrape_session)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                carrier.get("company_name", ""), carrier.get("usdot", ""), carrier.get("mc_number", ""),
                _fmt_phone(carrier.get("phone", "")), (carrier.get("email") or "").lower().strip(),
                carrier.get("address", ""), carrier.get("formation_state", ""), carrier.get("physical_state", ""),
                carrier.get("fleet_size", 0), carrier.get("authority_grant_date", ""), carrier.get("safety_rating", ""),
                carrier.get("property_authority", "UNKNOWN"), carrier.get("authority_check_after", ""),
                carrier.get("lead_status", "NEW"), tier, carrier.get("contact_method", ""),
                carrier.get("best_contact_date", ""), carrier.get("best_contact_time", ""),
                carrier.get("contact_priority", ""), carrier.get("pitch_type", ""),
                carrier.get("early_warning_signal", "NONE"),
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"), session_id,
            ),
        )
        saved = conn.total_changes > 0
        conn.commit()
        return saved
    except Exception as e:
        log(f"  DB error saving lead: {str(e)[:80]}", "WARNING")
        return False
    finally:
        conn.close()


def save_expired_lien(carrier, session_id):
    if is_duplicate(carrier):
        return False
    conn = db()
    try:
        conn.execute(
            """INSERT OR IGNORE INTO leads_expired_lien
            (company_name, usdot, mc_number, phone, email, address,
             formation_state, physical_state, fleet_size,
             lien_filing_date, lien_status, lien_state,
             safety_rating, property_authority, contact_method,
             best_contact_date, best_contact_time, contact_priority, pitch_type,
             date_added, scrape_session)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                carrier.get("company_name", ""), carrier.get("usdot", ""), carrier.get("mc_number", ""),
                _fmt_phone(carrier.get("phone", "")), (carrier.get("email") or "").lower().strip(),
                carrier.get("address", ""), carrier.get("formation_state", ""), carrier.get("physical_state", ""),
                carrier.get("fleet_size", 0), carrier.get("lien_filing_date", ""), carrier.get("lien_status", ""),
                carrier.get("lien_state", ""), carrier.get("safety_rating", ""), carrier.get("property_authority", ""),
                carrier.get("contact_method", ""), carrier.get("best_contact_date", ""),
                carrier.get("best_contact_time", ""), carrier.get("contact_priority", "HOT"),
                carrier.get("pitch_type", "RE_ENGAGEMENT"),
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"), session_id,
            ),
        )
        saved = conn.total_changes > 0
        conn.commit()
        return saved
    except Exception as e:
        log(f"  DB error saving expired lien: {str(e)[:80]}", "WARNING")
        return False
    finally:
        conn.close()


def update_ucc_status(usdot, tier, status):
    table = {"TIER1_NEW": "leads_tier1_new", "TIER2_RECENT": "leads_tier2_recent"}.get(tier, "leads_tier2_recent")
    conn = db()
    conn.execute(
        f"UPDATE {table} SET ucc_status=?, ucc_checked_date=? WHERE usdot=?",
        (status, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), usdot),
    )
    conn.commit()
    conn.close()


def get_counts():
    conn = db()
    c = conn.cursor()
    counts = {}
    for key, table in [("tier1_new", "leads_tier1_new"), ("tier2_recent", "leads_tier2_recent"),
                        ("expired_lien", "leads_expired_lien")]:
        c.execute(f"SELECT COUNT(*) FROM {table}")
        counts[key] = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM leads_tier1_new WHERE lead_status='HOT'")
    counts["tier1_hot"] = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM leads_tier2_recent WHERE lead_status='HOT'")
    counts["tier2_hot"] = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM leads_tier1_new WHERE lead_status='STALLED'")
    counts["tier1_stalled"] = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM leads_tier2_recent WHERE lead_status='STALLED'")
    counts["tier2_stalled"] = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM leads_tier2_recent WHERE ucc_status='LIEN_FOUND'")
    counts["lien_found"] = c.fetchone()[0]
    c.execute("SELECT contact_method, COUNT(*) FROM leads_tier1_new GROUP BY contact_method")
    counts["tier1_by_method"] = dict(c.fetchall())
    conn.close()
    return counts


def get_scrape_state():
    conn = db()
    c = conn.cursor()
    c.execute("SELECT tier, last_add_date, last_run_date, total_pulled FROM scrape_state")
    rows = c.fetchall()
    c.execute("SELECT current_month FROM expired_lien_state WHERE id=1")
    el = c.fetchone()
    conn.close()
    state = {r["tier"]: {"last_add_date": r["last_add_date"], "last_run_date": r["last_run_date"],
                          "total_pulled": r["total_pulled"]} for r in rows}
    state["EXPIRED_LIEN_MONTH"] = el["current_month"] if el else "2023-01"
    return state


def update_scrape_state(tier, last_add_date, records_saved=0):
    conn = db()
    conn.execute(
        "UPDATE scrape_state SET last_add_date=?, last_run_date=?, total_pulled=total_pulled+? WHERE tier=?",
        (last_add_date, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), records_saved, tier),
    )
    conn.commit()
    conn.close()


def advance_expired_lien_month():
    conn = db()
    c = conn.cursor()
    c.execute("SELECT current_month FROM expired_lien_state WHERE id=1")
    row = c.fetchone()
    current = datetime.strptime(row["current_month"] if row else "2023-01", "%Y-%m")
    nxt = (current.replace(day=1) + timedelta(days=32)).replace(day=1)
    next_str = nxt.strftime("%Y-%m")
    if next_str > "2025-12":
        next_str = "2023-01"
    c.execute(
        "UPDATE expired_lien_state SET current_month=?, last_run_date=? WHERE id=1",
        (next_str, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    conn.close()
    return next_str


# ═════════════════════════════════════════════════════════════
# PROXY SYSTEM (UCC ONLY)
# ═════════════════════════════════════════════════════════════
def get_next_proxy():
    global _proxy_index
    if not PROXIES:
        return None, None
    attempts = 0
    while attempts < len(PROXIES):
        idx = _proxy_index % len(PROXIES)
        _proxy_index += 1
        attempts += 1
        if _proxy_failures.get(idx, 0) < 3:
            return PROXIES[idx], idx
    log("WARNING: All proxies dead. UCC checks will be UNVERIFIABLE this run.", "WARNING")
    return None, None


def mark_proxy_result(idx, ok):
    if idx is None:
        return
    if ok:
        _proxy_failures[idx] = 0
    else:
        _proxy_failures[idx] = _proxy_failures.get(idx, 0) + 1


def _proxy_to_requests_url(proxy_dict):
    """Convert Playwright proxy dict back to http://user:pass@host:port for requests lib."""
    server = proxy_dict["server"].replace("http://", "").replace("https://", "")
    return f"http://{proxy_dict['username']}:{proxy_dict['password']}@{server}"


def test_all_proxies():
    log("=" * 55)
    log("TESTING ALL PROXIES")
    log("=" * 55)
    results = []
    for i, proxy_dict in enumerate(PROXIES):
        req_url = _proxy_to_requests_url(proxy_dict)
        try:
            resp = requests.get(
                "https://ifconfig.me/ip",
                proxies={"http": req_url, "https": req_url},
                timeout=15,
            )
            ok = resp.status_code == 200
            results.append((proxy_dict["server"], ok, resp.text.strip() if ok else f"HTTP {resp.status_code}"))
        except Exception as e:
            results.append((proxy_dict["server"], False, str(e)[:60]))
        ok = results[-1][1]
        mark_proxy_result(i, ok)
        status = "PASS" if ok else "FAIL"
        log(f"  [{i + 1:2}/{len(PROXIES)}] {status:4} {proxy_dict['server']} — {results[-1][2]}")
    passed = sum(1 for _, ok, _ in results if ok)
    log("=" * 55)
    log(f"PROXY TEST COMPLETE: {passed}/{len(PROXIES)} passed")
    log("=" * 55)
    return results


# ═════════════════════════════════════════════════════════════
# HTTP SESSION (DOT API / SAFER-adjacent requests, no proxy)
# ═════════════════════════════════════════════════════════════
def _requests_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "application/json",
    })
    return s


def fetch_with_retry(url, params=None, timeout=30, max_retries=3, session=None):
    session = session or _requests_session()
    for attempt in range(max_retries):
        try:
            resp = session.get(url, params=params, timeout=timeout)
            if resp.status_code == 429:
                wait = (2 ** attempt) * random.uniform(10, 20)
                log(f"  Rate limited. Waiting {wait:.0f}s...", "WARNING")
                time.sleep(wait)
                continue
            if resp.status_code >= 500:
                time.sleep((2 ** attempt) * random.uniform(5, 10))
                continue
            return resp
        except Exception as e:
            log(f"  Connection error ({type(e).__name__}). Retry {attempt + 1}/{max_retries}...", "WARNING")
            time.sleep((2 ** attempt) * random.uniform(3, 8))
    return None


# ═════════════════════════════════════════════════════════════
# PLAYWRIGHT CONTEXT
# ═════════════════════════════════════════════════════════════
def gaussian_delay(mean, std, minimum=0.5, maximum=None):
    delay = max(minimum, random.gauss(mean, std))
    if maximum:
        delay = min(maximum, delay)
    time.sleep(delay)


def human_delay(mode="short"):
    params = {
        "short": (3.5, 1.2, 1.5, 8.0),
        "medium": (8.5, 2.5, 4.0, 18.0),
        "long": (18.0, 4.0, 10.0, 35.0),
        "think": (5.0, 1.5, 2.5, 10.0),
        "read": (2.5, 0.8, 1.0, 5.0),
        "restart_pause": (20.0, 5.0, 15.0, 30.0),
    }
    mean, std, mn, mx = params.get(mode, (3.5, 1.2, 1.5, 8.0))
    gaussian_delay(mean, std, mn, mx)


def human_type(page, selector, text):
    page.click(selector)
    gaussian_delay(0.4, 0.15, 0.2, 1.0)
    for ch in text:
        page.keyboard.type(ch)
        gaussian_delay(0.08, 0.03, 0.02, 0.25)
    gaussian_delay(0.4, 0.15, 0.2, 1.0)


def human_mouse_move(page):
    try:
        vp = page.viewport_size or {"width": 1280, "height": 800}
        for _ in range(random.randint(2, 4)):
            page.mouse.move(random.randint(80, vp["width"] - 80), random.randint(80, vp["height"] - 80))
            gaussian_delay(0.08, 0.03, 0.03, 0.2)
    except Exception:
        pass


def human_scroll(page):
    try:
        for _ in range(random.randint(1, 3)):
            page.mouse.wheel(0, random.randint(80, 300))
            gaussian_delay(0.3, 0.1, 0.15, 0.6)
    except Exception:
        pass


def launch_browser(p, proxy_dict=None, ignore_cert_errors=False):
    """Launch Chromium with proxy at BOTH launch() and new_context().

    Bundled Chromium ignores the 'per-context' hint — the proxy must be set
    at launch() so Chromium initializes its network proxy subsystem, AND
    repeated at new_context() so the context inherits it.
    ignore_https_errors=True on all contexts fixes PA ERR_CERT_COMMON_NAME_INVALID.
    """
    chromium_args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
    ]
    if ignore_cert_errors:
        chromium_args.append("--ignore-certificate-errors")
    browser = p.chromium.launch(
        headless=True,
        channel="chrome",
        args=chromium_args,
        proxy=proxy_dict if proxy_dict else None,
    )
    context = browser.new_context(
        proxy=proxy_dict if proxy_dict else None,
        ignore_https_errors=True,
        user_agent=random.choice(USER_AGENTS),
        viewport={"width": random.randint(1200, 1440), "height": random.randint(700, 900)},
        locale="en-US",
        timezone_id="America/New_York",
    )
    return browser, context


# ═════════════════════════════════════════════════════════════
# DOT API FETCH — MOTUS (T1) / CENSUS (T2) / L&I BMC-91
# ═════════════════════════════════════════════════════════════
CENSUS_FIELDS = ("dot_number,legal_name,dba_name,phone,email_address,phy_street,phy_city,"
                 "phy_state,phy_zip,add_date,status_code,power_units,docket1prefix,docket1")

CENSUS_COL_MAP = {
    "dot": "dot_number", "name": "legal_name", "dba": "dba_name",
    "phone": "phone", "email": "email_address",
    "street": "phy_street", "city": "phy_city", "state": "phy_state", "zip": "phy_zip",
    "date": "add_date", "status": "status_code", "power": "power_units",
    "dpfx": "docket1prefix", "dnum": "docket1",
}

_schema_cache = {}


def _discover_schema(endpoint):
    """Fetch one row from a Socrata dataset to discover its column names."""
    if endpoint in _schema_cache:
        return _schema_cache[endpoint]
    resp = fetch_with_retry(endpoint, params={"$limit": 1}, timeout=15)
    if resp is None or resp.status_code != 200:
        log(f"  Schema discovery failed for {endpoint.split('/')[-1]}: "
            f"{resp.status_code if resp else 'no response'}", "WARNING")
        return None
    rows = resp.json()
    if not rows:
        log(f"  Schema discovery: no data in {endpoint.split('/')[-1]}", "WARNING")
        return None
    cols = set(rows[0].keys())
    _schema_cache[endpoint] = cols
    log(f"  Discovered columns in {endpoint.split('/')[-1]}: {sorted(cols)}")
    return cols


def _pick(available, *candidates):
    """Return the first candidate column name that exists in the available set."""
    if available is None:
        return candidates[0] if candidates else None
    for c in candidates:
        if c in available:
            return c
    return None



def _row_to_carrier(row, tier, col_map=None):
    cm = col_map or CENSUS_COL_MAP
    usdot = str(row.get(cm.get("dot") or "dot_number", "")).strip()
    if not usdot:
        return None
    try:
        power_units = int(str(row.get(cm.get("power") or "power_units", "0")).strip() or "0")
    except (ValueError, TypeError):
        power_units = 0
    if not (1 <= power_units <= 5):
        return None
    phone = str(row.get(cm.get("phone") or "phone", "")).strip()
    email = str(row.get(cm.get("email") or "email_address", "")).strip().lower()
    if not phone and not (email and "@" in email):
        return None
    add_date_str = str(row.get(cm.get("date") or "add_date", "")).strip()[:10].replace("-", "")
    add_date_display = f"{add_date_str[:4]}-{add_date_str[4:6]}-{add_date_str[6:]}" if len(add_date_str) == 8 else add_date_str
    mc_prefix = str(row.get(cm.get("dpfx") or "", "")).strip() if cm.get("dpfx") else ""
    mc_num = str(row.get(cm.get("dnum") or "", "")).strip() if cm.get("dnum") else ""
    phy_state = str(row.get(cm.get("state") or "phy_state", "")).strip().upper()
    name = str(row.get(cm.get("name") or "legal_name", "") or
               row.get(cm.get("dba") or "dba_name", "")).strip()
    street = str(row.get(cm.get("street") or "phy_street", "")).strip()
    city = str(row.get(cm.get("city") or "phy_city", "")).strip()
    return {
        "usdot": usdot, "company_name": name,
        "mc_number": f"{mc_prefix}-{mc_num}" if mc_prefix and mc_num else "",
        "phone": phone, "email": email if "@" in email else "",
        "address": f"{street}, {city}, {phy_state}".strip(", "),
        "formation_state": phy_state, "physical_state": phy_state,
        "fleet_size": power_units, "authority_grant_date": add_date_display,
        "lead_tier": tier, "early_warning_signal": "NONE",
    }


def _soql_timestamp(d):
    """Full ISO8601 SoQL timestamp literal — the conservative, always-valid
    form for floating_timestamp columns (a bare YYYY-MM-DD is accepted by
    some Socrata datasets but not guaranteed across all of them)."""
    return d.strftime("%Y-%m-%dT00:00:00.000")


def _fetch_dot_dataset(endpoint, where, limit, order="add_date DESC",
                       select_fields=None, col_map=None):
    carriers, offset, page_size = [], 0, 1000
    session = _requests_session()
    fields = select_fields or CENSUS_FIELDS
    for _ in range(10):
        if len(carriers) >= limit:
            break
        params = {"$limit": page_size, "$offset": offset, "$where": where,
                   "$order": order, "$select": fields}
        resp = fetch_with_retry(endpoint, params=params, session=session)
        if resp is None or resp.status_code != 200:
            code = resp.status_code if resp is not None else "no response"
            body = resp.text[:300] if resp is not None else ""
            log(f"  API error fetching {endpoint}: {code} — {body}", "WARNING")
            break
        rows = resp.json()
        if not rows:
            break
        for row in rows:
            if len(carriers) >= limit:
                break
            carrier = _row_to_carrier(row, None, col_map=col_map)
            if carrier and not usdot_exists(carrier["usdot"]):
                carriers.append(carrier)
        offset += page_size
        if len(rows) < page_size:
            break
        human_delay("short")
    return carriers


def _crossref_motus_authority(usdots):
    """Batch-check USDOT numbers against MOTUS (nakq-58th) for op_auth_status.

    MOTUS is an operating-authority dataset (not a carrier census), so it is
    used only to cross-reference authority status, never as the primary
    carrier source.  Returns {usdot_str: op_auth_status_str}.
    """
    if not usdots:
        return {}
    result = {}
    session = _requests_session()
    batch_size = 50
    for i in range(0, len(usdots), batch_size):
        batch = usdots[i:i + batch_size]
        usdot_list = ",".join(f"'{u}'" for u in batch)
        params = {
            "$where": f"usdot_number in({usdot_list})",
            "$select": "usdot_number,op_auth_status,op_auth_type,docket_number",
            "$limit": len(batch),
        }
        resp = fetch_with_retry(MOTUS_ENDPOINT, params=params, session=session)
        if resp and resp.status_code == 200:
            for row in resp.json():
                dot = str(row.get("usdot_number", "")).strip()
                status = str(row.get("op_auth_status", "")).strip().upper()
                if dot:
                    result[dot] = status
        if i + batch_size < len(usdots):
            human_delay("short")
    log(f"  MOTUS authority cross-ref: {len(result)}/{len(usdots)} carriers matched")
    return result


def fetch_motus_tier1(limit=200):
    """T1: Fresh carriers from Census (2-7 days), cross-referenced with MOTUS
    for operating authority status.  MOTUS (nakq-58th) is an authority dataset,
    not a carrier census — carrier data comes from Census (az4n-8mr2)."""
    today = datetime.now()
    start_d = today - timedelta(days=7)
    end_d = today - timedelta(days=2)
    start = start_d.strftime("%Y%m%d")
    end = end_d.strftime("%Y%m%d")
    where = (f"status_code='A' AND power_units::number>=1 AND power_units::number<=5 "
             f"AND (email_address IS NOT NULL OR phone IS NOT NULL) "
             f"AND add_date>='{start}' AND add_date<'{end}'")
    log(f"Fetching T1 from Census ({start_d.date()} to {end_d.date()}), target {limit}...")
    carriers = _fetch_dot_dataset(CENSUS_ENDPOINT, where, limit, col_map=CENSUS_COL_MAP)

    if carriers:
        usdots = [c["usdot"] for c in carriers if c.get("usdot")]
        auth_map = _crossref_motus_authority(usdots)
        for c in carriers:
            motus_status = auth_map.get(c["usdot"], "")
            if motus_status:
                if "ACTIVE" in motus_status or "AUTHORIZED" in motus_status:
                    c["property_authority"] = "ACTIVE"
                    c["early_warning_signal"] = "MOTUS_AUTH_ACTIVE"
                elif "PENDING" in motus_status:
                    c["property_authority"] = "PENDING"

    for c in carriers:
        c["lead_tier"] = "TIER1_NEW"
    log(f"  T1: {len(carriers)} qualifying carriers")
    return carriers


def fetch_census_tier2(limit=200):
    today = datetime.now()
    state = get_scrape_state()
    t2_last = state.get("TIER2_RECENT", {}).get("last_add_date")
    end_cutoff = (today - timedelta(days=90)).strftime("%Y%m%d")
    start_cutoff = (today - timedelta(days=8)).strftime("%Y%m%d")
    if t2_last:
        where = (f"status_code='A' AND power_units::number>=1 AND power_units::number<=5 "
                 f"AND (email_address IS NOT NULL OR phone IS NOT NULL) "
                 f"AND add_date<'{t2_last}' AND add_date>='{end_cutoff}'")
        log(f"Fetching CENSUS T2 (continuing before {t2_last}), target {limit}...")
    else:
        where = (f"status_code='A' AND power_units::number>=1 AND power_units::number<=5 "
                 f"AND (email_address IS NOT NULL OR phone IS NOT NULL) "
                 f"AND add_date>='{end_cutoff}' AND add_date<'{start_cutoff}'")
        log(f"Fetching CENSUS T2 (first run, 8-90 days), target {limit}...")
    carriers = _fetch_dot_dataset(CENSUS_ENDPOINT, where, limit, col_map=CENSUS_COL_MAP)
    for c in carriers:
        c["lead_tier"] = "TIER2_RECENT"
    if carriers:
        dates = [c["authority_grant_date"].replace("-", "") for c in carriers if c.get("authority_grant_date")]
        if dates:
            update_scrape_state("TIER2_RECENT", min(dates))
    log(f"  CENSUS T2: {len(carriers)} qualifying carriers")
    return carriers


def fetch_li_bmc91():
    today = datetime.now()
    start = _soql_timestamp(today - timedelta(days=2))
    where = f"effective_date>='{start}' AND ins_type_code='BMC-91'"

    log("Fetching L&I BMC-91 filings (early warning)...")
    try:
        resp = fetch_with_retry(LI_ENDPOINT, params={"$where": where, "$limit": 500})
        if resp is None or resp.status_code != 200:
            code = resp.status_code if resp is not None else "no response"
            body = resp.text[:300] if resp is not None else ""
            log(f"  BMC-91 fetch failed: {code} — {body}", "WARNING")
            return []
        rows = resp.json()
        usdots = [str(r.get("usdot_number", "")).strip() for r in rows if r.get("usdot_number")]
        log(f"  BMC-91: {len(usdots)} recent insurance filings")
        return usdots
    except Exception as e:
        log(f"  BMC-91 fetch error: {e}", "WARNING")
        return []


def fetch_boc3_filings():
    if not BOC3_ENDPOINT:
        log("  BOC-3 dataset endpoint not configured — skipping BOC3_FILED signal.", "WARNING")
        return []
    try:
        resp = fetch_with_retry(BOC3_ENDPOINT, params={
            "$select": "dot_number",
            "$limit": 5000,
        })
        if resp is None or resp.status_code != 200:
            log(f"  BOC-3 fetch failed (status={getattr(resp, 'status_code', 'None')})", "WARNING")
            return []
        rows = resp.json()
        dots = [str(r.get("dot_number", "")).strip() for r in rows if r.get("dot_number")]
        log(f"  BOC-3: fetched {len(dots)} filings for cross-reference")
        return dots
    except Exception as e:
        log(f"  BOC-3 fetch error: {e}", "WARNING")
        return []


def apply_early_warning_signals(carriers):
    bmc91 = set(fetch_li_bmc91())
    boc3 = set(fetch_boc3_filings())
    upgraded = 0
    for c in carriers:
        if c["usdot"] in bmc91:
            c["early_warning_signal"] = "INSURANCE_FILED"
            upgraded += 1
        elif c["usdot"] in boc3:
            c["early_warning_signal"] = "BOC3_FILED"
            upgraded += 1
    if upgraded:
        log(f"  Upgraded {upgraded} carriers with early warning signals")
    return carriers


# ═════════════════════════════════════════════════════════════
# FMCSA QCMobile API ENRICHMENT (no proxy, no Playwright)
# ═════════════════════════════════════════════════════════════
def enrich_from_safer(carrier):
    """FMCSA QCMobile API lookup — direct HTTP, no proxy needed."""
    usdot = carrier["usdot"]
    url = FMCSA_CARRIER_URL.format(usdot=usdot)
    try:
        resp = requests.get(url, timeout=15)
        if resp.status_code != 200:
            log(f"  QCMobile USDOT {usdot}: HTTP {resp.status_code}", "WARNING")
            carrier["property_authority"] = "UNKNOWN"
            carrier["authority_check_after"] = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")
            return carrier
        data = resp.json()
        content = data.get("content", [{}])
        if not content:
            carrier["property_authority"] = "UNKNOWN"
            carrier["authority_check_after"] = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")
            return carrier
        if isinstance(content, list):
            c = content[0].get("carrier", content[0])
        elif isinstance(content, dict):
            c = content.get("carrier", content)
        else:
            c = {}
        auth = str(c.get("commonAuthorityStatus", "") or c.get("allowedToOperate", "")).strip().upper()
        if auth in ("A", "ACTIVE", "Y"):
            carrier["property_authority"] = "ACTIVE"
            carrier["authority_check_after"] = ""
        elif auth in ("N", "I", "NOT_AUTHORIZED"):
            carrier["property_authority"] = "NOT_AUTHORIZED"
            try:
                grant = datetime.strptime(carrier.get("authority_grant_date", "")[:10], "%Y-%m-%d")
                carrier["authority_check_after"] = (grant + timedelta(days=21)).strftime("%Y-%m-%d")
            except Exception:
                carrier["authority_check_after"] = (datetime.now() + timedelta(days=21)).strftime("%Y-%m-%d")
        else:
            carrier["property_authority"] = "UNKNOWN"
            carrier["authority_check_after"] = (datetime.now() + timedelta(days=21)).strftime("%Y-%m-%d")
        pu = c.get("totalPowerUnits") or c.get("powerUnits")
        if pu:
            try:
                carrier["fleet_size"] = int(pu)
            except (ValueError, TypeError):
                pass
        mc = c.get("mcMxFfNumbers", [])
        if mc and isinstance(mc, list) and mc[0]:
            prefix = str(mc[0].get("prefix", "")).strip()
            number = str(mc[0].get("number", "")).strip()
            if prefix and number:
                carrier["mc_number"] = f"{prefix}-{number}"
        if not carrier.get("phone"):
            carrier["phone"] = str(c.get("phone", "")).strip()
        carrier["safety_rating"] = str(c.get("safetyRating", "NOT_RATED")).strip() or "NOT_RATED"
        log(f"  QCMobile USDOT {usdot}: Auth={carrier['property_authority']} Fleet={carrier.get('fleet_size','')} Safety={carrier['safety_rating']}")
        return carrier
    except Exception as e:
        log(f"  QCMobile API error USDOT {usdot}: {e}", "WARNING")
        carrier["property_authority"] = "UNKNOWN"
        carrier["safety_rating"] = "UNKNOWN"
        carrier["authority_check_after"] = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")
        return carrier


def enrich_carriers_from_safer(carriers):
    enriched = []
    skipped = 0
    for carrier in carriers:
        auth = carrier.get("property_authority", "UNKNOWN")
        if auth not in ("UNKNOWN", ""):
            log(f"  QCMobile skip USDOT {carrier['usdot']}: already has Auth:{auth} from MOTUS")
            skipped += 1
            enriched.append(carrier)
            continue
        carrier = enrich_from_safer(carrier)
        enriched.append(carrier)
    if skipped:
        log(f"  QCMobile cache: skipped {skipped} carriers with existing auth status")
    return enriched


# ═════════════════════════════════════════════════════════════
# CONTACT TIMING CALCULATOR
# ═════════════════════════════════════════════════════════════
def next_business_day_window(from_date):
    """Return next Tue/Wed/Thu on or after from_date."""
    d = from_date
    while d.weekday() not in (1, 2, 3):
        d += timedelta(days=1)
    return d


def _parse_date(s):
    if not s:
        return None
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def calculate_contact_timing(carrier):
    tier = carrier.get("lead_tier")
    today = datetime.now().date()
    auth = carrier.get("property_authority")
    ucc = carrier.get("ucc_status")
    early = carrier.get("early_warning_signal", "NONE")

    if tier == "TIER1_NEW":
        if auth == "ACTIVE":
            best_date = next_business_day_window(today)
            priority, pitch = "HOT", "FACTORING"
        else:
            check_after = _parse_date(carrier.get("authority_check_after")) or today
            best_date = next_business_day_window(check_after)
            priority, pitch = "WARM", "INTRO_ONLY"
        if early in ("INSURANCE_FILED", "BOC3_FILED") and priority != "HOT":
            best_date = next_business_day_window(today)
    elif tier == "TIER2_RECENT":
        if auth == "ACTIVE" and ucc == "NO_LIEN":
            best_date = next_business_day_window(today)
            priority, pitch = "HOT", "FACTORING"
        else:
            check_after = _parse_date(carrier.get("authority_check_after")) or today
            best_date = next_business_day_window(check_after)
            priority, pitch = "PENDING", "WAIT"
    elif tier == "EXPIRED_LIEN":
        best_date = next_business_day_window(today)
        priority, pitch = "HOT", "RE_ENGAGEMENT"
    else:
        best_date = next_business_day_window(today)
        priority, pitch = "PENDING", "WAIT"

    phone, email = bool(carrier.get("phone")), bool(carrier.get("email"))
    if phone and email:
        contact_method = "EMAIL_THEN_CALL"
    elif phone:
        contact_method = "CALL_ONLY"
    elif email:
        contact_method = "EMAIL_ONLY"
    else:
        contact_method = "UNREACHABLE"

    carrier["best_contact_date"] = best_date.strftime("%Y-%m-%d")
    carrier["best_contact_time"] = "9:00-11:00 AM EST"
    carrier["contact_priority"] = priority
    carrier["pitch_type"] = pitch
    carrier["contact_method"] = contact_method
    if priority == "HOT":
        carrier["lead_status"] = "HOT"
    return carrier


# ═════════════════════════════════════════════════════════════
# UCC CHECKER
# ═════════════════════════════════════════════════════════════
def get_formation_state(carrier):
    """Formation state per UCC §9-307; physical state is fallback only."""
    fs = (carrier.get("formation_state") or "").strip().upper()
    if fs:
        return fs, False
    return (carrier.get("physical_state") or "").strip().upper(), True


def _clean_company_name(name):
    return re.sub(
        r"\b(LLC|INC|CORP|LTD|CO|TRUCKING|TRANSPORT|LOGISTICS|FREIGHT|SERVICES|GROUP)\b",
        "", name.strip().upper(),
    ).strip()


def _detect_lien_status(content, full_name):
    """Classify UCC search result HTML as NO_LIEN / LIEN_FOUND / UNVERIFIABLE.

    LIEN_FOUND excludes a carrier from outreach entirely, so an ambiguous read
    defaults to UNVERIFIABLE rather than guessing. A short, suffix-stripped
    search term (e.g. "ABC" from "ABC Trucking LLC") is too likely to appear
    incidentally anywhere on the page to trust as a positive match — the
    detection anchor uses the full company name and requires a minimum length.
    """
    content_lower = content.lower()
    for phrase in ("no records", "no results", "not found", "0 records", "no filings", "no matches", "no data"):
        if phrase in content_lower:
            return "NO_LIEN"

    anchor = re.sub(r"[^\w\s]", "", full_name).strip().upper()
    anchor = anchor[:10] if len(anchor) > 10 else anchor
    if len(anchor) >= 6 and anchor in content.upper():
        return "LIEN_FOUND"
    return "UNVERIFIABLE"


def _ucc_florida_post(search_name, full_name):
    from playwright.sync_api import sync_playwright
    proxy_dict, proxy_idx = get_next_proxy()
    if proxy_dict is None:
        return "UNVERIFIABLE"
    log(f"  FL UCC: proxy={proxy_dict['server']} idx={proxy_idx} search='{search_name}'")
    ok = False
    browser = None
    context = None
    page = None
    try:
        with sync_playwright() as p:
            browser, context = launch_browser(p, proxy_dict=proxy_dict)
            page = context.new_page()
            Stealth().apply_stealth_sync(page)
            page.goto("https://www.floridasecuredtransactionregistry.com/UCCSearch.aspx",
                       timeout=120000, wait_until="commit")
            page.wait_for_timeout(10000)
            human_delay("read")
            human_mouse_move(page)
            human_scroll(page)
            human_delay("short")
            human_mouse_move(page)
            filled = False
            for sel in ("input[id*='DebtorName']", "input[name*='DebtorName']",
                        "input[name*='debtor']", "input[type='text']:first-of-type"):
                try:
                    page.wait_for_selector(sel, timeout=5000)
                    human_type(page, sel, search_name)
                    filled = True
                    break
                except Exception:
                    continue
            if not filled:
                log("  FL UCC: could not find debtor name field", "WARNING")
                return "UNVERIFIABLE"
            human_delay("think")
            submitted = False
            for sel in ("input[type='submit']", "button[type='submit']",
                        "input[value='Search']", "button:has-text('Search')"):
                try:
                    page.click(sel)
                    submitted = True
                    break
                except Exception:
                    continue
            if not submitted:
                page.keyboard.press("Enter")
            page.wait_for_timeout(5000)
            page.wait_for_load_state("networkidle", timeout=120000)
            content = page.content()
            ok = True
            return _detect_lien_status(content, full_name)
    except Exception as e:
        err_msg = str(e)
        if "ERR_TUNNEL_CONNECTION_FAILED" in err_msg:
            log(f"  FL UCC proxy tunnel failed — marking UNVERIFIABLE, no retry", "WARNING")
        else:
            log(f"  FL UCC error: {err_msg[:60]}", "WARNING")
        return "UNVERIFIABLE"
    finally:
        if page:
            try: page.close()
            except Exception: pass
        if context:
            try: context.close()
            except Exception: pass
        if browser:
            try: browser.close()
            except Exception: pass
        mark_proxy_result(proxy_idx, ok)


def _ucc_portal_search(state, url, search_term, proxy_dict, proxy_idx):
    """Navigate a UCC portal and submit a debtor-name search. Returns the result
    page HTML, or None if the portal could not be searched (no debtor-name field
    found, navigation error, proxy failure, etc.) — callers must treat None as
    UNVERIFIABLE, never as an empty/negative result."""
    from playwright.sync_api import sync_playwright

    if proxy_dict:
        log(f"  {state} UCC: proxy={proxy_dict['server']} idx={proxy_idx} search='{search_term}'")
    else:
        log(f"  {state} UCC: NO PROXY (will likely fail) search='{search_term}'", "WARNING")

    browser = None
    context = None
    page = None
    ok = False
    try:
        with sync_playwright() as p:
            browser, context = launch_browser(p, proxy_dict=proxy_dict, ignore_cert_errors=(state == "PA"))
            page = context.new_page()
            Stealth().apply_stealth_sync(page)
            page.goto(url, timeout=120000, wait_until="commit")
            page.wait_for_timeout(15000)
            human_delay("read")
            human_mouse_move(page)
            human_scroll(page)
            human_delay("short")
            human_mouse_move(page)

            selectors = [
                "input[name*='DebtorName']", "input[id*='DebtorName']",
                "input[name*='debtor']", "input[id*='debtor']",
                "input[name*='Debtor']", "input[name*='SearchName']",
                "input[name*='name']", "input[placeholder*='name']",
                "input[placeholder*='debtor']", "input[type='search']",
                "input[type='text']:first-of-type",
            ]
            filled = False
            for sel in selectors:
                try:
                    page.wait_for_selector(sel, timeout=5000)
                    human_type(page, sel, search_term)
                    filled = True
                    break
                except Exception:
                    continue

            if not filled:
                return None

            human_delay("think")
            submitted = False
            for sel in ("input[type='submit']", "button[type='submit']", "button:has-text('Search')", "input[value='Search']"):
                try:
                    page.click(sel)
                    submitted = True
                    break
                except Exception:
                    continue
            if not submitted:
                page.keyboard.press("Enter")

            page.wait_for_timeout(5000)
            page.wait_for_load_state("networkidle", timeout=120000)
            content = page.content()
            ok = True
            return content
    except Exception as e:
        err_msg = str(e)
        if "ERR_TUNNEL_CONNECTION_FAILED" in err_msg:
            log(f"  {state} UCC proxy tunnel failed — marking UNVERIFIABLE, no retry ({search_term})", "WARNING")
        else:
            log(f"  {state} UCC portal search error ({search_term}): {err_msg[:70]}", "WARNING")
        return None
    finally:
        if page:
            try: page.close()
            except Exception: pass
        if context:
            try: context.close()
            except Exception: pass
        if browser:
            try: browser.close()
            except Exception: pass
        mark_proxy_result(proxy_idx, ok)


def _ucc_playwright(state, search_name, full_name, proxy_dict, proxy_idx):
    url = UCC_PORTALS.get(state)
    if not url or url in ("FL_API", "SKIP"):
        return "UNVERIFIABLE"
    content = _ucc_portal_search(state, url, search_name, proxy_dict, proxy_idx)
    if content is None:
        return "UNVERIFIABLE"
    return _detect_lien_status(content, full_name)


def check_ucc_lien(company_name, formation_state, physical_state=""):
    state, used_fallback = get_formation_state({"formation_state": formation_state, "physical_state": physical_state})
    if used_fallback:
        log(f"  No formation state on file — using physical state {state} as fallback")
    if not state:
        return "UNVERIFIABLE"
    if state in TIER2_UCC_STATES:
        return "TIER2_STATE"
    if state not in UCC_PORTALS or UCC_PORTALS[state] == "SKIP":
        return "UNVERIFIABLE"

    search_name = _clean_company_name(company_name)
    human_delay("medium")
    if state == "FL":
        return _ucc_florida_post(search_name, company_name)

    proxy_dict, proxy_idx = get_next_proxy()
    if proxy_dict is None:
        return "UNVERIFIABLE"
    return _ucc_playwright(state, search_name, company_name, proxy_dict, proxy_idx)


def run_ucc_checker(limit=150):
    """UCC check — Tier 2 only, today's leads, never re-checked."""
    log("UCC CHECKER STARTED (Tier 2 — today's leads only)")
    today = datetime.now().strftime("%Y-%m-%d")
    conn = db()
    c = conn.cursor()
    c.execute(
        "SELECT usdot, company_name, formation_state, physical_state FROM leads_tier2_recent "
        "WHERE ucc_checked_date IS NULL AND date(date_added)=? LIMIT ?",
        (today, limit),
    )
    pending = c.fetchall()
    conn.close()

    log(f"UCC PENDING: {len(pending)} Tier 2 leads from today ({today})")
    checked = 0
    for row in pending:
        result = check_ucc_lien(row["company_name"], row["formation_state"], row["physical_state"])
        update_ucc_status(row["usdot"], "TIER2_RECENT", result)
        checked += 1
        log(f"  [{result}] {row['company_name'][:40]}")
    log(f"UCC CHECKER COMPLETE — {checked} checked")
    return checked


# ═════════════════════════════════════════════════════════════
# AUTH RECHECK
# ═════════════════════════════════════════════════════════════
def run_auth_recheck():
    log("=" * 55)
    log("AUTHORITY RE-CHECK STARTED")
    log("=" * 55)
    today = datetime.now().strftime("%Y-%m-%d")
    conn = db()
    c = conn.cursor()
    pending = []
    c.execute(
        "SELECT usdot, company_name, property_authority, authority_check_after, "
        "'leads_tier2_recent' AS tbl, 'TIER2_RECENT' AS tier FROM leads_tier2_recent "
        "WHERE property_authority IN ('NOT_AUTHORIZED','UNKNOWN') AND lead_status!='STALLED' "
        "AND date(date_added)=?",
        (today,),
    )
    pending.extend(c.fetchall())
    c.execute(
        "SELECT usdot, company_name, property_authority, authority_check_after, "
        "'leads_tier1_new' AS tbl, 'TIER1_NEW' AS tier FROM leads_tier1_new "
        "WHERE property_authority IN ('NOT_AUTHORIZED','UNKNOWN') AND lead_status!='STALLED' "
        "AND authority_check_after IS NOT NULL AND authority_check_after<=?",
        (today,),
    )
    pending.extend(c.fetchall())
    conn.close()

    log(f"Found {len(pending)} leads due for authority re-check")
    results = {"HOT": 0, "PENDING": 0, "STALLED": 0, "UNKNOWN": 0}

    for row in pending:
        carrier = {"usdot": row["usdot"], "company_name": row["company_name"],
                   "authority_grant_date": "", "lead_tier": row["tier"]}
        carrier = enrich_from_safer(carrier)
        new_auth = carrier["property_authority"]

        conn = db()
        c = conn.cursor()
        if new_auth == "ACTIVE":
            calc = calculate_contact_timing({**dict(row), "lead_tier": row["tier"], "property_authority": "ACTIVE",
                                              "phone": "x", "email": "x"})
            c.execute(
                f"UPDATE {row['tbl']} SET property_authority='ACTIVE', authority_check_after=NULL, "
                f"lead_status='HOT', contact_priority='HOT', pitch_type='FACTORING', "
                f"best_contact_date=?, best_contact_time=? WHERE usdot=?",
                (calc["best_contact_date"], calc["best_contact_time"], row["usdot"]),
            )
            results["HOT"] += 1
        elif new_auth == "NOT_AUTHORIZED":
            try:
                days_past = (datetime.now() - datetime.strptime((row["authority_check_after"] or today)[:10], "%Y-%m-%d")).days
            except Exception:
                days_past = 0
            if days_past > 60:
                c.execute(f"UPDATE {row['tbl']} SET lead_status='STALLED', contact_priority='STALLED' WHERE usdot=?", (row["usdot"],))
                results["STALLED"] += 1
            else:
                next_check = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")
                c.execute(f"UPDATE {row['tbl']} SET property_authority='NOT_AUTHORIZED', authority_check_after=? WHERE usdot=?",
                          (next_check, row["usdot"]))
                results["PENDING"] += 1
        else:
            next_check = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")
            c.execute(f"UPDATE {row['tbl']} SET authority_check_after=? WHERE usdot=?", (next_check, row["usdot"]))
            results["UNKNOWN"] += 1
        conn.commit()
        conn.close()

    log("=" * 55)
    log(f"AUTH RE-CHECK COMPLETE — HOT:{results['HOT']} PENDING:{results['PENDING']} "
        f"STALLED:{results['STALLED']} UNKNOWN:{results['UNKNOWN']}")
    log("=" * 55)
    return results


# ═════════════════════════════════════════════════════════════
# EXPIRED LIEN MODULE
# ═════════════════════════════════════════════════════════════
def _extract_date_from_text(text):
    """Best-effort date extraction from a table row's plain text. Tries the
    common formats state UCC portals render (ISO, US slash, US dash)."""
    patterns = [
        (r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", "%Y-%m-%d"),
        (r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", "%m/%d/%Y"),
        (r"\b(\d{1,2})-(\d{1,2})-(\d{4})\b", "%m-%d-%Y"),
        (r"\b(\d{1,2})/(\d{1,2})/(\d{2})\b", "%m/%d/%y"),
    ]
    for pattern, fmt in patterns:
        m = re.search(pattern, text)
        if m:
            try:
                return datetime.strptime(m.group(0), fmt).date()
            except ValueError:
                continue
    return None


def _search_expired_liens_state(state, url, month_start, month_end):
    """Broad debtor-name search using common trucking keywords, since most state
    UCC portals expose name search on the landing page but not a date-range
    filter. Returns a de-duplicated list of qualifying liens (status +
    in-range filing date extracted per-row), or None if the portal could not
    be searched at all with ANY keyword — callers must treat None as
    UNVERIFIABLE for this state, never as a silent empty result."""
    month_start_d = datetime.strptime(month_start, "%Y-%m-%d").date()
    month_end_d = datetime.strptime(month_end, "%Y-%m-%d").date()

    any_success = False
    seen = set()
    liens = []
    for term in EXPIRED_LIEN_SEARCH_TERMS:
        proxy_dict, proxy_idx = get_next_proxy()
        content = _ucc_portal_search(state, url, term, proxy_dict, proxy_idx)
        if content is None:
            continue
        any_success = True
        for lead in _parse_expired_liens_from_html(content, state, month_start_d, month_end_d):
            key = lead["company_name"].upper()
            if key in seen:
                continue
            seen.add(key)
            liens.append(lead)
        human_delay("medium")

    if not any_success:
        log(f"  {state}: UNVERIFIABLE — portal could not be searched with any keyword", "WARNING")
        return None
    return liens


def _parse_expired_liens_from_html(html, state, month_start_d, month_end_d):
    liens = []
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.IGNORECASE | re.DOTALL)
    for row in rows:
        row_text = re.sub(r"<[^>]+>", " ", row)
        row_lower = row_text.lower()
        status_found = next((s.upper() for s in EXPIRED_STATUSES if s in row_lower), None)
        if not status_found or ("active" in row_lower and "inactive" not in row_lower):
            continue

        name_match = re.search(
            r"<td[^>]*>([A-Z][A-Z0-9\s&',\.\-]{4,60}(?:LLC|INC|CORP|LTD|CO|TRUCKING|TRANSPORT|LOGISTICS)\.?)\s*</td>",
            row, re.IGNORECASE,
        )
        if not name_match:
            continue
        company_name = name_match.group(1).strip()
        skip_kw = ("BANK", "FINANCIAL", "CREDIT", "INSURANCE", "REAL ESTATE", "MEDICAL", "DENTAL", "RESTAURANT", "FARM EQUIPMENT")
        if any(kw in company_name.upper() for kw in skip_kw):
            continue

        # No server-side date filter was applied (broad keyword search), so the
        # row's own filing date must be extracted and checked against the
        # target month — never assume the requested month applies.
        filing_date = _extract_date_from_text(row_text)
        if not filing_date or not (month_start_d <= filing_date < month_end_d):
            continue

        liens.append({"company_name": company_name, "lien_status": status_found,
                       "lien_state": state, "lien_filing_date": filing_date.strftime("%Y-%m-%d")})
    return liens


def _enrich_expired_lien(lead):
    company_name = lead.get("company_name", "")
    if not company_name:
        return None
    search_name = re.sub(r"[^\w\s]", "", company_name).strip()
    url = FMCSA_NAME_URL.format(name=requests.utils.quote(search_name))
    try:
        resp = requests.get(url, timeout=15)
        if resp.status_code != 200:
            log(f"  Expired lien QCMobile name lookup failed for '{company_name[:30]}': HTTP {resp.status_code}", "WARNING")
            return None
        data = resp.json()
        content = data.get("content", [])
        if not content:
            return None
        if isinstance(content, list):
            c = content[0].get("carrier", content[0])
        elif isinstance(content, dict):
            c = content.get("carrier", content)
        else:
            c = {}
        usdot = str(c.get("dotNumber", "")).strip()
        if not usdot or usdot_exists(usdot):
            return None
        pu = c.get("totalPowerUnits") or c.get("powerUnits") or 0
        try:
            fleet = int(pu)
        except (ValueError, TypeError):
            fleet = 0
        if not (1 <= fleet <= 10):
            return None
        phone = str(c.get("phone", "")).strip()
        email = str(c.get("email", "")).strip().lower()
        if not phone and not (email and "@" in email):
            return None
        carrier = {
            "usdot": usdot, "company_name": company_name, "mc_number": "",
            "phone": phone, "email": email, "address": "",
            "formation_state": lead.get("lien_state", ""), "physical_state": lead.get("lien_state", ""),
            "fleet_size": fleet, "authority_grant_date": "",
            "lien_filing_date": lead.get("lien_filing_date", ""), "lien_status": lead.get("lien_status", ""),
            "lien_state": lead.get("lien_state", ""), "lead_tier": "EXPIRED_LIEN",
        }
        auth = str(c.get("commonAuthorityStatus", "") or c.get("allowedToOperate", "")).strip().upper()
        if auth in ("A", "ACTIVE", "Y"):
            carrier["property_authority"] = "ACTIVE"
        elif auth in ("N", "I", "NOT_AUTHORIZED"):
            carrier["property_authority"] = "NOT_AUTHORIZED"
        else:
            carrier["property_authority"] = "UNKNOWN"
        carrier["safety_rating"] = str(c.get("safetyRating", "NOT_RATED")).strip() or "NOT_RATED"
        log(f"  Expired lien QCMobile '{company_name[:30]}': USDOT={usdot} Auth={carrier['property_authority']} Fleet={fleet}")
        return carrier
    except Exception as e:
        log(f"  Expired lien QCMobile error for '{company_name[:30]}': {e}", "WARNING")
        return None


def run_expired_liens(limit=100):
    log("=" * 55)
    log("EXPIRED LIEN MODULE STARTED")
    state_data = get_scrape_state()
    current_month = state_data.get("EXPIRED_LIEN_MONTH", "2023-01")
    log(f"Searching month: {current_month} across {len(EXPIRED_LIEN_STATES)} states")
    log("=" * 55)

    try:
        month_dt = datetime.strptime(current_month, "%Y-%m")
    except Exception:
        month_dt = datetime(2023, 1, 1)
    month_start = month_dt.strftime("%Y-%m-01")
    month_end = (month_dt.replace(day=1) + timedelta(days=32)).replace(day=1).strftime("%Y-%m-01")

    session_id = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    total_found = total_saved = 0
    unverifiable_states = []

    for state in EXPIRED_LIEN_STATES:
        if total_saved >= limit:
            break
        url = UCC_PORTALS.get(state)
        if not url or url in ("FL_API", "SKIP"):
            continue
        log(f"  Searching {state} for {current_month} expired liens...")
        leads = _search_expired_liens_state(state, url, month_start, month_end)
        if leads is None:
            unverifiable_states.append(state)
            continue
        total_found += len(leads)

        for lead in leads:
            if total_saved >= limit:
                break
            enriched = _enrich_expired_lien(lead)
            if not enriched:
                continue
            enriched = calculate_contact_timing(enriched)
            if save_expired_lien(enriched, session_id):
                total_saved += 1
                log(f"  [EXP] {enriched.get('company_name','')[:40]} ({state}) "
                    f"Fleet:{enriched.get('fleet_size','')} Lien:{lead.get('lien_status','')}")
        human_delay("medium")

    next_month = advance_expired_lien_month()
    log("=" * 55)
    log(f"EXPIRED LIEN MODULE COMPLETE — month:{current_month} found:{total_found} "
        f"saved:{total_saved} next_month:{next_month}")
    if unverifiable_states:
        log(f"  UNVERIFIABLE this run: {', '.join(unverifiable_states)}", "WARNING")
    log("=" * 55)
    return total_saved


# ═════════════════════════════════════════════════════════════
# MAIN SCRAPE ORCHESTRATOR (MOTUS + CENSUS + SAFER)
# ═════════════════════════════════════════════════════════════
def run_scrape(limit=200):
    start_time = time.time()
    session_id = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    log("=" * 55)
    log(f"SCRAPE STARTED — session {session_id} — limit {limit}")
    log("=" * 55)

    per_tier = max(limit // 2, 10)
    carriers = fetch_motus_tier1(per_tier) + fetch_census_tier2(per_tier)
    if not carriers:
        log("No carriers retrieved. Check connection / DOT API status.", "WARNING")
        log_scrape_run("scrape", 0, 0, int(time.time() - start_time), "NO_DATA")
        return session_id

    carriers = apply_early_warning_signals(carriers)
    log(f"Retrieved {len(carriers)} carriers — enriching via SAFER...")
    carriers = enrich_carriers_from_safer(carriers)

    saved = {"TIER1_NEW": 0, "TIER2_RECENT": 0}
    for carrier in carriers:
        tier = carrier["lead_tier"]
        carrier = calculate_contact_timing(carrier)
        if save_lead(carrier, tier, session_id):
            saved[tier] = saved.get(tier, 0) + 1
            log(f"  [{tier}] {carrier.get('company_name','')[:35]:<37} USDOT:{carrier.get('usdot','')} "
                f"Auth:{carrier.get('property_authority','')} Method:{carrier.get('contact_method','')}")

    duration = int(time.time() - start_time)
    total_saved = sum(saved.values())
    log("=" * 55)
    log(f"SCRAPE COMPLETE in {duration}s — T1:{saved['TIER1_NEW']} T2:{saved['TIER2_RECENT']} Total:{total_saved}")
    log("=" * 55)
    log_scrape_run("scrape", len(carriers), total_saved, duration, "OK")
    return session_id


# ═════════════════════════════════════════════════════════════
# CSV EXPORT
# ═════════════════════════════════════════════════════════════
def _export_sort_key(row):
    auth = row.get("property_authority", "")
    ucc = row.get("ucc_status", "")
    method = row.get("contact_method", "")
    early = row.get("early_warning_signal", "NONE")
    tier = row.get("lead_tier", "")
    is_hot = row.get("lead_status") == "HOT" or auth == "ACTIVE"

    if is_hot and ucc == "NO_LIEN":
        return {"EMAIL_THEN_CALL": 0, "CALL_ONLY": 1, "EMAIL_ONLY": 2}.get(method, 2)
    if is_hot and (ucc in ("UNVERIFIABLE", "PENDING", "TIER2_STATE") or tier == "TIER1_NEW"):
        return 3
    if early in ("INSURANCE_FILED", "BOC3_FILED"):
        return 4
    if row.get("contact_priority") == "PENDING" and ucc == "NO_LIEN":
        return 5
    return 6


def export_leads_to_csv(output_path, today_only=False):
    conn = db()
    c = conn.cursor()
    today = datetime.now().strftime("%Y-%m-%d")
    all_rows = []
    for table in ("leads_tier1_new", "leads_tier2_recent"):
        query = f"SELECT * FROM {table} WHERE lead_status!='STALLED' AND ucc_status!='LIEN_FOUND'"
        if today_only:
            query += " AND date(date_added)=?"
            c.execute(query, (today,))
        else:
            c.execute(query)
        all_rows.extend(dict(r) for r in c.fetchall())
    conn.close()

    all_rows.sort(key=_export_sort_key)
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(all_rows)
    return len(all_rows), output_path


def export_expired_liens_csv(output_path):
    conn = db()
    c = conn.cursor()
    c.execute("SELECT * FROM leads_expired_lien WHERE lead_status!='STALLED' ORDER BY date_added DESC")
    rows = [dict(r) for r in c.fetchall()]
    conn.close()
    fieldnames = [col for col in CSV_COLUMNS if col not in ("authority_check_after", "ucc_status", "ucc_checked_date")] + \
                 ["lien_filing_date", "lien_status", "lien_state"]
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows), output_path


def run_export(scope):
    today = datetime.now().strftime("%Y-%m-%d")
    if scope == "today":
        path = f"{EXPORT_DIR}/ready_to_send_{today}.csv"
        count, path = export_leads_to_csv(path, today_only=True)
    elif scope == "all":
        path = f"{EXPORT_DIR}/all_leads_{today}.csv"
        count, path = export_leads_to_csv(path, today_only=False)
    elif scope == "expired":
        path = f"{EXPORT_DIR}/expired_liens_{today}.csv"
        count, path = export_expired_liens_csv(path)
    else:
        raise ValueError(f"Unknown export scope: {scope}")
    log(f"Exported {count} leads to {path}")
    return count, path


# ═════════════════════════════════════════════════════════════
# DAILY PIPELINE
# ═════════════════════════════════════════════════════════════
def run_daily(limit=200):
    check_disk_space()
    acquire_lock()
    try:
        backup_db()
        session_id = run_scrape(limit)
        run_auth_recheck()
        run_ucc_checker()
        run_expired_liens(limit=min(limit, 50))
        count, path = run_export("today")
        email_csv_with_retry(path, EMAIL_RECIPIENT)
        log(f"DAILY PIPELINE COMPLETE — session {session_id}, {count} leads exported")
    finally:
        release_lock()


# ═════════════════════════════════════════════════════════════
# STATS
# ═════════════════════════════════════════════════════════════
def print_stats():
    counts = get_counts()
    state = get_scrape_state()
    print("=" * 55)
    print("CARRIERHIVE DB STATS")
    print("=" * 55)
    print(f"Tier 1 New:          {counts['tier1_new']}  (HOT: {counts['tier1_hot']}, STALLED: {counts['tier1_stalled']})")
    print(f"Tier 2 Recent:       {counts['tier2_recent']}  (HOT: {counts['tier2_hot']}, STALLED: {counts['tier2_stalled']})")
    print(f"Expired Liens:       {counts['expired_lien']}")
    print(f"Lien Found (T2):     {counts['lien_found']}")
    print(f"Contact methods T1:  {counts['tier1_by_method']}")
    print("-" * 55)
    for tier in ("TIER1_NEW", "TIER2_RECENT"):
        s = state.get(tier, {})
        print(f"{tier}: last_add_date={s.get('last_add_date')} total_pulled={s.get('total_pulled')}")
    print(f"Expired lien month tracker: {state.get('EXPIRED_LIEN_MONTH')}")
    print("=" * 55)


# ═════════════════════════════════════════════════════════════
# CLI
# ═════════════════════════════════════════════════════════════
def main():
    parser = argparse.ArgumentParser(description="CarrierHive VPS Scraper")
    parser.add_argument("--mode", choices=["daily", "scrape", "auth-recheck", "ucc", "expired-liens"])
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--export", choices=["today", "all", "expired"])
    parser.add_argument("--stats", action="store_true")
    parser.add_argument("--test-proxies", action="store_true")
    args = parser.parse_args()

    init_db()
    _validate_proxies()

    if args.stats:
        print_stats()
        return
    if args.test_proxies:
        test_all_proxies()
        return
    if args.export:
        run_export(args.export)
        return

    if args.mode == "daily":
        run_daily(args.limit)
    elif args.mode == "scrape":
        run_scrape(args.limit)
    elif args.mode == "auth-recheck":
        run_auth_recheck()
    elif args.mode == "ucc":
        run_ucc_checker(args.limit)
    elif args.mode == "expired-liens":
        run_expired_liens(args.limit)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
