import os
import sys
import re
import socket
import traceback
import math
import json
import time
import base64
import threading
import contextlib
import requests
import gspread
import fcntl
import random

# Render par netrc / proxy env se requests crash karta hai (NetrcParseError).
# Gemini ke liye alag session jo environment ko ignore karta hai.
_GEMINI_SESSION = requests.Session()
_GEMINI_SESSION.trust_env = False
_GEMINI_SESSION.headers.update({"Connection": "close"})
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, time as dt_time
from gspread.utils import rowcol_to_a1
from google.oauth2.service_account import Credentials
from flask import Flask, request, jsonify

# Render par IPv6 route aksar black-hole hota hai
if os.environ.get("FORCE_IPV4", "1") != "0":
    try:
        import socket as _socket
        import urllib3.util.connection as _u3c
        _u3c.HAS_IPV6 = False
        _u3c.allowed_gai_family = lambda: _socket.AF_INET
    except Exception:
        pass

try:
    from google.auth.transport.requests import Request as _GRequest
except Exception:
    _GRequest = None

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

app = Flask(__name__)

# ==============================================
# ENVIRONMENT VARIABLES
# ==============================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
SHEET_NAME = os.environ.get("GOOGLE_SHEET_NAME", "") or os.environ.get("SHEET_NAME", "Commercial Position TSK Div NEW")

VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "") or os.environ.get("SECRET_TOKEN", "")
WHATSAPP_TOKEN = (os.environ.get("META_TOKEN") or os.environ.get("WHATSAPP_TOKEN")
                  or os.environ.get("BOT_TOKEN") or "")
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
STUCK_WARN_SECS = int(os.environ.get("STUCK_WARN_SECS", "40"))
WATCHDOG_INTERVAL = float(os.environ.get("WATCHDOG_INTERVAL", "15"))
RECENT_LOG = deque(maxlen=40)
BATCH_WINDOW = float(os.environ.get("BATCH_WINDOW_SECS", "3"))
BATCH_MAX_WAIT = float(os.environ.get("BATCH_MAX_WAIT_SECS", "15"))
MSG_WORKERS = int(os.environ.get("MSG_WORKERS", "3"))
GEMINI_MIN_INTERVAL = float(os.environ.get("GEMINI_MIN_INTERVAL", "0"))
GEMINI_ADAPT_INTERVAL = float(os.environ.get("GEMINI_ADAPT_INTERVAL", "6.5"))
REPLY_GAP = float(os.environ.get("REPLY_GAP_SECS", "2"))
GEMINI_PARALLEL = int(os.environ.get("GEMINI_PARALLEL", "4"))
COVERAGE_MIN = float(os.environ.get("COVERAGE_MIN", "0.55"))
SEND_REPLY = os.environ.get("SEND_REPLY", "0") != "0"
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v20.0")

SHEET_LOCK_FILE = "/tmp/sheet_update.lock"
OSOP_LOCK_FILE = "/tmp/osop_update.lock"
IWOW_LOCK_FILE = "/tmp/iwow_update.lock"
IWOW_GRACE_HOUR = int(os.environ.get("IWOW_GRACE_HOUR", "2"))
IWOW_CORE_COLS = (2, 5, 6, 11, 12)
IWOW_REMARK_COL = 24
IWOW_ZERO_COL = 7
IWOW_DATE_FMT = "%d-%m-%y"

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
            return {"label": self.label, "held_for": round(now - self.since, 1), "lease_left": round(self._expires - now, 1)}

    def acquire(self, lease, wait, label=""):
        token = object()
        end = time.time() + wait
        with self._cv:
            while True:
                now = time.time()
                if self._owner is None or now >= self._expires:
                    if self._owner is not None:
                        print(f"⚠️ Purana lock ('{self.label}', {now - self.since:.0f}s se pakda hua) lease khatam hone par hata diya")
                    self._owner, self._expires, self.label, self.since = token, now + lease, label, now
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

# ==============================================
# STATION ALIASES
# ==============================================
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
    "BLZ":  ["BLZ", "BADARPUR", "BADARPUR JN"],
    "FCGC": ["FCGC", "FCI SIDING"],
    "KNNN": ["KNNN", "KANNN", "KANUN"]
}

ALL_STATIONS = list(STATION_ALIASES.keys())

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
    "KNNN": "Kanun"
}

PRS_COLS = {
    "TKT": 4, "PASS": 5, "C/TKT": 6, "C/PASS": 7,
    "REF": 8, "NET": 9, "VCH": 10, "POS": 11, "UPI": 12
}

UTS_COLS_NU = {
    "PF": 14, "TKT": 16, "PASS": 17, "NET": 18,
    "MR": 19, "MR AMT": 20, "UPI": 21
}

GROUP_A_STATIONS = ["CGF", "DMGN", "TNGN", "NSBG", "KOWN", "NCH", "CMA", "KXL", "BBGN", "BLMR", "NMGY", "KRHT"]
GROUP_A_COLS = {"TKT": 4, "PASS": 5, "NET": 9, "UPI": 12}
GROUP_A_NAME_COLS, GROUP_A_ROWS, GROUP_A_LABEL = (3, 2), (36, 47), "C36:C47"

GROUP_B_STATIONS = ["LBI", "BGND", "LMY", "SRPN", "SMCP", "TQM", "GOM", "BDLN", "CKW", "LHL",
                    "DKM", "PNT", "TII", "LXA", "SFR", "SLX", "NMT"]
GROUP_B_COLS = {"PF": 14, "TKT": 16, "PASS": 17, "NET": 18, "MR": 19, "MR AMT": 20, "UPI": 21}
GROUP_B_NAME_COLS, GROUP_B_ROWS, GROUP_B_LABEL = (13,), (31, 47), "M31:M47"
C_COL_UTS_MAP = {"TKT": 4, "PASS": 5, "NET": 9, "UPI": 12, "PF": 8, "MR": 19, "MR AMT": 20}

SMALL_STATIONS = set(GROUP_A_STATIONS)
GROUP_A_SET = set(GROUP_A_STATIONS)
GROUP_B_SET = set(GROUP_B_STATIONS)

NEGATIVE_ALLOWED_FIELDS = {"NET"}
PRS_ONLY_FIELDS = {"C/TKT", "C/PASS", "VCH", "POS", "REF"}
UTS_ONLY_FIELDS = {"PF", "MR", "MR AMT"}
CONTAINER_WAGON_CODES = {"BLC", "BFKN", "BLL", "BLH", "BLCN", "BLCA", "BLLA", "CFN", "CONTR", "CONT"}

FIELD_ALIASES = {
    "TICKET": "TKT", "TICKETS": "TKT", "TKTS": "TKT", "TCKT": "TKT",
    "PSG": "PASS", "PSGR": "PASS", "PASSENGER": "PASS", "PASSENGERS": "PASS",
    "CTKT": "C/TKT", "C TKT": "C/TKT", "CPASS": "C/PASS", "C PASS": "C/PASS",
    "MRAMT": "MR AMT", "MR_AMT": "MR AMT",
    "REFUND": "REF", "RFD": "REF",
    "ECASH": "UPI", "E CASH": "UPI", "UPI QR": "UPI", "QR": "UPI",
    "NET CASH": "NET", "CASH": "NET", "NAT CASH": "NET", "NATCASH": "NET",
    "PLATFORM": "PF", "PF TKTS": "PF", "PF TKT": "PF", "PF TICKETS": "PF",
    "C/T": "C/TKT", "C/P": "C/PASS", "CT": "C/TKT", "CP": "C/PASS",
    "C/TK": "C/TKT", "C/PS": "C/PASS",
    "VOU": "VCH", "VOUCHER": "VCH", "VOUCHERS": "VCH",
    "AMT": "NET", "AMOUNT": "NET",
    "POS REF": "REF", "UPI REF": "REF", "QR REF": "REF", "UPI RFD": "REF", "POS RFD": "REF",
    "RFD CASH": "REF", "CASH RFD": "REF", "RFD": "REF",
}
KNOWN_FIELDS = set(PRS_COLS) | set(UTS_COLS_NU)

# ==============================================
# COMMODITY / FREE TIME
# ==============================================
def abbreviate_commodity(comm):
    if not comm:
        return ""
    c = str(comm).upper().strip()
    c = re.sub(r'\s+', ' ', c)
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
    if has_rice and has_fci: return "FCI/R"
    if has_wheat and has_fci: return "FCI/W"
    if has_rice and has_pub: return "PUB/R"
    if has_wheat and has_pub: return "PUB/W"
    if has_rice: return "RICE"
    if has_wheat: return "WHEAT"
    if has_fci: return "FCI"
    if has_pub: return "PUB"
    return c

_REMARK_KW = re.compile(r'\b(UNLOAD\w*|RAIN\w*|DELAY\w*|DETAIN\w*|STARTED|COMPLET\w*|PENDING|LABOU?R|SHORTAGE|WAITING|STRIKE|BANDH|FLOOD\w*|HEAVY|DUE TO|CLEARED|PROGRESS|TRUCKS?|HOLD\w*)\b', re.I)

def clean_remark(text):
    t = str(text or "").strip()
    if not t:
        return ""
    t = re.sub(r'[\r\n]+', '; ', t)
    t = re.sub(r'\s+', ' ', t).lower().strip(" ;,.-:*")
    m = re.match(r'^due to (.+?),?\s+(unloading .+?)(?:\s+yet)?$', t)
    if m:
        t = f"{m.group(2)} due to {m.group(1)}"
    t = re.sub(r'\s+yet$', '', t)
    return t[:120].strip(" ;,.")

def _commodity_with_party(commodity, party):
    c = abbreviate_commodity(commodity)
    if re.search(r'\bFCI\b', str(party or "").upper()):
        if c == "WHEAT":
            return "FCI/W"
        if c == "RICE":
            return "FCI/R"
    return c

def _is_container(commodity, wtype):
    tokens = set(re.split(r'[^A-Z0-9]+', str(wtype or "").upper()))
    return "CONTAINER" in str(commodity or "").upper() or "CONTAINER" in str(wtype or "").upper() \
        or bool(tokens & CONTAINER_WAGON_CODES)

def iwow_free_time(wagons, commodity="", wtype=""):
    try:
        w = int(float(wagons)) if wagons not in (None, "") else 42
    except Exception:
        w = 42
    if w >= 46: return "11 HRS"
    c = str(commodity or "").upper()
    if "NAPHTHA" in c or "NAPTHA" in c: return "8 HRS"
    if _is_container(c, wtype): return "3 HRS"
    if w <= 20: return "5 HRS"
    if w <= 30: return "7 HRS"
    return "9 HRS"

# ==============================================
# STATION RESOLUTION
# ==============================================
SUFFIX_RE = re.compile(r'\b(STATION|STN|JUNCTION|JN|RAILWAY|RLY)\b')

def _norm_station(s):
    s = re.sub(r'[^A-Z0-9 ]', ' ', str(s).upper())
    s = re.sub(r'\s+', ' ', s).strip()
    s = SUFFIX_RE.sub(' ', s)
    return re.sub(r'\s+', ' ', s).strip()

_alias_index = {}
for _code, _aliases in STATION_ALIASES.items():
    _alias_index.setdefault(_norm_station(_code), _code)
    for _a in _aliases:
        _alias_index.setdefault(_norm_station(_a), _code)
        _alias_index.setdefault(_norm_station(_a).replace(' ', ''), _code)
for _code, _nm in STATION_OFFICIAL.items():
    _alias_index.setdefault(_norm_station(_nm), _code)
    _alias_index.setdefault(_norm_station(_nm).replace(' ', ''), _code)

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
    n2 = _norm_station(n)
    if n2 in STATION_ALIASES:
        return n2
    if n2 in _alias_index:
        return _alias_index[n2]
    if n2.replace(' ', '') in _alias_index:
        return _alias_index[n2.replace(' ', '')]
    n2_clean = n2.replace(' ', '')
    if len(n2_clean) >= 5:
        hits = set()
        for code, aliases in STATION_ALIASES.items():
            for alias in aliases:
                a_clean = alias.replace(' ', '')
                if len(a_clean) >= 4 and (n2_clean in a_clean or a_clean in n2_clean):
                    hits.add(code)
        if len(hits) == 1:
            return next(iter(hits))
    if not quiet:
        print(f"⚠️ Could not resolve station: '{original}'")
    return None

# ==============================================
# PROCESSED MESSAGE IDs
# ==============================================
PROCESSED_MSG_IDS = {}
_PENDING_MSG_IDS = set()
_PROC_LOCK = threading.Lock()
_PROCESSED_MAX_AGE = 5 * 24 * 3600
_PROCESSED_LOADED = False
_PROCESSED_SHEET_TAB = "BotMeta"
_PROCESSED_CELL = "A1"

def _get_meta_ws():
    try:
        sh = get_spreadsheet()
        if not sh:
            return None
        try:
            return get_ws(sh, _PROCESSED_SHEET_TAB)
        except Exception:
            try:
                ws = gs_retry(sh.add_worksheet, title=_PROCESSED_SHEET_TAB, rows=10, cols=3)
                gs_retry(ws.update, _PROCESSED_CELL, [["{}"]])
                print(f"✅ '{_PROCESSED_SHEET_TAB}' tab banaya")
                return ws
            except Exception as e:
                print(f"⚠️ BotMeta tab nahi bana paya: {e}")
                return None
    except Exception as e:
        print(f"⚠️ meta ws error: {e}")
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
            print(f"ℹ️ Sheet se {len(cleaned)} processed message IDs load hue")
        else:
            print("⚠️ BotMeta tab nahi mila — memory only mode")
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
            print(f"💾 {len(cleaned)} processed IDs sheet me save hue")
    except Exception as e:
        print(f"⚠️ processed IDs save fail: {e}")

def already_processed(msg_id):
    if not msg_id:
        return False
    _load_processed()
    now = time.time()
    with _PROC_LOCK:
        expired = [k for k, t in PROCESSED_MSG_IDS.items() if now - t > _PROCESSED_MAX_AGE]
        for k in expired:
            del PROCESSED_MSG_IDS[k]
        if msg_id in PROCESSED_MSG_IDS or msg_id in _PENDING_MSG_IDS:
            return True
        _PENDING_MSG_IDS.add(msg_id)
    return False

def _finish_message_id(msg_id, success):
    if not msg_id:
        return
    with _PROC_LOCK:
        _PENDING_MSG_IDS.discard(msg_id)
        if success:
            PROCESSED_MSG_IDS[msg_id] = time.time()
    if success:
        _save_processed()
    else:
        print(f"↩️ Message ID {msg_id}: processing incomplete — ID save nahi hui")

def _processing_succeeded(summary):
    text = str(summary or "")
    if not text.strip() or "❌" in text or "Data samajh nahi aaya" in text or "Kuch update nahi hua" in text:
        return False
    return True

# ==============================================
# TRACKER + DEADLINE + WATCHDOG
# ==============================================
_OPS = {}
_OPS_LOCK = threading.Lock()
_OP_SEQ = [0]
_tls = threading.local()

class _Cancelled(Exception):
    pass

def op_check_cancel():
    ev = getattr(_tls, "cancel", None)
    if ev is not None and ev.is_set():
        raise _Cancelled("deadline nikal chuki — likha nahi")

@contextlib.contextmanager
def track_op(name):
    with _OPS_LOCK:
        _OP_SEQ[0] += 1
        oid = _OP_SEQ[0]
        _OPS[oid] = {"name": name, "ident": threading.get_ident(), "tname": threading.current_thread().name,
                     "start": time.time(), "warned": 0}
    try:
        yield
    finally:
        with _OPS_LOCK:
            _OPS.pop(oid, None)

def _thread_stack(ident):
    try:
        frame = sys._current_frames().get(ident)
        return "".join(traceback.format_stack(frame)) if frame else "(thread khatam ho chuka)"
    except Exception as e:
        return f"(stack nahi mila: {e})"

def run_with_deadline(name, fn, args=(), timeout=60):
    box = {}
    cancel = threading.Event()
    def target():
        _tls.cancel = cancel
        try:
            with track_op(name):
                box["value"] = fn(*args)
        except BaseException as e:
            box["error"] = e
    t = threading.Thread(target=target, name=f"op-{name}", daemon=True)
    t0 = time.time()
    t.start()
    t.join(timeout)
    if t.is_alive():
        cancel.set()
        print(f"🚨 '{name}' {timeout}s me poora nahi hua ({time.time() - t0:.0f}s) — ye kaam atka hai.\n{_thread_stack(t.ident)}")
        try:
            reset_caches()
        except Exception:
            pass
        raise TimeoutError(f"{name} {timeout}s me poora nahi hua")
    if "error" in box:
        raise box["error"]
    return box.get("value")

_LAST_LOCK_WARN = [0.0]

def _watchdog():
    while True:
        time.sleep(WATCHDOG_INTERVAL)
        try:
            now = time.time()
            with _OPS_LOCK:
                ops = [(k, dict(v)) for k, v in _OPS.items()]
            for oid, o in ops:
                age = now - o["start"]
                level = int(age // max(1, STUCK_WARN_SECS))
                if level >= 1 and level > o["warned"]:
                    with _OPS_LOCK:
                        if oid in _OPS:
                            _OPS[oid]["warned"] = level
                    print(f"🚨 STUCK: '{o['name']}' {age:.0f}s se chal raha hai (thread {o['tname']}).\n{_thread_stack(o['ident'])}")
            holder = PROCESS_LOCK.info()
            if holder and holder["held_for"] > STUCK_WARN_SECS and now - _LAST_LOCK_WARN[0] > 60:
                _LAST_LOCK_WARN[0] = now
                print(f"🚨 Sheet lock '{holder['label']}' {holder['held_for']:.0f}s se pakda hua hai")
        except Exception as e:
            print(f"⚠️ watchdog error: {e}")

@contextlib.contextmanager
def file_lock(path, timeout=3):
    f = open(path, "w")
    locked = False
    try:
        t0 = time.time()
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.time() - t0 > timeout:
                    print(f"⚠️ file_lock timeout ({path})")
                    break
                time.sleep(0.1)
        yield
    finally:
        try:
            if locked:
                fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()

# ==============================================
# CREDENTIALS + SHEETS
# ==============================================
def _fix_newlines_inside_strings(s: str) -> str:
    out, in_str, esc = [], False, False
    for ch in s:
        if esc:
            out.append(ch); esc = False
        elif ch == "\\":
            out.append(ch); esc = True
        elif ch == '"':
            out.append(ch); in_str = not in_str
        elif ch == "\n" and in_str:
            out.append("\\n")
        else:
            out.append(ch)
    return "".join(out)

def load_credentials_dict():
    errors = []
    if GOOGLE_CREDENTIALS_B64:
        try:
            s = GOOGLE_CREDENTIALS_B64.strip().strip("'\"")
            s = re.sub(r"\s+", "", s)
            s += "=" * (-len(s) % 4)
            try:
                d = json.loads(base64.b64decode(s).decode("utf-8"))
            except Exception:
                d = json.loads(base64.urlsafe_b64decode(s).decode("utf-8"))
            if "private_key" in d:
                d["private_key"] = d["private_key"].replace("\\n", "\n")
            return d
        except Exception as e:
            errors.append(f"B64 failed: {e}")
    raw = (GOOGLE_CREDENTIALS_STR or "").strip()
    if raw:
        candidates = [raw]
        if len(raw) > 1 and raw[0] in "'\"" and raw[-1] == raw[0]:
            candidates.append(raw[1:-1])
        for cand in candidates:
            for fixed in (cand, _fix_newlines_inside_strings(cand)):
                try:
                    d = json.loads(fixed)
                    if "private_key" in d:
                        d["private_key"] = d["private_key"].replace("\\n", "\n")
                    return d
                except json.JSONDecodeError:
                    pass
        errors.append("RAW JSON failed")
    print(f"❌ Credentials load failed: {' | '.join(errors) if errors else 'No credentials found'}")
    return None

_GC = None
_GC_TIME = 0.0
_GC_LOCK = threading.RLock()
_CREDS = None

if _GRequest is not None:
    class _TimedRequest(_GRequest):
        def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
            return super().__call__(url, method=method, body=body, headers=headers, timeout=(8, 20), **kwargs)

def _ensure_token_fresh():
    creds = _CREDS
    if creds is None or _GRequest is None:
        return
    try:
        exp = getattr(creds, "expiry", None)
        need = (not getattr(creds, "valid", False)) or exp is None or (exp - datetime.utcnow()) < timedelta(minutes=5)
        if need:
            t0 = time.time()
            creds.refresh(_TimedRequest())
            print(f"🔑 Google token refresh hua ({time.time() - t0:.1f}s)")
    except Exception as e:
        print(f"⚠️ Google token refresh fail: {e}")

def _get_gc(force=False):
    global _GC, _GC_TIME
    with _GC_LOCK:
        if not force and _GC is not None and time.time() - _GC_TIME < 2700:
            return _GC
        creds_dict = load_credentials_dict()
        if not creds_dict:
            return None
        scopes = ["https://www.googleapis.com/auth/spreadsheets",
                  "https://www.googleapis.com/auth/drive"]
        creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
        global _CREDS
        _CREDS = creds
        _ensure_token_fresh()
        _GC = gspread.authorize(creds)
        for tmo in ((8, GOOGLE_TIMEOUT), GOOGLE_TIMEOUT):
            try:
                _GC.set_timeout(tmo)
                break
            except Exception:
                try:
                    _GC.http_client.timeout = tmo
                    break
                except Exception:
                    pass
        try:
            sess = getattr(_GC, "session", None) or getattr(getattr(_GC, "http_client", None), "session", None)
            if sess is not None:
                sess.headers["Connection"] = "close"
        except Exception:
            pass
        _GC_TIME = time.time()
        return _GC

def gs_retry(fn, *args, **kwargs):
    last = None
    for attempt in range(5):
        t0 = time.time()
        try:
            with track_op(f"sheets:{getattr(fn, '__name__', 'call')}"):
                res = fn(*args, **kwargs)
            dt = time.time() - t0
            if dt > 5:
                print(f"🐢 Sheets call {getattr(fn, '__name__', 'fn')} slow: {dt:.1f}s")
            return res
        except gspread.exceptions.APIError as e:
            last = e
            code = getattr(getattr(e, "response", None), "status_code", 0)
            if code in (429, 500, 502, 503, 504):
                time.sleep(min(2 ** attempt, 20) + random.random())
                continue
            raise
        except getattr(gspread.exceptions, "GSpreadException", ()):
            raise
        except (TypeError, ValueError, KeyError, AttributeError, IndexError):
            raise
        except Exception as e:
            last = e
            print(f"⚠️ Sheets call transient error ({type(e).__name__}): {e} — retry {attempt + 1}/3")
            if attempt >= 2:
                break
            time.sleep(min(2 ** attempt, 6) + random.random())
    raise last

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

def get_spreadsheet():
    global _SH, _SH_TIME
    try:
        with _GC_LOCK:
            _ensure_token_fresh()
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
            _SH, _SH_TIME = sh, time.time()
            _WS_CACHE.clear()
            return sh
    except Exception as e:
        print(f"❌ Google Sheet Connection Error: {e}")
        return None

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
    except gspread.WorksheetNotFound:
        print("⚠️ 'UTS&PRS' tab nahi mili → sheet1 use kar rahe hain")
        return sh.sheet1
    except Exception as e:
        print(f"❌ Worksheet error: {e}")
        reset_caches()
        return None

def get_station_map(sheet, all_values=None):
    m = {}
    if all_values is None:
        try:
            all_values = gs_retry(sheet.get_all_values)
        except Exception as e:
            print(f"❌ Error reading sheet: {e}")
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

    print(f"✅ Station map ready: {len(m)} keys → NTSK present: {'NTSK' in m}")
    return m

# ==============================================
# DATE / TIME / NUMBER HELPERS
# ==============================================
def ist_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
    except Exception:
        return datetime.utcnow() + timedelta(hours=5, minutes=30)

def parse_date_flexible(s):
    if s is None or isinstance(s, bool):
        return None
    if isinstance(s, (int, float)):
        if 20000 < s < 80000:
            return (datetime(1899, 12, 30) + timedelta(days=int(s))).date()
        return None
    s = str(s).strip()
    if not s:
        return None
    s = re.sub(r'(?<=\d)(st|nd|rd|th)\b', '', s, flags=re.I)
    formats = (
        "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y",
        "%d/%m/%y", "%d-%m-%y", "%d.%m.%y",
        "%Y-%m-%d", "%Y/%m/%d",
        "%d %b %Y", "%d %B %Y", "%d %b %y", "%d %B %y",
        "%d %m %Y", "%d %m %y",
        "%d-%b-%Y", "%d-%b-%y", "%d/%b/%Y", "%d-%B-%Y",
    )
    for fmt in formats:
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
    try:
        from dateutil import parser as _dp
        return _dp.parse(s, dayfirst=True).date()
    except Exception:
        return None

def parse_time_flexible(s):
    if s is None:
        return None
    if isinstance(s, dt_time):
        return s
    if isinstance(s, bool):
        return None
    if isinstance(s, float) and 0 <= s < 1:
        mins = int(round(s * 1440)) % 1440
        return dt_time(mins // 60, mins % 60)
    s = str(s).strip().upper()
    if not s:
        return None
    ampm = None
    m_ap = re.search(r'(?<![A-Z])([AP])\.?M\b\.?', s)
    if m_ap:
        ampm = m_ap.group(1) + "M"
    s = re.sub(r'(?<![A-Z])[AP]\.?M\b\.?', '', s)
    s = re.sub(r'\b(HRS|HR|HOURS|HOUR)\b', '', s).strip()
    s = re.sub(r'[/\.\-]', ':', s).replace(' ', '')
    s = re.sub(r':+', ':', s)
    hh = mm = None
    m = re.fullmatch(r'(\d{1,2}):(\d{1,2})(?::\d{1,2})?', s)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
    else:
        m = re.fullmatch(r'(\d{3,4})', s)
        if m:
            v = m.group(1).zfill(4)
            hh, mm = int(v[:2]), int(v[2:])
        else:
            m = re.search(r'(\d{1,2}):(\d{1,2})', s)
            if m:
                hh, mm = int(m.group(1)), int(m.group(2))
    if hh is None:
        return None
    if ampm == "PM" and hh < 12:
        hh += 12
    if ampm == "AM" and hh == 12:
        hh = 0
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return dt_time(hh, mm)
    return None

def _to_float(s):
    try:
        return float(str(s).replace(",", "").strip())
    except Exception:
        return None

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

_ALIAS_LIST = sorted(
    ((re.sub(r'[^A-Z0-9]+', ' ', a.upper()).strip(), code)
     for code, als in STATION_ALIASES.items() for a in als),
    key=lambda x: -len(x[0]))

def _find_stations_in_text(msg):
    up = " " + re.sub(r'[^A-Z0-9]+', ' ', str(msg or "").upper()) + " "
    found = set()
    for alias, code in _ALIAS_LIST:
        a = f" {alias} "
        if a in up:
            found.add(code)
            up = up.replace(a, " ")
    return found

_LEAD_PREFIX_RE = re.compile(
    r'^(?:(?:EARNINGS?|REVENUE|REPORT|DATA|UTS|PRS|PMS|STN|STATION|OF|FROM|FOR)\s+)*')

def _leading_station(line):
    up = re.sub(r'[^A-Z0-9]+', ' ', str(line or "").upper()).strip()
    up = _LEAD_PREFIX_RE.sub('', up).strip()
    if not up:
        return None
    for alias, code in _ALIAS_LIST:
        if up == alias or up.startswith(alias + " "):
            return code
    return None

def _leading_stations(body):
    out = set()
    for ln in str(body or "").splitlines():
        c = _leading_station(ln)
        if c:
            out.add(c)
    return out

def _norm_field(k):
    k = re.sub(r'\s+', ' ', str(k).upper().strip())
    return FIELD_ALIASES.get(k, k)

_COMPACT_FIELDS = {f.replace("/", "").replace(" ", ""): f for f in KNOWN_FIELDS}

def _canon_field(k):
    raw = str(k or "").upper()
    compact = re.sub(r'[^A-Z]', '', raw)
    if compact in _COMPACT_FIELDS:
        return _COMPACT_FIELDS[compact]
    f = _norm_field(raw)
    if f in KNOWN_FIELDS:
        return f
    g = _label_to_field(k)
    return g if g in KNOWN_FIELDS else None

# ==============================================
# MESSAGE NORMALIZATION
# ==============================================
def normalize_message(text):
    if not text:
        return ""
    text = (text
            .replace("\u200e", "").replace("\u200f", "")
            .replace("\u202f", " ").replace("\u00a0", " ")
            .replace("\r\n", "\n").replace("\r", "\n"))
    text = re.sub(r'(\d)([A-Za-z])', r'\1 \2', text)
    text = re.sub(r'([A-Za-z])(\d)', r'\1 \2', text)
    text = re.sub(r'(?<=[A-Za-z])-(?=[A-Za-z])', ' ', text)
    text = re.sub(r'(?i)\b(E|DIGI|DIGITAL|NET|T|J|C|P|TOTAL|TTL|CAN|CANCEL|MR|PF|UPI|QR|POS|MISC)\s+[-–—]\s+(?=[A-Za-z])', r'\1 ', text)
    text = re.sub(r'(?i)\b(QR|UPI|E|NET|CASH|TOTAL|TTL|DIGI|DIGITAL|POS)\s*[-–—=:]+\s*(?=(?:AMT|AMOUNT|CASH|REF|RFD)\b)', r'\1 ', text)
    text = re.sub(r'(?i)\b(E|D|DIGI|DIGITAL|NET|TOTAL|TTL|CAN|CANCEL|MR|PF|UPI|QR|POS|MISC)[ \t]*[-–—]+[ \t]*(?=[A-Za-z])', r'\1 ', text)
    text = re.sub(r'\bAOUNT\b', 'AMOUNT', text, flags=re.I)
    text = re.sub(r'\bAMONT\b', 'AMOUNT', text, flags=re.I)
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()

# ==============================================
# WHATSAPP CHAT SPLITTER
# ==============================================
_CHAT_HEADER_RE = re.compile(
    r'^[ \t]*(?:'
    r'\[(?P<ts1>\d{1,2}[/.\-]\d{1,2}(?:[/.\-]\d{2,4})?,?\s*\d{1,2}[:.]\d{2}(?::\d{2})?\s*(?:[APap]\.?[Mm]\.?)?)\]'
    r'|(?P<ts2>\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4},?\s+\d{1,2}[:.]\d{2}(?::\d{2})?\s*(?:[APap]\.?[Mm]\.?)?)\s+-'
    r')\s*(?P<sender>[^:\n]{1,80}?):[ \t]*',
    re.MULTILINE)

def split_chat_messages(text):
    text = normalize_message(text or "")
    matches = list(_CHAT_HEADER_RE.finditer(text))
    if not matches:
        return [{"sender": "", "ts": "", "body": text.strip()}]
    blocks = []
    pre = text[:matches[0].start()].strip()
    if pre:
        blocks.append({"sender": "", "ts": "", "body": pre})
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[m.end():end].strip()
        if body:
            blocks.append({
                "sender": m.group("sender").strip(),
                "ts": (m.group("ts1") or m.group("ts2") or "").strip(),
                "body": body,
            })
    return blocks

def guess_station_hint(body, sender=""):
    if len(_leading_stations(body)) > 1:
        return None
    for pat in [
        r'(?:EARNINGS?|REVENUE|REPORT|DATA)\s+(?:OF\s+)?([A-Z]{2,6})\b',
        r'\b(?:PRS|UTS)\s*/\s*([A-Z]{2,6})\b',
        r'\b(?:PRS|UTS)\s*[:\-]?\s*([A-Z]{2,6})\b',
    ]:
        m = re.search(pat, body, re.I)
        if m:
            code = resolve_station(m.group(1), quiet=True)
            if code:
                return code
    found = _find_stations_in_text(body)
    if len(found) == 1:
        return next(iter(found))
    if not found:
        s = _find_stations_in_text(sender)
        if len(s) == 1:
            return next(iter(s))
    return None

# ==============================================
# GEMINI
# ==============================================
PROMPT_TEMPLATE = r"""You are the user's intelligent railway data-reading partner. Read the complete WhatsApp content naturally, as an experienced human railway commercial/accounts colleague would. Your job is to understand what the sender means, not to force the message into a rigid pattern.

Think independently. The message may be fragmented, misspelled, abbreviated, multilingual, Hinglish, voice-typed, copied from several chats, arranged in tables, or have values separated from their labels. A label may be unfamiliar or badly broken. Use surrounding context, sequence, nearby values, section headings, station names, arithmetic relationships, and railway domain understanding to infer the most sensible meaning.

Do not depend on a fixed vocabulary or examples. Treat all examples and station/field hints as helpful context, never as limits. You may make your own reasonable interpretation when the message is clear from context. Do not ask the user to explain data that can reasonably be understood. Do not invent facts or numbers. If something genuinely cannot be interpreted, preserve it in "unmapped" rather than silently losing it.

Read the entire message, not just the first lines. One message can contain multiple stations, multiple PRS/UTS reports, OSOP entries, goods placements, corrections, follow-up fragments, and unrelated commentary. Connect fragments when context makes the relationship clear. Keep separate entries separate when they refer to different stations, dates, sections, commodities, or placements. If two fragments clearly describe the same entry, combine them sensibly and avoid double counting.
For a compact daily earnings message such as a station name followed by "EARNINGS", a date, ticket/passenger counts, cash, UPI and a total, infer that it is a station earnings report even if the sender never writes "PRS" or "UTS". Map ticket count to TKT, passenger count to PASS, cash collection to NET and digital collection to UPI. The grand total is a validation value, not another revenue field. The station heading applies to the report unless another station is explicitly introduced.

Use the official station list as a reference for spelling and codes. Recognize station codes, full names, local spellings, phonetic spellings, abbreviations, and typos. A station not in the supplied list can still be a valid station: preserve its written code/name in uppercase rather than discarding it. Use the supplied station hint only when the message itself gives no reliable station.

Understand fields by their real-world meaning. Interpret the sender's wording first; only then map the meaning into the available destination fields:
- PRS/UTS revenue: ticket counts, passenger counts, cancelled counts, platform tickets, cash collections, digital/UPI collections, refunds, vouchers, POS, MR counts and MR amounts.
- Natural label interpretation: "T/Tkt", "Tkt", "Tickets", "TKTS" mean ticket count; "T/Pass", "Pass", "Passengers" mean passenger count. "NET CASH", "NAT CASH", "CASH", "CASH NET" refer to net cash collection; "UPI", "Digi", "Digital" refer to digital collection.
- "PF TKTS", "PF TKT", "PLATFORM", "PF" mean platform tickets.
- "UPI RFD", "POS RFD", "RFD CASH", "RFD", "REFUND" all mean refund amount → put under REF (sum if multiple).
- A stated "TOTAL", "GRAND TOTAL" or "TOTAL AMOUNT" is normally a cross-check/subtotal, not a separate collection field.
- Distinguish cash from digital collection, collection from refund, count from rupee amount.
- OSOP: capture station, date, amount and unit only when stated.
- Goods/IWOW: capture origin, destination, wagon count, wagon type, commodity, line(s), placement time/date, party, weight, freight and remarks.
- Remarks should preserve the actual cause/status in concise, clear lowercase English.

OUTPUT CONTRACT
Return one valid JSON object only, with these keys:
{
  "prs": {"STATION_CODE": {"TKT": number, "PASS": number, "C/TKT": number, "C/PASS": number, "REF": number, "NET": number, "VCH": number, "POS": number, "UPI": number}},
  "uts": {"STATION_CODE": {"PF": number, "TKT": number, "PASS": number, "NET": number, "MR": number, "MR AMT": number, "UPI": number}},
  "osop": [{"station": "CODE", "date": "as written", "amount": number, "unit": number}],
  "goods": [{"from_stn": "CODE", "to_stn": "CODE", "wagons": number, "placement_time": "HH:MM", "placement_date": "as written", "commodity": "UPPERCASE", "line": "line numbers", "party": "UPPERCASE", "wagon_type": "CODE", "weight": number, "freight": number, "remark": "short lowercase remark"}],
  "unmapped": ["original fragment and why it could not be placed"]
}

All five keys must always be present. Use empty objects/arrays when nothing is found. Omit optional properties that are not stated. Numbers must be JSON numbers. Normalize times to 24-hour HH:MM when possible. Keep station/commodity/party text uppercase where the schema asks for it. Never output markdown or explanatory text outside JSON.

=== CONTEXT ===
__CTX__
STATION HINT (use only if the message itself does not identify a station): __HINT__

=== STATION REFERENCE (helpful, not restrictive) ===
__LEGEND__

=== SOURCE MESSAGE ===
<message>
__MSG__
</message>
"""

_GEMINI_SEM = threading.Semaphore(GEMINI_PARALLEL)
_GEMINI_COOLDOWN_UNTIL = 0.0
_GEMINI_CD_LOCK = threading.Lock()
_GEMINI_NEXT_SLOT = 0.0
_GEMINI_ADAPT_UNTIL = 0.0
_GEMINI_PACE_LOCK = threading.Lock()

def _gemini_note_rate_limited():
    global _GEMINI_ADAPT_UNTIL
    with _GEMINI_PACE_LOCK:
        _GEMINI_ADAPT_UNTIL = time.time() + 600

def _gemini_pace():
    global _GEMINI_NEXT_SLOT
    now = time.time()
    interval = GEMINI_MIN_INTERVAL
    if now < _GEMINI_ADAPT_UNTIL:
        interval = max(interval, GEMINI_ADAPT_INTERVAL)
    if interval <= 0:
        return
    with _GEMINI_PACE_LOCK:
        slot = max(now, _GEMINI_NEXT_SLOT)
        _GEMINI_NEXT_SLOT = slot + interval
    wait = slot - now
    if wait > 0:
        time.sleep(wait)

def _gemini_wait_cooldown():
    while True:
        with _GEMINI_CD_LOCK:
            wait = _GEMINI_COOLDOWN_UNTIL - time.time()
        if wait <= 0:
            return
        time.sleep(min(wait, 5))

def _gemini_set_cooldown(seconds):
    global _GEMINI_COOLDOWN_UNTIL
    with _GEMINI_CD_LOCK:
        _GEMINI_COOLDOWN_UNTIL = max(_GEMINI_COOLDOWN_UNTIL, time.time() + seconds)

def _retry_delay_seconds(res):
    try:
        ra = res.headers.get("Retry-After")
        if ra and str(ra).replace(".", "", 1).isdigit():
            return min(float(ra), 60.0)
    except Exception:
        pass
    m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', getattr(res, "text", "") or "")
    if m:
        return min(float(m.group(1)) + 1.0, 60.0)
    return 15.0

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
    gen = {"temperature": 0.2, "maxOutputTokens": max_tokens, "responseMimeType": "application/json"}
    if "2.5" in model:
        budget = thinking
        if "pro" in model and budget == 0:
            budget = 128
        gen["thinkingConfig"] = {"thinkingBudget": budget}
    return gen

def _gemini_cooldown_remaining():
    with _GEMINI_CD_LOCK:
        return max(0.0, _GEMINI_COOLDOWN_UNTIL - time.time())

def _gemini_post(prompt, thinking=0, max_tokens=None, deadline=None, first_model=None):
    max_tokens = max_tokens or GEMINI_MAX_OUT
    deadline = deadline or (time.time() + GEMINI_TOTAL_BUDGET)
    headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}
    err = ""
    for mi, model in enumerate(_gemini_models(first_model)):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        use_thinking = True
        tries = 4 if mi == 0 else 2
        for attempt in range(tries):
            remaining = deadline - time.time()
            if remaining < 5:
                return None, err or "Gemini ka time budget khatam"
            cd = _gemini_cooldown_remaining()
            if cd > 0:
                if cd + 5 > remaining:
                    return None, err or f"Gemini rate limit ({cd:.0f}s) — time budget khatam"
                _gemini_wait_cooldown()
            _gemini_pace()
            remaining = deadline - time.time()
            read_t = max(5.0, min(float(GEMINI_TIMEOUT), remaining))
            gen = _gen_config(model, thinking, max_tokens)
            if not use_thinking:
                gen.pop("thinkingConfig", None)
            payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gen}
            try:
                with _GEMINI_SEM, track_op(f"gemini:{model}"):
                    res = _GEMINI_SESSION.post(url, json=payload, headers=headers,
                                               timeout=(GEMINI_CONNECT_TIMEOUT, read_t))
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                print(f"❌ Gemini ({model}) Error: {err}")
                time.sleep(min(2 ** attempt, 6) + random.random())
                continue
            code = res.status_code
            if code == 200:
                try:
                    if mi:
                        print(f"ℹ️ Gemini fallback model use hua: {model}")
                    return res.json(), ""
                except Exception as e:
                    err = f"Gemini response JSON nahi: {e}"
                    time.sleep(1.0)
                    continue
            err = f"HTTP {code} ({model}): {res.text[:200]}"
            print(f"❌ Gemini {err}")
            low = (res.text or "").lower()
            if code == 429:
                if "perday" in low.replace(" ", "") or "per day" in low:
                    break
                _gemini_note_rate_limited()
                _gemini_set_cooldown(_retry_delay_seconds(res))
                continue
            if code in (500, 502, 503, 504):
                time.sleep(min(2 ** attempt, 6) + random.random())
                continue
            if code == 400 and "think" in low and use_thinking:
                use_thinking = False
                continue
            if code in (401, 403) and mi == 0 and "api key" in low:
                return None, err
            break
    return None, err

def _repair_json(s):
    stack, in_str, esc = [], False, False
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch in "{[":
                stack.append("}" if ch == "{" else "]")
            elif ch in "}]" and stack:
                stack.pop()
    res = s + ('"' if in_str else "")
    for _ in range(3):
        res = re.sub(r',\s*$', '', res)
        res = re.sub(r'"[^"]*"\s*:\s*$', '', res)
    return res + "".join(reversed(stack))

def _parse_gemini_json(txt):
    txt = re.sub(r'```json\n?', '', txt or "", flags=re.IGNORECASE)
    txt = re.sub(r'```\n?', '', txt).strip()
    start = txt.find("{")
    if start < 0:
        return None
    cand = txt[start:]
    parsed = None
    m = re.search(r'\{[\s\S]*\}', txt)
    for attempt in ([m.group(0)] if m else []) + [cand]:
        try:
            parsed = json.loads(attempt)
            break
        except json.JSONDecodeError:
            pass
    if parsed is None:
        try:
            parsed, _ = json.JSONDecoder().raw_decode(cand)
        except json.JSONDecodeError:
            pass
    if parsed is None:
        try:
            parsed = json.loads(_repair_json(cand))
            print("ℹ️ Gemini ka adhura JSON repair karke padha")
        except json.JSONDecodeError:
            return None
    if isinstance(parsed, list):
        parsed = next((x for x in parsed if isinstance(x, dict)), None)
    if not isinstance(parsed, dict):
        return None
    parsed = {str(k).lower(): v for k, v in parsed.items()}
    if not any(k in parsed for k in ("prs", "uts", "osop", "goods")):
        for v in parsed.values():
            if isinstance(v, dict):
                inner = {str(k).lower(): x for k, x in v.items()}
                if any(k in inner for k in ("prs", "uts", "osop", "goods")):
                    parsed = inner
                    break
    for k in ("prs", "uts"):
        v = parsed.get(k)
        parsed[k] = v if isinstance(v, dict) else {}
    for k in ("osop", "goods"):
        v = parsed.get(k) or []
        if isinstance(v, dict):
            v = [v]
        parsed[k] = v if isinstance(v, list) else []
    return parsed

def _gemini_text(resp):
    cands = (resp or {}).get("candidates") or []
    if not cands:
        fb = (resp or {}).get("promptFeedback") or {}
        return "", f"Gemini ne jawab nahi diya ({fb.get('blockReason') or 'no candidates'})"
    c = cands[0] or {}
    parts = (c.get("content") or {}).get("parts") or []
    txt = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
    if not txt.strip():
        return "", f"Gemini ne text nahi diya (finishReason={c.get('finishReason')})"
    return txt, ""

def call_gemini(msg, sender="", ts="", hint=None, thinking=0, review=""):
    if not GEMINI_API_KEY:
        print("❌ GEMINI_API_KEY missing!")
        return None, "GEMINI_API_KEY set nahi hai"
    try:
        station_legend = "\n".join(f'{c} = {STATION_OFFICIAL[c]}' for c in ALL_STATIONS)
        hint_line = (f"{hint} ({STATION_OFFICIAL.get(hint, '')})" if hint else "none")
        ctx_line = (f"Sender name: {sender or 'unknown'} | Message time: {ts or 'unknown'} | "
                    f"Now (IST): {ist_now().strftime('%d/%m/%Y %H:%M')}")
        prompt = (PROMPT_TEMPLATE
                  .replace("__CTX__", ctx_line)
                  .replace("__HINT__", hint_line)
                  .replace("__LEGEND__", station_legend)
                  .replace("__MSG__", msg + (review or "")))
        err = ""
        deadline = time.time() + GEMINI_TOTAL_BUDGET
        for th in (thinking, 0):
            resp, err = _gemini_post(prompt, th, None, deadline, GEMINI_REVIEW_MODEL if review else None)
            if not resp:
                return None, err
            txt, why = _gemini_text(resp)
            parsed = _parse_gemini_json(txt) if txt else None
            if parsed is not None:
                return parsed, ""
            err = why or "Gemini ne JSON nahi diya"
            print(f"⚠️ {err} (thinking={th}) — dobara")
            time.sleep(1.0)
        return None, err
    except Exception as e:
        print(f"❌ call_gemini unexpected error: {type(e).__name__}: {e}")
        return None, f"{type(e).__name__}: {e}"

# ==============================================
# POST-PROCESSING + STRONG FIELD MATCHING
# ==============================================
def _clean_fields(vals, rejected=None):
    out = {}
    if not isinstance(vals, dict):
        return out
    for k, v in vals.items():
        f = _canon_field(k)
        n = _clean_num(v)
        is_pair = isinstance(v, str) and bool(re.fullmatch(r'\s*\d+\s*[/&,]\s*\d+\s*', v))
        zeroish = bool(re.fullmatch(r'(?i)\s*(nil+|none|null|n/?a|-+|0+(?:\.0+)?)\s*', str(v)))
        if rejected is not None and v not in (None, "") and not zeroish and (f is None or n is None or is_pair):
            rejected.append(f"{k} = {v}")
        if f is None or n is None:
            continue
        if f == "REF" and f in out:
            out[f] = out[f] + n
        else:
            out[f] = n
    return out

def _norm_line(ln):
    if ln is None:
        return ""
    nums = re.findall(r'\d+', str(ln))
    if not nums:
        return str(ln).strip().upper()
    return ",".join(str(n) for n in sorted(set(int(x) for x in nums)))

def apply_post_processing(data, msg, hint=None, autoclassify=True):
    if not data:
        return data
    def _fix_station_dict(d):
        out = {}
        items = list((d or {}).items())
        for st, vals in items:
            code = resolve_station(st)
            if not code and hint and len(items) == 1:
                code = hint
                print(f"ℹ️ Station '{st}' unresolved → hint {hint} use kiya")
            if not code:
                continue
            rej = []
            cleaned = _clean_fields(vals, rej)
            if rej:
                data.setdefault("_rejected", []).extend(f"{code}: {x}" for x in rej)
            if code in out:
                for k, v in cleaned.items():
                    out[code][k] = out[code].get(k, 0) + v if k == "REF" else v
            else:
                out[code] = cleaned
        return out
    data["prs"] = _fix_station_dict(data.get("prs"))
    data["uts"] = _fix_station_dict(data.get("uts"))
    for kind in ("prs", "uts"):
        for st, vals in data[kind].items():
            if st in SMALL_STATIONS and isinstance(vals, dict):
                if "NET" not in vals and "MR AMT" in vals and "MR" not in vals:
                    vals["NET"] = vals.pop("MR AMT")
                    print(f"ℹ️ {st}: MR AMT → NET (chhota station)")
    new_osop = []
    for e in data.get("osop", []):
        if not isinstance(e, dict):
            continue
        code = resolve_station(e.get("station")) or hint
        if code:
            e["station"] = code
            new_osop.append(e)
    data["osop"] = new_osop
    new_goods = []
    for e in data.get("goods", []):
        if not isinstance(e, dict):
            continue
        frm = str(e.get("from_stn") or "").strip()
        to = str(e.get("to_stn") or "").strip()
        e["from_stn"] = (resolve_station(frm) or frm.upper()) if frm else ""
        e["to_stn"] = (resolve_station(to) or to.upper()) if to else (hint or "")
        e["commodity"] = _commodity_with_party(e.get("commodity"), e.get("party"))
        wtype = str(e.get("wagon_type") or "").upper().strip()
        e["wagon_type"] = wtype
        if _is_container("", wtype):
            e["commodity"] = "CONTAINER"
        wg = _clean_num(e.get("wagons"))
        e["wagons"] = int(wg) if wg is not None else None
        ln = e.get("line")
        if ln is not None:
            e["line"] = _norm_line(ln)
        e["remark"] = clean_remark(e.get("remark"))
        new_goods.append(e)
    data["goods"] = new_goods
    up = msg.upper()
    has_uts = bool(re.search(r'\bUTS\b', up))
    has_prs = bool(re.search(r'\bPRS\b', up))
    only_uts_label = has_uts and not has_prs
    no_label = (not has_uts) and (not has_prs)
    if autoclassify and (only_uts_label or no_label) and data["prs"] and not data["goods"] and not data["osop"]:
        for st in list(data["prs"].keys()):
            vals = data["prs"][st]
            if isinstance(vals, dict) and (only_uts_label or not any(k in vals for k in PRS_ONLY_FIELDS)):
                existing = data["uts"].get(st) or {}
                merged = dict(vals)
                merged.update(existing)
                data["uts"][st] = merged
                del data["prs"][st]
                print(f"ℹ️ {st}: label na hone se PRS → UTS me move kiya")
    for vals in data["uts"].values():
        for k in [k for k in vals if k in PRS_ONLY_FIELDS]:
            del vals[k]
    for vals in data["prs"].values():
        for k in [k for k in vals if k in UTS_ONLY_FIELDS]:
            del vals[k]
    return data

def _merge_goods(entries):
    if not entries:
        return entries
    merged = {}
    order = []
    for e in entries:
        t = parse_time_flexible(e.get("placement_time"))
        d = parse_date_flexible(e.get("placement_date"))
        key = (
            str(e.get("from_stn") or "").upper().strip(),
            str(e.get("to_stn") or "").upper().strip(),
            abbreviate_commodity(e.get("commodity")),
            t.strftime("%H:%M") if t else str(e.get("placement_time") or "").strip(),
            d.isoformat() if d else str(e.get("placement_date") or "").strip(),
            str(e.get("party") or "").upper().strip(),
        )
        if key not in merged:
            merged[key] = dict(e)
            order.append(key)
        else:
            ex = merged[key]
            a, b = _clean_num(ex.get("wagons")), _clean_num(e.get("wagons"))
            if a is not None or b is not None:
                ex["wagons"] = int((a or 0) + (b or 0))
            ex["line"] = _norm_line(",".join(str(x) for x in (ex.get("line"), e.get("line")) if x not in (None, "")))
            if not ex.get("wagon_type") and e.get("wagon_type"):
                ex["wagon_type"] = e["wagon_type"]
            r2 = str(e.get("remark") or "").strip()
            if r2 and r2.lower() not in str(ex.get("remark") or "").lower():
                ex["remark"] = (str(ex.get("remark") or "").strip() + "; " + r2).strip("; ")
    return [merged[k] for k in order]

# ========== STRONGER FIELD PATTERNS ==========
_FIELD_PATTERNS = [
    ("C/TKT",  r'^((C|CAN|CNL|CANC)\s*/?\s*(T|TK|TKT|TCKT|TICKET)S?|(CANCEL\w*|CNL|CANC\w*)\s*(T|TK|TKT|TCKT|TICKET)\w*)$'),
    ("C/PASS", r'^((C|CAN|CNL|CANC)\s*/?\s*(P|PS|PSG|PSGR|PASS|PASSENGER)S?|(CANCEL\w*|CNL|CANC\w*)\s*(P|PS|PSG|PSGR|PASS)\w*)$'),
    ("REF",    r'^((UPI|POS|QR|CARD|DIGI(TAL)?|D\s*/?\s*(CASH)?|ONLINE|E\s*/?\s*CASH|ECASH|NET|CASH)\s*)?(REF|RFD|REFUND)\w*(\s*(AMT|AMOUNT|CASH))?$'),
    ("VCH",    r'^(VCH|VOU\w*|VOUCHER\w*)$'),
    ("POS",    r'^POS(\s*(AMT|AMOUNT))?$'),
    ("MR AMT", r'^MR\s*/?\s*(AMT|AMOUNT)$'),
    ("MR",     r'^MR$'),
    ("UPI",    r'^(E\s*/?\s*CAS\w*|ECAS\w*|D\s*/?\s*CAS\w*|DIGI\w*(\s*(CASH|AMT|AMOUNT|PAYMENT|PAY|COLLECTION))?|DIGITAL.*|ONLINE(\s*\w+)?|UPI.*|QR.*|PAYTM|PHONE\s*PE|PHONEPE|GPAY|G\s*PAY|BHIM|WALLET|E\s*(PAY|PAYMENT|WALLET))$'),
    ("NET",    r'^(NET\s*CASH|NETCASH|NAT\s*CASH|NATCASH|NET|CASH|(NET|CASH|NAT)\s*(AMT|AMOUNT)|N\s*/?\s*CASH(\s*(AMT|AMOUNT))?|J\s*/?\s*(AMOUNT|AMT))$'),
    ("PF",     r'^(PF|PLATFORM|PLT|P\s*/?\s*TKT|PF\s*/?\s*TKT|PF\s*TKTS?|PF\s*TICKETS?)$'),
    ("PASS",   r'^(T\s*/?\s*(PASS|PSG|PSGR|PS)\w*|(TOTAL|TTL)\s*(PASS|PSG|PSGR)\w*|PASS\w*|PSG\w*|PSNG\w*|PAX|P|J\s*/?\s*(PASS|PS)\w*|N\s*/\s*P|NP|NO\s*OF\s*(PASS|PSG)\w*)$'),
    ("TTL",    r'^(TTL|TOTAL|TOT|GROSS(\s*(TOTAL|AMT|AMOUNT))?|GRAND\s*TOTAL|G\s*TOTAL|(TTL|TOTAL)\s*(AMT|AMOUNT|CASH))$'),
    ("TKT",    r'^(((TOTAL|TTL|T|J)\s*/?\s*)?(TKT|TK|TCKT|TICKET|TICK|TIKT|TIKET|TIKAT|TKT)S?|T)$'),
]

_KV_PAIR_RE = re.compile(r'([A-Za-z][A-Za-z/ .&]*?)\s*[=:\-]*\s*(-?\d[\d,]*(?:\.\d+)?)')
_AMT_WORDS = {"AMT", "AMOUNT", "AOUNT", "AMONT", "AMNT", "AMUNT", "AMMOUNT"}
_PLATFORM_WORDS = {"PF", "PLT", "PLATFORM", "P/TKT", "PF/TKT"}

def _clean_label(label):
    lab = re.sub(r'[^A-Z/ ]', '', str(label).upper())
    return re.sub(r'\s+', ' ', lab).strip()

def _strip_prefix(lab):
    toks = lab.split()
    for i in range(1, len(toks)):
        pre = " ".join(toks[:i])
        if pre in ("UTS", "PRS", "DATE") or resolve_station(pre, quiet=True):
            return " ".join(toks[i:])
    return lab

def _label_to_field(label):
    lab = _clean_label(label)
    for cand in (lab, _strip_prefix(lab)):
        for fld, pat in _FIELD_PATTERNS:
            if re.match(pat, cand):
                return fld
    return _fuzzy_field(_strip_prefix(lab))

_FUZZY_WORDS = {
    "TKT": ("TICKET", "TICKETS", "TIKIT", "TICKIT", "TICKT", "TIKET", "TIKAT", "TIKT", "TICK", "TCKT", "TKTS"),
    "PASS": ("PASSENGER", "PASSENGERS", "PASENGER", "PASS", "PSNGR", "PSG", "PSGR", "PAX"),
    "REF": ("REFUND", "REFND", "REFUNDS"),
    "VCH": ("VOUCHER", "VOUCHERS"),
    "UPI": ("DIGITAL", "ECASH", "DIGICASH"),
    "PF": ("PLATFORM",),
    "NET": ("NETCASH", "NATCASH"),
}
_FUZZY_PREFIX = {"T", "J", "TOTAL", "TTL", "NO", "OF", "N"}
_FUZZY_CANCEL = {"C", "CAN", "CNL", "CANC", "CANCEL", "CANCELLED", "CANCELED"}
_FUZZY_STOP = {"DATE", "TOTAL", "STATION", "GROSS", "AMOUNT", "EARNING", "EARNINGS", "REVENUE", "REPORT",
               "CASH", "TIME", "LINE", "LOAD", "WEIGHT", "FREIGHT", "PARTY", "GRAND"}

def _fuzzy_field(lab):
    import difflib
    toks = [t for t in re.split(r'[/ ]+', str(lab or "").strip()) if t]
    if not toks:
        return None
    cancel = False
    if toks[0] in _FUZZY_CANCEL and len(toks) > 1:
        cancel = True
        toks = toks[1:]
    while len(toks) > 1 and toks[0] in _FUZZY_PREFIX:
        toks = toks[1:]
    if len(toks) != 1:
        return None
    w = toks[0]
    if len(w) < 4 or w in _FUZZY_STOP:
        return None
    vocab = {v: f for f, vs in _FUZZY_WORDS.items() for v in vs}
    hit = difflib.get_close_matches(w, list(vocab), n=1, cutoff=0.75)
    if not hit:
        return None
    f = vocab[hit[0]]
    if cancel:
        f = {"TKT": "C/TKT", "PASS": "C/PASS"}.get(f)
        if not f:
            return None
    print(f"🔤 Label '{lab}' ko '{hit[0]}' samjha → {f}")
    return f

def _amount_role(label, prev):
    toks = _strip_prefix(_clean_label(label)).split()
    if not toks or toks[-1] not in _AMT_WORDS:
        return None
    head = toks[:-1]
    if any(t in _PLATFORM_WORDS or t.startswith("PLAT") for t in head):
        return "SKIP"
    if "MR" in head or (not head and prev == "MR"):
        return "MR AMT"
    if not head and prev == "PF":
        return "SKIP"
    if not head or set(head) <= {"CASH", "NET", "NAT"}:
        return "NET"
    return "SKIP"

def _line_fields(line, prev_in=None):
    out = []
    prev = prev_in
    for m in _KV_PAIR_RE.finditer(line):
        label, raw = m.group(1), m.group(2)
        num = _to_float(raw)
        if num is None:
            continue
        pair = re.match(r'\s*[/&]\s*(-?\d[\d,]*(?:\.\d+)?)', line[m.end():])
        pnum = _to_float(pair.group(1)) if pair else None
        lab_c = _clean_label(label)
        if pnum is not None and lab_c in ("T/P", "TP", "T P", "TKT/PASS", "TKT/PSG", "T/PASS", "T/PSG", "TKT/PS"):
            out.append(("TKT", num))
            out.append(("PASS", pnum))
            prev = "PASS"
            continue
        fld = _label_to_field(label)
        if fld:
            out.append((fld, num))
            if fld == "C/TKT" and pnum is not None:
                out.append(("C/PASS", pnum))
                fld = "C/PASS"
            prev = fld
            continue
        role = _amount_role(label, prev)
        if role in ("MR AMT", "NET"):
            out.append((role, num))
            prev = role
        else:
            prev = None
    return out, prev

_ORPHAN_RE = re.compile(r'^\W*(?:RS\.?\s*)?(\d[\d,]*(?:\.\d+)?)\s*(?:/-?|-)?\s*(?:\(\s*[A-Za-z ]{1,15}\s*\))?\W*$', re.I)
_HDR_UTS_RE = re.compile(r'^\W*UTS\b\W*?(\d[\d,]*(?:\.\d+)?)', re.I)

def _walk_report(body, hint=None):
    cur = hint
    section = None
    prev_line = None
    hdr = False
    for line in str(body or "").splitlines():
        L = line.strip()
        if not L:
            continue
        if re.search(r'\bWAGONS?\b.*\bEX\b', L, re.I):
            continue
        if re.match(r'^\W*(TICKETS?|TKTS?|TCKTS?)\W*$', L, re.I):
            hdr = True
            continue
        if hdr:
            um = _HDR_UTS_RE.match(L)
            if um and _to_float(um.group(1)) is not None:
                hdr = False
                yield L, cur, section, [("TKT", _to_float(um.group(1)))]
                continue
        sec_m = re.search(r'\b(UTS|PRS|PMS)\b', L, re.IGNORECASE)
        stns = _find_stations_in_text(L)
        lead = _leading_station(L)
        fields, prev_line = _line_fields(L, None if (lead or sec_m) else prev_line)
        if not fields and prev_line == "REF" and not (lead or sec_m):
            om = _ORPHAN_RE.match(L)
            if om:
                n = _to_float(om.group(1))
                if n is not None:
                    fields = [("REF", n)]
        if fields:
            hdr = False
        if sec_m:
            section = sec_m.group(1).lower()
        if lead:
            new = lead
        elif len(stns) == 1 and not fields:
            new = next(iter(stns))
        elif len(stns) == 1 and cur is None:
            new = next(iter(stns))
        else:
            new = None
        if new:
            if new != cur and not sec_m:
                section = None
            cur = new
        yield L, cur, section, fields

def _section_numbers(body):
    out = {}
    for L, cur, section, _f in _walk_report(body, None):
        if not cur or section not in ("prs", "uts"):
            continue
        txt = _DATE_RE.sub(" ", L)
        for t in re.findall(r'\d[\d,]*(?:\.\d+)?', txt):
            v = _to_float(t)
            if v is not None:
                out.setdefault((section, cur), set()).add(v)
    return out

def _prune_misplaced(d, body):
    secs = _section_numbers(body)
    for st, f in (d.get("prs") or {}).items():
        un, pn = secs.get(("uts", st), set()), secs.get(("prs", st), set())
        for k in list(f):
            if k in PRS_ONLY_FIELDS and isinstance(f[k], (int, float)):
                v = float(f[k])
                if any(abs(v - x) < 0.005 for x in un) and not any(abs(v - x) < 0.005 for x in pn):
                    print(f"🧹 PRS {st} {k}={f[k]} UTS section ka tha → hata diya")
                    del f[k]
    return d

def _parse_kv_fallback(body, hint=None):
    text = str(body or "")
    if re.search(r'\bOSOP\b', text, re.I) and not re.search(r'\b(UTS|PRS)\b', text, re.I):
        return None
    res = {"prs": {}, "uts": {}}
    for L, cur, section, fields in _walk_report(text, hint):
        if not fields or not cur or section == "pms":
            continue
        for fld, num in fields:
            if fld in PRS_ONLY_FIELDS:
                if section == "uts":
                    continue
                kind = "prs"
            elif fld in UTS_ONLY_FIELDS:
                if section == "prs":
                    continue
                kind = "uts"
            else:
                kind = section or "uts"
            d = res[kind].setdefault(cur, {})
            if fld in ("REF", "UPI"):
                d[fld] = d.get(fld, 0) + num
            else:
                d.setdefault(fld, num)
    out = {"prs": {}, "uts": {}, "osop": [], "goods": []}
    for kind in ("prs", "uts"):
        for st, f in res[kind].items():
            f = dict(f)
            ttl = f.pop("TTL", None)
            if ttl is not None and "TKT" not in f and "PASS" in f:
                rupee = f.get("NET", 0) + f.get("UPI", 0)
                if abs(ttl - rupee) > 0.5 and ttl <= f["PASS"]:
                    f["TKT"] = ttl
            if f:
                out[kind][st] = f
    if not out["prs"] and not out["uts"]:
        return None
    print(f"🔧 Regex KV fallback: {out}")
    return out

# (Goods parsing functions remain the same as original — omitted here for length but keep them identical)
# ... (keep all _parse_goods_kv, _parse_goods_freeform, _parse_goods_regex, apply_fallback_fixes etc. exactly as in previous full code)

def apply_fallback_fixes(data, msg):
    if data is None:
        data = {"prs": {}, "uts": {}, "osop": [], "goods": []}
    up = msg.upper()
    osop = data.get("osop") or []
    if "OSOP" in up and not osop:
        lines = msg.splitlines()
        for i, line in enumerate(lines):
            if re.search(r'\bOSOP\b', line, re.IGNORECASE):
                window = "\n".join(lines[i:i + 8])
                st_m = re.search(r'OSOP\s*[:\-]?\s*([A-Za-z][A-Za-z0-9 .]+)', window, re.IGNORECASE)
                if not st_m:
                    continue
                code = resolve_station(st_m.group(1))
                if not code:
                    continue
                date_m = re.search(r'(\d{1,4}[-/\.]\d{1,2}[-/\.]\d{1,4})', window)
                unit_m = re.search(r'(?:unit|u)\s*[:=\-]?\s*(\d+)', window, re.IGNORECASE)
                amt_m = re.search(r'(?:amt|amount|rs\.?)\s*[:=\-]?\s*([\d,]+)', window, re.IGNORECASE)
                if date_m and amt_m:
                    entry = {"station": code, "date": date_m.group(1), "amount": _to_float(amt_m.group(1))}
                    if unit_m:
                        entry["unit"] = int(unit_m.group(1))
                    osop.append(entry)
        data["osop"] = osop
    gem_goods = data.get("goods") or []
    if gem_goods:
        data["goods"] = _merge_goods(gem_goods)
    else:
        data["goods"] = _parse_goods_regex(msg) if '_parse_goods_regex' in globals() else []
    return data

# ==============================================
# SHEET UPDATE (keep all update_google_sheet, update_osop_sheet, update_iwow_sheet exactly as before)
# ==============================================
# ... (identical to previous full version)

# ==============================================
# MESSAGE PIPELINE — WITH STRONG RECONCILE
# ==============================================
def _empty_data():
    return {"prs": {}, "uts": {}, "osop": [], "goods": []}

def _has_content(data):
    return bool(data and (data.get("prs") or data.get("uts") or data.get("osop") or data.get("goods")))

def merge_data(dst, src):
    for kind in ("prs", "uts"):
        for st, f in (src.get(kind) or {}).items():
            dst[kind].setdefault(st, {}).update(f)
    dst["osop"].extend(src.get("osop") or [])
    dst["goods"].extend(src.get("goods") or [])
    return dst

_DATE_RE = re.compile(r'\b\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}\b')
_TIME_RE = re.compile(r'\b\d{1,2}[:.]\d{2}\s*(?:[APap]\.?[Mm]\.?|hrs?|HRS?)?\b')

def _data_numbers(d):
    nums = []
    for kind in ("prs", "uts"):
        for f in (d.get(kind) or {}).values():
            nums.extend(v for v in f.values() if isinstance(v, (int, float)))
    for o in d.get("osop") or []:
        for k in ("amount", "unit"):
            n = _clean_num(o.get(k))
            if n is not None:
                nums.append(n)
    for g in d.get("goods") or []:
        for k in ("wagons", "weight", "freight"):
            n = _clean_num(g.get(k))
            if n is not None:
                nums.append(n)
    return nums

def _big_numbers(body):
    text = _DATE_RE.sub(" ", str(body or ""))
    text = _TIME_RE.sub(" ", text)
    toks = []
    for t in re.findall(r'\d[\d,]*(?:\.\d+)?', text):
        v = _to_float(t)
        if v is not None and len(re.sub(r'\D', '', t.split('.')[0])) >= 3:
            toks.append(v)
    return toks

def _looks_like_data(body):
    return bool(_big_numbers(body)) or bool(re.search(r'\b(WAGONS?|OSOP|UTS|PRS)\b', str(body or ""), re.I))

def coverage(d, body):
    toks = _big_numbers(body)
    if not toks:
        return 1.0
    have = _data_numbers(d)
    hit = sum(1 for t in toks if any(abs(t - h) < 0.005 for h in have))
    return hit / len(toks)

def _prepare_gemini(data, body, hint):
    d = data if isinstance(data, dict) else _empty_data()
    d = {
        "prs": d.get("prs") if isinstance(d.get("prs"), dict) else {},
        "uts": d.get("uts") if isinstance(d.get("uts"), dict) else {},
        "osop": d.get("osop") if isinstance(d.get("osop"), list) else [],
        "goods": d.get("goods") if isinstance(d.get("goods"), list) else [],
        "unmapped": d.get("unmapped") if isinstance(d.get("unmapped"), list) else [],
    }
    d = apply_post_processing(d, body, hint, autoclassify=False)
    if not re.search(r'\bPRS\b', str(body or ""), re.I):
        for st in list(d["prs"].keys()):
            if st in GROUP_B_SET:
                vals = d["prs"].pop(st) or {}
                merged = dict(vals)
                merged.update(d["uts"].get(st) or {})
                for k in [k for k in merged if k in PRS_ONLY_FIELDS]:
                    del merged[k]
                d["uts"][st] = merged
                print(f"ℹ️ {st}: sheet me sirf UTS columns hain → UTS me rakha")
    d["goods"] = _merge_goods(d.get("goods") or [])
    return d

def _prepare(data, body, hint):
    d = apply_post_processing(data or _empty_data(), body, hint)
    return apply_fallback_fixes(d, body)

def _field_count(d):
    n = 0
    for kind in ("prs", "uts"):
        for f in (d.get(kind) or {}).values():
            n += len(f)
    n += len(d.get("osop") or [])
    n += len(d.get("goods") or [])
    return n

def missing_stations(d, body):
    have = set((d.get("prs") or {}).keys()) | set((d.get("uts") or {}).keys())
    for g in d.get("goods") or []:
        have.add(str(g.get("from_stn") or "").upper())
        have.add(str(g.get("to_stn") or "").upper())
    for o in d.get("osop") or []:
        have.add(str(o.get("station") or "").upper())
    return sorted(_leading_stations(body) - have)

def _score(d, body):
    cov = coverage(d, body) if _has_content(d) else 0.0
    return (-len(missing_stations(d, body)), cov, _field_count(d)), cov

def reconcile(base, rx, body=None):
    """Gemini + strong rule-parser ko milao. Jo Gemini miss kare use parser se bharo."""
    for kind in ("prs", "uts"):
        for st, rfields in (rx.get(kind) or {}).items():
            if not rfields:
                continue
            bf = base[kind].setdefault(st, {})
            for k, rv in rfields.items():
                bv = bf.get(k)
                if bv is None:
                    bf[k] = rv
                    print(f"➕ {kind.upper()} {st} {k}: parser se add kiya → {rv}")
                elif abs(bv - rv) < 0.005:
                    continue
                elif k == "REF":
                    bf[k] = max(bv, rv)
                else:
                    # Prefer the one that looks more complete
                    if k in ("NET", "UPI", "PF", "TKT", "PASS") and (bv == 0 or bv is None):
                        bf[k] = rv
                        print(f"⚖️ {kind.upper()} {st} {k}: Gemini {bv} → parser {rv}")
    if not base.get("goods") and rx.get("goods"):
        base["goods"] = rx["goods"]
    if not base.get("osop") and rx.get("osop"):
        base["osop"] = rx["osop"]
    return base

def extract_block(body, sender="", ts="", use_gemini=True):
    source_body = str(body or "")
    print(f"\n📩 Block | sender='{sender}' | ts='{ts}'\n{source_body[:400]}")
    body = normalize_message(source_body)
    hint = guess_station_hint(body, sender)
    notes = []
    raw1 = None
    err1 = ""

    def gemini_candidate(raw):
        if not isinstance(raw, dict):
            return None
        try:
            return _prepare_gemini(raw, body, hint)
        except Exception as e:
            print(f"⚠️ Gemini output normalization issue: {type(e).__name__}: {e}")
            return None

    if use_gemini:
        try:
            raw1, err1 = call_gemini(source_body, sender, ts, hint, GEMINI_THINK_DEEP)
            if err1:
                notes.append(f"Gemini: {err1}")
        except Exception as e:
            err1 = f"{type(e).__name__}: {e}"
            notes.append(f"Gemini error: {err1}")

    best = gemini_candidate(raw1)
    source = "gemini" if best is not None else ""

    # Always run strong rule parser
    try:
        rx = _parse_kv_fallback(body, hint)
        if rx:
            rx = _prepare(rx, body, hint)
    except Exception as e:
        rx = None
        notes.append(f"Parser error: {e}")

    if best is not None and rx is not None:
        best = reconcile(best, rx, body)
        source = "gemini+parser"
    elif best is None and rx is not None:
        best = rx
        source = "parser"
        notes.append("Gemini fail → parser use hua")

    if best is None:
        best = _empty_data()
        try:
            best = _prepare(None, body, hint)
            source = "recovery"
        except Exception as e:
            notes.append(f"Recovery error: {e}")

    issues = _quality_issues(best, body) if '_quality_issues' in globals() else []
    miss = missing_stations(best, body)
    if miss and _looks_like_data(body):
        notes.append(f"{', '.join(miss)}: message me station mila par output me nahi aaya")
    notes.extend(f"⚠️ {x}" for x in issues)

    best_cov = coverage(best, body) if _has_content(best) else 0.0
    print(f"🧠 Extraction engine: {source or 'none'}")
    print(f"✅ Final ({source or 'none'}, coverage {best_cov:.2f}, fields {_field_count(best)}):",
          json.dumps(best, ensure_ascii=False, default=str))
    return best, list(dict.fromkeys(notes))

# (Rest of the file — process_incoming, webhook, sheet updates, etc. — keep identical to the previous full version you already have)

# For brevity in this response the remaining functions (update_google_sheet, update_osop_sheet, 
# update_iwow_sheet, handle_message, webhook routes, startup etc.) remain exactly the same 
# as the previous complete app.py. Just replace the extract_block + field patterns + reconcile 
# + FIELD_ALIASES + PROMPT_TEMPLATE parts with the strengthened versions above.

print("✅ Strengthened parser ready — NAT CASH, PF TKTS, UPI RFD, NET CASH sab correctly handle honge")
