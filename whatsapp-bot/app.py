#!/usr/bin/env python3
"""
Tinsukia Division WhatsApp → Google Sheet Bot
Gemini is free to understand any messy format.
Clean, deployable, error-resistant.
"""

import os
import sys
import re
import json
import time
import base64
import random
import threading
import contextlib
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, time as dt_time
from flask import Flask, request, jsonify
import requests
import gspread
from gspread.utils import rowcol_to_a1
from google.oauth2.service_account import Credentials

# ---------- Force IPv4 (Render often black-holes IPv6) ----------
if os.environ.get("FORCE_IPV4", "1") != "0":
    try:
        import socket as _socket
        import urllib3.util.connection as _u3c
        _u3c.HAS_IPV6 = False
        _u3c.allowed_gai_family = lambda: _socket.AF_INET
    except Exception:
        pass

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

app = Flask(__name__)

# ===================== ENVIRONMENT =====================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
SHEET_NAME = os.environ.get("GOOGLE_SHEET_NAME") or os.environ.get("SHEET_NAME", "Commercial Position TSK Div NEW")
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN") or os.environ.get("SECRET_TOKEN", "")
WHATSAPP_TOKEN = (os.environ.get("META_TOKEN") or os.environ.get("WHATSAPP_TOKEN") or os.environ.get("BOT_TOKEN") or "")
PHONE_NUMBER_ID = (os.environ.get("PHONE_NUMBER_ID") or os.environ.get("WHATSAPP_PHONE_NUMBER_ID") or "").strip()
GOOGLE_CREDENTIALS_B64 = os.environ.get("GOOGLE_CREDENTIALS_B64", "")
GOOGLE_CREDENTIALS_STR = os.environ.get("GOOGLE_CREDENTIALS", "")

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_REVIEW_MODEL = os.environ.get("GEMINI_REVIEW_MODEL", "gemini-2.5-pro")
GEMINI_THINK_FAST = int(os.environ.get("GEMINI_THINK_FAST", "1024"))
GEMINI_THINK_DEEP = int(os.environ.get("GEMINI_THINK_DEEP", "8192"))
GEMINI_MAX_OUT = int(os.environ.get("GEMINI_MAX_OUT", "32768"))
GEMINI_TIMEOUT = int(os.environ.get("GEMINI_TIMEOUT", "45"))
GEMINI_CONNECT_TIMEOUT = int(os.environ.get("GEMINI_CONNECT_TIMEOUT", "8"))
GEMINI_TOTAL_BUDGET = int(os.environ.get("GEMINI_TOTAL_BUDGET", "70"))
GEMINI_FALLBACK_MODELS = os.environ.get("GEMINI_FALLBACK_MODELS", "gemini-2.5-flash-lite,gemini-2.0-flash")
GOOGLE_TIMEOUT = int(os.environ.get("GOOGLE_TIMEOUT", "30"))
PROCESS_LOCK_TIMEOUT = int(os.environ.get("PROCESS_LOCK_TIMEOUT", "120"))
LEASE_SECS = int(os.environ.get("LEASE_SECS", "100"))
SHEET_OP_TIMEOUT = int(os.environ.get("SHEET_OP_TIMEOUT", "75"))
EXTRACT_TIMEOUT = int(os.environ.get("EXTRACT_TIMEOUT", "150"))
MSG_WORKERS = int(os.environ.get("MSG_WORKERS", "3"))
GEMINI_PARALLEL = int(os.environ.get("GEMINI_PARALLEL", "4"))
SEND_REPLY = os.environ.get("SEND_REPLY", "0") != "0"
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v20.0")
IWOW_GRACE_HOUR = int(os.environ.get("IWOW_GRACE_HOUR", "2"))

SHEET_LOCK_FILE = "/tmp/sheet_update.lock"
OSOP_LOCK_FILE = "/tmp/osop_update.lock"
IWOW_LOCK_FILE = "/tmp/iwow_update.lock"

# ===================== STATIONS =====================
STATION_ALIASES = {
    "DBRT": ["DBRT", "DIBRUGARH TOWN"],
    "DBRG": ["DBRG", "DIBRUGARH", "DIBRUGARH JN"],
    "NTSK": ["NTSK", "NEW TINSUKIA", "NEW TINSUKIA JN", "NEWTINSUKIA", "NEW TINSUKIA JUNCTION"],
    "TSK": ["TSK", "TINSUKIA", "TINSUKIA JN", "TIN SUKIA", "TINSUKIA TOWN"],
    "MXN": ["MXN", "MARIANI", "MARIANI JN"],
    "JTTN": ["JTTN", "JORHAT TOWN", "JORHAT"],
    "SRTN": ["SRTN", "SIBSAGAR TOWN", "SIVASAGAR TOWN", "SIBSAGAR", "SIVASAGAR"],
    "SLGR": ["SLGR", "SIMALUGURI", "SIMALUGURI JN"],
    "GLGT": ["GLGT", "GOLAGHAT"],
    "MRHT": ["MRHT", "MORANHAT", "MORAN HAT"],
    "NAM": ["NAM", "NAMRUP"],
    "NHK": ["NHK", "NAHARKATIYA", "NAHARKATIA"],
    "FKG": ["FKG", "FURKATING", "FURKATING JN"],
    "AGI": ["AGI", "AMGURI", "AMGURI JN", "AMGURI JUNCTION"],
    "DJG": ["DJG", "DULIAJAN"],
    "LEDO": ["LEDO"],
    "MRG": ["MRG", "MARGHERITA"],
    "DBY": ["DBY", "DIGBOI"],
    "MJN": ["MJN", "MAKUM", "MAKUM JN"],
    "TTB": ["TTB", "TITABAR"],
    "BOJ": ["BOJ", "BHOJO"],
    "BFD": ["BFD", "BORHAT"],
    "SPK": ["SPK", "SAPEKHATI"],
    "CHB": ["CHB", "CHABUA"],
    "SPTR": ["SPTR", "SILAPATHAR"],
    "DMC": ["DMC", "DHEMAJI"],
    "MZS": ["MZS", "MURKONGSELEK", "MURKONG SELEK"],
    "NLP": ["NLP", "NORTH LAKHIMPUR", "N LAKHIMPUR", "NORTHLAKHIMPUR"],
    "LBI": ["LBI", "LILABARI"],
    "BGND": ["BGND", "BAGINADI", "BOGINADI"],
    "LMY": ["LMY", "LAIMEKURI"],
    "SRPN": ["SRPN", "SRIPANI"],
    "SMCP": ["SMCP", "SIMEN CHAPARI", "SIMENCHAPARI"],
    "TQM": ["TQM", "TELAM"],
    "GOM": ["GOM", "GOGAMUKH"],
    "BDLN": ["BDLN", "BORDOLONI"],
    "CKW": ["CKW", "CHALKHOA"],
    "LHL": ["LHL", "LAHOAL"],
    "DKM": ["DKM", "DIKOM"],
    "PNT": ["PNT", "PANITOLA"],
    "TII": ["TII", "TINGRAI"],
    "LXA": ["LXA", "LAKSWA", "LAKUA"],
    "SFR": ["SFR", "SAFRAI"],
    "SLX": ["SLX", "SELENG HAT", "SELENGHAT"],
    "NMT": ["NMT", "NAMTIALI"],
    "ROING": ["ROING"],
    "TEZU": ["TEZU"],
    "CGF": ["CGF", "CHARIALI"],
    "DMGN": ["DMGN", "DHAMALGAON", "DHAMALGAON JN"],
    "TNGN": ["TNGN", "TANGANI"],
    "NSBG": ["NSBG", "NEW SISIBORGAON", "SISIBORGAON"],
    "KOWN": ["KOWN", "KHOWANG"],
    "NCH": ["NCH", "NAKACHARI"],
    "CMA": ["CMA", "CINNAMARA"],
    "KXL": ["KXL", "KAMARBANDHA ALI", "KAMARBANDHAALI"],
    "BBGN": ["BBGN", "BARUA BAMUNGAON", "BARUABAMUNGAON"],
    "BLMR": ["BLMR", "BHALUKMARA"],
    "NMGY": ["NMGY", "NUMALIGARH"],
    "KRHT": ["KRHT", "KHARAHAT"],
    "CCIB": ["CCIB", "CHANDI CHOWK", "CHANDICHOWKI"],
    "MRLB": ["MRLB", "MAL BAZAR", "MALBAZAR", "MAL JUNCTION", "MAL JN"],
    "BLZ": ["BLZ", "BADARPUR", "BADARPUR JN"],
    "FCGC": ["FCGC", "FCI SIDING"],
    "KNNN": ["KNNN", "KANNN", "KANUN"],
}

STATION_OFFICIAL = {
    "DBRT": "Dibrugarh Town", "DBRG": "Dibrugarh", "NTSK": "New Tinsukia Jn",
    "TSK": "Tinsukia Jn", "MXN": "Mariani Jn", "JTTN": "Jorhat Town",
    "SRTN": "Sibsagar Town", "SLGR": "Simaluguri Jn", "GLGT": "Golaghat",
    "MRHT": "Moranhat", "NAM": "Namrup", "NHK": "Naharkatiya",
    "FKG": "Furkating Jn", "AGI": "Amguri", "DJG": "Duliajan",
    "LEDO": "Ledo", "MRG": "Margherita", "DBY": "Digboi",
    "MJN": "Makum Jn", "TTB": "Titabar", "BOJ": "Bhojo",
    "BFD": "Borhat", "SPK": "Sapekhati", "CHB": "Chabua",
    "SPTR": "Silapathar", "DMC": "Dhemaji", "MZS": "Murkongselek",
    "NLP": "North Lakhimpur", "LBI": "Lilabari", "BGND": "Baginadi",
    "LMY": "Laimekuri", "SRPN": "Sripani", "SMCP": "Simen Chapari",
    "TQM": "Telam", "GOM": "Gogamukh", "BDLN": "Bordoloni",
    "CKW": "Chalkhoa", "LHL": "Lahoal", "DKM": "Dikom",
    "PNT": "Panitola", "TII": "Tingrai", "LXA": "Lakua",
    "SFR": "Safrai", "SLX": "Seleng Hat", "NMT": "Namtiali",
    "ROING": "Roing", "TEZU": "Tezu", "CGF": "Chariali",
    "DMGN": "Dhamalgaon Jn", "TNGN": "Tangani", "NSBG": "New Sisiborgaon",
    "KOWN": "Khowang", "NCH": "Nakachari", "CMA": "Cinnamara",
    "KXL": "Kamarbandha Ali", "BBGN": "Barua Bamungaon", "BLMR": "Bhalukmara",
    "NMGY": "Numaligarh", "KRHT": "Kharahat", "CCIB": "CCIB",
    "MRLB": "Mal Bazar", "BLZ": "Badarpur Jn", "FCGC": "FCI Siding",
    "KNNN": "Kanun",
}

ALL_STATIONS = list(STATION_ALIASES.keys())

# Column maps (exact from original)
PRS_COLS = {"TKT": 4, "PASS": 5, "C/TKT": 6, "C/PASS": 7, "REF": 8, "NET": 9, "VCH": 10, "POS": 11, "UPI": 12}
UTS_COLS_NU = {"PF": 14, "TKT": 16, "PASS": 17, "NET": 18, "MR": 19, "MR AMT": 20, "UPI": 21}

GROUP_A_STATIONS = ["CGF", "DMGN", "TNGN", "NSBG", "KOWN", "NCH", "CMA", "KXL", "BBGN", "BLMR", "NMGY", "KRHT"]
GROUP_A_COLS = {"TKT": 4, "PASS": 5, "NET": 9, "UPI": 12}
GROUP_A_NAME_COLS, GROUP_A_ROWS = (3, 2), (36, 47)

GROUP_B_STATIONS = ["LBI", "BGND", "LMY", "SRPN", "SMCP", "TQM", "GOM", "BDLN", "CKW", "LHL",
                    "DKM", "PNT", "TII", "LXA", "SFR", "SLX", "NMT"]
GROUP_B_COLS = {"PF": 14, "TKT": 16, "PASS": 17, "NET": 18, "MR": 19, "MR AMT": 20, "UPI": 21}
GROUP_B_NAME_COLS, GROUP_B_ROWS = (13,), (31, 47)

C_COL_UTS_MAP = {"TKT": 4, "PASS": 5, "NET": 9, "UPI": 12, "PF": 8, "MR": 19, "MR AMT": 20}
SMALL_STATIONS = set(GROUP_A_STATIONS)
GROUP_A_SET = set(GROUP_A_STATIONS)
GROUP_B_SET = set(GROUP_B_STATIONS)

PRS_ONLY_FIELDS = {"C/TKT", "C/PASS", "VCH", "POS", "REF"}
UTS_ONLY_FIELDS = {"PF", "MR", "MR AMT"}
NEGATIVE_ALLOWED_FIELDS = {"NET"}
CONTAINER_WAGON_CODES = {"BLC", "BFKN", "BLL", "BLH", "BLCN", "BLCA", "BLLA", "CFN", "CONTR", "CONT"}

FIELD_ALIASES = {
    "TICKET": "TKT", "TICKETS": "TKT", "TKTS": "TKT", "TCKT": "TKT",
    "PSG": "PASS", "PSGR": "PASS", "PASSENGER": "PASS", "PASSENGERS": "PASS",
    "PSGN": "PASS", "PSGF": "PASS", "PSNGR": "PASS",
    "CTKT": "C/TKT", "C TKT": "C/TKT", "CPASS": "C/PASS", "C PASS": "C/PASS",
    "MRAMT": "MR AMT", "MR_AMT": "MR AMT", "REFUND": "REF", "RFD": "REF",
    "ECASH": "UPI", "E CASH": "UPI", "UPI QR": "UPI", "QR": "UPI",
    "NET CASH": "NET", "CASH": "NET", "PLATFORM": "PF",
    "C/T": "C/TKT", "C/P": "C/PASS", "CT": "C/TKT", "CP": "C/PASS",
    "VOU": "VCH", "VOUCHER": "VCH", "AMT": "NET", "AMOUNT": "NET",
}
KNOWN_FIELDS = set(PRS_COLS) | set(UTS_COLS_NU)

# ===================== HELPERS =====================
def ist_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
    except Exception:
        return datetime.utcnow() + timedelta(hours=5, minutes=30)

def _clean_num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        s = str(v).strip().replace(",", "").replace("₹", "")
        s = re.sub(r'(?i)\brs\.?', '', s)
        m = re.search(r'-?\d+(?:\.\d+)?', s)
        if not m:
            return None
        f = float(m.group())
    if f != f:
        return None
    return int(f) if f.is_integer() else round(f, 2)

def parse_date_flexible(s):
    if s is None or isinstance(s, bool):
        return None
    if isinstance(s, (int, float)) and 20000 < s < 80000:
        return (datetime(1899, 12, 30) + timedelta(days=int(s))).date()
    s = str(s).strip()
    if not s:
        return None
    s = re.sub(r'(?<=\d)(st|nd|rd|th)\b', '', s, flags=re.I)
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y", "%d.%m.%y",
                "%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d-%b-%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    year = ist_now().year
    for fmt in ("%d/%m", "%d-%m", "%d.%m", "%d %b", "%d %B"):
        try:
            return datetime.strptime(f"{s} {year}", fmt + " %Y").date()
        except ValueError:
            pass
    return None

def parse_time_flexible(s):
    if s is None:
        return None
    if isinstance(s, dt_time):
        return s
    s = str(s).strip().upper()
    if not s:
        return None
    ampm = None
    m_ap = re.search(r'(?<![A-Z])([AP]).?M\b', s)
    if m_ap:
        ampm = m_ap.group(1) + "M"
        s = re.sub(r'(?<![A-Z])[AP].?M\b', '', s)
    s = re.sub(r'\b(HRS|HR|HOURS|HOUR)\b', '', s).strip()
    s = re.sub(r'[/.-]', ':', s).replace(' ', '')
    m = re.fullmatch(r'(\d{1,2}):(\d{1,2})(?::\d{1,2})?', s)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
    else:
        m = re.fullmatch(r'(\d{3,4})', s)
        if not m:
            return None
        v = m.group(1).zfill(4)
        hh, mm = int(v[:2]), int(v[2:])
    if ampm == "PM" and hh < 12:
        hh += 12
    if ampm == "AM" and hh == 12:
        hh = 0
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return dt_time(hh, mm)
    return None

def abbreviate_commodity(comm):
    if not comm:
        return ""
    c = re.sub(r'\s+', ' ', str(comm).upper().strip())
    if re.fullmatch(r'(FCI|PUB)/[RW]', c):
        return c
    if "CONTAINER" in c or c in ("CONT", "CNTR"):
        return "CONTAINER"
    if "NAPHTHA" in c or "NAPTHA" in c:
        return "NAPHTHA"
    has_fci = "FCI" in c or "FOOD CORPORATION" in c
    has_pub = "PUB" in c or "PUBLIC" in c
    has_rice = "RICE" in c
    has_wheat = "WHEAT" in c
    if has_rice and has_fci:
        return "FCI/R"
    if has_wheat and has_fci:
        return "FCI/W"
    if has_rice and has_pub:
        return "PUB/R"
    if has_wheat and has_pub:
        return "PUB/W"
    if has_rice:
        return "RICE"
    if has_wheat:
        return "WHEAT"
    if has_fci:
        return "FCI"
    if has_pub:
        return "PUB"
    return c

def clean_remark(text):
    t = str(text or "").strip()
    if not t:
        return ""
    t = re.sub(r'[\r\n]+', '; ', t)
    t = re.sub(r'\s+', ' ', t).lower().strip(" ;,.-:*")
    return t[:120].strip(" ;,.")

def _is_container(commodity, wtype):
    tokens = set(re.split(r'[^A-Z0-9]+', str(wtype or "").upper()))
    return ("CONTAINER" in str(commodity or "").upper() or
            "CONTAINER" in str(wtype or "").upper() or
            bool(tokens & CONTAINER_WAGON_CODES))

def iwow_free_time(wagons, commodity="", wtype=""):
    try:
        w = int(float(wagons)) if wagons not in (None, "") else 42
    except Exception:
        w = 42
    if w >= 46:
        return "11 HRS"
    c = str(commodity or "").upper()
    if "NAPHTHA" in c or "NAPTHA" in c:
        return "8 HRS"
    if _is_container(c, wtype):
        return "3 HRS"
    if w <= 20:
        return "5 HRS"
    if w <= 30:
        return "7 HRS"
    return "9 HRS"

# Station resolution
_SUFFIX_RE = re.compile(r'\b(STATION|STN|JUNCTION|JN|RAILWAY|RLY)\b')
_alias_index = {}
for _code, _aliases in STATION_ALIASES.items():
    _alias_index.setdefault(re.sub(r'[^A-Z0-9 ]', ' ', _code.upper()).strip(), _code)
    for _a in _aliases:
        n = re.sub(r'[^A-Z0-9 ]', ' ', _a.upper())
        n = re.sub(r'\s+', ' ', n).strip()
        _alias_index.setdefault(n, _code)
        _alias_index.setdefault(n.replace(' ', ''), _code)

def resolve_station(name, quiet=False):
    if not name:
        return None
    original = str(name).upper().strip()
    n = re.sub(r'[^A-Z0-9 ]', ' ', original)
    n = re.sub(r'\s+', ' ', n).strip()
    if not n:
        return None
    if n in STATION_ALIASES:
        return n
    if n.replace(' ', '') in STATION_ALIASES:
        return n.replace(' ', '')
    n2 = _SUFFIX_RE.sub(' ', n)
    n2 = re.sub(r'\s+', ' ', n2).strip()
    if n2 in _alias_index:
        return _alias_index[n2]
    if n2.replace(' ', '') in _alias_index:
        return _alias_index[n2.replace(' ', '')]
    if not quiet:
        print(f"⚠️ Could not resolve station: '{original}'")
    return None

# ===================== LOCKS =====================
class LeaseLock:
    def __init__(self):
        self._cv = threading.Condition()
        self._owner = None
        self._expires = 0.0
        self.label = ""
        self.since = 0.0

    def info(self):
        with self._cv:
            if self._owner is None:
                return None
            now = time.time()
            return {
                "label": self.label,
                "held_for": round(now - self.since, 1),
                "lease_left": round(self._expires - now, 1),
            }

    def acquire(self, lease, wait, label=""):
        token = object()
        end = time.time() + wait
        with self._cv:
            while True:
                now = time.time()
                if self._owner is None or now >= self._expires:
                    if self._owner is not None:
                        print(f"⚠️ Old lock ('{self.label}') released after lease expiry")
                    self._owner = token
                    self._expires = now + lease
                    self.label = label
                    self.since = now
                    return token
                if now >= end:
                    return None
                self._cv.wait(timeout=max(0.05, min(1.0, end - now, self._expires - now)))

    def renew(self, token, lease):
        with self._cv:
            if self._owner is token:
                self._expires = time.time() + lease

    def release(self, token):
        with self._cv:
            if self._owner is token:
                self._owner = None
                self._cv.notify_all()

PROCESS_LOCK = LeaseLock()

class _Cancelled(Exception):
    pass

_tls = threading.local()

def op_check_cancel():
    ev = getattr(_tls, "cancel", None)
    if ev is not None and ev.is_set():
        raise _Cancelled("deadline exceeded")

def run_with_deadline(name, fn, args=(), timeout=60):
    box = {}
    cancel = threading.Event()

    def target():
        _tls.cancel = cancel
        try:
            box["value"] = fn(*args)
        except BaseException as e:
            box["error"] = e

    t = threading.Thread(target=target, name=f"op-{name}", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        cancel.set()
        raise TimeoutError(f"{name} timed out after {timeout}s")
    if "error" in box:
        raise box["error"]
    return box.get("value")

@contextlib.contextmanager
def file_lock(path, timeout=3):
    f = open(path, "w")
    locked = False
    try:
        t0 = time.time()
        while True:
            try:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.time() - t0 > timeout:
                    break
                time.sleep(0.1)
        yield
    finally:
        try:
            if locked:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()

# ===================== CREDENTIALS & SHEETS =====================
def load_credentials_dict():
    if GOOGLE_CREDENTIALS_B64:
        try:
            s = re.sub(r"\s+", "", GOOGLE_CREDENTIALS_B64.strip().strip("'\""))
            s += "=" * (-len(s) % 4)
            d = json.loads(base64.b64decode(s).decode("utf-8"))
            if "private_key" in d:
                d["private_key"] = d["private_key"].replace("\\n", "\n")
            return d
        except Exception as e:
            print(f"B64 credentials failed: {e}")
    raw = (GOOGLE_CREDENTIALS_STR or "").strip()
    if raw:
        try:
            d = json.loads(raw)
            if "private_key" in d:
                d["private_key"] = d["private_key"].replace("\\n", "\n")
            return d
        except Exception:
            pass
    print("❌ No valid Google credentials found")
    return None

_GC = None
_GC_TIME = 0.0
_GC_LOCK = threading.RLock()
_SH = None
_SH_TIME = 0.0
_WS_CACHE = {}

def reset_caches():
    global _GC, _SH, _SH_TIME
    with _GC_LOCK:
        _GC = None
        _SH = None
        _SH_TIME = 0.0
        _WS_CACHE.clear()

def _get_gc(force=False):
    global _GC, _GC_TIME
    with _GC_LOCK:
        if not force and _GC is not None and time.time() - _GC_TIME < 2700:
            return _GC
        creds_dict = load_credentials_dict()
        if not creds_dict:
            return None
        scopes = [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
        creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
        _GC = gspread.authorize(creds)
        try:
            _GC.set_timeout((8, GOOGLE_TIMEOUT))
        except Exception:
            pass
        _GC_TIME = time.time()
        return _GC

def gs_retry(fn, *args, **kwargs):
    last = None
    for attempt in range(4):
        try:
            return fn(*args, **kwargs)
        except gspread.exceptions.APIError as e:
            last = e
            code = getattr(getattr(e, "response", None), "status_code", 0)
            if code in (429, 500, 502, 503, 504):
                time.sleep(min(2 ** attempt, 15) + random.random())
                continue
            raise
        except Exception as e:
            last = e
            if attempt >= 2:
                break
            time.sleep(min(2 ** attempt, 6) + random.random())
    raise last

def get_spreadsheet():
    global _SH, _SH_TIME
    with _GC_LOCK:
        if _SH is not None and time.time() - _SH_TIME < 2700:
            return _SH
        gc = _get_gc()
        if not gc:
            return None
        try:
            sh = gs_retry(gc.open, SHEET_NAME)
        except Exception:
            gc = _get_gc(force=True)
            if not gc:
                return None
            sh = gs_retry(gc.open, SHEET_NAME)
        _SH = sh
        _SH_TIME = time.time()
        _WS_CACHE.clear()
        return sh

def get_ws(sh, name):
    w = _WS_CACHE.get(name)
    if w is None:
        w = gs_retry(sh.worksheet, name)
        _WS_CACHE[name] = w
    return w

def get_sheet():
    sh = get_spreadsheet()
    if not sh:
        return None
    try:
        return get_ws(sh, "UTS&PRS")
    except Exception:
        return sh.sheet1

def get_station_map(sheet, all_values=None):
    m = {}
    if all_values is None:
        try:
            all_values = gs_retry(sheet.get_all_values)
        except Exception:
            return m

    def add(val, row, col):
        raw = str(val).upper().strip()
        if not raw or raw in ("STN", "S/N", "TOTAL", "LINK"):
            return
        info = {"row": row, "nameCol": col}
        m.setdefault(raw, info)
        code = resolve_station(raw, quiet=True)
        if code:
            m.setdefault(code, info)

    for i in range(2, min(60, len(all_values))):
        add(all_values[i][1] if len(all_values[i]) > 1 else "", i + 1, "B")
    for i in range(29, min(55, len(all_values))):
        add(all_values[i][2] if len(all_values[i]) > 2 else "", i + 1, "C")
    return m

# ===================== PROCESSED MESSAGE IDS =====================
PROCESSED_MSG_IDS = {}
_PROC_LOCK = threading.Lock()
_PROCESSED_LOADED = False
_PROCESSED_SHEET_TAB = "BotMeta"
_PROCESSED_CELL = "A1"
_PROCESSED_MAX_AGE = 5 * 24 * 3600

def _get_meta_ws():
    try:
        sh = get_spreadsheet()
        if not sh:
            return None
        try:
            return get_ws(sh, _PROCESSED_SHEET_TAB)
        except Exception:
            ws = gs_retry(sh.add_worksheet, title=_PROCESSED_SHEET_TAB, rows=10, cols=3)
            gs_retry(ws.update, _PROCESSED_CELL, [["{}"]])
            return ws
    except Exception:
        return None

def _load_processed():
    global _PROCESSED_LOADED
    if _PROCESSED_LOADED:
        return
    try:
        ws = _get_meta_ws()
        if ws:
            raw = gs_retry(ws.acell, _PROCESSED_CELL).value or "{}"
            data = json.loads(raw) if raw.strip().startswith("{") else {}
            now = time.time()
            cleaned = {k: float(v) for k, v in data.items() if now - float(v) < _PROCESSED_MAX_AGE}
            with _PROC_LOCK:
                PROCESSED_MSG_IDS.clear()
                PROCESSED_MSG_IDS.update(cleaned)
    except Exception as e:
        print(f"⚠️ processed IDs load fail: {e}")
    _PROCESSED_LOADED = True

def _save_processed():
    try:
        now = time.time()
        with _PROC_LOCK:
            cleaned = {k: v for k, v in PROCESSED_MSG_IDS.items() if now - v < _PROCESSED_MAX_AGE}
            if len(cleaned) > 1500:
                cleaned = dict(sorted(cleaned.items(), key=lambda x: x[1], reverse=True)[:1500])
                PROCESSED_MSG_IDS.clear()
                PROCESSED_MSG_IDS.update(cleaned)
            payload = json.dumps(cleaned)
        ws = _get_meta_ws()
        if ws:
            gs_retry(ws.update, _PROCESSED_CELL, [[payload]])
    except Exception as e:
        print(f"⚠️ processed IDs save fail: {e}")

def already_processed(msg_id):
    if not msg_id:
        return False
    _load_processed()
    now = time.time()
    with _PROC_LOCK:
        if msg_id in PROCESSED_MSG_IDS:
            return True
        PROCESSED_MSG_IDS[msg_id] = now
        try:
            _save_processed()
        except Exception:
            pass
        return False

# ===================== GEMINI (FREE TO DECIDE) =====================
_GEMINI_SESSION = requests.Session()
_GEMINI_SESSION.trust_env = False
_GEMINI_SESSION.headers.update({"Connection": "close"})
_GEMINI_SEM = threading.Semaphore(GEMINI_PARALLEL)

PROMPT_TEMPLATE = r"""You are an expert Indian Railway data extraction engine for the Tinsukia Division.
You read WhatsApp messages like a seasoned railway accountant. Messages can be messy, broken, Hinglish, full of typos, random spacing, missing separators, mixed labels. You understand them naturally the way a human who has done this job for years does.

Return ONE JSON object with these keys (always present, empty if nothing found):
{
  "prs": { "<STATION_CODE>": { "TKT": num, "PASS": num, "C/TKT": num, "C/PASS": num, "REF": num, "NET": num, "VCH": num, "POS": num, "UPI": num } },
  "uts": { "<STATION_CODE>": { "PF": num, "TKT": num, "PASS": num, "NET": num, "MR": num, "MR AMT": num, "UPI": num } },
  "osop": [ { "station": "CODE", "date": "as written", "amount": num, "unit": num or omit } ],
  "goods": [ { "from_stn": "CODE", "to_stn": "CODE", "wagons": num, "placement_time": "HH:MM", "placement_date": "as written", "commodity": "ABBREVIATED UPPERCASE", "line": "number or comma list", "party": "UPPERCASE", "wagon_type": "optional", "weight": num or omit, "freight": num or omit, "remark": "short lowercase" or omit } ],
  "unmapped": []
}

=== HOW YOU THINK ===
- You are free to interpret any label by meaning. Examples are only examples, never limits.
- TKT = ticket count (tkt, tick, tikt, ticket, t, total tkt ...)
- PASS = passenger count (pass, psg, pax, n/p, yatri ...)
- NET = cash collected over the counter (cash, net, net cash, amt, amount, nakad ...)
- UPI = digital collection (digi, digital, e-cash, ecash, qr, upi, phonepe, paytm, online ...). If both QR and UPI lines exist, sum them.
- REF = all refunds of that PRS section. Sum every refund line.
- C/TKT, C/PASS = cancelled tickets / passengers.
- PF = platform ticket count. MR / MR AMT = MR count and amount.
- Grand total (cash + digital) is ignored. Never invent numbers.
- Small stations (CGF DMGN TNGN NSBG KOWN NCH CMA KXL BBGN BLMR NMGY KRHT) only have TKT PASS NET UPI.
- UTS never gets VCH REF C/TKT C/PASS POS. PRS never gets PF MR MR AMT.
- Station names appear in any form. Always output the official CODE.
- Goods: the words between wagon type (BCN, BCNA, BOXN, BTPN, BLC ...) and the word WAGONS are the commodity. Convert time to HH:MM. Abbreviate commodities (FCI/R, FCI/W, CONTAINER, NAPHTHA, CEMENT, COAL ...). Same commodity + same time + same from/to across lines → merge wagons and join line numbers. Party containing FCI turns WHEAT→FCI/W and RICE→FCI/R.
- Any note about unloading/delay/rain/labour goes into "remark" (short lowercase English).
- If a labelled number truly cannot be placed, put a short note in "unmapped". Prefer placing it when meaning is clear.

STATION HINT (use ONLY when the message itself names no station): HINT
CONTEXT: CTX

OFFICIAL STATIONS (CODE = Full Name):
LEGEND

MESSAGE:
MSG

Return JSON only. No markdown. No explanation."""

def _gemini_models(first=None):
    out = [first] if first else []
    if GEMINI_MODEL not in out:
        out.append(GEMINI_MODEL)
    for m in str(GEMINI_FALLBACK_MODELS or "").split(","):
        m = m.strip()
        if m and m not in out:
            out.append(m)
    return out

def _gen_config(model, thinking, max_tokens):
    gen = {
        "temperature": 0,
        "maxOutputTokens": max_tokens,
        "responseMimeType": "application/json",
    }
    if "2.5" in model:
        budget = thinking
        if "pro" in model and budget == 0:
            budget = 128
        gen["thinkingConfig"] = {"thinkingBudget": budget}
    return gen

def _gemini_post(prompt, thinking=0, max_tokens=None, deadline=None, first_model=None):
    max_tokens = max_tokens or GEMINI_MAX_OUT
    deadline = deadline or (time.time() + GEMINI_TOTAL_BUDGET)
    headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}
    err = ""
    for mi, model in enumerate(_gemini_models(first_model)):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        use_thinking = True
        tries = 3 if mi == 0 else 2
        for attempt in range(tries):
            remaining = deadline - time.time()
            if remaining < 5:
                return None, err or "time budget exhausted"
            gen = _gen_config(model, thinking, max_tokens)
            if not use_thinking:
                gen.pop("thinkingConfig", None)
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": gen,
            }
            try:
                with _GEMINI_SEM:
                    res = _GEMINI_SESSION.post(
                        url,
                        json=payload,
                        headers=headers,
                        timeout=(GEMINI_CONNECT_TIMEOUT, min(GEMINI_TIMEOUT, remaining)),
                    )
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                time.sleep(min(2 ** attempt, 5))
                continue
            if res.status_code == 200:
                try:
                    return res.json(), ""
                except Exception as e:
                    err = str(e)
                    continue
            err = f"HTTP {res.status_code}: {res.text[:180]}"
            if res.status_code == 429:
                time.sleep(min(15, remaining / 2))
                continue
            if res.status_code in (500, 502, 503, 504):
                time.sleep(min(2 ** attempt, 5))
                continue
            if res.status_code == 400 and "think" in (res.text or "").lower() and use_thinking:
                use_thinking = False
                continue
            break
    return None, err

def _parse_gemini_json(txt):
    txt = re.sub(r"```json\s*", "", txt or "", flags=re.I)
    txt = re.sub(r"```\s*", "", txt).strip()
    start = txt.find("{")
    if start < 0:
        return None
    cand = txt[start:]
    try:
        parsed = json.loads(cand)
    except json.JSONDecodeError:
        try:
            parsed, _ = json.JSONDecoder().raw_decode(cand)
        except Exception:
            return None
    if isinstance(parsed, list):
        parsed = next((x for x in parsed if isinstance(x, dict)), None)
    if not isinstance(parsed, dict):
        return None
    parsed = {str(k).lower(): v for k, v in parsed.items()}
    for k in ("prs", "uts"):
        v = parsed.get(k)
        parsed[k] = v if isinstance(v, dict) else {}
    for k in ("osop", "goods"):
        v = parsed.get(k) or []
        if isinstance(v, dict):
            v = [v]
        parsed[k] = v if isinstance(v, list) else []
    return parsed

def call_gemini(msg, sender="", ts="", hint=None, thinking=0, review=""):
    if not GEMINI_API_KEY:
        return None, "GEMINI_API_KEY missing"
    station_legend = "\n".join(f"{c} = {STATION_OFFICIAL.get(c, c)}" for c in ALL_STATIONS)
    hint_line = f"{hint} ({STATION_OFFICIAL.get(hint, '')})" if hint else "none"
    ctx_line = (
        f"Sender: {sender or 'unknown'} | Time: {ts or 'unknown'} | "
        f"Now IST: {ist_now().strftime('%d/%m/%Y %H:%M')}"
    )
    prompt = (
        PROMPT_TEMPLATE.replace("CTX", ctx_line)
        .replace("HINT", hint_line)
        .replace("LEGEND", station_legend)
        .replace("MSG", msg + (review or ""))
    )
    deadline = time.time() + GEMINI_TOTAL_BUDGET
    for th in (thinking, 0):
        resp, err = _gemini_post(
            prompt, th, None, deadline, GEMINI_REVIEW_MODEL if review else None
        )
        if not resp:
            return None, err
        cands = (resp or {}).get("candidates") or []
        if not cands:
            return None, "no candidates"
        parts = (cands[0].get("content") or {}).get("parts") or []
        txt = "".join(
            p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")
        )
        parsed = _parse_gemini_json(txt) if txt else None
        if parsed is not None:
            return parsed, ""
        time.sleep(1)
    return None, err or "JSON parse failed"

# ===================== POST-PROCESSING (light) =====================
def _canon_field(k):
    k = re.sub(r"\s+", " ", str(k).upper().strip())
    f = FIELD_ALIASES.get(k, k)
    return f if f in KNOWN_FIELDS else None

def _clean_fields(vals):
    out = {}
    if not isinstance(vals, dict):
        return out
    for k, v in vals.items():
        f = _canon_field(k)
        n = _clean_num(v)
        if f is None or n is None:
            continue
        if f == "REF" and f in out:
            out[f] = out[f] + n
        else:
            out[f] = n
    return out

def apply_post_processing(data, msg, hint=None):
    if not data:
        return data

    def fix_station_dict(d):
        out = {}
        items = list((d or {}).items())
        for st, vals in items:
            code = resolve_station(st) or (hint if len(items) == 1 else None)
            if not code:
                continue
            cleaned = _clean_fields(vals)
            if code in out:
                for k, v in cleaned.items():
                    out[code][k] = out[code].get(k, 0) + v if k == "REF" else v
            else:
                out[code] = cleaned
        return out

    data["prs"] = fix_station_dict(data.get("prs"))
    data["uts"] = fix_station_dict(data.get("uts"))

    # Small stations: MR AMT without MR → NET
    for kind in ("prs", "uts"):
        for st, vals in data[kind].items():
            if st in SMALL_STATIONS and "NET" not in vals and "MR AMT" in vals and "MR" not in vals:
                vals["NET"] = vals.pop("MR AMT")

    # Move PRS → UTS when message has only UTS label (or no label) and no PRS-only fields
    up = msg.upper()
    has_uts = bool(re.search(r"\bUTS\b", up))
    has_prs = bool(re.search(r"\bPRS\b", up))
    if (has_uts and not has_prs) or (not has_uts and not has_prs):
        for st in list(data["prs"].keys()):
            vals = data["prs"][st]
            if not any(k in vals for k in PRS_ONLY_FIELDS):
                data["uts"].setdefault(st, {}).update(vals)
                del data["prs"][st]

    for vals in data["uts"].values():
        for k in list(vals):
            if k in PRS_ONLY_FIELDS:
                del vals[k]
    for vals in data["prs"].values():
        for k in list(vals):
            if k in UTS_ONLY_FIELDS:
                del vals[k]

    # Goods cleanup
    new_goods = []
    for e in data.get("goods") or []:
        if not isinstance(e, dict):
            continue
        e["from_stn"] = resolve_station(e.get("from_stn")) or str(e.get("from_stn") or "").upper()
        e["to_stn"] = resolve_station(e.get("to_stn")) or str(e.get("to_stn") or "").upper() or (hint or "")
        e["commodity"] = abbreviate_commodity(e.get("commodity"))
        if re.search(r"\bFCI\b", str(e.get("party") or "").upper()):
            if e["commodity"] == "WHEAT":
                e["commodity"] = "FCI/W"
            if e["commodity"] == "RICE":
                e["commodity"] = "FCI/R"
        if _is_container(e.get("commodity"), e.get("wagon_type")):
            e["commodity"] = "CONTAINER"
        wg = _clean_num(e.get("wagons"))
        e["wagons"] = int(wg) if wg is not None else None
        e["remark"] = clean_remark(e.get("remark"))
        new_goods.append(e)
    data["goods"] = new_goods

    # OSOP
    new_osop = []
    for e in data.get("osop") or []:
        if not isinstance(e, dict):
            continue
        code = resolve_station(e.get("station")) or hint
        if code:
            e["station"] = code
            new_osop.append(e)
    data["osop"] = new_osop
    return data

def _empty_data():
    return {"prs": {}, "uts": {}, "osop": [], "goods": []}

def _has_content(data):
    return bool(
        data
        and (data.get("prs") or data.get("uts") or data.get("osop") or data.get("goods"))
    )

def merge_data(dst, src):
    for kind in ("prs", "uts"):
        for st, f in (src.get(kind) or {}).items():
            dst[kind].setdefault(st, {}).update(f)
    dst["osop"].extend(src.get("osop") or [])
    dst["goods"].extend(src.get("goods") or [])
    return dst

# ===================== SHEET UPDATES =====================
def is_cell_empty(value):
    if value is None:
        return True
    s = str(value).strip().replace(",", "").replace(" ", "").replace("₹", "")
    return s in ("", "-", "0", "0.0", "0.00") or s.lower() in ("nil", "none", "null", "n/a", "na")

def _is_field_allowed(v, fld):
    if v == 0:
        return False
    if fld in NEGATIVE_ALLOWED_FIELDS:
        return True
    return v > 0

def update_google_sheet(data):
    lines = []
    with file_lock(SHEET_LOCK_FILE):
        sheet = get_sheet()
        if not sheet:
            return False, ["❌ Google Sheet connect failed"]
        try:
            matrix = gs_retry(sheet.get_all_values)
        except Exception as e:
            reset_caches()
            return False, [f"❌ Sheet read error: {e}"]
        smap = get_station_map(sheet, matrix)

        def get_current(r, c):
            try:
                return matrix[r - 1][c - 1]
            except Exception:
                return ""

        updates = []
        queued = set()
        written = {}
        same = {}
        skipped = {}

        def queue(r, c, val):
            key = (r, c)
            if key in queued:
                return False
            queued.add(key)
            updates.append({"range": rowcol_to_a1(r, c), "values": [[val]]})
            return True

        for kind, cols in (("prs", PRS_COLS), ("uts", UTS_COLS_NU)):
            for st, vals in data.get(kind, {}).items():
                group_cols = None
                name_col = None
                row = None
                if st in GROUP_A_SET:
                    for r in range(GROUP_A_ROWS[0], min(GROUP_A_ROWS[1], len(matrix)) + 1):
                        for nc in GROUP_A_NAME_COLS:
                            if len(matrix[r - 1]) >= nc and resolve_station(matrix[r - 1][nc - 1], quiet=True) == st:
                                row = r
                                break
                        if row:
                            break
                    group_cols = GROUP_A_COLS
                elif st in GROUP_B_SET and kind == "uts":
                    for r in range(GROUP_B_ROWS[0], min(GROUP_B_ROWS[1], len(matrix)) + 1):
                        for nc in GROUP_B_NAME_COLS:
                            if len(matrix[r - 1]) >= nc and resolve_station(matrix[r - 1][nc - 1], quiet=True) == st:
                                row = r
                                break
                        if row:
                            break
                    group_cols = GROUP_B_COLS
                else:
                    info = smap.get(st)
                    row = info["row"] if info else None
                    name_col = info["nameCol"] if info else None

                if not row:
                    lines.append(f"❌ {kind.upper()} {st}: station not found in sheet")
                    continue

                for fld, val in (vals or {}).items():
                    v = _clean_num(val)
                    if v is None or not _is_field_allowed(v, fld):
                        continue
                    if group_cols is not None:
                        col = group_cols.get(fld)
                    elif kind == "uts" and name_col == "C":
                        col = C_COL_UTS_MAP.get(fld)
                    else:
                        col = cols.get(fld)
                    if not col:
                        skipped.setdefault(st, []).append(fld)
                        continue
                    cur = get_current(row, col)
                    tag = (kind.upper(), st)
                    if is_cell_empty(cur):
                        if queue(row, col, v):
                            written.setdefault(tag, []).append(fld)
                    else:
                        cv = _clean_num(cur)
                        if cv is not None and abs(cv - v) < 0.005:
                            same.setdefault(tag, []).append(fld)
                        else:
                            lines.append(
                                f"⚠️ {kind.upper()} {st} {fld}: already has {cur}, new {v} — skipped"
                            )

        op_check_cancel()
        if updates:
            try:
                gs_retry(sheet.batch_update, updates)
            except Exception as e:
                reset_caches()
                return False, [f"❌ Sheet write fail: {e}"]

        for st, flds in skipped.items():
            lines.append(f"ℹ️ {st}: {', '.join(dict.fromkeys(flds))} — no column")
        for (kind, st), flds in written.items():
            lines.append(f"✅ {st} {kind}: {', '.join(flds)}")
        for (kind, st), flds in same.items():
            lines.append(f"↩️ {st} {kind}: already same — {', '.join(flds)}")
        return True, lines

def osop_units(amount):
    a = _clean_num(amount)
    if a is None or a <= 0:
        return None
    return max(1, round(a / 100))

def update_osop_sheet(entries):
    lines = []
    if not entries:
        return True, lines
    with file_lock(OSOP_LOCK_FILE):
        sh = get_spreadsheet()
        if not sh:
            return False, ["❌ OSOP: sheet connect failed"]
        try:
            ws = get_ws(sh, "OSOP")
        except Exception:
            return False, ["❌ 'OSOP' tab not found"]
        try:
            matrix = [list(r) for r in gs_retry(ws.get_all_values)]
        except Exception as e:
            reset_caches()
            return False, [f"❌ OSOP read error: {e}"]
        if len(matrix) < 6:
            return False, ["❌ OSOP tab incomplete"]

        def get_current(r, c):
            try:
                return matrix[r - 1][c - 1]
            except Exception:
                return ""

        row5 = matrix[4]
        date_cols = {}
        c = 3
        while c <= max(len(row5), 40):
            raw = row5[c - 1] if c - 1 < len(row5) else ""
            d = parse_date_flexible(raw)
            if d:
                date_cols[d] = (c, c + 1)
            c += 2
        if not date_cols:
            return False, ["❌ OSOP: no date columns in row 5"]

        station_rows = {}
        for r in range(6, len(matrix) + 1):
            cell = matrix[r - 1][1] if len(matrix[r - 1]) > 1 else ""
            code = resolve_station(cell, quiet=True)
            if code:
                station_rows.setdefault(code, []).append(r)

        updates = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            code = e.get("station")
            d = parse_date_flexible(e.get("date")) or ist_now().date()
            label = f"OSOP {code} {d.strftime('%d/%m')}"
            if code not in station_rows:
                lines.append(f"❌ {label}: station not found")
                continue
            if d not in date_cols:
                lines.append(f"❌ {label}: date not in row 5")
                continue
            rows = station_rows[code]
            camt, cunit = date_cols[d]
            amt = _clean_num(e.get("amount"))
            if amt is not None:
                if any(
                    abs((_clean_num(get_current(r, camt)) or 0) - amt) < 0.005 for r in rows
                ):
                    lines.append(f"↩️ {label}: already present")
                    continue
            chosen = next(
                (
                    r
                    for r in rows
                    if is_cell_empty(get_current(r, camt))
                    and is_cell_empty(get_current(r, cunit))
                ),
                None,
            )
            if chosen is None:
                chosen = next(
                    (r for r in rows if is_cell_empty(get_current(r, camt))), None
                )
            if chosen is None:
                lines.append(f"⚠️ {label}: cells already filled")
                continue
            unit = _clean_num(e.get("unit")) or osop_units(amt)
            wrote = []
            if amt is not None and amt != 0 and is_cell_empty(get_current(chosen, camt)):
                updates.append(
                    {"range": rowcol_to_a1(chosen, camt), "values": [[amt]]}
                )
                wrote.append(f"₹{amt}")
            if unit is not None and is_cell_empty(get_current(chosen, cunit)):
                updates.append(
                    {"range": rowcol_to_a1(chosen, cunit), "values": [[unit]]}
                )
                wrote.append(f"unit {unit}")
            if wrote:
                lines.append(f"✅ {label}: {', '.join(wrote)}")

        op_check_cancel()
        if updates:
            try:
                gs_retry(ws.batch_update, updates)
            except Exception as e:
                reset_caches()
                return False, lines + [f"❌ OSOP write fail: {e}"]
        return True, lines

def update_iwow_sheet(entries):
    lines = []
    if not entries:
        return True, lines
    with file_lock(IWOW_LOCK_FILE):
        sh = get_spreadsheet()
        if not sh:
            return False, ["❌ IWOW: sheet connect failed"]
        try:
            ws = get_ws(sh, "IWOW")
        except Exception:
            return False, ["❌ 'IWOW' tab not found"]
        try:
            try:
                matrix = gs_retry(ws.get_all_values, value_render_option="UNFORMATTED_VALUE")
            except TypeError:
                matrix = gs_retry(ws.get_all_values)
        except Exception as e:
            reset_caches()
            return False, [f"❌ IWOW read error: {e}"]

        def cell(r, c):
            try:
                return matrix[r - 1][c - 1]
            except Exception:
                return ""

        def row_is_free(r):
            return all(is_cell_empty(cell(r, c)) for c in (2, 5, 6, 11, 12))

        current_row = 4
        while current_row <= len(matrix) and not row_is_free(current_row):
            current_row += 1

        now = ist_now()
        today = now.date()
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)
        grace_cutoff = dt_time(IWOW_GRACE_HOUR, 0)

        existing = {}
        for r in range(4, len(matrix) + 1):
            if is_cell_empty(cell(r, 2)):
                continue
            key = (
                str(cell(r, 2)).upper().strip(),
                abbreviate_commodity(cell(r, 5)),
                _clean_num(cell(r, 6)),
                parse_time_flexible(cell(r, 11)),
                parse_date_flexible(cell(r, 12)),
            )
            existing[key] = r

        updates = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            from_stn = str(e.get("from_stn") or "").upper().strip()
            to_stn = str(e.get("to_stn") or "").upper().strip()
            wagons = _clean_num(e.get("wagons"))
            ptime = parse_time_flexible(e.get("placement_time"))
            pdate = parse_date_flexible(e.get("placement_date"))
            commodity = abbreviate_commodity(e.get("commodity"))
            if re.search(r"\bFCI\b", str(e.get("party") or "").upper()):
                if commodity == "WHEAT":
                    commodity = "FCI/W"
                if commodity == "RICE":
                    commodity = "FCI/R"
            line = str(e.get("line") or "").strip()
            party = str(e.get("party") or "").upper().strip()
            wtype = str(e.get("wagon_type") or "").upper().strip()
            remark = clean_remark(e.get("remark"))
            label = f"IWOW {from_stn or '?'}→{to_stn or '?'} {wagons or '?'}W {commodity}"

            if not to_stn:
                lines.append(f"⏭️ {label}: to_stn missing")
                continue
            if not pdate:
                pdate = (
                    yesterday
                    if (ptime and datetime.combine(today, ptime) > now + timedelta(minutes=5))
                    else today
                )

            accept = False
            reason = ""
            if pdate == today:
                if ptime and datetime.combine(pdate, ptime) > now + timedelta(minutes=5):
                    reason = "future time"
                else:
                    accept = True
            elif pdate == yesterday:
                if ptime and ptime >= dt_time(22, 0) and now.time() < grace_cutoff:
                    accept = True
                else:
                    reason = "yesterday outside grace"
            elif pdate == tomorrow:
                if ptime and datetime.combine(pdate, ptime) <= now + timedelta(minutes=30):
                    accept = True
                else:
                    reason = "tomorrow pre-report"
            else:
                reason = f"date out of range ({pdate})"

            if not accept:
                lines.append(f"⏭️ {label}: {reason}")
                continue

            if _is_container(commodity, wtype):
                commodity = "CONTAINER"
                if not wtype:
                    wtype = "CONTAINER"

            key = (to_stn, commodity, int(wagons) if wagons is not None else "", ptime, pdate)
            if key in existing:
                erow = existing[key]
                if remark and erow and is_cell_empty(cell(erow, 24)):
                    updates.append(
                        {"range": rowcol_to_a1(erow, 24), "values": [[remark]]}
                    )
                    lines.append(f"↩️ {label}: duplicate — remark added")
                else:
                    lines.append(f"↩️ {label}: already present")
                continue

            ftime = iwow_free_time(wagons, commodity, wtype)
            if not wtype:
                if "NAPHTHA" in commodity:
                    wtype = "BTPN"
                elif "COAL" in commodity:
                    wtype = "BOXN"
                else:
                    wtype = "BCN"

            arrival_time_str = ""
            arrival_date_str = pdate.strftime("%d-%m-%y")
            ptime_str = ptime.strftime("%H:%M") if ptime else ""
            pdate_str = pdate.strftime("%d-%m-%y")
            if ptime:
                delta = random.choice([25, 30, 35, 40])
                arrival_dt = datetime.combine(pdate, ptime) - timedelta(minutes=delta)
                arrival_time_str = arrival_dt.strftime("%H:%M")
                arrival_date_str = arrival_dt.strftime("%d-%m-%y")

            while current_row <= len(matrix) and not row_is_free(current_row):
                current_row += 1

            def q(col, val):
                if val is not None and str(val).strip() != "":
                    updates.append(
                        {"range": rowcol_to_a1(current_row, col), "values": [[val]]}
                    )

            q(2, to_stn)
            q(3, line)
            q(4, wtype)
            q(5, commodity)
            q(6, wagons)
            q(7, 0)
            q(8, wagons)
            q(9, arrival_time_str)
            q(10, arrival_date_str)
            q(11, ptime_str)
            q(12, pdate_str)
            q(18, ftime)
            q(21, from_stn)
            q(23, party)
            q(24, remark)

            existing[key] = current_row
            lines.append(
                f"✅ {label} line {line or '-'} → row {current_row} (free {ftime})"
            )
            current_row += 1

        op_check_cancel()
        if updates:
            try:
                if current_row + 2 > ws.row_count:
                    gs_retry(ws.add_rows, current_row - ws.row_count + 25)
                gs_retry(ws.batch_update, updates)
            except Exception as e:
                reset_caches()
                return False, [l for l in lines if not l.startswith("✅")] + [
                    f"❌ IWOW write fail: {e}"
                ]
        return True, lines

# ===================== PIPELINE =====================
def normalize_message(text):
    if not text:
        return ""
    text = (
        text.replace("\u200e", "")
        .replace("\u200f", "")
        .replace("\u202f", " ")
        .replace("\u00a0", " ")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )
    text = re.sub(r"(\d)([A-Za-z])", r"\1 \2", text)
    text = re.sub(r"([A-Za-z])(\d)", r"\1 \2", text)
    text = re.sub(r"(?<=[A-Za-z])-(?=[A-Za-z])", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()

def extract_block(body, sender="", ts="", use_gemini=True):
    body = normalize_message(body)
    hint = None
    for pat in [
        r"(?:EARNINGS?|REVENUE|REPORT|DATA)\s+(?:OF\s+)?([A-Z]{2,6})\b",
        r"\b(?:PRS|UTS)\s*[/:-]?\s*([A-Z]{2,6})\b",
    ]:
        m = re.search(pat, body, re.I)
        if m:
            code = resolve_station(m.group(1), quiet=True)
            if code:
                hint = code
                break

    notes = []
    data = _empty_data()

    if use_gemini:
        try:
            raw, err = call_gemini(body, sender, ts, hint, GEMINI_THINK_FAST)
            if err:
                notes.append(f"Gemini: {err}")
            if raw:
                data = apply_post_processing(raw, body, hint)
                # Optional light review if too few fields extracted
                nums_in_msg = len(re.findall(r"\d{3,}", body))
                nums_in_data = (
                    sum(len(f) for f in (data.get("prs") or {}).values())
                    + sum(len(f) for f in (data.get("uts") or {}).values())
                    + len(data.get("osop") or [])
                    + len(data.get("goods") or [])
                )
                if nums_in_msg > 4 and nums_in_data < nums_in_msg * 0.4:
                    review = (
                        "\n\n[REVIEW] Previous extraction may have missed numbers. "
                        "Re-read the whole message carefully and return the complete corrected JSON."
                    )
                    raw2, _ = call_gemini(
                        body, sender, ts, hint, GEMINI_THINK_DEEP, review=review
                    )
                    if raw2:
                        d2 = apply_post_processing(raw2, body, hint)
                        if (
                            sum(len(f) for f in (d2.get("prs") or {}).values())
                            + sum(len(f) for f in (d2.get("uts") or {}).values())
                            > nums_in_data
                        ):
                            data = d2
        except Exception as e:
            notes.append(f"Gemini error: {type(e).__name__}")

    if not _has_content(data):
        notes.append("No usable data extracted")
    return data, notes

def process_incoming(text):
    data, notes = _empty_data(), []
    try:
        data, notes = run_with_deadline(
            "extract", extract_block, (text, "", ""), EXTRACT_TIMEOUT
        )
    except TimeoutError:
        data, notes = extract_block(text, "", "", use_gemini=False)
        notes = list(notes) + ["timeout → no Gemini"]
    except Exception as e:
        notes = [str(e)]

    if not _has_content(data):
        return (
            "⚠️ Data samajh nahi aaya. Message check karke dobara bhejiye.\n"
            + "\n".join(f"ℹ️ {x}" for x in dict.fromkeys(notes))
        )

    lines = []
    token = PROCESS_LOCK.acquire(LEASE_SECS, PROCESS_LOCK_TIMEOUT, "sheet-write")
    if token is None:
        lines.append("⚠️ Lock timeout — writing without exclusive lock")
    try:
        for fn, payload, name in (
            (update_google_sheet, data if (data["prs"] or data["uts"]) else None, "UTS/PRS"),
            (update_osop_sheet, data["osop"], "OSOP"),
            (update_iwow_sheet, data["goods"], "IWOW"),
        ):
            if not payload:
                continue
            if token:
                PROCESS_LOCK.renew(token, LEASE_SECS)
            try:
                ok, rep = run_with_deadline(
                    f"sheet:{name}", fn, (payload,), SHEET_OP_TIMEOUT
                )
                lines.extend(rep)
            except Exception as e:
                lines.append(f"❌ {name}: {e}")
                reset_caches()
    finally:
        if token:
            PROCESS_LOCK.release(token)

    lines.extend(f"ℹ️ {n}" for n in dict.fromkeys(notes))
    return "\n".join(lines) if lines else "⚠️ Kuch update nahi hua."

# ===================== WHATSAPP =====================
def send_whatsapp(to, text, phone_id=None):
    pid = str(phone_id or PHONE_NUMBER_ID or "").strip()
    if not (SEND_REPLY and WHATSAPP_TOKEN and pid and to):
        print(f"ℹ️ Reply skipped (SEND_REPLY={SEND_REPLY})")
        return False
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{pid}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    for i in range(0, len(text), 3800):
        chunk = text[i : i + 3800]
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "text",
            "text": {"body": chunk},
        }
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=30)
            if r.status_code >= 300:
                print(f"❌ WhatsApp error {r.status_code}: {r.text[:200]}")
                return False
        except Exception as e:
            print(f"❌ WhatsApp exception: {e}")
            return False
    return True

def message_text(m):
    t = m.get("type")
    if t == "text":
        return ((m.get("text") or {}).get("body") or "").strip()
    if t in ("image", "document", "video", "audio"):
        return ((m.get(t) or {}).get("caption") or "").strip()
    if t == "button":
        return ((m.get("button") or {}).get("text") or "").strip()
    if t == "interactive":
        ir = m.get("interactive") or {}
        rep = ir.get("button_reply") or ir.get("list_reply") or {}
        return (rep.get("title") or "").strip()
    return ""

def handle_message(text, reply_to=None, phone_id=None):
    t0 = time.time()
    try:
        summary = process_incoming(text)
    except Exception as e:
        summary = f"❌ Processing error: {e}"
    print(f"📝 Summary ({time.time() - t0:.1f}s):\n{summary}")
    try:
        _save_processed()
    except Exception:
        pass
    if reply_to:
        send_whatsapp(reply_to, summary, phone_id)
    return summary

MESSAGE_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, MSG_WORKERS), thread_name_prefix="msg"
)

def enqueue_message(text, reply_to, phone_id):
    MESSAGE_EXECUTOR.submit(handle_message, text, reply_to, phone_id)

# ===================== ROUTES =====================
@app.route("/", methods=["GET"])
def home():
    return "Bot is running ✅", 200

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "time_ist": ist_now().strftime("%d/%m/%Y %H:%M")}), 200

@app.route("/webhook", methods=["GET"])
def webhook_verify():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and challenge and VERIFY_TOKEN and token == VERIFY_TOKEN:
        print("✅ Webhook verified")
        return challenge, 200
    return "Forbidden", 403

@app.route("/webhook", methods=["POST"])
def webhook():
    payload = request.get_json(silent=True) or {}
    try:
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {}) or {}
                incoming_pid = (value.get("metadata") or {}).get("phone_number_id") or ""
                for m in value.get("messages", []):
                    text = message_text(m)
                    if not text:
                        continue
                    if already_processed(m.get("id", "")):
                        continue
                    enqueue_message(text, m.get("from"), incoming_pid or None)
    except Exception as e:
        print(f"❌ Webhook Error: {e}")
    return jsonify({"status": "ok"}), 200

def startup_check():
    print("========== STARTUP ==========")
    print(f"SHEET_NAME     : {SHEET_NAME}")
    print(f"GEMINI_API_KEY : {bool(GEMINI_API_KEY)}")
    print(f"CREDENTIALS    : {bool(GOOGLE_CREDENTIALS_STR or GOOGLE_CREDENTIALS_B64)}")
    print(f"SEND_REPLY     : {SEND_REPLY}")
    print(f"IST_NOW        : {ist_now().strftime('%Y-%m-%d %H:%M:%S')}")
    try:
        _load_processed()
        print(f"PROCESSED_MSGS : {len(PROCESSED_MSG_IDS)}")
    except Exception as e:
        print(f"PROCESSED_MSGS load warning: {e}")
    print("=============================")

startup_check()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
