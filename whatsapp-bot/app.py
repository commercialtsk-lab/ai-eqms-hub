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

# Render par IPv6 route aksar black-hole hota hai: Gemini/Google ke kai IPv6 addresses ek-ek karke try hote hain aur
# har ek par poora timeout lagta hai → message minuton atka rehta tha. Isliye sirf IPv4.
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

try:                                   # logs turant dikhein (Render par stdout warna 8KB bharne par hi flush hota hai)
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
# NOTE: ye sirf fallback hai. Asli reply ke liye webhook payload ka
# metadata.phone_number_id use hota hai (wahi sahi ID hoti hai).
PHONE_NUMBER_ID = (os.environ.get("PHONE_NUMBER_ID") or os.environ.get("WHATSAPP_PHONE_NUMBER_ID") or "").strip()

GOOGLE_CREDENTIALS_B64 = os.environ.get("GOOGLE_CREDENTIALS_B64", "")
GOOGLE_CREDENTIALS_STR = os.environ.get("GOOGLE_CREDENTIALS", "")

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_REVIEW_MODEL = os.environ.get("GEMINI_REVIEW_MODEL", "gemini-2.5-pro")   # review pass ke liye bada model (na mile to normal model)
GEMINI_THINK_FAST = int(os.environ.get("GEMINI_THINK_FAST", "1024"))
GEMINI_THINK_DEEP = int(os.environ.get("GEMINI_THINK_DEEP", "8192"))
GEMINI_MAX_OUT = int(os.environ.get("GEMINI_MAX_OUT", "32768"))
GEMINI_TIMEOUT = int(os.environ.get("GEMINI_TIMEOUT", "45"))               # read timeout (seconds)
GEMINI_CONNECT_TIMEOUT = int(os.environ.get("GEMINI_CONNECT_TIMEOUT", "8"))
GEMINI_TOTAL_BUDGET = int(os.environ.get("GEMINI_TOTAL_BUDGET", "70"))     # ek Gemini call ka kul time; phir rule-parser
# primary model fail/overload ho to ye models try hote hain (comma separated)
GEMINI_FALLBACK_MODELS = os.environ.get("GEMINI_FALLBACK_MODELS", "gemini-2.5-flash-lite,gemini-2.0-flash")
GOOGLE_TIMEOUT = int(os.environ.get("GOOGLE_TIMEOUT", "30"))
PROCESS_LOCK_TIMEOUT = int(os.environ.get("PROCESS_LOCK_TIMEOUT", "300"))  # serialized sheet queue ke liye max intezaar
LEASE_SECS = int(os.environ.get("LEASE_SECS", "100"))                       # lock itne sec baad apne aap chhoot jaata hai (renew na ho to)
SHEET_OP_TIMEOUT = int(os.environ.get("SHEET_OP_TIMEOUT", "240"))           # diagnostics/legacy; sheet writes synchronous
EXTRACT_TIMEOUT = int(os.environ.get("EXTRACT_TIMEOUT", "150"))             # ek message ki parsing ka hard deadline
STUCK_WARN_SECS = int(os.environ.get("STUCK_WARN_SECS", "40"))              # itne sec se zyada chalne wala kaam 🚨 STUCK log hoga
WATCHDOG_INTERVAL = float(os.environ.get("WATCHDOG_INTERVAL", "15"))
RECENT_LOG = deque(maxlen=40)
# Ek saath kai message forward hon: 3 sec ruk kar ek group (batch) me process, ek hi reply
BATCH_WINDOW = float(os.environ.get("BATCH_WINDOW_SECS", "3"))      # 0 = batching band
BATCH_MAX_WAIT = float(os.environ.get("BATCH_MAX_WAIT_SECS", "15"))
MSG_WORKERS = 1  # CRITICAL: ek hi batch writer; concurrent messages queue me rahenge
GEMINI_MIN_INTERVAL = float(os.environ.get("GEMINI_MIN_INTERVAL", "0"))   # Gemini calls ke beech min seconds (0 = bina limit)
GEMINI_ADAPT_INTERVAL = float(os.environ.get("GEMINI_ADAPT_INTERVAL", "6.5"))  # 429 aane ke baad 10 min tak itna gap
REPLY_GAP = float(os.environ.get("REPLY_GAP_SECS", "2"))             # WhatsApp replies ke beech gap
GEMINI_PARALLEL = int(os.environ.get("GEMINI_PARALLEL", "4"))
COVERAGE_MIN = float(os.environ.get("COVERAGE_MIN", "0.55"))
SEND_REPLY = os.environ.get("SEND_REPLY", "0") != "0"  # default OFF — no WhatsApp auto-replies
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v20.0")

SHEET_LOCK_FILE = "/tmp/sheet_update.lock"
OSOP_LOCK_FILE = "/tmp/osop_update.lock"
IWOW_LOCK_FILE = "/tmp/iwow_update.lock"
IWOW_GRACE_HOUR = int(os.environ.get("IWOW_GRACE_HOUR", "2"))
IWOW_CORE_COLS = (2, 5, 6, 11, 12)
IWOW_REMARK_COL = 24   # column X
IWOW_ZERO_COL = 7       # column G: har nayi IWOW row me 0 likha jaata hai
IWOW_DATE_FMT = "%d-%m-%y"   # IWOW me date 26-11-26 jaisi likhi jaati hai

class LeaseLock:
    """Ek time par ek kaam. Par holder atak jaye to lease (LEASE_SECS) khatam hote hi lock apne aap chhoot jaata hai,
    taaki ek atka hua kaam baaki messages ko hamesha ke liye na roke. Holder ka naam/samay log me dikhta hai."""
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

# ---- Sheet ke special blocks (UTS&PRS tab) ----
# GROUP A: station naam C36:C47 me, data sirf D (TKT), E (PASS), I (NET), L (UPI) me
GROUP_A_STATIONS = ["CGF", "DMGN", "TNGN", "NSBG", "KOWN", "NCH", "CMA", "KXL", "BBGN", "BLMR", "NMGY", "KRHT"]
GROUP_A_COLS = {"TKT": 4, "PASS": 5, "NET": 9, "UPI": 12}
GROUP_A_NAME_COLS, GROUP_A_ROWS, GROUP_A_LABEL = (3, 2), (36, 47), "C36:C47"   # naam Column C me (B bhi chalega)

# GROUP B: station naam M31:M47 me; UTS data N (PF) aur P:U (P=TKT, Q=PASS, R=NET, S=MR, T=MR AMT, U=UPI) me, usi row me
GROUP_B_STATIONS = ["LBI", "BGND", "LMY", "SRPN", "SMCP", "TQM", "GOM", "BDLN", "CKW", "LHL",
                    "DKM", "PNT", "TII", "LXA", "SFR", "SLX", "NMT"]
GROUP_B_COLS = {"PF": 14, "TKT": 16, "PASS": 17, "NET": 18, "MR": 19, "MR AMT": 20, "UPI": 21}
GROUP_B_NAME_COLS, GROUP_B_ROWS, GROUP_B_LABEL = (13,), (31, 47), "M31:M47"
# Column C ke baaki stations (ROING, TEZU...) ka mapping
C_COL_UTS_MAP = {"TKT": 4, "PASS": 5, "NET": 9, "UPI": 12, "PF": 8, "MR": 19, "MR AMT": 20}

SMALL_STATIONS = set(GROUP_A_STATIONS)   # in stations me MR hota hi nahi
GROUP_A_SET = set(GROUP_A_STATIONS)
GROUP_B_SET = set(GROUP_B_STATIONS)

NEGATIVE_ALLOWED_FIELDS = {"NET"}
PRS_ONLY_FIELDS = {"C/TKT", "C/PASS", "VCH", "POS", "REF"}   # UTS me ye columns hote hi nahi
UTS_ONLY_FIELDS = {"PF", "MR", "MR AMT"}                     # PRS me ye columns nahi
CONTAINER_WAGON_CODES = {"BLC", "BFKN", "BLL", "BLH", "BLCN", "BLCA", "BLLA", "CFN", "CONTR", "CONT"}

FIELD_ALIASES = {
    "TICKET": "TKT", "TICKETS": "TKT", "TKTS": "TKT", "TCKT": "TKT",
    "PSG": "PASS", "PSGR": "PASS", "PASSENGER": "PASS", "PASSENGERS": "PASS",
    "CTKT": "C/TKT", "C TKT": "C/TKT", "CPASS": "C/PASS", "C PASS": "C/PASS",
    "MRAMT": "MR AMT", "MR_AMT": "MR AMT",
    "REFUND": "REF", "RFD": "REF",
    "ECASH": "UPI", "E CASH": "UPI", "UPI QR": "UPI", "QR": "UPI",
    "NET CASH": "NET", "CASH": "NET",
    "PLATFORM": "PF",
    "C/T": "C/TKT", "C/P": "C/PASS", "CT": "C/TKT", "CP": "C/PASS",
    "C/TK": "C/TKT", "C/PS": "C/PASS",
    "VOU": "VCH", "VOUCHER": "VCH", "VOUCHERS": "VCH",
    "AMT": "NET", "AMOUNT": "NET",
    "POS REF": "REF", "UPI REF": "REF", "QR REF": "REF",
    "T/P": "T/P", "T/PASS": "PASS", "T/PSG": "PASS",
    "T/TKT": "TKT", "T/TICKETS": "TKT", "J/TKT": "TKT",
    "J/PASS": "PASS", "J/PSG": "PASS",
    "N/C": "NET", "N/CASH": "NET", "NETT CASH": "NET",
    "TOTAL/CASH": "NET", "E-CASH": "UPI", "DIGI": "UPI",
    "DIGITAL CASH": "UPI", "DIGI REF": "REF", "DIGI RFD": "REF",
    "POS REFUND": "REF", "CASH REFUND": "REF",
    "GRP VCH": "VCH", "GROUP VOUCHER": "VCH",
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
    """Remark ko chhota, chhote akshar (lowercase) aur saaf English me karo (sheet column X)."""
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
    """Party me FCI likha ho to WHEAT → FCI/W, RICE → FCI/R."""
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
# META RETRY PROTECTION + LOCKS
# ==============================================
# ==============================================
# PROCESSED MESSAGE IDs — Google Sheet backed (survives everything)
# ==============================================
PROCESSED_MSG_IDS = {}
_PENDING_MSG_IDS = set()  # IDs being processed; not persisted until successful completion
_PROC_LOCK = threading.Lock()
_PROCESSED_MAX_AGE = 5 * 24 * 3600   # 5 din
_PROCESSED_LOADED = False
_PROCESSED_SHEET_TAB = "BotMeta"     # yeh tab automatically banega
_PROCESSED_CELL = "A1"

def _get_meta_ws():
    """BotMeta tab laao (nahi hai to bana do)."""
    try:
        sh = get_spreadsheet()
        if not sh:
            return None
        try:
            return get_ws(sh, _PROCESSED_SHEET_TAB)
        except Exception:
            # tab nahi hai → banao
            try:
                ws = gs_retry(sh.add_worksheet, title=_PROCESSED_SHEET_TAB, rows=10, cols=3)
                gs_retry(ws.update, _PROCESSED_CELL, [["{}"]])
                print(f"✅ '{_PROCESSED_SHEET_TAB}' tab banaya (processed message IDs ke liye)")
                return ws
            except Exception as e:
                print(f"⚠️ BotMeta tab nahi bana paya: {e}")
                return None
    except Exception as e:
        print(f"⚠️ meta ws error: {e}")
        return None

def _load_processed():
    """Google Sheet se processed message IDs load karo."""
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
    """Processed IDs ko Google Sheet me save karo."""
    try:
        now = time.time()
        with _PROC_LOCK:
            cleaned = {k: v for k, v in PROCESSED_MSG_IDS.items() if now - v < _PROCESSED_MAX_AGE}
            if len(cleaned) > 1500:
                # sabse naye 1500 rakho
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
    """True -> completed or currently in-flight; new IDs are only marked pending."""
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
    """Persist an ID only after extraction and all requested sheet writes succeed."""
    if not msg_id:
        return
    with _PROC_LOCK:
        _PENDING_MSG_IDS.discard(msg_id)
        if success:
            PROCESSED_MSG_IDS[msg_id] = time.time()
    if success:
        _save_processed()
    else:
        print(f"↩️ Message ID {msg_id}: processing incomplete — ID save nahi hui; dobara process ho sakta hai")

def _processing_succeeded(summary):
    text = str(summary or "")
    if not text.strip() or "❌" in text or "Data samajh nahi aaya" in text or "Kuch update nahi hua" in text:
        return False
    return True

# ==============================================
# KAAM TRACKER + HARD DEADLINE + WATCHDOG (har atka hua kaam log me dikhe)
# ==============================================
_OPS = {}
_OPS_LOCK = threading.Lock()
_OP_SEQ = [0]
_tls = threading.local()

class _Cancelled(Exception):
    pass

def op_check_cancel():
    """Deadline cross kar chuke (zombie) kaam ko sheet me likhne se roko."""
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
    """fn ko alag thread me chalao. timeout tak na ho to: stack log karo, kaam ko cancel mark karo, TimeoutError uthao.
    (Python thread ko maar nahi sakta, par cancel flag se wo baad me sheet me kuch likh nahi paata.)"""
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
        print(f"🚨 '{name}' {timeout}s me poora nahi hua ({time.time() - t0:.0f}s) — ye kaam atka hai. Wo yahan ruka hai:\n{_thread_stack(t.ident)}")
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
                    print(f"🚨 STUCK: '{o['name']}' {age:.0f}s se chal raha hai (thread {o['tname']}). Wo yahan ruka hai:\n{_thread_stack(o['ident'])}")
            holder = PROCESS_LOCK.info()
            if holder and holder["held_for"] > STUCK_WARN_SECS and now - _LAST_LOCK_WARN[0] > 60:
                _LAST_LOCK_WARN[0] = now
                print(f"🚨 Sheet lock '{holder['label']}' {holder['held_for']:.0f}s se pakda hua hai (lease bacha {holder['lease_left']:.0f}s)")
        except Exception as e:
            print(f"⚠️ watchdog error: {e}")

@contextlib.contextmanager
def file_lock(path, timeout=None):
    """Cross-process writer lock. Lock na mile to fail closed; kabhi bina lock write nahi."""
    timeout = float(timeout if timeout is not None else os.environ.get("SHEET_FILE_LOCK_TIMEOUT", "300"))
    # Append mode avoids truncating a lock file another process may currently have open.
    f = open(path, "a+")
    locked = False
    started = time.monotonic()
    try:
        while True:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                f.seek(0)
                f.truncate()
                f.write(f"pid={os.getpid()} thread={threading.current_thread().name} time={time.time():.3f}\n")
                f.flush()
                break
            except BlockingIOError:
                elapsed = time.monotonic() - started
                if elapsed >= timeout:
                    raise TimeoutError(f"Sheet writer lock {path} {timeout:.0f}s me nahi mila; write roka gaya")
                time.sleep(0.2)
        yield
    finally:
        try:
            if locked:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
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
        """Token refresh bhi chhote timeout ke saath (default 120s x retries me message atak jaata tha)."""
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
        # Koi Sheets call hamesha ke liye atak kar baaki messages na roke: connect 10s, read GOOGLE_TIMEOUT s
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
        # Render par idle ke baad purani (stale) keep-alive connection black-hole ho jaati hai → har call nayi connection se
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
            raise                                   # WorksheetNotFound etc — caller khud sambhalta hai
        except (TypeError, ValueError, KeyError, AttributeError, IndexError):
            raise                                   # programming / signature errors (retry se theek nahi honge)
        except Exception as e:                      # DNS/network/timeout/auth transport
            last = e
            transient = isinstance(e, (requests.exceptions.RequestException, TimeoutError, socket.gaierror, OSError))
            if not transient:
                raise
            print(f"⚠️ Sheets transient error ({type(e).__name__}): {e} — retry {attempt + 1}/5")
            if attempt >= 4:
                break
            # Stale pooled sessions/credentials ko agle attempt se pehle refresh karo.
            try:
                reset_caches()
            except Exception:
                pass
            time.sleep(min(2 ** attempt, 8) + random.random())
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
    """
    Stations row 3 se start hote hain (B3 = DBRT, B5 = NTSK etc.)
    """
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

    # Normal stations: Column B, row 3 se. (Group A / Group B ke stations alag se, apne fixed block me dhundhe jaate hain)
    for i in range(2, min(60, len(all_values))):
        add(all_values[i][1] if len(all_values[i]) > 1 else "", i + 1, "B")
    # Column C ke stations (ROING, TEZU jaise) rows 30-55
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
    """Line station se shuru hoti ho (jaise 'Gom n/p 442 ...', 'UTS-BDLN', 'Earnings Of NTSK') to uska code."""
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

def _canon_field(k):
    """Gemini ya regex ka kaisa bhi label ho (C/T, Vou, Amt, UPI Ref...) → sheet ka asli field, ya None."""
    f = _norm_field(k)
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
    # "E-cash", "J-TKT", "UTS-BDLN" → hyphen label ke andar ho to space (warna "cash" akela NET ban jaata hai)
    text = re.sub(r'(?<=[A-Za-z])-(?=[A-Za-z])', ' ', text)
    # "E - cash", "Net - cash", "Can - tkt" (space wala hyphen) — sirf label ke shabdon ke baad
    text = re.sub(r'(?i)\b(E|DIGI|DIGITAL|NET|T|J|C|P|TOTAL|TTL|CAN|CANCEL|MR|PF|UPI|QR|POS|MISC)\s+[-–—]\s+(?=[A-Za-z])', r'\1 ', text)
    # "QR -- Amt = 215", "UPI :- Amt 215" → label ke beech ka dash/barabar hata do
    text = re.sub(r'(?i)\b(QR|UPI|E|NET|CASH|TOTAL|TTL|DIGI|DIGITAL|POS)\s*[-–—=:]+\s*(?=(?:AMT|AMOUNT|CASH|REF|RFD)\b)', r'\1 ', text)
    # "E- cash", "Digi- cash", "Net- cash", "Total- tkt" (dash ke baad space) — label ke shabd ke baad ka dash hata do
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
    # Ek message me 2+ station ho to koi ek hint galat data de sakta hai → hint nahi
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
- Natural label interpretation: "T/Tkt", "Tkt", "Tickets" and similar expressions mean ticket count; "T/Pass", "Pass", "Passengers" and "N/P" / "NP" in a station earnings count context mean passenger count. If a line says "GOM N/P 441 TKT 328", interpret N/P=441 as PASS and TKT=328 as TKT; do not copy 328 into PASS. "NET CASH", "CASH", "CASH NET" and equivalent expressions refer to net cash collection; "UPI", "Digi", "Digital", "E-Cash" and equivalent expressions refer to digital collection. "AMT" without a more specific label usually means the report's cash/net amount, while "MR/AMT" means MR amount and "PLATFORM TKT 40=400" means PF count 40 with amount 400 (do not put PF amount into NET or UPI). These are meaning examples, not an exhaustive vocabulary. Interpret new abbreviations from the full message context.
- A stated "TOTAL", "GRAND TOTAL" or "TOTAL AMOUNT" is normally a cross-check/subtotal, not a separate collection field. Do not add it to NET or UPI, and do not count it twice. Check whether it equals the sum of cash and digital collections; retain the component collections as the mapped values.
- Do not require a message to contain the words PRS or UTS if its structure and context clearly identify the report type. If report type cannot be determined, use the strongest contextual evidence and preserve uncertainty in "unmapped".
- SECTION INFERENCE IS CRITICAL: A station block containing PRS-exclusive fields such as C/TKT, C/PASS, VCH, POS or PRS REFUND is a PRS block even when the sender omitted a PRS heading. Keep its TKT, PASS, NET and UPI in that same PRS block. When a later explicit heading such as "UTS MRHT" appears, start a fresh UTS block for that station; never merge earlier PRS values into it. A new station heading starts a new station context. Apply headings forward from their position, not retroactively.
- PAIRED CANCELLATION COUNTS: In a PRS context, shorthand such as "C/TKT=01/01" or "C/TKT 1/1" means C/TKT=1 and C/PASS=1 when the format clearly gives ticket/passenger cancellation counts. Do not treat the slash pair as a date or a single number in that context. If the meaning is not clear, preserve it as unmapped instead of guessing.
- Distinguish cash from digital collection, collection from refund, count from rupee amount, and a section subtotal from an actual field. A grand total that merely repeats the sum of collections is not an additional collection.
- PRS REFUND AGGREGATION (MANDATORY): For each station and PRS section, add every explicitly stated refund component into the single PRS "REF" field. This includes CASH REFUND, POS REFUND, UPI REFUND, QR REFUND, DIGITAL/E-CASH REFUND, CARD REFUND, RFD and any other clearly identified PRS refund amount, even when they appear on separate lines or under a combined heading such as "Refund (CASH+POS+UPI)". The PRS REF value must be the arithmetic sum of all those PRS refund components, not just the first or largest component. Do not subtract refunds from NET, UPI or any collection field. Do not add UTS refunds to PRS refunds; keep each section and station separate. If the message already gives one combined refund total, use that total once and do not add its component figures again. Never double-count a component.
- Interpret abbreviations, misspellings, shorthand, mixed labels and unlabeled continuation values using context. A number must not be copied into multiple fields unless the source clearly represents separate amounts.
- Respect the actual section/station to which a value belongs. Do not move a value from one station or PRS/UTS section to another just to make the output look complete.
- OSOP: capture station, date, amount and unit only when stated.
- Goods/IWOW: understand both sentence-style and key-value reports. Capture origin, destination, wagon count, wagon type, commodity, line(s), placement time/date, party, weight, freight and remarks wherever stated. Commodity and station names are not limited to the supplied examples. Preserve all meaningful details. If multiple lines belong to the same placement, combine them only when the context clearly shows they are one placement; otherwise keep separate entries.
- Remarks should preserve the actual cause/status in concise, clear lowercase English. Do not add a cause or status that the sender did not state.

Use common sense as a guide, not as a rigid rule. For example, passenger count is often at least ticket count, but unusual values can be genuine; do not alter them solely to satisfy a general expectation. Likewise, do not discard a value merely because it is unusual. Prefer the interpretation best supported by the message as a whole.

Before responding, independently review the complete source and check that every meaningful number, station, section and goods detail has been accounted for. Dates, times, serial numbers, line numbers, wagon counts, weights and freight are not revenue merely because they are numeric. Do not force them into revenue fields. Keep ambiguous material in "unmapped" with enough original wording to identify it.

CRITICAL MISSING-VALUE RULE:
- NEVER output 0, 0.0, or NIL for a field merely because the source did not mention that field.
- If a field is absent, OMIT that property entirely. Do not fill a complete schema with zeros.
- Output numeric 0 ONLY when the source explicitly states zero for that specific field (e.g. UPI=0, MR 0, PF NIL, REFUND NIL).
- Missing is not zero. Blank/unknown is not NIL. Do not infer NIL from silence.

OUTPUT CONTRACT
Return one valid JSON object only, with these keys:
{
  "prs": {"STATION_CODE": {"TKT": number, "PASS": number, "C/TKT": number, "C/PASS": number, "REF": number, "NET": number, "VCH": number, "POS": number, "UPI": number}},
  "uts": {"STATION_CODE": {"PF": number, "TKT": number, "PASS": number, "NET": number, "MR": number, "MR AMT": number, "UPI": number}},
  "osop": [{"station": "CODE", "date": "as written", "amount": number, "unit": number}],
  "goods": [{"from_stn": "CODE", "to_stn": "CODE", "wagons": number, "placement_time": "HH:MM", "placement_date": "as written", "commodity": "UPPERCASE", "line": "line numbers", "party": "UPPERCASE", "wagon_type": "CODE", "weight": number, "freight": number, "remark": "short lowercase remark"}],
  "unmapped": ["original fragment and why it could not be placed"]
}

All five keys must always be present. Use empty objects/arrays when nothing is found. Omit optional properties that are not stated or cannot reasonably be inferred. Numbers must be JSON numbers, not formatted strings. Normalize times to 24-hour HH:MM when possible. Keep station/commodity/party text uppercase where the schema asks for it. Never output markdown or explanatory text outside JSON.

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
    """429 mila → agle 10 minute tak Gemini calls ek-ek karke thode gap se jayengi (sab ek saath tootne se bachne ke liye)."""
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
    """429 aane par saare threads milkar thodi der ruk jaate hain (rate limit ko aur na todne ke liye)."""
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
            budget = 128                              # 2.5-pro me thinking band nahi hoti
        gen["thinkingConfig"] = {"thinkingBudget": budget}
    return gen

def _gemini_cooldown_remaining():
    with _GEMINI_CD_LOCK:
        return max(0.0, _GEMINI_COOLDOWN_UNTIL - time.time())

def _gemini_post(prompt, thinking=0, max_tokens=None, deadline=None, first_model=None):
    """Primary model, fail/overload par fallback models. (response_json, error_text) lautata hai.
    `deadline` (epoch) ke baad aur koshish nahi — taaki message minuton na atke; rule-parser aage sambhal leta hai."""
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
            if code == 402 or "prepayment credits are depleted" in low or "insufficient prepaid" in low:
                return None, f"Gemini billing credits khatam hain (HTTP {code}); recovery parser try kiya jayega. Credits top-up ke baad Gemini phir primary rahega."
            if code == 429:
                if "perday" in low.replace(" ", "") or "per day" in low:
                    break                              # roz ka quota khatam → agla model
                _gemini_note_rate_limited()
                _gemini_set_cooldown(_retry_delay_seconds(res))
                continue
            if code in (500, 502, 503, 504):
                time.sleep(min(2 ** attempt, 6) + random.random())
                continue
            if code == 400 and "think" in low and use_thinking:
                use_thinking = False                   # is model me thinking setting supported nahi
                continue
            if code in (401, 403) and mi == 0 and "api key" in low:
                return None, err                       # key hi galat/band hai
            break                                      # 400/404/other → agla model
    return None, err

def _repair_json(s):
    """Adhura (truncated) JSON band karne ki koshish."""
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
        for v in parsed.values():                    # {"result": {...}} / {"data": {...}} jaisa wrapper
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
        # 1st: jaisa maanga; agar jawab adhura/khali aaye to 2nd: thinking band (poora token output ke liye)
        deadline = time.time() + GEMINI_TOTAL_BUDGET
        for th in (thinking, 0):
            resp, err = _gemini_post(prompt, th, None, deadline, None)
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
# POST-PROCESSING + FALLBACKS
# ==============================================
def _clean_fields(vals):
    out = {}
    if not isinstance(vals, dict):
        return out
    for k, v in vals.items():
        f = _canon_field(k)
        n = _clean_num(v)
        if f is None or n is None:
            continue
        # All explicitly labelled refund components for the same station/section
        # (cash + POS + UPI + QR + digital, etc.) are accumulated into the one REF cell.
        # Missing components are not treated as zero; explicit zero/NIL remains zero.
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
            cleaned = _clean_fields(vals)
            if code in out:
                for k, v in cleaned.items():
                    out[code][k] = out[code].get(k, 0) + v if k == "REF" else v
            else:
                out[code] = cleaned
        return out
    data["prs"] = _fix_station_dict(data.get("prs"))
    data["uts"] = _fix_station_dict(data.get("uts"))
    # Chhote stations me MR hota hi nahi: agar amount "MR AMT" ban gaya aur NET nahi mila to wo NET hai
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
    # UTS me PRS-only columns (VCH, REF, C/TKT, C/PASS, POS) nahi hote; PRS me PF/MR nahi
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

_FIELD_PATTERNS = [
    ("C/TKT",  r'^((C|CAN|CNL|CANC)\s*/?\s*(T|TK|TKT|TCKT|TICKET)S?|(CANCEL\w*|CNL|CANC\w*)\s*(T|TK|TKT|TCKT|TICKET)\w*)$'),
    ("C/PASS", r'^((C|CAN|CNL|CANC)\s*/?\s*(P|PS|PSG|PSGR|PASS|PASSENGER)S?|(CANCEL\w*|CNL|CANC\w*)\s*(P|PS|PSG|PSGR|PASS)\w*)$'),
    ("REF",    r'^((UPI|U\s*/?|POS|QR|CARD|DIGI(TAL)?|D\s*/?\s*(CASH)?|ONLINE|E\s*/?\s*CASH|ECASH|NET|CASH)\s*)?(REF|RFD|REFUND)\w*(\s*(AMT|AMOUNT))?(\s*(CASH|UPI|POS|QR|DIGI(TAL)?))?$'),
    ("VCH",    r'^(VCH|VOU\w*|VOUCHER\w*)$'),
    ("POS",    r'^POS(\s*(AMT|AMOUNT))?$'),
    ("MR AMT", r'^MR\s*(?:/\s*|\s+)?(?:AMT|AMOUNT|V|VALUE)$'),
    ("MR",     r'^MR$'),
    ("UPI",    r'^(E\s*/?\s*CAS\w*|E\s+CASH|TOTAL\s+E\s+CASH|ECAS\w*|D\s*/?\s*CAS\w*|DIGI\w*(\s*(CASH|AMT|AMOUNT|PAYMENT|PAY|COLLECTION))?|DIGITAL.*|ONLINE(\s*\w+)?|UPI.*|QR.*|PAYTM|PHONE\s*PE|PHONEPE|GPAY|G\s*PAY|BHIM|WALLET|E\s*(PAY|PAYMENT|WALLET))$'),
    ("NET",    r'^(NETT?\s*CASH|NETT?CASH|NETT?|CASH|(NETT?|CASH)\s*(AMT|AMOUNT)|N\s*/?\s*CASH(\s*(AMT|AMOUNT))?|N\s*/\s*C|J\s*/?\s*(AMOUNT|AMT))$'),
    ("PF",     r'^(PF|PLATFORM|PLT|P\s*/?\s*TKT|PF\s*/?\s*TKT)$'),
    ("PASS",   r'^(T\s*/?\s*(PASS|PSG|PSGR|PS)\w*|(TOTAL|TTL)\s*(PASS|PSG|PSGR)\w*|PASS\w*|PSG\w*|PSNG\w*|PAX|P|TP|J\s*/?\s*(PASS|PS)\w*|N\s*/\s*P|NP|NO\s*OF\s*(PASS|PSG)\w*|T\s*/\s*P)$'),
    ("TTL",    r'^(TTL|TOTAL|TOT|TOTAL\s*/?\s*CASH|GROSS(\s*(TOTAL|AMT|AMOUNT))?|GRAND\s*TOTAL|G\s*TOTAL|(TTL|TOTAL)\s*(AMT|AMOUNT))$'),
    ("TKT",    r'^(((TOTAL|TTL|T|J)\s*/?\s*)?(TKT|TK|TCKT|TICKET|TICK|TIKT|TIKET|TIKAT|TKT)S?|T|TT|T/T)$'),
]

_KV_PAIR_RE = re.compile(r'([A-Za-z][A-Za-z/ .&]*?)\s*[=:\-]*\s*(?:₹|Rs\.?\s*)?\s*(-?\d[\d,]*(?:\.\d+)?)')
_AMT_WORDS = {"AMT", "AMOUNT", "AOUNT", "AMONT", "AMNT", "AMUNT", "AMMOUNT"}
_PLATFORM_WORDS = {"PF", "PLT", "PLATFORM", "P/TKT", "PF/TKT"}

def _clean_label(label):
    lab = re.sub(r'[^A-Z/ ]', '', str(label).upper())
    return re.sub(r'\s+', ' ', lab).strip()

def _strip_prefix(lab):
    """Label ke aage station / UTS / PRS / DATE likha ho (jaise 'GOM N/P') to wo hata do."""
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
    "NET": ("NETCASH",),
}
_FUZZY_PREFIX = {"T", "J", "TOTAL", "TTL", "NO", "OF", "N"}
_FUZZY_CANCEL = {"C", "CAN", "CNL", "CANC", "CANCEL", "CANCELLED", "CANCELED"}
_FUZZY_STOP = {"DATE", "TOTAL", "STATION", "GROSS", "AMOUNT", "EARNING", "EARNINGS", "REVENUE", "REPORT",
               "CASH", "TIME", "LINE", "LOAD", "WEIGHT", "FREIGHT", "PARTY", "GRAND"}

def _fuzzy_field(lab):
    """Spelling galat ho (T/paas, Tickit, Passanger, Refnd...) to sabse paas ke field par le jao.
    T/ J/ Total/ No of jaise aage ke shabd aur C/ Can/ (cancelled) bhi samajhta hai."""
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
    """Akela 'amt/amount' label: MR ke baad → MR AMT, platform ke baad → ignore, warna NET."""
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
    # In PRS reports an unlabeled AMOUNT immediately following cancellation
    # counts is commonly the cancellation/refund amount (e.g. C/PASS: 6, AMOUNT: 990).
    if not head and prev in {"C/TKT", "C/PASS"}:
        return "REF"
    if not head or set(head) <= {"CASH", "NET"}:
        return "NET"
    return "SKIP"

def _line_fields(line, prev_in=None):
    out = []
    prev = prev_in
    # WhatsApp reports often use underscores as visual separators: DIGI ___15890.
    # Convert them to a colon so the normal label/value matcher reads the amount.
    line = re.sub(r"_+", ":", str(line or ""))
    # Normalize hyphenated field names before the generic label/value matcher.
    line = re.sub(r'(?i)\b(E|N|NET|DIGI|DIGITAL|UPI)\s*-\s*(CASH|REFUND|REF|RFD)\b', r'\1 \2', line)
    # "QR Amt" / "QR Amount" is the digital collection, not cash NET.
    line = re.sub(r'(?i)\bQR\s+(?:AMT|AMOUNT)\b', 'UPI', line)
    # In a combined cancellation line, PASS/PSGN after C/TKT belongs to C/PASS.
    # Rewrite only when the cancellation-ticket label starts the same line.
    line = re.sub(
        r'(?i)^(\s*(?:C|CAN|CNL|CANC)\s*/?\s*(?:T|TK|TKT|TICKET)\w*\s*[-:=]+\s*\d+[\d,]*\s*[,;]\s*)(P|PS|PSG|PSGN|PSGR|PASS|PASSENGER)\w*(\s*[-:=]+)',
        r'\1C/PASS\3', line
    )
    # Paired PRS cancellation shorthand: C/TKT=01/01 means one cancelled ticket and one cancelled passenger.
    # Only apply to an explicitly labelled cancellation-ticket pair, never to dates or ordinary amounts.
    cancel_pair = re.search(
        r'(?i)(?<![A-Z0-9])C\s*/?\s*TKT\s*[-:=]+\s*(\d[\d,]*)\s*/\s*(\d[\d,]*)(?!\d)',
        str(line or '')
    )
    if cancel_pair:
        return [
            ("C/TKT", _to_float(cancel_pair.group(1))),
            ("C/PASS", _to_float(cancel_pair.group(2))),
        ], "C/PASS"
    # Combined UTS shorthand: MR 14 = 28993 means MR count=14 and MR amount=28993.
    mr_pair = re.search(r'(?i)(?<![A-Z0-9])MR\s*[-:=]?\s*(\d[\d,]*)\s*[/=]\s*(\d[\d,]*)(?!\d)', str(line or ''))
    if mr_pair:
        mr_count, mr_amount = _to_float(mr_pair.group(1)), _to_float(mr_pair.group(2))
        pairs = []
        if mr_count is not None:
            pairs.append(("MR", mr_count))
        if mr_amount is not None:
            pairs.append(("MR AMT", mr_amount))
        return pairs, "MR AMT"
    # Railway shorthand: T/P=27/49 means TKT=27 and PASS=49.
    # Do not split ordinary dates, monetary fractions, or unrelated slash values.
    pair = re.search(r'(?i)(?<![A-Z0-9])T\s*/\s*P\s*[:=\-]+\s*(\d[\d,]*)\s*/\s*(\d[\d,]*)(?!\d)', str(line or ''))
    if pair:
        out.extend((("TKT", _to_float(pair.group(1))), ("PASS", _to_float(pair.group(2)))))
        prev = "PASS"
        return [(k, v) for k, v in out if v is not None], prev
    pf_pair = re.search(r'(?i)\b(?:PLAT(?:FORM)?\s*FORM?\s*TKT|PF\s*TKT|PF\s*TKTS|P\s*/\s*TKT)\s*[:=\- ]+\s*(\d[\d,]*)(?:\s*[=/]\s*(\d[\d,]*))?', str(line or ''))
    if pf_pair:
        value = _to_float(pf_pair.group(1))
        # The current sheet schema has a PF-count field; the paired amount is
        # retained as an unmapped clue for Gemini/diagnostics, never put in NET.
        return ([("PF", value)] if value is not None else []), "PF"
    for m in _KV_PAIR_RE.finditer(line):
        label, raw = m.group(1), m.group(2)
        num = _to_float(raw)
        if num is None:
            continue
        fld = _label_to_field(label)
        if fld:
            # A plain AMOUNT immediately after C/TKT or C/PASS in PRS is the
            # cancellation/refund amount, not normal NET cash.
            clean_lab = _clean_label(label)
            if fld == "NET" and clean_lab in {"AMOUNT", "AMT"} and prev in {"C/TKT", "C/PASS"}:
                fld = "REF"
            out.append((fld, num))
            prev = fld
            continue
        role = _amount_role(label, prev)
        if role in ("MR AMT", "NET", "REF"):
            out.append((role, num))
            prev = role
        else:
            prev = None
    return out, prev

_ORPHAN_RE = re.compile(r'^\W*(?:RS\.?\s*)?(\d[\d,]*(?:\.\d+)?)\s*(?:/-?|-)?\s*(?:\(\s*[A-Za-z ]{1,15}\s*\))?\W*$', re.I)

_HDR_UTS_RE = re.compile(r'^\W*UTS\b\W*?(\d[\d,]*(?:\.\d+)?)', re.I)

def _walk_report(body, hint=None):
    """Message ko line-by-line chalao: har line par (line, station, section, fields). Section = prs / uts / pms / None."""
    cur = hint
    section = None
    prev_line = None
    hdr = False
    for line in str(body or "").splitlines():
        L = line.strip()
        if not L:
            continue
        if re.search(r'\bWAGONS?\b.*\bEX\b', L, re.I):
            continue   # goods wali line revenue ka station/section na badle
        # "Ticket" akela header, uske neeche "UTS--78" → ye UTS ki ticket ginti hai (section heading nahi)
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
        # Refund do line me ho ("Rfd :- 6100/ ( cash )" ke neeche "2780/- (digi )") → neeche wali bhi refund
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
        elif section is None and any(f in PRS_ONLY_FIELDS for f, _ in fields):
            # An unheaded station block with PRS-exclusive fields is PRS as a whole,
            # including its TKT/PASS/NET/UPI lines before the next explicit section heading.
            section = "prs"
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
    """Har (section, station) ke andar likhe saare numbers — galat section me gaye fields pakadne ke liye."""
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
    """PRS-only field (VCH, REF, C/TKT...) agar uska number message me UTS section me likha hai (PRS me nahi) to hata do."""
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
    """Label-number wali lines ko rule se padho (Gemini ka doosra ray). Section (PRS/UTS/PMS) aur station line-by-line track hota hai."""
    text = str(body or "")
    # OSOP / goods message me ye parser kuch nahi karta (wahan 'amt' NET nahi hota)
    if re.search(r'\bOSOP\b', text, re.I) and not re.search(r'\b(UTS|PRS)\b', text, re.I):
        return None
    res = {"prs": {}, "uts": {}}
    records = list(_walk_report(text, hint))
    # If an unheaded station block later reveals PRS-only fields before the next
    # explicit section heading, its earlier generic TKT/PASS/NET/UPI lines belong
    # to that same PRS block, not to an implicit UTS block.
    implicit_prs_stations = {
        cur for _line, cur, section, fields in records
        if cur and section == "prs" and any(f in PRS_ONLY_FIELDS for f, _ in fields)
    }
    for L, cur, section, fields in records:
        if section is None and cur in implicit_prs_stations:
            section = "prs"
        if not fields or not cur or section == "pms":
            continue
        for fld, num in fields:
            if fld in PRS_ONLY_FIELDS:
                if section == "uts":
                    continue            # UTS me VCH / REF / C/TKT / C/PASS / POS hote hi nahi → skip
                kind = "prs"
            elif fld in UTS_ONLY_FIELDS:
                if section == "prs":
                    continue            # PRS me PF / MR nahi
                kind = "uts"
            else:
                kind = section or "uts"
            d = res[kind].setdefault(cur, {})
            if fld in ("REF", "UPI"):
                # REF: saare refund (REF + UPI REF + POS REF + alag lines) ka jod; UPI: QR + UPI ka jod
                d[fld] = d.get(fld, 0) + num
            else:
                d.setdefault(fld, num)
    out = {"prs": {}, "uts": {}, "osop": [], "goods": []}
    for kind in ("prs", "uts"):
        for st, f in res[kind].items():
            f = dict(f)
            ttl = f.pop("TTL", None)
            # TOTAL CASH ko NET tabhi banao jab alag NET CASH label na diya ho.
            # Agar dono hain (jaise NSBG), NET CASH ki specific value jeetegi.
            if ttl is not None and "NET" not in f:
                f["NET"] = ttl
            # TTL numeric count ho aur TKT na mila ho to wahi TKT ho sakta hai.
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

def _pick_station(raw):
    toks = re.findall(r"[A-Z0-9]+", str(raw or "").upper())
    for n in (3, 2, 1):
        if len(toks) >= n:
            code = resolve_station(" ".join(toks[:n]), quiet=True)
            if code:
                return code
    return toks[0] if toks else ""

_G_SEP = r'[\s\-:=.]*'
_G_DATE = re.compile(r'^\W*(?:DT|DATE|PLACEMENT\s*DATE|PLACED\s*DATE)\b' + _G_SEP + r'(\d{1,4}[-/.]\d{1,2}[-/.]\d{2,4})')
_G_EX = re.compile(r'^\W*EX\b' + _G_SEP + r'(.+?)\s+TO\b' + _G_SEP + r'(.+)$')
_G_TYPE = re.compile(r'^\W*(?:WAGON\s*TYPE|RAKE\s*TYPE|TYPE)\b' + _G_SEP + r'([A-Z]{2,6})\b')
_G_WAGONS = re.compile(r'^\W*(?:LOAD|NO\.?\s*OF\s*WAGONS?|WAGONS?|WGNS?)\b' + _G_SEP + r'(\d+)')
_G_COMM = re.compile(r'^\W*COMM(?:ODITY)?\b' + _G_SEP + r'(.+?)\W*$')
_G_LINE = re.compile(r'^\W*(?:LINE\s*NO|LINE|L\s*/\s*NO)\b' + _G_SEP + r'(\d+(?:\s*(?:,|&|AND|/)\s*\d+)*)')
_G_TIME = re.compile(r'^\W*(?:PLACEMENT\s*TIME|PLACED\s*(?:AT|TIME)|P\s*/?\s*TIME|TIME)\b' + _G_SEP + r'(\d{1,2}\s*[:.]\s*\d{2}|\d{3,4})\b')
_G_WEIGHT = re.compile(r'^\W*(?:WEIGHT|WT)\b' + _G_SEP + r'([\d,]+(?:\.\d+)?)')
_G_FREIGHT = re.compile(r'^\W*(?:FREIGHT|FRT)\b' + _G_SEP + r'([\d,]+(?:\.\d+)?)')
_G_PARTY = re.compile(r'^\W*(?:PARTY|CONSIGNEE|FIRM)\b' + _G_SEP + r'(.+?)\s*$')

def _is_goods_data_line(L):
    for rx in (_G_DATE, _G_EX, _G_TYPE, _G_WAGONS, _G_COMM, _G_LINE, _G_TIME, _G_WEIGHT, _G_FREIGHT, _G_PARTY):
        if rx.match(L):
            return True
    return bool(re.search(r'\bWAGONS?\b.*\bEX\b|\bEX\b.*\bTO\b', L)) and bool(re.search(r'\d', L))

def _remark_from_text(msg):
    """Fallback: goods message me data ke alawa unloading/delay se judi lines → remark."""
    out = []
    for raw in str(msg or "").upper().splitlines():
        L = raw.strip()
        if L and _REMARK_KW.search(L) and not _is_goods_data_line(L):
            out.append(L)
    return clean_remark("; ".join(out))

def _parse_goods_kv(msg):
    """Key-value goods message (DT / EX X TO Y / LOAD / COMMODITY / LINE NO / PLACEMENT TIME / WEIGHT / FREIGHT / PARTY)."""
    entries, cur = [], {}
    last_date = ""
    def flush():
        nonlocal cur
        if cur.get("from_stn") and cur.get("wagons") is not None:
            entries.append(cur)
        cur = {}
    for raw in str(msg or "").upper().splitlines():
        L = raw.strip()
        if not L:
            continue
        m = _G_DATE.match(L)
        if m:
            if cur.get("placement_date") or (cur.get("from_stn") and cur.get("wagons") is not None):
                flush()
            cur["placement_date"] = last_date = m.group(1)
            continue
        m = _G_EX.match(L)
        if m:
            if cur.get("from_stn"):
                flush()
            cur["from_stn"] = _pick_station(m.group(1))
            cur["to_stn"] = _pick_station(m.group(2))
            if "placement_date" not in cur and last_date:
                cur["placement_date"] = last_date
            continue
        m = _G_TYPE.match(L)
        if m:
            cur["wagon_type"] = m.group(1)
            continue
        m = _G_WAGONS.match(L)
        if m:
            cur["wagons"] = int(m.group(1))
            continue
        m = _G_COMM.match(L)
        if m:
            cur["commodity"] = m.group(1).strip()
            continue
        m = _G_LINE.match(L)
        if m:
            cur["line"] = _norm_line(m.group(1))
            continue
        m = _G_TIME.match(L)
        if m:
            cur["placement_time"] = m.group(1)
            continue
        m = _G_WEIGHT.match(L)
        if m:
            cur["weight"] = _to_float(m.group(1))
            continue
        m = _G_FREIGHT.match(L)
        if m:
            cur["freight"] = _to_float(m.group(1))
            continue
        m = _G_PARTY.match(L)
        if m:
            cur["party"] = m.group(1).strip()
            continue
    flush()
    out = []
    for e in entries:
        party = e.get("party", "")
        out.append({
            "from_stn": e.get("from_stn", ""),
            "to_stn": e.get("to_stn", ""),
            "wagons": e.get("wagons"),
            "placement_time": e.get("placement_time", ""),
            "placement_date": e.get("placement_date", ""),
            "commodity": _commodity_with_party(e.get("commodity", ""), party),
            "line": e.get("line", ""),
            "party": party,
            "wagon_type": e.get("wagon_type", ""),
            "weight": e.get("weight"),
            "freight": e.get("freight"),
            "remark": _remark_from_text(msg),
        })
    return out

def _fill_goods(goods, kv, trusted=True):
    """Gemini ke goods me jo khali ho wo rule-parser se bharo.
    trusted=True (key-value list): label se saaf padhe fields me rule-parser ki value jeetti hai.
    trusted=False (free text): sirf khali jagah bharti hai, Gemini ki bhari value nahi badalti."""
    if not goods or not kv:
        return goods
    pairs = []
    if len(goods) == len(kv):
        for g, k in zip(goods, kv):
            gw, kw = _clean_num(g.get("wagons")), _clean_num(k.get("wagons"))
            if not trusted and gw is not None and kw is not None and gw != kw:
                continue
            pairs.append((g, k))
    else:
        used = set()
        for g in goods:
            for j, k in enumerate(kv):
                if j in used:
                    continue
                same_w = _clean_num(g.get("wagons")) == _clean_num(k.get("wagons"))
                same_to = (not g.get("to_stn")) or (not k.get("to_stn")) or g.get("to_stn") == k.get("to_stn")
                if same_w and same_to:
                    pairs.append((g, k))
                    used.add(j)
                    break
    for g, k in pairs:
        for key, trust in (("from_stn", False), ("to_stn", False), ("wagons", True), ("placement_time", True),
                           ("placement_date", True), ("commodity", False), ("line", True), ("party", False),
                           ("wagon_type", False), ("weight", True), ("freight", True), ("remark", False)):
            kvv = k.get(key)
            if kvv in (None, ""):
                continue
            gv = g.get(key)
            if gv in (None, ""):
                g[key] = kvv
            elif trust and trusted and str(gv).strip().upper() != str(kvv).strip().upper():
                if key in ("wagons", "weight", "freight", "line"):
                    same = _clean_num(gv) == _clean_num(kvv) if key != "line" else _norm_line(gv) == _norm_line(kvv)
                    if same:
                        continue
                elif key in ("placement_time",):
                    t1, t2 = parse_time_flexible(gv), parse_time_flexible(kvv)
                    if t1 == t2:
                        continue
                elif key == "placement_date":
                    d1, d2 = parse_date_flexible(gv), parse_date_flexible(kvv)
                    if d1 == d2:
                        continue
                print(f"⚖️ GOODS {key}: Gemini {gv} vs label-parser {kvv} → {kvv}")
                g[key] = kvv
        g["commodity"] = _commodity_with_party(g.get("commodity"), g.get("party"))
    return goods

# ---- free-text goods: "21 BCNAHS SALT WAGONS EX- SNLR TO NTSK PLACED AT 23/40 HRS ON DATED- 23/11/26 ON LINE NO 10"
_WAGON_TYPE_RE = re.compile(
    r'^(?:BCN[A-Z]{0,5}|BOXN[A-Z]{0,5}|BTP[A-Z]{1,5}|BRN[A-Z]{0,4}|BLC[A-Z]{0,3}|BLL[A-Z]{0,3}|BLH[A-Z]{0,3}|'
    r'BFK[A-Z]{0,3}|BOBR[A-Z]{0,4}|BOBS[A-Z]{0,4}|BOST[A-Z]{0,4}|BCC[A-Z]{0,3}|BCX[A-Z]{0,3}|BTC[A-Z]{0,3}|'
    r'BVZ[A-Z]{0,3}|BTA[A-Z]{0,3}|BRH[A-Z]{0,3}|BKH[A-Z]{0,3}|BOY[A-Z]{0,3}|CFN)$')
_FF_STOPWORDS = {"NO", "NOS", "OF", "LOADED", "EMPTY", "RAKE", "FULL", "X", "WGNS", "WAGON", "WAGONS", "LOAD",
                 "BOX", "THE", "TOTAL", "FOR", "WITH", "AND", "A", "ON", "IN", "NR"}
_KNOWN_COMMODITIES = re.compile(
    r'\b(RICE|WHEAT|CEMENT|COAL|NAPHTHA|CONTAINER|FERT\w*|SALT|SUGAR|UREA|STONE|CHIPS|COKE|STEEL|PETROL|DIESEL|'
    r'LPG|PADDY|MAIZE|OIL|POL|SAND|TIMBER|FLYASH|BALLAST|GYPSUM|LIME\w*|BRICKS?|IRON|ORE|PULSES?|FLOUR|ATTA|'
    r'MUSTARD|EDIBLE|POTATO|TEA|JUTE|PLYWOOD|BITUMEN|CLINKER|FOODGRAIN\w*)\b')
_FF_TOKEN = r'(?!\d)[A-Z(][A-Z0-9()/.\-&]*'
_FF_STN = r'[A-Z][A-Z ]{1,28}?'
_FF_STOP = (r'(?=\s+(?:PLACED|PLACE|PLCD|AT|ON|IN|LINE|LN|L\s*/|DT|DATE|DATED|WITH|VIDE|FOR|AND|LOADED|HRS|'
            r'WEIGHT|WT|FREIGHT|PARTY)\b|\s+\d|\s*[,;.]|\s*$)')
_FF_EX_TO = (r'EX\s*[-:.=]*\s*(?P<f>' + _FF_STN + r')\s+TO\s*[-:.=]*\s*(?P<t>' + _FF_STN + r')' + _FF_STOP)
_FF_A = re.compile(r'(?<![\w/.\-:])(?P<n>\d{1,3})\s+(?P<mid>(?:' + _FF_TOKEN + r'\s+){0,6}?)WAGONS?\s+' + _FF_EX_TO)
_FF_B = re.compile(r'\b(?:WAGONS?|WGNS?|LOAD(?:ED)?)\s*[-:=.]?\s*(?P<n>\d{1,3})\s+(?P<mid>(?:' + _FF_TOKEN + r'\s+){0,6}?)' + _FF_EX_TO)
_FF_LINE = re.compile(r'(?:\bL\s*/\s*NO|\bLINE\s*(?:NO|NUMBER|NUM)?|\bLN|\bL\.\s*NO|\bPL\s*NO)\.?\s*[-:=.]?\s*'
                      r'(\d+(?:\s*(?:,|&|AND|/)\s*\d+)*)')
_FF_TIME = re.compile(r'(?:\bAT|\bPLACED(?:\s+AT)?|\bP\s*/?\s*TIME|\bPLACEMENT\s*TIME|\bTIME)\s*[-:=.]?\s*'
                      r'(\d{1,2}\s*[:/.]\s*\d{2}(?![/.\-]?\d)|\d{3,4}(?=\s*(?:HRS?|HOURS)\b))')
_FF_DATE_L = re.compile(r'(?:\bDATED?|\bDT|\bON\s+DATE)\s*[-:=.]?\s*(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})')
_FF_DATE_ANY = re.compile(r'(?<![\d/.\-])(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})(?![\d/])')
_FF_COMM_L = re.compile(r'\bCOMM(?:ODITY)?\s*[-:=.]?\s*([A-Z][A-Z()/ ]*?)(?=\s+(?:EX|AT|ON|PLACED|LINE|DT|DATE)\b|\s+\d|$)')
_FF_PARTY = re.compile(r'\b(?:PARTY|CONSIGNEE|FIRM)\s*[-:=.]?\s*(.+?)(?=\s+(?:EX|AT|ON|PLACED|LINE|DT|DATE)\b|\s+\d|$)')

def _ff_pick(rx, text):
    m = rx.search(text)
    return m.group(1) if m else ""

def _parse_goods_freeform(msg):
    """Seedhe likhe hue goods vaakya ko insaan ki tarah padho (wagons, type, commodity, from/to, time, date, line)."""
    up = re.sub(r'\s+', ' ', str(msg or "").upper().replace("\n", " "))
    ms = list(_FF_A.finditer(up)) or list(_FF_B.finditer(up))
    if not ms:
        return []
    shared_time = _ff_pick(_FF_TIME, up)
    shared_date = _ff_pick(_FF_DATE_L, up) or _ff_pick(_FF_DATE_ANY, up)
    out = []
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(up)
        seg = up[m.start():end]
        wtype, comm_toks = "", []
        for t in m.group("mid").split():
            tt = re.sub(r'[^A-Z0-9]', '', t)
            if not tt or tt in _FF_STOPWORDS:
                continue
            if not wtype and _WAGON_TYPE_RE.match(tt):
                wtype = tt
                continue
            comm_toks.append(t)
        commodity = " ".join(comm_toks).strip(" -:,.")
        if not commodity:
            commodity = _ff_pick(_FF_COMM_L, seg).strip()
        if not commodity:
            km = _KNOWN_COMMODITIES.search(seg)
            commodity = km.group(1) if km else ""
        line = _ff_pick(_FF_LINE, seg) or (_ff_pick(_FF_LINE, up) if len(ms) == 1 else "")
        party = _ff_pick(_FF_PARTY, seg).strip()
        raw_time = _ff_pick(_FF_TIME, seg) or shared_time
        parsed_time = parse_time_flexible(raw_time) if raw_time else None
        out.append({
            "from_stn": _pick_station(m.group("f")),
            "to_stn": _pick_station(m.group("t")),
            "wagons": int(m.group("n")),
            "placement_time": parsed_time.strftime("%H:%M") if parsed_time else raw_time,
            "placement_date": _ff_pick(_FF_DATE_L, seg) or _ff_pick(_FF_DATE_ANY, seg) or shared_date,
            "commodity": _commodity_with_party(commodity, party),
            "line": _norm_line(line) if line else "",
            "party": party,
            "wagon_type": wtype,
        })
    return out

def _parse_goods_regex(msg):
    kv = _parse_goods_kv(msg)
    if kv:
        kv = _merge_goods(kv)
        print(f"🔧 Key-value goods parsed → {len(kv)} entries")
        return kv
    entries = _parse_goods_freeform(msg)
    if entries:
        entries = _merge_goods(entries)
        rem = _remark_from_text(msg)
        for en in entries:
            en["remark"] = rem
        print(f"🔧 Free-text goods parsed → {len(entries)} entries")
    return entries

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
        data["goods"] = _parse_goods_regex(msg)
    return data

# ==============================================
# SHEET UPDATE
# ==============================================
def is_cell_empty(value):
    if value is None:
        return True
    s = str(value).strip().replace(",", "").replace(" ", "").replace("₹", "")
    if s in ("", "-", "0", "0.0", "0.00"):
        return True
    if s.lower() in ("nil", "none", "null", "n/a", "na"):
        return True
    return False

def _has_any_nonzero(vals):
    if not vals:
        return False
    for v in vals.values():
        try:
            if float(v) != 0:
                return True
        except Exception:
            continue
    return False

def _is_field_allowed(v, fld):
    # Explicitly reported zero is valid data (e.g. PRS UPI QR = 0); it may
    # fill an empty cell but the normal no-overwrite guard still applies.
    if v == 0:
        return True
    if fld in NEGATIVE_ALLOWED_FIELDS:
        return True
    return v > 0

def _fmt_num(v):
    n = _clean_num(v)
    return str(n) if n is not None else str(v)

def _find_group_row(matrix, code, name_cols, r1, r2):
    """Station ka row sirf us block ke andar dhundho (jaise M31:M47)."""
    for r in range(r1, min(r2, len(matrix)) + 1):
        row = matrix[r - 1]
        for name_col in name_cols:
            if len(row) >= name_col:
                val = row[name_col - 1]
                if str(val).strip() and resolve_station(val, quiet=True) == code:
                    return r
    return None

def update_google_sheet(data):
    lines = []
    with file_lock(SHEET_LOCK_FILE):
        sheet = get_sheet()
        if not sheet:
            return False, ["❌ Google Sheet connect nahi ho payi (credentials/sheet name check karein)"]
        t_read = time.time()
        print("📥 UTS&PRS sheet padh rahe hain...")
        try:
            matrix = gs_retry(sheet.get_all_values)
        except Exception as e:
            print(f"❌ Sheet read error: {e}")
            reset_caches()
            return False, [f"❌ Sheet read error: {e}"]
        print(f"📥 UTS&PRS sheet padhi ({time.time() - t_read:.1f}s)")
        smap = get_station_map(sheet, matrix)
        def get_current(r, c):
            try:
                return matrix[r - 1][c - 1]
            except Exception:
                return ""
        updates = []
        queued = set()
        written, same, skipped = {}, {}, {}
        queued_vals = {}
        def queue(r, c, val):
            key = (r, c)
            if key in queued:
                if abs(queued_vals.get(key, val) - val) > 0.005:
                    lines.append(f"⚠️ {rowcol_to_a1(r, c)}: ek hi cell ke liye do alag value mili ({queued_vals.get(key)} / {val}) — pehli rakhi")
                return False
            queued_vals[key] = val
            queued.add(key)
            updates.append({"range": rowcol_to_a1(r, c), "values": [[val]]})
            return True
        for kind, cols in (("prs", PRS_COLS), ("uts", UTS_COLS_NU)):
            for st, vals in data.get(kind, {}).items():
                group_cols = None
                name_col = None
                if st in GROUP_A_SET:
                    row = _find_group_row(matrix, st, GROUP_A_NAME_COLS, *GROUP_A_ROWS)
                    group_cols, where = GROUP_A_COLS, GROUP_A_LABEL
                elif st in GROUP_B_SET and kind == "uts":
                    row = _find_group_row(matrix, st, GROUP_B_NAME_COLS, *GROUP_B_ROWS)
                    group_cols, where = GROUP_B_COLS, GROUP_B_LABEL
                else:
                    info = smap.get(st)
                    row = info["row"] if info else None
                    name_col = info["nameCol"] if info else None
                    where = "B/C column"
                if not row:
                    lines.append(f"❌ {kind.upper()} {st}: sheet me {where} me station nahi mila")
                    continue
                if not _has_any_nonzero(vals):
                    continue
                for fld, val in (vals or {}).items():
                    v = _to_float(val)
                    if v is None or not _is_field_allowed(v, fld):
                        continue
                    if group_cols is not None:
                        col = group_cols.get(fld)
                        if not col:
                            skipped.setdefault(st, []).append(fld)
                            continue
                    elif kind == "uts" and name_col == "C":
                        col = C_COL_UTS_MAP.get(fld)
                    else:
                        col = cols.get(fld)
                    if not col:
                        continue
                    cur = get_current(row, col)
                    tag = (kind.upper(), st)
                    if is_cell_empty(cur):
                        if queue(row, col, v):
                            written.setdefault(tag, []).append(fld)
                            print(f"✅ {kind.upper()} {st} {fld}: wrote {v} → {rowcol_to_a1(row, col)}")
                    else:
                        cv = _clean_num(cur)
                        if cv is not None and abs(cv - v) < 0.005:
                            same.setdefault(tag, []).append(fld)
                        else:
                            lines.append(f"⚠️ {kind.upper()} {st} {fld}: sheet me {cur} pehle se hai, naya {_fmt_num(v)} — overwrite nahi kiya")
                            print(f"⏭️ {kind.upper()} {st} {fld}: cell already filled ({cur})")
        op_check_cancel()
        if updates:
            try:
                op_check_cancel()
                gs_retry(sheet.batch_update, updates)
                # Read-back verification: write acknowledgement alone is not treated as proof.
                op_check_cancel()
                verify_matrix = gs_retry(sheet.get_all_values)
                verified = 0
                for item in updates:
                    # gspread may return a sheet-qualified A1 range, e.g. 'UTS&PRS'!P37.
                    # Verification needs only the cell coordinate; safely remove the sheet prefix.
                    a1 = str(item["range"]).strip()
                    if "!" in a1:
                        a1 = a1.rsplit("!", 1)[1].strip()
                    a1 = a1.replace("$", "").upper()
                    m_a1 = re.fullmatch(r"([A-Z]+)([1-9][0-9]*)", a1)
                    if not m_a1:
                        raise RuntimeError(f"Invalid A1 cell in write verification: {item['range']!r}")
                    vc = 0
                    for ch in m_a1.group(1):
                        vc = vc * 26 + ord(ch) - 64
                    vr = int(m_a1.group(2))
                    expected = _to_float(item["values"][0][0])
                    actual = ""
                    if vr <= len(verify_matrix) and vc <= len(verify_matrix[vr - 1]):
                        actual = verify_matrix[vr - 1][vc - 1]
                    actual_num = _clean_num(actual)
                    if expected is None or actual_num is None or abs(actual_num - expected) > 0.005:
                        raise RuntimeError(f"Read-back mismatch at {item['range']}: expected {expected}, got {actual!r}")
                    verified += 1
                print(f"✅ Batch update + read-back verified ({verified}/{len(updates)} cells)")
            except Exception as e:
                print(f"❌ Batch update failed: {e}")
                reset_caches()
                return False, [f"❌ Sheet write fail: {e}"]
        out = []
        for st, flds in skipped.items():
            out.append(f"ℹ️ {st}: {', '.join(dict.fromkeys(flds))} ke liye sheet me column nahi — skip kiya")
        for (kind, st), flds in written.items():
            out.append(f"✅ {st} {kind}: {', '.join(flds)}")
        for (kind, st), flds in same.items():
            out.append(f"↩️ {st} {kind}: pehle se bhara (same value) — {', '.join(flds)}")
        return True, out + lines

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
            return False, ["❌ OSOP: Google Sheet connect nahi ho payi"]
        try:
            ws = get_ws(sh, "OSOP")
        except gspread.WorksheetNotFound:
            print("❌ 'OSOP' worksheet nahi mili")
            return False, ["❌ 'OSOP' tab sheet me nahi mili"]
        except Exception as ex:
            reset_caches()
            return False, [f"❌ OSOP tab error: {ex}"]
        try:
            matrix = [list(r) for r in gs_retry(ws.get_all_values)]
        except Exception as ex:
            print(f"❌ OSOP read error: {ex}")
            reset_caches()
            return False, [f"❌ OSOP read error: {ex}"]
        if len(matrix) < 6:
            return False, ["❌ OSOP tab me header/station rows nahi mili"]
        def get_current(r, c):
            try:
                return matrix[r - 1][c - 1]
            except Exception:
                return ""
        def set_local(r, c, v):
            while len(matrix) < r:
                matrix.append([])
            row = matrix[r - 1]
            while len(row) < c:
                row.append("")
            row[c - 1] = v
        row5 = matrix[4]
        date_cols = {}
        c = 3
        max_cols = max(len(row5), 40)
        while c <= max_cols:
            raw = row5[c - 1] if c - 1 < len(row5) else ""
            if not str(raw).strip() and c < len(row5):
                raw = row5[c]
            d = parse_date_flexible(raw)
            if d:
                date_cols[d] = (c, c + 1)
            c += 2
        if not date_cols:
            return False, ["❌ OSOP: row 5 me date columns nahi mile"]
        station_rows = {}
        for r in range(6, len(matrix) + 1):
            cell = matrix[r - 1][1] if len(matrix[r - 1]) > 1 else ""
            if not str(cell).strip():
                continue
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
                lines.append(f"❌ {label}: sheet me station nahi mila")
                continue
            if d not in date_cols:
                lines.append(f"❌ {label}: row 5 me ye date nahi hai")
                continue
            rows = station_rows[code]
            camt, cunit = date_cols[d]
            amt = _clean_num(e.get("amount"))
            dup = False
            if amt is not None:
                for r in rows:
                    cur = _clean_num(get_current(r, camt))
                    if cur is not None and abs(cur - amt) < 0.005:
                        dup = True
                        break
            if dup:
                lines.append(f"↩️ {label}: {amt} pehle se likha hai")
                continue
            chosen_row = None
            for r in rows:
                if is_cell_empty(get_current(r, camt)) and is_cell_empty(get_current(r, cunit)):
                    chosen_row = r
                    break
            if chosen_row is None:
                for r in rows:
                    if is_cell_empty(get_current(r, camt)):
                        chosen_row = r
                        break
            if chosen_row is None:
                lines.append(f"⚠️ {label}: cells pehle se bhare hain — overwrite nahi kiya")
                continue
            row = chosen_row
            unit = _clean_num(e.get("unit"))
            if unit is None:
                unit = osop_units(amt)
            wrote = []
            if amt is not None and amt != 0 and is_cell_empty(get_current(row, camt)):
                updates.append({"range": rowcol_to_a1(row, camt), "values": [[amt]]})
                set_local(row, camt, amt)
                wrote.append(f"₹{amt}")
            if unit is not None and is_cell_empty(get_current(row, cunit)):
                updates.append({"range": rowcol_to_a1(row, cunit), "values": [[unit]]})
                set_local(row, cunit, unit)
                wrote.append(f"unit {unit}")
            if wrote:
                lines.append(f"✅ {label}: {', '.join(wrote)}")
                print(f"✅ OSOP {code} {d}: row {row} {wrote}")
        op_check_cancel()
        if updates:
            try:
                gs_retry(ws.batch_update, updates)
            except Exception as ex:
                print(f"❌ OSOP write failed: {ex}")
                reset_caches()
                return False, lines + [f"❌ OSOP write fail: {ex}"]
    return True, lines

def _norm_str(v):
    return str(v or "").strip().upper()

def _iwow_key(to, commodity, wagons, ptime, pdate):
    w = _clean_num(wagons)
    return (_norm_str(to), _norm_str(abbreviate_commodity(commodity)),
            int(w) if w is not None else "",
            ptime.strftime("%H:%M") if ptime else "",
            pdate.isoformat() if pdate else "")

def _key_str(key):
    return "|".join(str(x) for x in key)

def update_iwow_sheet(entries):
    lines = []
    if not entries:
        return True, lines
    with file_lock(IWOW_LOCK_FILE):
        sh = get_spreadsheet()
        if not sh:
            return False, ["❌ IWOW: Google Sheet connect nahi ho payi"]
        try:
            ws = get_ws(sh, "IWOW")
        except gspread.WorksheetNotFound:
            print("❌ 'IWOW' worksheet nahi mili")
            return False, ["❌ 'IWOW' tab sheet me nahi mili"]
        except Exception as ex:
            reset_caches()
            return False, [f"❌ IWOW tab error: {ex}"]
        try:
            try:
                matrix = gs_retry(ws.get_all_values, value_render_option="UNFORMATTED_VALUE")
            except TypeError:
                matrix = gs_retry(ws.get_all_values)
        except Exception as e:
            print(f"❌ IWOW read error: {e}")
            reset_caches()
            return False, [f"❌ IWOW read error: {e}"]
        def cell(r, c):
            try:
                return matrix[r - 1][c - 1]
            except Exception:
                return ""
        def row_is_free(r):
            return all(is_cell_empty(cell(r, c)) for c in IWOW_CORE_COLS)
        current_row = 4
        while current_row <= len(matrix) and not row_is_free(current_row):
            current_row += 1
        now = ist_now()
        today = now.date()
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)
        grace_cutoff = dt_time(IWOW_GRACE_HOUR, 0)
        print(f"🕐 IWOW now (IST): {now.strftime('%Y-%m-%d %H:%M')} | grace_cutoff={grace_cutoff} | first free row={current_row}")
        existing = {}
        for r in range(4, len(matrix) + 1):
            if is_cell_empty(cell(r, 2)):
                continue
            existing.setdefault(_iwow_key(cell(r, 2), cell(r, 5), cell(r, 6),
                                          parse_time_flexible(cell(r, 11)), parse_date_flexible(cell(r, 12))), r)
        new_rows = set()
        updates = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            from_stn = _norm_str(e.get("from_stn"))
            to_stn = _norm_str(e.get("to_stn"))
            wagons = _clean_num(e.get("wagons"))
            ptime = parse_time_flexible(e.get("placement_time"))
            pdate = parse_date_flexible(e.get("placement_date"))
            commodity = _commodity_with_party(e.get("commodity"), e.get("party"))
            line = _norm_line(e.get("line"))
            party = _norm_str(e.get("party"))
            wtype = _norm_str(e.get("wagon_type"))
            remark = clean_remark(e.get("remark"))
            label = f"IWOW {from_stn or '?'}→{to_stn or '?'} {wagons if wagons is not None else '?'}W {commodity}".strip()
            if not to_stn:
                lines.append(f"⏭️ {label}: station (to_stn) samajh nahi aaya")
                continue
            if not pdate:
                if ptime and datetime.combine(today, ptime) > now + timedelta(minutes=5):
                    pdate = yesterday
                else:
                    pdate = today
            print(f"🔎 {from_stn}→{to_stn} | date={pdate} time={ptime} wagons={wagons} line={line} commodity={commodity}")
            accept = False
            reason = ""
            if pdate == today:
                if ptime and datetime.combine(pdate, ptime) > now + timedelta(minutes=5):
                    reason = f"placement time {ptime.strftime('%H:%M')} abhi (IST {now.strftime('%H:%M')}) se aage ka hai"
                else:
                    accept = True
            elif pdate == yesterday:
                if ptime and ptime >= dt_time(22, 0) and now.time() < grace_cutoff:
                    accept = True
                elif not ptime:
                    reason = "kal ki date bina time ke"
                elif ptime < dt_time(22, 0):
                    reason = f"kal ki date, time {ptime.strftime('%H:%M')} (22:00 se pehle)"
                else:
                    reason = f"kal raat ka data, par grace time ({IWOW_GRACE_HOUR}:00 IST) nikal gaya"
            elif pdate == tomorrow:
                if ptime and datetime.combine(pdate, ptime) <= now + timedelta(minutes=30):
                    accept = True
                else:
                    reason = "agli date ka pre-report"
            else:
                reason = f"date range se bahar ({pdate.strftime('%d/%m/%Y')})"
            if not accept:
                print(f"⏭️ Rejected ({reason})")
                lines.append(f"⏭️ {label}: {reason}")
                continue
            if _is_container(commodity, wtype):
                commodity = "CONTAINER"
                if not wtype:
                    wtype = "CONTAINER"
            key = _iwow_key(to_stn, commodity, wagons, ptime, pdate)
            ks = _key_str(key)
            if key in existing:
                erow = existing[key]
                if remark and erow and erow not in new_rows and is_cell_empty(cell(erow, IWOW_REMARK_COL)):
                    updates.append({"range": rowcol_to_a1(erow, IWOW_REMARK_COL), "values": [[remark]]})
                    print(f"⏭️ Duplicate ({ks}) — sirf remark (col X) row {erow} me likha")
                    lines.append(f"↩️ {label}: sheet me pehle se hai — remark column X me likha: {remark}")
                else:
                    print(f"⏭️ Duplicate — sheet me pehle se hai ({ks})")
                    lines.append(f"↩️ {label}: sheet me pehle se hai (duplicate nahi likha)")
                continue
            existing[key] = None
            ftime = iwow_free_time(wagons, commodity, wtype)
            if not wtype:
                if "NAPHTHA" in commodity:
                    wtype = "BTPN"
                elif "COAL" in commodity:
                    wtype = "BOXN"
                else:
                    wtype = "BCN"
            arrival_time_str = ""
            arrival_date_str = pdate.strftime(IWOW_DATE_FMT)
            ptime_str = ptime.strftime("%H:%M") if ptime else ""
            pdate_str = pdate.strftime(IWOW_DATE_FMT)
            if ptime:
                delta = random.choice([25, 30, 35, 40])
                arrival_dt = datetime.combine(pdate, ptime) - timedelta(minutes=delta)
                arrival_time_str = arrival_dt.strftime("%H:%M")
                arrival_date_str = arrival_dt.strftime(IWOW_DATE_FMT)
            while current_row <= len(matrix) and not row_is_free(current_row):
                current_row += 1
            def q(col, val):
                if val is not None and str(val).strip() != "":
                    updates.append({"range": rowcol_to_a1(current_row, col), "values": [[val]]})
            q(2, to_stn); q(3, line); q(4, wtype); q(5, commodity)
            q(6, wagons); q(IWOW_ZERO_COL, 0); q(8, wagons)
            q(9, arrival_time_str); q(10, arrival_date_str)
            q(11, ptime_str); q(12, pdate_str)
            q(18, ftime); q(21, from_stn); q(23, party); q(IWOW_REMARK_COL, remark)
            existing[key] = current_row
            new_rows.add(current_row)
            lines.append(f"✅ {label} line {line or '-'} → row {current_row} (free {ftime})" + (f" | remark: {remark}" if remark else ""))
            print(f"✅ IWOW row {current_row}: {from_stn}→{to_stn} | wagons={wagons} | line={line} | {commodity} | free={ftime}")
            current_row += 1
        op_check_cancel()
        if updates:
            try:
                need = current_row + 2
                if need > ws.row_count:
                    gs_retry(ws.add_rows, need - ws.row_count + 20)
                gs_retry(ws.batch_update, updates)
                print(f"✅ IWOW batch update successful ({len(updates)} cells)")
            except Exception as e:
                print(f"❌ IWOW batch update failed: {e}")
                reset_caches()
                return False, [l for l in lines if not l.startswith("✅")] + [f"❌ IWOW write fail: {e}"]
    return True, lines

# ==============================================
# MESSAGE PIPELINE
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

def _zero_is_explicit(body, fld):
    """True only when the source explicitly assigns zero/NIL to this field."""
    aliases = {
        "TKT": r"(?:T\s*/?\s*TKT|TKT|TICKETS?|TKTS?)",
        "PASS": r"(?:T\s*/?\s*PASS|PASS(?:ENGERS?)?|N\s*/?\s*P|N\s*P)",
        "C/TKT": r"(?:C\s*/?\s*TKT|CAN(?:CELL?ATION)?\s*TKT)",
        "C/PASS": r"(?:C\s*/?\s*PASS|CAN(?:CELL?ATION)?\s*PASS)",
        "NET": r"(?:NET(?:\s+CASH)?|CASH(?:\s+NET)?|N\s*CASH|AMOUNT|AMT)",
        "UPI": r"(?:UPI|E\s*CASH|ECASH|DIGI(?:TAL)?\s*CASH|QR)",
        "REF": r"(?:REF(?:UND)?(?:\s+(?:CASH|UPI|POS))?|RFD)",
        "VCH": r"(?:VOUCHER|VCH|VCHR)",
        "POS": r"POS",
        "PF": r"(?:PF|PLATFORM(?:\s*TKT|\s*TICKET)?)",
        "MR": r"MR",
        "MR AMT": r"(?:MR\s*/?\s*(?:AMT|AMOUNT|V|VALUE))",
    }
    alias = aliases.get(fld)
    if not alias:
        return False
    # Require a field label and an explicit zero/NIL value nearby; never treat silence as zero.
    pat = re.compile(r"(?<![A-Z0-9])" + alias + r"\s*(?:[:=\-]|IS)?\s*(?:₹\s*)?(?:0+(?:\.0+)?|NIL|NONE|N\.?A\.?)(?![A-Z0-9])", re.I)
    return bool(pat.search(str(body or "")))


def _drop_unstated_zero_fields(data, body):
    """Remove zero placeholders for fields not explicitly reported in the source."""
    if not isinstance(data, dict):
        return data
    for kind in ("prs", "uts"):
        for station, fields in list((data.get(kind) or {}).items()):
            if not isinstance(fields, dict):
                continue
            for fld, value in list(fields.items()):
                try:
                    is_zero = float(value) == 0.0
                except (TypeError, ValueError):
                    is_zero = False
                if is_zero and not _zero_is_explicit(body, fld):
                    fields.pop(fld, None)
                    print(f"ℹ️ {kind.upper()} {station} {fld}: missing value kept blank (zero was not stated)")
            if not fields:
                data[kind].pop(station, None)
    return data


def _prepare_gemini(data, body, hint):
    """Normalize Gemini's interpretation without letting the regex parser overrule it."""
    d = data if isinstance(data, dict) else _empty_data()
    d = {
        "prs": d.get("prs") if isinstance(d.get("prs"), dict) else {},
        "uts": d.get("uts") if isinstance(d.get("uts"), dict) else {},
        "osop": d.get("osop") if isinstance(d.get("osop"), list) else [],
        "goods": d.get("goods") if isinstance(d.get("goods"), list) else [],
        "unmapped": d.get("unmapped") if isinstance(d.get("unmapped"), list) else [],
    }
    d = apply_post_processing(d, body, hint, autoclassify=False)
    d = _drop_unstated_zero_fields(d, body)
    # Merge only clearly identical goods placements; never fill missing Gemini fields
    # from a regex interpretation.
    d["goods"] = _merge_goods(d.get("goods") or [])
    return d


def _prepare(data, body, hint):
    d = apply_post_processing(data or _empty_data(), body, hint)
    d = apply_fallback_fixes(d, body)
    return _drop_unstated_zero_fields(d, body)

def _field_count(d):
    n = 0
    for kind in ("prs", "uts"):
        for f in (d.get(kind) or {}).values():
            n += len(f)
    n += len(d.get("osop") or [])
    n += len(d.get("goods") or [])
    return n

def missing_stations(d, body):
    """Message me jo station line ke shuru me likhe hain par data me nahi aaye."""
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

def _refund_numbers(body):
    """Message ki refund-wali lines ke numbers (aur unka total) — Gemini ne galti se UPI/NET me jod diye ho to pakadne ke liye."""
    nums = []
    for line in str(body or "").splitlines():
        fields, _ = _line_fields(line.strip(), None)
        nums.extend(n for f, n in fields if f == "REF")
    if nums:
        nums.append(sum(nums))
    return nums

def reconcile(base, rx, body=None):
    """Gemini (base) aur rule-parser (rx) ko milao.
    - jo field ek me hai doosre me nahi → add
    - REF / UPI me jo bada (jod wala) hai wahi
    - baaki me value alag ho to rule-parser ki (label se seedha padhi hui) value"""
    for kind in ("prs", "uts"):
        for st, rfields in (rx.get(kind) or {}).items():
            if not rfields:
                continue
            bf = base[kind].setdefault(st, {})
            for k, rv in rfields.items():
                bv = bf.get(k)
                if bv is None:
                    bf[k] = rv
                elif abs(bv - rv) < 0.005:
                    continue
                elif k == "REF":
                    # Gemini ne UTS section ka refund PRS me jod diya ho to rule-parser ki value; warna jod wali badi value
                    uts_nums = _section_numbers(body).get(("uts", st), set()) if (kind == "prs" and body) else set()
                    if bv > rv and any(abs((bv - rv) - x) < 0.005 for x in uts_nums):
                        print(f"⚖️ PRS {st} REF: Gemini {bv} me UTS ka refund juda tha → {rv}")
                        bf[k] = rv
                    else:
                        bf[k] = max(bv, rv)
                elif k == "UPI" and bv > rv and not any(abs((bv - rv) - n) < 0.005 for n in _refund_numbers(body)):
                    # Gemini ko koi extra payment line mili jo rule-parser ne nahi padhi (refund ka jod nahi) → badi value
                    pass
                else:
                    print(f"⚖️ {kind.upper()} {st} {k}: Gemini {bv} vs label-parser {rv} → {rv}")
                    bf[k] = rv
    if not base.get("goods") and rx.get("goods"):
        base["goods"] = rx["goods"]
    if not base.get("osop") and rx.get("osop"):
        base["osop"] = rx["osop"]
    return base

def _fmtn(v):
    n = _clean_num(v)
    return str(n) if n is not None else str(v)

def _quality_issues(d, body=""):
    """Final data me jo cheez ghalat/adhoori lagti hai uski list (reply me dikhti hai, aur Gemini se review karwane ka karan banti hai)."""
    issues = []
    for kind in ("prs", "uts"):
        for st, f in (d.get(kind) or {}).items():
            if not isinstance(f, dict) or not f:
                continue
            if "PASS" in f and "TKT" not in f:
                issues.append(f"{st} {kind.upper()}: PASS {_fmtn(f['PASS'])} mila par TKT (tickets) nahi mila")
            elif "TKT" in f and "PASS" not in f:
                issues.append(f"{st} {kind.upper()}: TKT {_fmtn(f['TKT'])} mila par PASS (passengers) nahi mila")
            elif "TKT" in f and "PASS" in f and f["PASS"] < f["TKT"]:
                issues.append(f"{st} {kind.upper()}: PASS ({_fmtn(f['PASS'])}) TKT ({_fmtn(f['TKT'])}) se kam hai — check karein")
    for g in d.get("goods") or []:
        lab = f"IWOW {g.get('from_stn') or '?'}→{g.get('to_stn') or '?'} {g.get('wagons') if g.get('wagons') is not None else '?'}W"
        for key, nm in (("commodity", "commodity"), ("line", "line no"), ("placement_time", "placement time"), ("wagons", "wagons")):
            if g.get(key) in (None, ""):
                issues.append(f"{lab}: {nm} nahi mila")
    return issues

_IGNORE_LABEL_RE = re.compile(r'\b(DATE|DT|STN|STATION|UTS|PRS|PMS|JENNY|JTBS|MISC|INWARD|OUTWARD|SCANNED|BOOKING|'
                              r'PF|FROM|SS|SM|NO|SR|TIME|HRS?|LINE|LOAD|WEIGHT|FREIGHT)\b')

def _unplaced_lines(body, hint, d):
    """Station ke andar aisi 'label number' lines jo kisi field me nahi gayi (aur number data me bhi nahi aaya)."""
    have = _data_numbers(d)
    out = []
    try:
        for L, cur, section, fields in _walk_report(body, hint):
            if fields or not cur or section == "pms" or _is_goods_data_line(L):
                continue
            txt = _TIME_RE.sub(" ", _DATE_RE.sub(" ", L))
            for m in _KV_PAIR_RE.finditer(txt):
                label = _clean_label(m.group(1))
                num = _to_float(m.group(2))
                if num is None or len(label.replace(" ", "")) < 2 or _IGNORE_LABEL_RE.search(label):
                    continue
                if any(abs(num - h) < 0.005 for h in have):
                    continue
                out.append({"station": cur, "kind": section if section in ("prs", "uts") else "uts",
                            "label": label, "num": num, "line": L.strip()})
                break
    except Exception as e:
        print(f"⚠️ unplaced-lines check error: {e}")
    return out

def _unknown_label_notes(body, hint, d):
    return [f"{x['station']}: line '{x['line'][:40]}' samajh nahi aayi — sheet me nahi likhi"
            for x in _unplaced_lines(body, hint, d)]

def _infer_missing(d, body, hint):
    """Elimination: kisi station me TKT/PASS me se sirf ek missing ho aur ek hi anjaan label wali line bachi ho,
    to wo number wahi field hai (PASS >= TKT ka common-sense check ke saath)."""
    try:
        un = _unplaced_lines(body, hint, d)
        for kind in ("prs", "uts"):
            for st, f in (d.get(kind) or {}).items():
                if not isinstance(f, dict) or not f:
                    continue
                cand = [x for x in un if x["station"] == st and x["kind"] == kind]
                if len(cand) != 1:
                    continue
                n = cand[0]["num"]
                if "TKT" in f and "PASS" not in f and n >= f["TKT"]:
                    f["PASS"] = _clean_num(n)
                    print(f"🧩 {st} {kind.upper()}: '{cand[0]['line']}' → PASS (elimination)")
                elif "PASS" in f and "TKT" not in f and n <= f["PASS"]:
                    f["TKT"] = _clean_num(n)
                    print(f"🧩 {st} {kind.upper()}: '{cand[0]['line']}' → TKT (elimination)")
    except Exception as e:
        print(f"⚠️ elimination error: {e}")
    return d

def _unmapped_notes(items, d):
    """Gemini ne khud bataya ki ye number place nahi kar paya (jo data me aa chuka ya rupee-total hai wo chhod do)."""
    if not items:
        return []
    have = _data_numbers(d)
    sums = set()
    for kind in ("prs", "uts"):
        for f in (d.get(kind) or {}).values():
            sums.add(round(float(f.get("NET", 0)) + float(f.get("UPI", 0)), 2))
    out = []
    for it in items if isinstance(items, list) else [items]:
        s = str(it)
        nums = [_to_float(x) for x in re.findall(r'\d[\d,]*(?:\.\d+)?', _DATE_RE.sub(" ", s))]
        nums = [n for n in nums if n is not None]
        if nums and all(any(abs(n - h) < 0.005 for h in have) or round(n, 2) in sums for n in nums):
            continue
        out.append(f"Gemini ne ye place nahi kiya: {s[:80]}")
    return out

def _review_note(best, issues, miss, cov, unplaced=None, um=None):
    probs = list(issues)
    for x in (unplaced or []):
        probs.append(f"this line of the message was NOT used by anyone: \"{x['line'][:60]}\" (station {x['station']}) - decide what it means")
    for x in (um or []):
        probs.append(x)
    if miss:
        probs.append("station(s) with no data: " + ", ".join(miss))
    if cov < COVERAGE_MIN:
        probs.append(f"only {cov:.0%} of the big numbers in the message were used")
    prev = json.dumps({k: best.get(k) for k in ("prs", "uts", "osop", "goods")}, default=str)
    return ("\n\n[REVIEW - this block is NOT part of the message] An earlier reading of this message was:\n" + prev +
            "\nProblems found by the checker:\n- " + "\n- ".join(probs) +
            "\nRe-read the WHOLE message line by line. Understand every label by MEANING (typos, abbreviations, Hinglish and odd "
            "spellings are normal - e.g. Tick = tickets, Digi / D/cash = digital UPI collection). Fix every problem and return the "
            "COMPLETE corrected JSON (all stations, all goods). Anything you truly cannot place goes into \"unmapped\".")

def extract_block(body, sender="", ts="", use_gemini=True):
    """Rule-first extraction; call Gemini once only when deterministic checks find a real gap."""
    source_body = str(body or "")
    print(f"\n📩 Block | sender='{sender}' | ts='{ts}'\\n{source_body[:400]}")
    body = normalize_message(source_body)
    hint = guess_station_hint(body, sender)
    notes = []
    looks = _looks_like_data(body)
    best = None
    source = ""

    # 1) Cheap deterministic pass. This never makes a Gemini request.
    try:
        parsed = _parse_kv_fallback(body, hint)
        if parsed:
            best = _prepare(parsed, body, hint)
            best = _infer_missing(best, body, hint)
            source = "rule-parser"
    except Exception as e:
        notes.append(f"Rule parser error: {type(e).__name__}: {e}")
        print(f"⚠️ Rule parser error: {type(e).__name__}: {e}")

    if best is None:
        try:
            best = _prepare(None, body, hint)
            source = "local-fallback" if _has_content(best) else ""
        except Exception as e:
            notes.append(f"Local preparation error: {type(e).__name__}: {e}")

    if best is None:
        best = _empty_data()

    # 2) Decide whether AI is genuinely needed. Two-digit ticket/passenger counts
    # are checked through unplaced key/value labels, not the >=3-digit coverage test.
    issues = _quality_issues(best, body)
    miss = missing_stations(best, body)
    unplaced = _unplaced_lines(body, hint, best) if _has_content(best) else []
    cov = coverage(best, body) if _has_content(best) else (0.0 if looks else 1.0)
    has_unparsed_numbers = bool(unplaced)
    duplicate_pair_suspect = False
    for _kind in ("prs", "uts"):
        for _st, _fields in (best.get(_kind) or {}).items():
            if not isinstance(_fields, dict):
                continue
            if ("TKT" in _fields and "PASS" in _fields and
                abs(float(_fields["TKT"]) - float(_fields["PASS"])) < 0.005):
                # Ask Gemini only if the source contains more than one distinct count candidate.
                count_nums = [x for x in _big_numbers(body) if x < 10000]
                if len(set(count_nums)) > 1:
                    duplicate_pair_suspect = True
            if ("NET" in _fields and "UPI" in _fields and
                abs(float(_fields["NET"]) - float(_fields["UPI"])) < 0.005):
                money_nums = [x for x in _big_numbers(body) if x >= 1000]
                if len(set(money_nums)) > 1:
                    duplicate_pair_suspect = True
    should_use_gemini = bool(use_gemini and looks and (not _has_content(best) or issues or miss or has_unparsed_numbers or cov < COVERAGE_MIN or duplicate_pair_suspect))

    # 3) One independent Gemini read of the ORIGINAL WhatsApp message, only on demand.
    raw = None
    if should_use_gemini:
        gaps = []
        if issues: gaps.append("validation issues=" + "; ".join(issues[:8]))
        if miss: gaps.append("missing stations=" + ", ".join(miss))
        if unplaced: gaps.append("unmapped label-number lines=" + json.dumps(unplaced[:15], ensure_ascii=False))
        if cov < COVERAGE_MIN: gaps.append(f"numeric coverage={cov:.2f}")
        if duplicate_pair_suspect: gaps.append("suspicious duplicate assignment in TKT/PASS or NET/UPI; independently determine each field from original wording")
        review = ("\\n\\nPARSER QUALITY ALERT: Re-read the COMPLETE ORIGINAL MESSAGE independently. "
                  "Do not assume the parser result is correct. Interpret every label by meaning, including abbreviations, "
                  "misspellings and paired values such as MR=15/30160 or PLATFORM TKT 40=400. "
                  "Return the COMPLETE structured result for every station and section. " + " | ".join(gaps))
        try:
            raw, err = call_gemini(source_body, sender, ts, hint, GEMINI_THINK_FAST, review=review)
            if err:
                notes.append(f"Gemini fallback: {err}")
            if isinstance(raw, dict):
                candidate = _prepare_gemini(raw, body, hint)
                if _has_content(candidate):
                    # Gemini has independently re-read the ORIGINAL message.
                    # Prefer its interpretation on conflicts; use deterministic parsing
                    # only to fill fields Gemini genuinely omitted (never overwrite AI values).
                    if _has_content(best):
                        for kind in ("prs", "uts"):
                            for st, fields in (best.get(kind) or {}).items():
                                target = candidate[kind].setdefault(st, {})
                                for field, value in fields.items():
                                    if field not in target:
                                        target[field] = value
                        if not candidate.get("osop") and best.get("osop"):
                            candidate["osop"] = best["osop"]
                        if not candidate.get("goods") and best.get("goods"):
                            candidate["goods"] = best["goods"]
                    best = candidate
                    source = "gemini-fallback"
                else:
                    notes.append("Gemini fallback returned no usable station data")
        except Exception as e:
            notes.append(f"Gemini fallback error: {type(e).__name__}: {e}")
            print(f"⚠️ Gemini fallback error: {type(e).__name__}: {e}")

    # 4) Final diagnostics. Never silently invent missing values.
    issues = _quality_issues(best, body)
    miss = missing_stations(best, body)
    if miss and looks:
        notes.append(f"{', '.join(miss)}: message me station/entry mila par output me nahi aaya — source check karein")
    notes.extend(f"⚠️ {x}" for x in issues)
    if _has_content(best):
        if isinstance(raw, dict) and raw.get("unmapped"):
            notes.extend(f"⚠️ {x}" for x in _unmapped_notes(raw.get("unmapped"), best))
        notes.extend(f"⚠️ {x}" for x in _unknown_label_notes(body, hint, best))
    best_cov = coverage(best, body) if _has_content(best) else 0.0
    print(f"🧠 Extraction engine: {source or 'none'} (Gemini called={should_use_gemini})")
    print(f"✅ Final ({source or 'none'}, coverage {best_cov:.2f}, fields {_field_count(best)}):",
          json.dumps(best, ensure_ascii=False, default=str))
    return best, list(dict.fromkeys(notes))

@contextlib.contextmanager
def _process_lock(timeout=120, label=""):
    """In-process writer lock with heartbeat; lease expiry must never allow parallel writers."""
    holder = PROCESS_LOCK.info()
    if holder:
        print(f"⏳ Sheet lock '{holder['label']}' ke paas hai ({holder['held_for']:.0f}s) — baari ka intezaar")
    token = PROCESS_LOCK.acquire(LEASE_SECS, timeout, label or threading.current_thread().name)
    if token is None:
        raise TimeoutError(f"In-process Sheet lock {timeout}s me nahi mila; write roka gaya")
    stop_heartbeat = threading.Event()
    def heartbeat():
        interval = max(1.0, min(20.0, LEASE_SECS / 3.0))
        while not stop_heartbeat.wait(interval):
            PROCESS_LOCK.renew(token, LEASE_SECS)
    pulse = threading.Thread(target=heartbeat, name="sheet-lock-heartbeat", daemon=True)
    pulse.start()
    try:
        yield token
    finally:
        stop_heartbeat.set()
        pulse.join(timeout=2)
        PROCESS_LOCK.release(token)

def _extract_text(text):
    """Phase 1 (Gemini + parsers, sheet ko haath nahi lagata). {"early": msg} ya {"agg":..., "notes":[...]}"""
    blocks = [b for b in split_chat_messages(text) if re.search(r'\d', b["body"])]
    print(f"📦 {len(blocks)} message block(s) mile")
    if not blocks:
        return {"early": "⚠️ Message me koi data (number) nahi mila."}
    def work(b):
        try:
            try:
                # Explicitly enable selective Gemini fallback for every normal block.
                result = run_with_deadline("extract", extract_block, (b["body"], b["sender"], b["ts"], True), EXTRACT_TIMEOUT)
                try:
                    d, n = result
                    print(f"🔎 Block extraction complete: content={_has_content(d)} stations={list((d.get('prs') or {}).keys()) + list((d.get('uts') or {}).keys())} notes={len(n or [])}")
                except Exception:
                    print("⚠️ Block extraction returned an unexpected result shape")
                return result
            except TimeoutError:
                print("⏱️ Parsing time se zyada laga — Gemini chhod kar rule-parser se kar rahe hain")
                data, notes = extract_block(b["body"], b["sender"], b["ts"], False)
                return data, list(notes) + ["Gemini bahut der laga raha tha — rule-parser use hua"]
        except Exception as e:
            print(f"❌ Block error: {e}")
            return _empty_data(), [f"Block error: {e}"]
    if len(blocks) == 1:
        results = [work(blocks[0])]
    else:
        with ThreadPoolExecutor(max_workers=min(GEMINI_PARALLEL, len(blocks))) as ex:
            results = list(ex.map(work, blocks))
    agg = _empty_data()
    notes = []
    for data, n in results:
        print(f"🔗 Merging extracted block: content={_has_content(data)} prs={list((data.get('prs') or {}).keys())} uts={list((data.get('uts') or {}).keys())}")
        merge_data(agg, data)
        notes.extend(n)
    print(f"📦 Extraction aggregate: prs={list(agg['prs'].keys())} uts={list(agg['uts'].keys())} osop={len(agg['osop'])} goods={len(agg['goods'])}")
    if not _has_content(agg):
        msg = "⚠️ Data samajh nahi aaya. Message check karke dobara bhejiye."
        if notes:
            msg += "\n" + "\n".join(f"ℹ️ {n}" for n in dict.fromkeys(notes))
        return {"early": msg}
    return {"agg": agg, "notes": notes}

def _write_extracted(ex):
    """Phase 2: sheets me likho (lock ke andar, ek-ek karke, har kaam par hard deadline). Summary text lautata hai."""
    if ex.get("early"):
        return ex["early"]
    agg, notes = ex["agg"], ex["notes"]
    lines = []
    all_ok = True
    try:
        lock_context = _process_lock(PROCESS_LOCK_TIMEOUT, "sheet-write")
        with lock_context as token:
            if token is None:
                return "❌ Sheet lock nahi mila; koi data write nahi kiya. Message retry karein."
            for fn, payload, name in ((update_google_sheet, agg if (agg["prs"] or agg["uts"]) else None, "UTS/PRS"),
                                      (update_osop_sheet, agg["osop"], "OSOP"),
                                      (update_iwow_sheet, agg["goods"], "IWOW")):
                if not payload:
                    continue
                if token is not None:
                    PROCESS_LOCK.renew(token, LEASE_SECS)
                t0 = time.time()
                try:
                    # Do not put sheet writes in run_with_deadline: Python cannot
                    # kill a blocked worker thread. An abandoned thread would keep
                    # the OS file lock and make later messages wait/timeout.
                    # Execute synchronously under both locks; gs_retry has bounded
                    # HTTP timeouts and handles transient DNS/network/API failures.
                    op_check_cancel()
                    print(f"🚀 Starting {name} sheet write; payload_type={type(payload).__name__}; stations={list((payload or {}).keys()) if isinstance(payload, dict) else len(payload or [])}")
                    ok, rep = fn(payload)
                    print(f"📋 {name} sheet writer returned ok={ok}; report={rep}")
                    lines.extend(rep or [])
                    if not ok:
                        all_ok = False
                        if not any("❌" in str(x) for x in (rep or [])):
                            lines.append(f"❌ {name}: sheet update returned failure; message remains retryable")
                    print(f"⏱️ {name} sheet update {time.time() - t0:.1f}s")
                except Exception as e:
                    all_ok = False
                    print(f"❌ {name} write crashed: {type(e).__name__}: {e}")
                    reset_caches()
                    lines.append(f"❌ {name} update fail: {type(e).__name__}: {e}")
    except TimeoutError as e:
        print(f"❌ Sheet lock acquisition failed: {e}")
        return f"❌ {e}. Message dobara bhejein; data write nahi hua."
    lines.extend(f"ℹ️ {n}" for n in dict.fromkeys(notes))
    result = "\n".join(lines) if lines else "⚠️ Kuch update nahi hua."
    if not all_ok and "❌" not in result:
        result = "❌ Ek ya zyada sheet updates fail hue; message ID complete mark nahi hui.\n" + result
    return result

def process_incoming(text):
    return _write_extracted(_extract_text(text))

# ==============================================
# WHATSAPP + WEBHOOK
# ==============================================
def _chunk_text(text, limit=3800):
    text = str(text or "")
    if len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for ln in text.split("\n"):
        if len(cur) + len(ln) + 1 > limit and cur:
            chunks.append(cur)
            cur = ""
        cur += (ln[:limit] + "\n")
    if cur.strip():
        chunks.append(cur.rstrip("\n"))
    return chunks

_REPLY_LOCK = threading.Lock()
_LAST_REPLY = {}

def _wa_error_code(r):
    try:
        return int((r.json().get("error") or {}).get("code") or 0)
    except Exception:
        return 0

def send_whatsapp(to, text, phone_id=None):
    """
    Reply hamesha usi phone_number_id se bhejo jis par message aaya tha
    (webhook payload: value.metadata.phone_number_id). Env ki PHONE_NUMBER_ID sirf fallback hai.
    Replies ek-ek karke thode gap se jaate hain; Meta ka "pair rate limit" (131056/130429) aaye to dobara try.
    """
    pid = str(phone_id or PHONE_NUMBER_ID or "").strip()
    if not (SEND_REPLY and WHATSAPP_TOKEN and pid and to):
        print(f"ℹ️ Reply skip: SEND_REPLY={SEND_REPLY} token={bool(WHATSAPP_TOKEN)} phone_id={pid or 'missing'} to={bool(to)}")
        return False
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{pid}/messages"
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}", "Content-Type": "application/json"}
    ok_all = True
    with _REPLY_LOCK:
        for chunk in _chunk_text(text):
            wait = _LAST_REPLY.get(to, 0) + REPLY_GAP - time.time()
            if wait > 0:
                time.sleep(wait)
            payload = {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": chunk}}
            sent = False
            for attempt in range(3):
                try:
                    r = requests.post(url, headers=headers, json=payload, timeout=30)
                except Exception as e:
                    print(f"❌ WhatsApp reply exception: {e}")
                    time.sleep(2)
                    continue
                _LAST_REPLY[to] = time.time()
                if r.status_code < 300:
                    sent = True
                    break
                code = _wa_error_code(r)
                print(f"❌ WhatsApp reply error {r.status_code} (phone_id={pid}): {r.text[:300]}")
                if code in (131056, 130429, 131048) and attempt < 2:
                    print("ℹ️ WhatsApp rate limit — 7 sec baad dobara bhej rahe hain")
                    time.sleep(7)
                    continue
                if r.status_code == 400 and "does not exist" in r.text:
                    print("💡 Hint: PHONE_NUMBER_ID galat hai ya token us number ka access nahi rakhta. "
                          "Meta → WhatsApp → API Setup me 'Phone number ID' copy karein (WABA ID nahi), "
                          "aur token me whatsapp_business_messaging permission honi chahiye.")
                if r.status_code == 400 and ("Authorization Error" in r.text or code == 100):
                    print("💡 Hint: Meta 'Authorization Error' — WHATSAPP_TOKEN is phone number (ID {}) ke liye authorized nahi hai. "
                          "Token usi app/WhatsApp Business Account ka hona chahiye jiska ye number hai: System User token banayein, "
                          "WhatsApp account asset assign karein, permissions whatsapp_business_messaging + whatsapp_business_management dein.".format(pid))
                if r.status_code in (401, 403):
                    print("💡 Hint: WHATSAPP_TOKEN expire/invalid hai — permanent System User token use karein.")
                break
            if not sent:
                ok_all = False
                break
    return ok_all

def _message_text(m):
    """WhatsApp message se text nikalo: text, ya image/document/video ka caption, button/list reply."""
    t = m.get("type")
    if t == "text":
        return ((m.get("text") or {}).get("body") or "").strip()
    if t in ("image", "document", "video", "audio"):
        return ((m.get(t) or {}).get("caption") or "").strip()
    if t == "button":
        return ((m.get("button") or {}).get("text") or "").strip()
    if t == "interactive":
        ir = m.get("interactive") or {}
        rep_ = ir.get("button_reply") or ir.get("list_reply") or {}
        return (rep_.get("title") or "").strip()
    return ""

def _remember(text, summary, secs, reply_to=None):
    try:
        RECENT_LOG.append({"time_ist": ist_now().strftime("%d/%m %H:%M:%S"), "secs": round(secs, 1),
                           "from": str(reply_to or "")[-4:], "text": str(text)[:300], "result": str(summary)[:600]})
    except Exception:
        pass

def handle_message(text, reply_to=None, phone_id=None, msg_id=None):
    t0 = time.time()
    try:
        summary = process_incoming(text)
    except BaseException as e:
        print(f"❌ process_incoming error: {e}")
        summary = f"❌ Processing me error aaya: {e}"
    _remember(text, summary, time.time() - t0, reply_to)
    print("📝 Summary:\n" + summary)
    _finish_message_id(msg_id, _processing_succeeded(summary))
    if reply_to:
        send_whatsapp(reply_to, summary, phone_id)
    return summary

MESSAGE_EXECUTOR = ThreadPoolExecutor(max_workers=max(1, MSG_WORKERS), thread_name_prefix="msg")
_BATCH = {}
_BATCH_LOCK = threading.Lock()

def _safe_extract(text):
    try:
        return _extract_text(text)
    except BaseException as e:
        print(f"❌ extract error: {e}")
        return {"early": f"❌ Processing me error aaya: {e}"}

def _label_for(ex, text):
    names = []
    agg = ex.get("agg")
    if agg:
        names += list(agg["prs"].keys()) + list(agg["uts"].keys())
        names += [str(g.get("to_stn") or "") for g in agg["goods"]]
        names += [str(o.get("station") or "") for o in agg["osop"]]
    names = [n for n in dict.fromkeys(names) if n]
    if names:
        return ", ".join(names[:6])
    first = next((ln.strip() for ln in str(text).splitlines() if ln.strip()), "")
    return first[:30]

def handle_batch(texts, reply_to=None, phone_id=None, message_ids=None):
    """Ek saath aaye kai messages: pehle sabka Gemini/parsing saath-saath, phir sheet me ek-ek karke (order me), ek combined reply."""
    try:
        pairs = [(t.strip(), mid) for t, mid in zip(texts, message_ids or [None] * len(texts)) if t and t.strip()]
        ids_by_text = {}
        for t, mid in pairs:
            ids_by_text.setdefault(t, []).append(mid)
        uniq = list(ids_by_text)
        if not uniq:
            return ""
        if len(uniq) == 1:
            mids = ids_by_text[uniq[0]]
            result = handle_message(uniq[0], reply_to, phone_id, mids[0] if mids else None)
            for mid in mids[1:]:
                _finish_message_id(mid, _processing_succeeded(result))
            return result
        t0 = time.time()
        print(f"📨 Batch: {len(uniq)} messages ek saath")
        with ThreadPoolExecutor(max_workers=min(GEMINI_PARALLEL, len(uniq))) as pool:
            extracted = list(pool.map(_safe_extract, uniq))
        parts = [f"📨 {len(uniq)} messages process hue"]
        for i, (text, ex) in enumerate(zip(uniq, extracted), 1):
            t1 = time.time()
            try:
                summary = _write_extracted(ex)
            except BaseException as e:
                print(f"❌ write error: {e}")
                reset_caches()
                summary = f"❌ Sheet update me error aaya: {e}"
            _remember(text, summary, time.time() - t1, reply_to)
            for mid in ids_by_text.get(text, []):
                _finish_message_id(mid, _processing_succeeded(summary))
            parts.append(f"━━ {i}) {_label_for(ex, text)}\n{summary}")
        reply = "\n\n".join(parts)
        print(f"📝 Batch summary ({time.time() - t0:.0f}s):\n" + reply)
        if reply_to:
            send_whatsapp(reply_to, reply, phone_id)
        return reply
    except BaseException as e:
        print(f"❌ handle_batch error: {e}")
        for mid in (message_ids or []):
            _finish_message_id(mid, False)
        return ""

def _batch_waiter(key):
    while True:
        time.sleep(0.4)
        now = time.time()
        with _BATCH_LOCK:
            b = _BATCH.get(key)
            if b is None:
                return
            if now - b["last"] >= BATCH_WINDOW or now - b["first"] >= BATCH_MAX_WAIT or len(b["texts"]) >= 60:
                _BATCH.pop(key, None)
                break
    try:
        MESSAGE_EXECUTOR.submit(handle_batch, b["texts"], key, b["pid"], b.get("ids", []))
    except Exception as e:
        print(f"❌ Batch queue submit fail: {e}")
        for mid in b.get("ids", []):
            _finish_message_id(mid, False)

def enqueue_message(text, reply_to, phone_id, msg_id=None):
    """Webhook se aaya message: bounded workers + (same sender ke) messages ka group."""
    if BATCH_WINDOW <= 0 or not reply_to:
        try:
            MESSAGE_EXECUTOR.submit(handle_message, text, reply_to, phone_id, msg_id)
        except Exception:
            _finish_message_id(msg_id, False)
            raise
        return
    now = time.time()
    with _BATCH_LOCK:
        b = _BATCH.get(reply_to)
        if b is None:
            _BATCH[reply_to] = {"texts": [text], "ids": [msg_id], "first": now, "last": now, "pid": phone_id}
            start = True
        else:
            b["texts"].append(text)
            b.setdefault("ids", []).append(msg_id)
            b["last"] = now
            start = False
    if start:
        threading.Thread(target=_batch_waiter, args=(reply_to,), daemon=True).start()

@app.route("/", methods=["GET"])
def home():
    return "Bot is running ✅", 200

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "time_ist": ist_now().strftime("%d/%m/%Y %H:%M")}), 200

@app.route("/recent", methods=["GET"])
def recent():
    """Pichle 40 messages ka natija (debug): /recent?token=<VERIFY_TOKEN>"""
    if not VERIFY_TOKEN or request.args.get("token") != VERIFY_TOKEN:
        return "Forbidden", 403
    return jsonify(list(RECENT_LOG)), 200

def _net_check(host):
    out = {"host": host}
    t0 = time.time()
    try:
        infos = socket.getaddrinfo(host, 443, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except Exception as e:
        out["dns"] = f"FAIL {type(e).__name__}: {e}"
        return out
    out["dns"] = f"ok {int((time.time() - t0) * 1000)}ms"
    for fam, label in ((socket.AF_INET, "ipv4"), (socket.AF_INET6, "ipv6")):
        addrs = [i[4] for i in infos if i[0] == fam]
        if not addrs:
            out[label] = "no address"
            continue
        t1 = time.time()
        try:
            so = socket.socket(fam, socket.SOCK_STREAM)
            so.settimeout(4)
            so.connect(addrs[0])
            so.close()
            out[label] = f"ok {int((time.time() - t1) * 1000)}ms"
        except Exception as e:
            out[label] = f"FAIL {type(e).__name__} after {int((time.time() - t1) * 1000)}ms"
    return out

def _diag_gemini():
    t0 = time.time()
    payload = {"contents": [{"parts": [{"text": "reply with one word: ok"}]}],
               "generationConfig": {"maxOutputTokens": 32, "temperature": 0}}
    if "2.5" in GEMINI_MODEL:
        payload["generationConfig"]["thinkingConfig"] = {"thinkingBudget": 0}
    r = _GEMINI_SESSION.post(f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
                             json=payload, headers={"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"},
                             timeout=(GEMINI_CONNECT_TIMEOUT, 25))
    return f"HTTP {r.status_code} in {time.time() - t0:.1f}s"

def _diag_sheet():
    t0 = time.time()
    sh = get_sheet()
    if not sh:
        return "FAIL: sheet connect nahi hui"
    v = sh.acell("A1").value
    return f"ok in {time.time() - t0:.1f}s (A1={str(v)[:20]!r})"

def _diag_payload(deep=False):
    hosts = ["generativelanguage.googleapis.com", "sheets.googleapis.com", "oauth2.googleapis.com", "graph.facebook.com"]
    with ThreadPoolExecutor(max_workers=len(hosts)) as ex:
        futs = [ex.submit(_net_check, h) for h in hosts]
        net = []
        for h, f in zip(hosts, futs):
            try:
                net.append(f.result(timeout=15))
            except Exception as e:
                net.append({"host": h, "error": f"{type(e).__name__}"})
    now = time.time()
    with _OPS_LOCK:
        ops = [{"name": v["name"], "age_s": round(now - v["start"], 1), "thread": v["tname"]} for v in _OPS.values()]
    try:
        backlog = MESSAGE_EXECUTOR._work_queue.qsize()
    except Exception:
        backlog = None
    out = {
        "time_ist": ist_now().strftime("%d/%m/%Y %H:%M:%S"),
        "network": net,
        "ops_in_flight": ops,
        "sheet_lock": PROCESS_LOCK.info(),
        "executor_backlog": backlog,
        "threads": threading.active_count(),
        "gemini_cooldown_s": round(_gemini_cooldown_remaining(), 1),
        "config": {"ipv4_only": os.environ.get("FORCE_IPV4", "1") != "0", "gemini_models": _gemini_models(),
                   "gemini_budget_s": GEMINI_TOTAL_BUDGET, "sheet_op_timeout_s": SHEET_OP_TIMEOUT,
                   "lease_s": LEASE_SECS, "batch_window_s": BATCH_WINDOW, "google_timeout_s": GOOGLE_TIMEOUT},
        "recent_failed": sum(1 for r in list(RECENT_LOG) if "❌" in str(r.get("result", ""))),
    }
    if deep:
        for key, fn, tmo in (("gemini_ping", _diag_gemini, 30), ("sheet_ping", _diag_sheet, 40)):
            try:
                out[key] = run_with_deadline(f"diag-{key}", fn, (), tmo)
            except BaseException as e:
                out[key] = f"FAIL {type(e).__name__}: {e}"
    return out

@app.route("/diag", methods=["GET"])
def diag():
    """Poori sehat ki report: /diag?token=<VERIFY_TOKEN>  (aur &deep=1 se Gemini + Sheet ka asli test)"""
    if not VERIFY_TOKEN or request.args.get("token") != VERIFY_TOKEN:
        return "Forbidden", 403
    return jsonify(_diag_payload(request.args.get("deep") == "1")), 200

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
                # Sahi phone_number_id yahin se milta hai
                incoming_pid = (value.get("metadata") or {}).get("phone_number_id") or ""
                if incoming_pid and PHONE_NUMBER_ID and incoming_pid != PHONE_NUMBER_ID:
                    print(f"⚠️ Env PHONE_NUMBER_ID ({PHONE_NUMBER_ID}) webhook ID ({incoming_pid}) se alag hai — webhook wali use hogi")
                for m in value.get("messages", []):
                    text = _message_text(m)
                    if not text:
                        print(f"ℹ️ Message type '{m.get('type')}' me text nahi — skip")
                        continue
                    if already_processed(m.get("id", "")):
                        continue
                    msg_id = m.get("id", "")
                    try:
                        enqueue_message(text, m.get("from"), incoming_pid or None, msg_id)
                    except Exception:
                        _finish_message_id(msg_id, False)
                        raise
    except Exception as e:
        print(f"❌ Webhook Error: {e}")
    return jsonify({"status": "ok"}), 200

def _startup_sheet_check():
    """Sheet connection check background me chalta hai — taaki Render/gunicorn start hote hi port khul jaye
    (Google Sheets slow / rate-limited ho tab bhi deploy timeout na ho)."""
    def _check():
        s = get_sheet()
        if s:
            print(f"✅ Google Sheet connected: tab '{s.title}'")
            smap = get_station_map(s)
            print(f"✅ NTSK in station map: {'NTSK' in smap}")
            if "NTSK" in smap:
                print(f"   → NTSK row = {smap['NTSK']['row']}")
    try:
        run_with_deadline("startup-sheet-check", _check, (), 60)
    except BaseException as e:
        print(f"⚠️ Startup sheet check failed: {type(e).__name__}: {e}")

def startup_check():
    print("========== STARTUP CHECK ==========")
    try:
        print(f"SHEET_NAME      : {SHEET_NAME}")
        print(f"GEMINI_API_KEY  : {bool(GEMINI_API_KEY)}  models={_gemini_models()} think={GEMINI_THINK_FAST}/{GEMINI_THINK_DEEP}")
        print(f"CREDENTIALS     : {bool(GOOGLE_CREDENTIALS_STR or GOOGLE_CREDENTIALS_B64)}")
        print(f"IWOW_GRACE_HOUR : {IWOW_GRACE_HOUR}:00 IST")
        print(f"WA REPLY        : {SEND_REPLY and bool(WHATSAPP_TOKEN)} (phone_id env={'set' if PHONE_NUMBER_ID else 'not set — webhook se auto lega'})")
        print(f"IST_NOW         : {ist_now().strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"NETWORK         : ipv4_only={os.environ.get('FORCE_IPV4', '1') != '0'} gemini_budget={GEMINI_TOTAL_BUDGET}s google_timeout={GOOGLE_TIMEOUT}s")
        print(f"BATCH           : window={BATCH_WINDOW}s workers={MSG_WORKERS} gemini_parallel={GEMINI_PARALLEL}")
        # pehle se process hue messages load karo (sleep ke baad dubara na likhe)
        _load_processed()
        print(f"PROCESSED_MSGS  : {len(PROCESSED_MSG_IDS)} IDs loaded (7 din tak yaad)")
    except Exception as e:
        print(f"⚠️ Startup info print failed: {e}")
    threading.Thread(target=_startup_sheet_check, daemon=True).start()
    threading.Thread(target=_watchdog, daemon=True, name="watchdog").start()
    print("===================================")

startup_check()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

# ===== END OF app.py (3532 lines) — agar ye line nahi dikhti to file adhoori copy hui hai =====

