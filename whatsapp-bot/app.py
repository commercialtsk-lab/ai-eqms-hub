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
try:
    import fcntl
except ImportError:
    fcntl = None
    import msvcrt
import random
_GEMINI_SESSION = requests.Session()
_GEMINI_SESSION.trust_env = False
_GEMINI_SESSION.headers.update({'Connection': 'close'})
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, time as dt_time
from gspread.utils import rowcol_to_a1
from google.oauth2.service_account import Credentials
from flask import Flask, request, jsonify
if os.environ.get('FORCE_IPV4', '1') != '0':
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
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY', '')
SHEET_NAME = os.environ.get('GOOGLE_SHEET_NAME', '') or os.environ.get('SHEET_NAME', 'Commercial Position TSK Div NEW')
VERIFY_TOKEN = os.environ.get('VERIFY_TOKEN', '') or os.environ.get('SECRET_TOKEN', '')
WHATSAPP_TOKEN = os.environ.get('META_TOKEN') or os.environ.get('WHATSAPP_TOKEN') or os.environ.get('BOT_TOKEN') or ''
PHONE_NUMBER_ID = (os.environ.get('PHONE_NUMBER_ID') or os.environ.get('WHATSAPP_PHONE_NUMBER_ID') or '').strip()
GOOGLE_CREDENTIALS_B64 = os.environ.get('GOOGLE_CREDENTIALS_B64', '')
GOOGLE_CREDENTIALS_STR = os.environ.get('GOOGLE_CREDENTIALS', '')
GEMINI_MODEL = os.environ.get('GEMINI_MODEL', 'gemini-2.5-flash')
GEMINI_REVIEW_MODEL = ''
GEMINI_THINK_FAST = int(os.environ.get('GEMINI_THINK_FAST', '1024'))
GEMINI_THINK_DEEP = int(os.environ.get('GEMINI_THINK_DEEP', '8192'))
GEMINI_MAX_OUT = int(os.environ.get('GEMINI_MAX_OUT', '32768'))
GEMINI_TIMEOUT = int(os.environ.get('GEMINI_TIMEOUT', '45'))
GEMINI_CONNECT_TIMEOUT = int(os.environ.get('GEMINI_CONNECT_TIMEOUT', '8'))
GEMINI_TOTAL_BUDGET = int(os.environ.get('GEMINI_TOTAL_BUDGET', '70'))
GEMINI_FALLBACK_MODELS = os.environ.get('GEMINI_FALLBACK_MODELS', 'gemini-2.5-flash-lite,gemini-2.0-flash')
GOOGLE_TIMEOUT = int(os.environ.get('GOOGLE_TIMEOUT', '30'))
PROCESS_LOCK_TIMEOUT = int(os.environ.get('PROCESS_LOCK_TIMEOUT', '120'))
LEASE_SECS = int(os.environ.get('LEASE_SECS', '100'))
SHEET_OP_TIMEOUT = int(os.environ.get('SHEET_OP_TIMEOUT', '75'))
EXTRACT_TIMEOUT = int(os.environ.get('EXTRACT_TIMEOUT', '150'))
STUCK_WARN_SECS = int(os.environ.get('STUCK_WARN_SECS', '40'))
WATCHDOG_INTERVAL = float(os.environ.get('WATCHDOG_INTERVAL', '15'))
RECENT_LOG = deque(maxlen=40)
BATCH_WINDOW = float(os.environ.get('BATCH_WINDOW_SECS', '3'))
BATCH_MAX_WAIT = float(os.environ.get('BATCH_MAX_WAIT_SECS', '15'))
MSG_WORKERS = int(os.environ.get('MSG_WORKERS', '3'))
GEMINI_MIN_INTERVAL = float(os.environ.get('GEMINI_MIN_INTERVAL', '0'))
GEMINI_ADAPT_INTERVAL = float(os.environ.get('GEMINI_ADAPT_INTERVAL', '6.5'))
REPLY_GAP = float(os.environ.get('REPLY_GAP_SECS', '2'))
GEMINI_PARALLEL = int(os.environ.get('GEMINI_PARALLEL', '4'))
COVERAGE_MIN = float(os.environ.get('COVERAGE_MIN', '0.55'))
SEND_REPLY = os.environ.get('SEND_REPLY', '0') != '0'
GRAPH_VERSION = os.environ.get('GRAPH_VERSION', 'v20.0')
SHEET_LOCK_FILE = '/tmp/sheet_update.lock'
OSOP_LOCK_FILE = '/tmp/osop_update.lock'
IWOW_LOCK_FILE = '/tmp/iwow_update.lock'
IWOW_GRACE_HOUR = int(os.environ.get('IWOW_GRACE_HOUR', '2'))
IWOW_CORE_COLS = (2, 5, 6, 11, 12)
IWOW_REMARK_COL = 24
IWOW_ZERO_COL = 7
IWOW_DATE_FMT = '%d-%m-%y'

class LeaseLock:

    def __init__(self):
        self._cv = threading.Condition()
        self._owner = None
        self._expires = 0.0
        self.label = ''
        self.since = 0.0

    def info(self):
        with self._cv:
            if self._owner is None:
                return None
            now = time.time()
            return {'label': self.label, 'held_for': round(now - self.since, 1), 'lease_left': round(self._expires - now, 1)}

    def acquire(self, lease, wait, label=''):
        token = object()
        end = time.time() + wait
        with self._cv:
            while True:
                now = time.time()
                if self._owner is None or now >= self._expires:
                    if self._owner is not None:
                        print(f"⚠️ Purana lock ('{self.label}', {now - self.since:.0f}s se pakda hua) lease khatam hone par hata diya")
                    self._owner, self._expires, self.label, self.since = (token, now + lease, label, now)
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
STATION_ALIASES = {'DBRT': ['DBRT', 'DIBRUGARH TOWN'], 'DBRG': ['DBRG', 'DIBRUGARH', 'DIBRUGARH JN'], 'NTSK': ['NTSK', 'NEW TINSUKIA', 'NEW TINSUKIA JN', 'NEWTINSUKIA', 'NEW TINSUKIA JUNCTION'], 'TSK': ['TSK', 'TINSUKIA', 'TINSUKIA JN', 'TIN SUKIA', 'TINSUKIA TOWN'], 'MXN': ['MXN', 'MARIANI', 'MARIANI JN'], 'JTTN': ['JTTN', 'JORHAT TOWN', 'JORHAT'], 'SRTN': ['SRTN', 'SIBSAGAR TOWN', 'SIVASAGAR TOWN', 'SIBSAGAR', 'SIVASAGAR'], 'SLGR': ['SLGR', 'SIMALUGURI', 'SIMALUGURI JN'], 'GLGT': ['GLGT', 'GOLAGHAT'], 'MRHT': ['MRHT', 'MORANHAT', 'MORAN HAT'], 'NAM': ['NAM', 'NAMRUP'], 'NHK': ['NHK', 'NAHARKATIYA', 'NAHARKATIA'], 'FKG': ['FKG', 'FURKATING', 'FURKATING JN'], 'AGI': ['AGI', 'AMGURI', 'AMGURI JN', 'AMGURI JUNCTION'], 'DJG': ['DJG', 'DULIAJAN'], 'LEDO': ['LEDO'], 'MRG': ['MRG', 'MARGHERITA'], 'DBY': ['DBY', 'DIGBOI'], 'MJN': ['MJN', 'MAKUM', 'MAKUM JN'], 'TTB': ['TTB', 'TITABAR'], 'BOJ': ['BOJ', 'BHOJO'], 'BFD': ['BFD', 'BORHAT'], 'SPK': ['SPK', 'SAPEKHATI'], 'CHB': ['CHB', 'CHABUA'], 'SPTR': ['SPTR', 'SILAPATHAR'], 'DMC': ['DMC', 'DHEMAJI'], 'MZS': ['MZS', 'MURKONGSELEK', 'MURKONG SELEK'], 'NLP': ['NLP', 'NORTH LAKHIMPUR', 'N LAKHIMPUR', 'NORTHLAKHIMPUR'], 'LBI': ['LBI', 'LILABARI'], 'BGND': ['BGND', 'BAGINADI', 'BOGINADI'], 'LMY': ['LMY', 'LAIMEKURI'], 'SRPN': ['SRPN', 'SRIPANI'], 'SMCP': ['SMCP', 'SIMEN CHAPARI', 'SIMENCHAPARI'], 'TQM': ['TQM', 'TELAM'], 'GOM': ['GOM', 'GOGAMUKH'], 'BDLN': ['BDLN', 'BORDOLONI'], 'CKW': ['CKW', 'CHALKHOA'], 'LHL': ['LHL', 'LAHOAL'], 'DKM': ['DKM', 'DIKOM'], 'PNT': ['PNT', 'PANITOLA'], 'TII': ['TII', 'TINGRAI'], 'LXA': ['LXA', 'LAKSWA', 'LAKUA'], 'SFR': ['SFR', 'SAFRAI'], 'SLX': ['SLX', 'SELENG HAT', 'SELENGHAT'], 'NMT': ['NMT', 'NAMTIALI'], 'ROING': ['ROING'], 'TEZU': ['TEZU'], 'CGF': ['CGF', 'CHARIALI'], 'DMGN': ['DMGN', 'DHAMALGAON', 'DHAMALGAON JN'], 'TNGN': ['TNGN', 'TANGANI'], 'NSBG': ['NSBG', 'NEW SISIBORGAON', 'SISIBORGAON'], 'KOWN': ['KOWN', 'KHOWANG'], 'NCH': ['NCH', 'NAKACHARI'], 'CMA': ['CMA', 'CINNAMARA'], 'KXL': ['KXL', 'KAMARBANDHA ALI', 'KAMARBANDHAALI'], 'BBGN': ['BBGN', 'BARUA BAMUNGAON', 'BARUABAMUNGAON'], 'BLMR': ['BLMR', 'BHALUKMARA'], 'NMGY': ['NMGY', 'NUMALIGARH'], 'KRHT': ['KRHT', 'KHARAHAT'], 'CCIB': ['CCIB', 'CHANDI CHOWK', 'CHANDICHOWKI'], 'MRLB': ['MRLB', 'MAL BAZAR', 'MALBAZAR', 'MAL JUNCTION', 'MAL JN'], 'BLZ': ['BLZ', 'BADARPUR', 'BADARPUR JN'], 'FCGC': ['FCGC', 'FCI SIDING'], 'KNNN': ['KNNN', 'KANNN', 'KANUN']}
ALL_STATIONS = list(STATION_ALIASES.keys())
STATION_OFFICIAL = {'DBRT': 'Dibrugarh Town', 'DBRG': 'Dibrugarh', 'NTSK': 'New Tinsukia Jn', 'TSK': 'Tinsukia Jn', 'MXN': 'Mariani Jn', 'JTTN': 'Jorhat Town', 'SRTN': 'Sibsagar Town', 'SLGR': 'Simaluguri Jn', 'GLGT': 'Golaghat', 'MRHT': 'Moranhat', 'NAM': 'Namrup', 'NHK': 'Naharkatiya', 'FKG': 'Furkating Jn', 'AGI': 'Amguri', 'DJG': 'Duliajan', 'LEDO': 'Ledo', 'MRG': 'Margherita', 'DBY': 'Digboi', 'MJN': 'Makum Jn', 'TTB': 'Titabar', 'BOJ': 'Bhojo', 'BFD': 'Borhat', 'SPK': 'Sapekhati', 'CHB': 'Chabua', 'SPTR': 'Silapathar', 'DMC': 'Dhemaji', 'MZS': 'Murkongselek', 'NLP': 'North Lakhimpur', 'LBI': 'Lilabari', 'BGND': 'Baginadi', 'LMY': 'Laimekuri', 'SRPN': 'Sripani', 'SMCP': 'Simen Chapari', 'TQM': 'Telam', 'GOM': 'Gogamukh', 'BDLN': 'Bordoloni', 'CKW': 'Chalkhoa', 'LHL': 'Lahoal', 'DKM': 'Dikom', 'PNT': 'Panitola', 'TII': 'Tingrai', 'LXA': 'Lakua', 'SFR': 'Safrai', 'SLX': 'Seleng Hat', 'NMT': 'Namtiali', 'ROING': 'Roing', 'TEZU': 'Tezu', 'CGF': 'Chariali', 'DMGN': 'Dhamalgaon Jn', 'TNGN': 'Tangani', 'NSBG': 'New Sisiborgaon', 'KOWN': 'Khowang', 'NCH': 'Nakachari', 'CMA': 'Cinnamara', 'KXL': 'Kamarbandha Ali', 'BBGN': 'Barua Bamungaon', 'BLMR': 'Bhalukmara', 'NMGY': 'Numaligarh', 'KRHT': 'Kharahat', 'CCIB': 'CCIB', 'MRLB': 'Mal Bazar', 'BLZ': 'Badarpur Jn', 'FCGC': 'FCI Siding', 'KNNN': 'Kanun'}
PRS_COLS = {'TKT': 4, 'PASS': 5, 'C/TKT': 6, 'C/PASS': 7, 'REF': 8, 'NET': 9, 'VCH': 10, 'POS': 11, 'UPI': 12}
UTS_COLS_NU = {'PF': 14, 'TKT': 16, 'PASS': 17, 'NET': 18, 'MR': 19, 'MR AMT': 20, 'UPI': 21}
GROUP_A_STATIONS = ['CGF', 'DMGN', 'TNGN', 'NSBG', 'KOWN', 'NCH', 'CMA', 'KXL', 'BBGN', 'BLMR', 'NMGY', 'KRHT']
GROUP_A_COLS = {'TKT': 4, 'PASS': 5, 'NET': 9, 'UPI': 12}
GROUP_A_NAME_COLS, GROUP_A_ROWS, GROUP_A_LABEL = ((3, 2), (36, 47), 'C36:C47')
GROUP_B_STATIONS = ['LBI', 'BGND', 'LMY', 'SRPN', 'SMCP', 'TQM', 'GOM', 'BDLN', 'CKW', 'LHL', 'DKM', 'PNT', 'TII', 'LXA', 'SFR', 'SLX', 'NMT']
GROUP_B_COLS = {'PF': 14, 'TKT': 16, 'PASS': 17, 'NET': 18, 'MR': 19, 'MR AMT': 20, 'UPI': 21}
GROUP_B_NAME_COLS, GROUP_B_ROWS, GROUP_B_LABEL = ((13,), (31, 47), 'M31:M47')
C_COL_UTS_MAP = {'TKT': 4, 'PASS': 5, 'NET': 9, 'UPI': 12, 'PF': 8, 'MR': 19, 'MR AMT': 20}
SMALL_STATIONS = set(GROUP_A_STATIONS)
GROUP_A_SET = set(GROUP_A_STATIONS)
GROUP_B_SET = set(GROUP_B_STATIONS)
NEGATIVE_ALLOWED_FIELDS = {'NET'}
PRS_ONLY_FIELDS = {'C/TKT', 'C/PASS', 'VCH', 'POS', 'REF'}
UTS_ONLY_FIELDS = {'PF', 'MR', 'MR AMT'}
CONTAINER_WAGON_CODES = {'BLC', 'BFKN', 'BLL', 'BLH', 'BLCN', 'BLCA', 'BLLA', 'CFN', 'CONTR', 'CONT'}
FIELD_ALIASES = {'TICKET': 'TKT', 'TICKETS': 'TKT', 'TKTS': 'TKT', 'TCKT': 'TKT', 'PSG': 'PASS', 'PSGR': 'PASS', 'PASSENGER': 'PASS', 'PASSENGERS': 'PASS', 'CTKT': 'C/TKT', 'C TKT': 'C/TKT', 'CPASS': 'C/PASS', 'C PASS': 'C/PASS', 'MRAMT': 'MR AMT', 'MR_AMT': 'MR AMT', 'REFUND': 'REF', 'RFD': 'REF', 'ECASH': 'UPI', 'E CASH': 'UPI', 'UPI QR': 'UPI', 'QR': 'UPI', 'NET CASH': 'NET', 'CASH': 'NET', 'PLATFORM': 'PF', 'C/T': 'C/TKT', 'C/P': 'C/PASS', 'CT': 'C/TKT', 'CP': 'C/PASS', 'C/TK': 'C/TKT', 'C/PS': 'C/PASS', 'VOU': 'VCH', 'VOUCHER': 'VCH', 'VOUCHERS': 'VCH', 'AMT': 'NET', 'AMOUNT': 'NET', 'POS REF': 'REF', 'UPI REF': 'REF', 'QR REF': 'REF'}
KNOWN_FIELDS = set(PRS_COLS) | set(UTS_COLS_NU)

def abbreviate_commodity(comm):
    if not comm:
        return ''
    c = str(comm).upper().strip()
    c = re.sub('\\s+', ' ', c)
    if re.fullmatch('(FCI|PUB)/[RW]', c):
        return c
    if 'CONTAINER' in c or c in ('CONT', 'CNTR'):
        return 'CONTAINER'
    if 'NAPHTHA' in c or 'NAPTHA' in c:
        return 'NAPHTHA'
    has_fci = 'FCI' in c or 'FOOD CORPORATION' in c
    has_pub = 'PUB' in c or 'PUBLIC' in c
    has_rice = 'RICE' in c
    has_wheat = 'WHEAT' in c
    if has_rice and has_fci:
        return 'FCI/R'
    if has_wheat and has_fci:
        return 'FCI/W'
    if has_rice and has_pub:
        return 'PUB/R'
    if has_wheat and has_pub:
        return 'PUB/W'
    if has_rice:
        return 'RICE'
    if has_wheat:
        return 'WHEAT'
    if has_fci:
        return 'FCI'
    if has_pub:
        return 'PUB'
    return c
_REMARK_KW = re.compile('\\b(UNLOAD\\w*|RAIN\\w*|DELAY\\w*|DETAIN\\w*|STARTED|COMPLET\\w*|PENDING|LABOU?R|SHORTAGE|WAITING|STRIKE|BANDH|FLOOD\\w*|HEAVY|DUE TO|CLEARED|PROGRESS|TRUCKS?|HOLD\\w*)\\b', re.I)

def clean_remark(text):
    t = str(text or '').strip()
    if not t:
        return ''
    t = re.sub('[\\r\\n]+', '; ', t)
    t = re.sub('\\s+', ' ', t).lower().strip(' ;,.-:*')
    m = re.match('^due to (.+?),?\\s+(unloading .+?)(?:\\s+yet)?$', t)
    if m:
        t = f'{m.group(2)} due to {m.group(1)}'
    t = re.sub('\\s+yet$', '', t)
    return t[:120].strip(' ;,.')

def _commodity_with_party(commodity, party):
    c = abbreviate_commodity(commodity)
    if re.search('\\bFCI\\b', str(party or '').upper()):
        if c == 'WHEAT':
            return 'FCI/W'
        if c == 'RICE':
            return 'FCI/R'
    return c

def _is_container(commodity, wtype):
    tokens = set(re.split('[^A-Z0-9]+', str(wtype or '').upper()))
    return 'CONTAINER' in str(commodity or '').upper() or 'CONTAINER' in str(wtype or '').upper() or bool(tokens & CONTAINER_WAGON_CODES)

def iwow_free_time(wagons, commodity='', wtype=''):
    try:
        w = int(float(wagons)) if wagons not in (None, '') else 42
    except Exception:
        w = 42
    if w >= 46:
        return '11 HRS'
    c = str(commodity or '').upper()
    if 'NAPHTHA' in c or 'NAPTHA' in c:
        return '8 HRS'
    if _is_container(c, wtype):
        return '3 HRS'
    if w <= 20:
        return '5 HRS'
    if w <= 30:
        return '7 HRS'
    return '9 HRS'
SUFFIX_RE = re.compile('\\b(STATION|STN|JUNCTION|JN|RAILWAY|RLY)\\b')

def _norm_station(s):
    s = re.sub('[^A-Z0-9 ]', ' ', str(s).upper())
    s = re.sub('\\s+', ' ', s).strip()
    s = SUFFIX_RE.sub(' ', s)
    return re.sub('\\s+', ' ', s).strip()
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
    n = re.sub('[^A-Z0-9 ]', ' ', original)
    n = re.sub('\\s+', ' ', n).strip()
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
PROCESSED_MSG_IDS = {}
_PENDING_MSG_IDS = set()
_PROC_LOCK = threading.Lock()
_PROCESSED_MAX_AGE = 5 * 24 * 3600
_PROCESSED_LOADED = False
_PROCESSED_SHEET_TAB = 'BotMeta'
_PROCESSED_CELL = 'A1'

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
                gs_retry(ws.update, _PROCESSED_CELL, [['{}']])
                print(f"✅ '{_PROCESSED_SHEET_TAB}' tab banaya (processed message IDs ke liye)")
                return ws
            except Exception as e:
                print(f'⚠️ BotMeta tab nahi bana paya: {e}')
                return None
    except Exception as e:
        print(f'⚠️ meta ws error: {e}')
        return None

def _load_processed():
    global _PROCESSED_LOADED
    if _PROCESSED_LOADED:
        return
    try:
        ws = _get_meta_ws()
        if ws:
            raw = gs_retry(ws.acell, _PROCESSED_CELL).value or '{}'
            data = json.loads(raw) if raw.strip().startswith('{') else {}
            now = time.time()
            cleaned = {k: float(v) for k, v in data.items() if now - float(v) < _PROCESSED_MAX_AGE}
            with _PROC_LOCK:
                PROCESSED_MSG_IDS.clear()
                PROCESSED_MSG_IDS.update(cleaned)
            print(f'ℹ️ Sheet se {len(cleaned)} processed message IDs load hue')
        else:
            print('⚠️ BotMeta tab nahi mila — memory only mode')
    except Exception as e:
        print(f'⚠️ processed IDs load fail: {e}')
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
            print(f'💾 {len(cleaned)} processed IDs sheet me save hue')
    except Exception as e:
        print(f'⚠️ processed IDs save fail: {e}')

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
        print(f'↩️ Message ID {msg_id}: processing incomplete — ID save nahi hui; dobara process ho sakta hai')

def _processing_succeeded(summary):
    text = str(summary or '')
    if not text.strip() or '❌' in text or 'Data samajh nahi aaya' in text or ('Kuch update nahi hua' in text):
        return False
    return True
_OPS = {}
_OPS_LOCK = threading.Lock()
_OP_SEQ = [0]
_tls = threading.local()

class _Cancelled(Exception):
    pass

def op_check_cancel():
    ev = getattr(_tls, 'cancel', None)
    if ev is not None and ev.is_set():
        raise _Cancelled('deadline nikal chuki — likha nahi')

@contextlib.contextmanager
def track_op(name):
    with _OPS_LOCK:
        _OP_SEQ[0] += 1
        oid = _OP_SEQ[0]
        _OPS[oid] = {'name': name, 'ident': threading.get_ident(), 'tname': threading.current_thread().name, 'start': time.time(), 'warned': 0}
    try:
        yield
    finally:
        with _OPS_LOCK:
            _OPS.pop(oid, None)

def _thread_stack(ident):
    try:
        frame = sys._current_frames().get(ident)
        return ''.join(traceback.format_stack(frame)) if frame else '(thread khatam ho chuka)'
    except Exception as e:
        return f'(stack nahi mila: {e})'

def run_with_deadline(name, fn, args=(), timeout=60):
    box = {}
    cancel = threading.Event()

    def target():
        _tls.cancel = cancel
        try:
            with track_op(name):
                box['value'] = fn(*args)
        except BaseException as e:
            box['error'] = e
    t = threading.Thread(target=target, name=f'op-{name}', daemon=True)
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
        raise TimeoutError(f'{name} {timeout}s me poora nahi hua')
    if 'error' in box:
        raise box['error']
    return box.get('value')
_LAST_LOCK_WARN = [0.0]

def _watchdog():
    while True:
        time.sleep(WATCHDOG_INTERVAL)
        try:
            now = time.time()
            with _OPS_LOCK:
                ops = [(k, dict(v)) for k, v in _OPS.items()]
            for oid, o in ops:
                age = now - o['start']
                level = int(age // max(1, STUCK_WARN_SECS))
                if level >= 1 and level > o['warned']:
                    with _OPS_LOCK:
                        if oid in _OPS:
                            _OPS[oid]['warned'] = level
                    print(f"🚨 STUCK: '{o['name']}' {age:.0f}s se chal raha hai (thread {o['tname']}). Wo yahan ruka hai:\n{_thread_stack(o['ident'])}")
            holder = PROCESS_LOCK.info()
            if holder and holder['held_for'] > STUCK_WARN_SECS and (now - _LAST_LOCK_WARN[0] > 60):
                _LAST_LOCK_WARN[0] = now
                print(f"🚨 Sheet lock '{holder['label']}' {holder['held_for']:.0f}s se pakda hua hai (lease bacha {holder['lease_left']:.0f}s)")
        except Exception as e:
            print(f'⚠️ watchdog error: {e}')

@contextlib.contextmanager
def file_lock(path, timeout=3):
    f = open(path, 'a+b')
    locked = False
    try:
        if fcntl is None:
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b'\x00')
                f.flush()
        t0 = time.monotonic()
        while True:
            try:
                if fcntl is not None:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
                break
            except (OSError, BlockingIOError):
                if time.monotonic() - t0 >= timeout:
                    raise TimeoutError(f'File lock nahi mila: {path} ({timeout}s). Safe mode: write roka gaya.')
                time.sleep(0.1)
        yield
    finally:
        try:
            if locked:
                if fcntl is not None:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                else:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            f.close()

def _fix_newlines_inside_strings(s: str) -> str:
    out, in_str, esc = ([], False, False)
    for ch in s:
        if esc:
            out.append(ch)
            esc = False
        elif ch == '\\':
            out.append(ch)
            esc = True
        elif ch == '"':
            out.append(ch)
            in_str = not in_str
        elif ch == '\n' and in_str:
            out.append('\\n')
        else:
            out.append(ch)
    return ''.join(out)

def load_credentials_dict():
    errors = []
    if GOOGLE_CREDENTIALS_B64:
        try:
            s = GOOGLE_CREDENTIALS_B64.strip().strip('\'"')
            s = re.sub('\\s+', '', s)
            s += '=' * (-len(s) % 4)
            try:
                d = json.loads(base64.b64decode(s).decode('utf-8'))
            except Exception:
                d = json.loads(base64.urlsafe_b64decode(s).decode('utf-8'))
            if 'private_key' in d:
                d['private_key'] = d['private_key'].replace('\\n', '\n')
            return d
        except Exception as e:
            errors.append(f'B64 failed: {e}')
    raw = (GOOGLE_CREDENTIALS_STR or '').strip()
    if raw:
        candidates = [raw]
        if len(raw) > 1 and raw[0] in '\'"' and (raw[-1] == raw[0]):
            candidates.append(raw[1:-1])
        for cand in candidates:
            for fixed in (cand, _fix_newlines_inside_strings(cand)):
                try:
                    d = json.loads(fixed)
                    if 'private_key' in d:
                        d['private_key'] = d['private_key'].replace('\\n', '\n')
                    return d
                except json.JSONDecodeError:
                    pass
        errors.append('RAW JSON failed')
    print(f"❌ Credentials load failed: {(' | '.join(errors) if errors else 'No credentials found')}")
    return None
_GC = None
_GC_TIME = 0.0
_GC_LOCK = threading.RLock()
_CREDS = None
if _GRequest is not None:

    class _TimedRequest(_GRequest):

        def __call__(self, url, method='GET', body=None, headers=None, timeout=None, **kwargs):
            return super().__call__(url, method=method, body=body, headers=headers, timeout=(8, 20), **kwargs)

def _ensure_token_fresh():
    creds = _CREDS
    if creds is None or _GRequest is None:
        return
    try:
        exp = getattr(creds, 'expiry', None)
        need = not getattr(creds, 'valid', False) or exp is None or exp - datetime.utcnow() < timedelta(minutes=5)
        if need:
            t0 = time.time()
            creds.refresh(_TimedRequest())
            print(f'🔑 Google token refresh hua ({time.time() - t0:.1f}s)')
    except Exception as e:
        print(f'⚠️ Google token refresh fail: {e}')

def _get_gc(force=False):
    global _GC, _GC_TIME
    with _GC_LOCK:
        if not force and _GC is not None and (time.time() - _GC_TIME < 2700):
            return _GC
        creds_dict = load_credentials_dict()
        if not creds_dict:
            return None
        scopes = ['https://www.googleapis.com/auth/spreadsheets', 'https://www.googleapis.com/auth/drive']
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
            sess = getattr(_GC, 'session', None) or getattr(getattr(_GC, 'http_client', None), 'session', None)
            if sess is not None:
                sess.headers['Connection'] = 'close'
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
            code = getattr(getattr(e, 'response', None), 'status_code', 0)
            if code in (429, 500, 502, 503, 504):
                time.sleep(min(2 ** attempt, 20) + random.random())
                continue
            raise
        except getattr(gspread.exceptions, 'GSpreadException', ()):
            raise
        except (TypeError, ValueError, KeyError, AttributeError, IndexError):
            raise
        except Exception as e:
            last = e
            print(f'⚠️ Sheets call transient error ({type(e).__name__}): {e} — retry {attempt + 1}/3')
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
            _SH, _SH_TIME = (sh, time.time())
            _WS_CACHE.clear()
            return sh
    except Exception as e:
        print(f'❌ Google Sheet Connection Error: {e}')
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
        return get_ws(sh, 'UTS&PRS')
    except gspread.WorksheetNotFound:
        print("⚠️ 'UTS&PRS' tab nahi mili → sheet1 use kar rahe hain")
        return sh.sheet1
    except Exception as e:
        print(f'❌ Worksheet error: {e}')
        reset_caches()
        return None

def get_station_map(sheet, all_values=None):
    m = {}
    if all_values is None:
        try:
            all_values = gs_retry(sheet.get_all_values)
        except Exception as e:
            print(f'❌ Error reading sheet: {e}')
            return m

    def add(val, row, col):
        raw = str(val).upper().strip()
        if not raw or raw in ('STN', 'S/N', 'TOTAL', 'LINK'):
            return
        info = {'row': row, 'nameCol': col}
        m.setdefault(raw, info)
        code = resolve_station(raw, quiet=True)
        if code:
            m.setdefault(code, info)
    for i in range(2, min(60, len(all_values))):
        add(all_values[i][1] if len(all_values[i]) > 1 else '', i + 1, 'B')
    for i in range(29, min(55, len(all_values))):
        add(all_values[i][2] if len(all_values[i]) > 2 else '', i + 1, 'C')
    print(f"✅ Station map ready: {len(m)} keys → NTSK present: {'NTSK' in m}")
    return m

def ist_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo('Asia/Kolkata')).replace(tzinfo=None)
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
    s = re.sub('(?<=\\d)(st|nd|rd|th)\\b', '', s, flags=re.I)
    formats = ('%d/%m/%Y', '%d-%m-%Y', '%d.%m.%Y', '%d/%m/%y', '%d-%m-%y', '%d.%m.%y', '%Y-%m-%d', '%Y/%m/%d', '%d %b %Y', '%d %B %Y', '%d %b %y', '%d %B %y', '%d %m %Y', '%d %m %y', '%d-%b-%Y', '%d-%b-%y', '%d/%b/%Y', '%d-%B-%Y')
    for fmt in formats:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    year = ist_now().year
    for fmt in ('%d/%m', '%d-%m', '%d.%m', '%d %b', '%d %B'):
        try:
            return datetime.strptime(f'{s} {year}', fmt + ' %Y').date()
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
    m_ap = re.search('(?<![A-Z])([AP])\\.?M\\b\\.?', s)
    if m_ap:
        ampm = m_ap.group(1) + 'M'
    s = re.sub('(?<![A-Z])[AP]\\.?M\\b\\.?', '', s)
    s = re.sub('\\b(HRS|HR|HOURS|HOUR)\\b', '', s).strip()
    s = re.sub('[/\\.\\-]', ':', s).replace(' ', '')
    s = re.sub(':+', ':', s)
    hh = mm = None
    m = re.fullmatch('(\\d{1,2}):(\\d{1,2})(?::\\d{1,2})?', s)
    if m:
        hh, mm = (int(m.group(1)), int(m.group(2)))
    else:
        m = re.fullmatch('(\\d{3,4})', s)
        if m:
            v = m.group(1).zfill(4)
            hh, mm = (int(v[:2]), int(v[2:]))
        else:
            m = re.search('(\\d{1,2}):(\\d{1,2})', s)
            if m:
                hh, mm = (int(m.group(1)), int(m.group(2)))
    if hh is None:
        return None
    if ampm == 'PM' and hh < 12:
        hh += 12
    if ampm == 'AM' and hh == 12:
        hh = 0
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return dt_time(hh, mm)
    return None

def _to_float(s):
    try:
        return float(str(s).replace(',', '').strip())
    except Exception:
        return None

def _clean_num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        s = str(v).strip().replace(',', '').replace('₹', '')
        s = re.sub('(?i)\\brs\\.?', '', s)
        m = re.search('-?\\d+(?:\\.\\d+)?', s)
        if not m:
            return None
        f = float(m.group())
    if f != f:
        return None
    return int(f) if f.is_integer() else round(f, 2)
_ALIAS_LIST = sorted(((re.sub('[^A-Z0-9]+', ' ', a.upper()).strip(), code) for code, als in STATION_ALIASES.items() for a in als), key=lambda x: -len(x[0]))

def _find_stations_in_text(msg):
    up = ' ' + re.sub('[^A-Z0-9]+', ' ', str(msg or '').upper()) + ' '
    found = set()
    for alias, code in _ALIAS_LIST:
        a = f' {alias} '
        if a in up:
            found.add(code)
            up = up.replace(a, ' ')
    return found
_LEAD_PREFIX_RE = re.compile('^(?:(?:EARNINGS?|REVENUE|REPORT|DATA|UTS|PRS|PMS|STN|STATION|OF|FROM|FOR)\\s+)*')

def _leading_station(line):
    up = re.sub('[^A-Z0-9]+', ' ', str(line or '').upper()).strip()
    up = _LEAD_PREFIX_RE.sub('', up).strip()
    if not up:
        return None
    for alias, code in _ALIAS_LIST:
        if up == alias or up.startswith(alias + ' '):
            return code
    return None

def _leading_stations(body):
    out = set()
    for ln in str(body or '').splitlines():
        c = _leading_station(ln)
        if c:
            out.add(c)
    return out

def _norm_field(k):
    k = re.sub('\\s+', ' ', str(k).upper().strip())
    return FIELD_ALIASES.get(k, k)

def _canon_field(k):
    f = _norm_field(k)
    if f in KNOWN_FIELDS:
        return f
    g = _label_to_field(k)
    return g if g in KNOWN_FIELDS else None

def normalize_message(text):
    if not text:
        return ''
    text = text.replace('\u200e', '').replace('\u200f', '').replace('\u202f', ' ').replace('\xa0', ' ').replace('\r\n', '\n').replace('\r', '\n')
    text = re.sub('(\\d)([A-Za-z])', '\\1 \\2', text)
    text = re.sub('([A-Za-z])(\\d)', '\\1 \\2', text)
    text = re.sub('(?<=[A-Za-z])-(?=[A-Za-z])', ' ', text)
    text = re.sub('(?i)\\b(E|DIGI|DIGITAL|NET|T|J|C|P|TOTAL|TTL|CAN|CANCEL|MR|PF|UPI|QR|POS|MISC)\\s+[-–—]\\s+(?=[A-Za-z])', '\\1 ', text)
    text = re.sub('(?i)\\b(QR|UPI|E|NET|CASH|TOTAL|TTL|DIGI|DIGITAL|POS)\\s*[-–—=:]+\\s*(?=(?:AMT|AMOUNT|CASH|REF|RFD)\\b)', '\\1 ', text)
    text = re.sub('(?i)\\b(E|D|DIGI|DIGITAL|NET|TOTAL|TTL|CAN|CANCEL|MR|PF|UPI|QR|POS|MISC)[ \\t]*[-–—]+[ \\t]*(?=[A-Za-z])', '\\1 ', text)
    text = re.sub('\\bAOUNT\\b', 'AMOUNT', text, flags=re.I)
    text = re.sub('\\bAMONT\\b', 'AMOUNT', text, flags=re.I)
    text = re.sub('[ \\t]+', ' ', text)
    text = re.sub('\\n{3,}', '\n\n', text)
    return text.strip()
_CHAT_HEADER_RE = re.compile('^[ \\t]*(?:\\[(?P<ts1>\\d{1,2}[/.\\-]\\d{1,2}(?:[/.\\-]\\d{2,4})?,?\\s*\\d{1,2}[:.]\\d{2}(?::\\d{2})?\\s*(?:[APap]\\.?[Mm]\\.?)?)\\]|(?P<ts2>\\d{1,2}[/.\\-]\\d{1,2}[/.\\-]\\d{2,4},?\\s+\\d{1,2}[:.]\\d{2}(?::\\d{2})?\\s*(?:[APap]\\.?[Mm]\\.?)?)\\s+-)\\s*(?P<sender>[^:\\n]{1,80}?):[ \\t]*', re.MULTILINE)

def split_chat_messages(text):
    text = normalize_message(text or '')
    matches = list(_CHAT_HEADER_RE.finditer(text))
    if not matches:
        return [{'sender': '', 'ts': '', 'body': text.strip()}]
    blocks = []
    pre = text[:matches[0].start()].strip()
    if pre:
        blocks.append({'sender': '', 'ts': '', 'body': pre})
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[m.end():end].strip()
        if body:
            blocks.append({'sender': m.group('sender').strip(), 'ts': (m.group('ts1') or m.group('ts2') or '').strip(), 'body': body})
    return blocks

def guess_station_hint(body, sender=''):
    if len(_leading_stations(body)) > 1:
        return None
    for pat in ['(?:EARNINGS?|REVENUE|REPORT|DATA)\\s+(?:OF\\s+)?([A-Z]{2,6})\\b', '\\b(?:PRS|UTS)\\s*/\\s*([A-Z]{2,6})\\b', '\\b(?:PRS|UTS)\\s*[:\\-]?\\s*([A-Z]{2,6})\\b']:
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
PROMPT_TEMPLATE = 'You are a thoughtful railway commercial-data assistant. Read the WhatsApp message the way a capable human colleague would: understand what the sender is trying to report, even when the wording is casual, incomplete, misspelled, abbreviated, mixed-language, or out of order.\nUse the whole message and its context. Connect related fragments when that is clearly what the sender intended. Recognize station names and codes from the supplied reference, including local spellings and likely typos. A station or label not listed there may still be valid; use the strongest contextual interpretation rather than rejecting it.\nWork out the meaning first, then place each detail in the matching field:\n- PRS/UTS: tickets, passengers, cancellations, platform tickets, cash, digital/UPI, refunds, vouchers, POS and MR details.\n- OSOP: station, date, amount and units.\n- Goods/IWOW: from/to stations, wagons, wagon type, commodity, line, placement date/time, party, weight, freight and remarks.\nUnderstand unfamiliar shorthand from context; examples and station hints are guidance, not a fixed vocabulary. A message can contain more than one station or report type. Keep distinct entries separate, and combine fragments only when they clearly describe the same entry.\nUse sensible judgement with numbers. Distinguish counts from amounts, cash from digital collections, and collections from refunds. A stated total is usually a cross-check, not another collection to add. Do not force dates, times, line numbers, wagon counts, weights or freight into revenue fields. Unusual values can be genuine; do not change them just because they look unusual.\nBe accurate rather than overconfident. Do not invent missing facts or silently discard meaningful details. If a detail cannot reasonably be interpreted, preserve its original wording in "unmapped". Use the station hint only when the message itself does not identify the station clearly.\nReturn the information in the JSON structure below so the application can map it to the correct sheet cells. Include all five top-level keys. Use empty objects or arrays when a category is absent, omit optional fields that are not given, and use JSON numbers for numeric values. Keep station, commodity and party codes/names in the requested uppercase form; use 24-hour time when clear. Return JSON only.\nOUTPUT STRUCTURE\n{\n  "prs": {"STATION_CODE": {"TKT": number, "PASS": number, "C/TKT": number, "C/PASS": number, "REF": number, "NET": number, "VCH": number, "POS": number, "UPI": number}},\n  "uts": {"STATION_CODE": {"PF": number, "TKT": number, "PASS": number, "NET": number, "MR": number, "MR AMT": number, "UPI": number}},\n  "osop": [{"station": "CODE", "date": "as written", "amount": number, "unit": number}],\n  "goods": [{"from_stn": "CODE", "to_stn": "CODE", "wagons": number, "placement_time": "HH:MM", "placement_date": "as written", "commodity": "UPPERCASE", "line": "line numbers", "party": "UPPERCASE", "wagon_type": "CODE", "weight": number, "freight": number, "remark": "short lowercase remark"}],\n  "unmapped": ["original fragment and why it could not be placed"]\n}\n=== CONTEXT ===\n__CTX__\nSTATION HINT (use only if the message itself does not identify a station): __HINT__\n=== STATION REFERENCE (helpful, not restrictive) ===\n__LEGEND__\n=== SOURCE MESSAGE ===\n<message>\n__MSG__\n</message>\n'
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
        ra = res.headers.get('Retry-After')
        if ra and str(ra).replace('.', '', 1).isdigit():
            return min(float(ra), 60.0)
    except Exception:
        pass
    m = re.search('"retryDelay"\\s*:\\s*"(\\d+(?:\\.\\d+)?)s"', getattr(res, 'text', '') or '')
    if m:
        return min(float(m.group(1)) + 1.0, 60.0)
    return 15.0

def _gemini_models(first=None):
    out = [first] if first else []
    if GEMINI_MODEL not in out:
        out.append(GEMINI_MODEL)
    for m in str(GEMINI_FALLBACK_MODELS or '').split(','):
        m = m.strip()
        if m and m not in out:
            out.append(m)
    return out

def _gen_config(model, thinking, max_tokens):
    gen = {'temperature': 0.2, 'maxOutputTokens': max_tokens, 'responseMimeType': 'application/json'}
    if '2.5' in model:
        budget = thinking
        if 'pro' in model and budget == 0:
            budget = 128
        gen['thinkingConfig'] = {'thinkingBudget': budget}
    return gen

def _gemini_cooldown_remaining():
    with _GEMINI_CD_LOCK:
        return max(0.0, _GEMINI_COOLDOWN_UNTIL - time.time())

def _gemini_post(prompt, thinking=0, max_tokens=None, deadline=None, first_model=None):
    max_tokens = max_tokens or GEMINI_MAX_OUT
    deadline = deadline or time.time() + GEMINI_TOTAL_BUDGET
    headers = {'Content-Type': 'application/json', 'x-goog-api-key': GEMINI_API_KEY}
    err = ''
    for mi, model in enumerate(_gemini_models(first_model)):
        url = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'
        use_thinking = True
        tries = 4 if mi == 0 else 2
        for attempt in range(tries):
            remaining = deadline - time.time()
            if remaining < 5:
                return (None, err or 'Gemini ka time budget khatam')
            cd = _gemini_cooldown_remaining()
            if cd > 0:
                if cd + 5 > remaining:
                    return (None, err or f'Gemini rate limit ({cd:.0f}s) — time budget khatam')
                _gemini_wait_cooldown()
            _gemini_pace()
            remaining = deadline - time.time()
            read_t = max(5.0, min(float(GEMINI_TIMEOUT), remaining))
            gen = _gen_config(model, thinking, max_tokens)
            if not use_thinking:
                gen.pop('thinkingConfig', None)
            payload = {'contents': [{'parts': [{'text': prompt}]}], 'generationConfig': gen}
            try:
                with _GEMINI_SEM, track_op(f'gemini:{model}'):
                    res = _GEMINI_SESSION.post(url, json=payload, headers=headers, timeout=(GEMINI_CONNECT_TIMEOUT, read_t))
            except Exception as e:
                err = f'{type(e).__name__}: {e}'
                print(f'❌ Gemini ({model}) Error: {err}')
                time.sleep(min(2 ** attempt, 6) + random.random())
                continue
            code = res.status_code
            if code == 200:
                try:
                    if mi:
                        print(f'ℹ️ Gemini fallback model use hua: {model}')
                    return (res.json(), '')
                except Exception as e:
                    err = f'Gemini response JSON nahi: {e}'
                    time.sleep(1.0)
                    continue
            err = f'HTTP {code} ({model}): {res.text[:200]}'
            print(f'❌ Gemini {err}')
            low = (res.text or '').lower()
            if code == 429:
                if 'perday' in low.replace(' ', '') or 'per day' in low:
                    break
                _gemini_note_rate_limited()
                _gemini_set_cooldown(_retry_delay_seconds(res))
                continue
            if code in (500, 502, 503, 504):
                time.sleep(min(2 ** attempt, 6) + random.random())
                continue
            if code == 400 and 'think' in low and use_thinking:
                use_thinking = False
                continue
            if code in (401, 403) and mi == 0 and ('api key' in low):
                return (None, err)
            break
    return (None, err)

def _repair_json(s):
    stack, in_str, esc = ([], False, False)
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in '{[':
            stack.append('}' if ch == '{' else ']')
        elif ch in '}]' and stack:
            stack.pop()
    res = s + ('"' if in_str else '')
    for _ in range(3):
        res = re.sub(',\\s*$', '', res)
        res = re.sub('"[^"]*"\\s*:\\s*$', '', res)
    return res + ''.join(reversed(stack))

def _parse_gemini_json(txt):
    txt = re.sub('```json\\n?', '', txt or '', flags=re.IGNORECASE)
    txt = re.sub('```\\n?', '', txt).strip()
    start = txt.find('{')
    if start < 0:
        return None
    cand = txt[start:]
    parsed = None
    m = re.search('\\{[\\s\\S]*\\}', txt)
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
            print('ℹ️ Gemini ka adhura JSON repair karke padha')
        except json.JSONDecodeError:
            return None
    if isinstance(parsed, list):
        parsed = next((x for x in parsed if isinstance(x, dict)), None)
    if not isinstance(parsed, dict):
        return None
    parsed = {str(k).lower(): v for k, v in parsed.items()}
    if not any((k in parsed for k in ('prs', 'uts', 'osop', 'goods'))):
        for v in parsed.values():
            if isinstance(v, dict):
                inner = {str(k).lower(): x for k, x in v.items()}
                if any((k in inner for k in ('prs', 'uts', 'osop', 'goods'))):
                    parsed = inner
                    break
    for k in ('prs', 'uts'):
        v = parsed.get(k)
        parsed[k] = v if isinstance(v, dict) else {}
    for k in ('osop', 'goods'):
        v = parsed.get(k) or []
        if isinstance(v, dict):
            v = [v]
        parsed[k] = v if isinstance(v, list) else []
    return parsed

def _gemini_text(resp):
    cands = (resp or {}).get('candidates') or []
    if not cands:
        fb = (resp or {}).get('promptFeedback') or {}
        return ('', f"Gemini ne jawab nahi diya ({fb.get('blockReason') or 'no candidates'})")
    c = cands[0] or {}
    parts = (c.get('content') or {}).get('parts') or []
    txt = ''.join((p.get('text', '') for p in parts if isinstance(p, dict) and (not p.get('thought'))))
    if not txt.strip():
        return ('', f"Gemini ne text nahi diya (finishReason={c.get('finishReason')})")
    return (txt, '')

def call_gemini(msg, sender='', ts='', hint=None, thinking=0, review=''):
    if not GEMINI_API_KEY:
        print('❌ GEMINI_API_KEY missing!')
        return (None, 'GEMINI_API_KEY set nahi hai')
    try:
        station_legend = '\n'.join((f'{c} = {STATION_OFFICIAL[c]}' for c in ALL_STATIONS))
        hint_line = f"{hint} ({STATION_OFFICIAL.get(hint, '')})" if hint else 'none'
        ctx_line = f"Sender name: {sender or 'unknown'} | Message time: {ts or 'unknown'} | Now (IST): {ist_now().strftime('%d/%m/%Y %H:%M')}"
        prompt = PROMPT_TEMPLATE.replace('__CTX__', ctx_line).replace('__HINT__', hint_line).replace('__LEGEND__', station_legend).replace('__MSG__', msg + (review or ''))
        err = ''
        deadline = time.time() + GEMINI_TOTAL_BUDGET
        for th in (thinking, 0):
            resp, err = _gemini_post(prompt, th, None, deadline, GEMINI_REVIEW_MODEL if review else None)
            if not resp:
                return (None, err)
            txt, why = _gemini_text(resp)
            parsed = _parse_gemini_json(txt) if txt else None
            if parsed is not None:
                return (parsed, '')
            err = why or 'Gemini ne JSON nahi diya'
            print(f'⚠️ {err} (thinking={th}) — dobara')
            time.sleep(1.0)
        return (None, err)
    except Exception as e:
        print(f'❌ call_gemini unexpected error: {type(e).__name__}: {e}')
        return (None, f'{type(e).__name__}: {e}')

def _clean_fields(vals):
    out = {}
    if not isinstance(vals, dict):
        return out
    for k, v in vals.items():
        f = _canon_field(k)
        n = _clean_num(v)
        if f is None or n is None:
            continue
        if f == 'REF' and f in out:
            out[f] = out[f] + n
        else:
            out[f] = n
    return out

def _norm_line(ln):
    if ln is None:
        return ''
    nums = re.findall('\\d+', str(ln))
    if not nums:
        return str(ln).strip().upper()
    return ','.join((str(n) for n in sorted(set((int(x) for x in nums)))))

def apply_post_processing(data, msg, hint=None, autoclassify=True):
    if not data:
        return data

    def _fix_station_dict(d):
        out = {}
        items = list((d or {}).items())
        for st, vals in items:
            code = resolve_station(st)
            if not code and hint and (len(items) == 1):
                code = hint
                print(f"ℹ️ Station '{st}' unresolved → hint {hint} use kiya")
            if not code:
                continue
            cleaned = _clean_fields(vals)
            if code in out:
                for k, v in cleaned.items():
                    out[code][k] = out[code].get(k, 0) + v if k == 'REF' else v
            else:
                out[code] = cleaned
        return out
    data['prs'] = _fix_station_dict(data.get('prs'))
    data['uts'] = _fix_station_dict(data.get('uts'))
    for kind in ('prs', 'uts'):
        for st, vals in data[kind].items():
            if st in SMALL_STATIONS and isinstance(vals, dict):
                if 'NET' not in vals and 'MR AMT' in vals and ('MR' not in vals):
                    vals['NET'] = vals.pop('MR AMT')
                    print(f'ℹ️ {st}: MR AMT → NET (chhota station)')
    new_osop = []
    for e in data.get('osop', []):
        if not isinstance(e, dict):
            continue
        code = resolve_station(e.get('station')) or hint
        if code:
            e['station'] = code
            new_osop.append(e)
    data['osop'] = new_osop
    new_goods = []
    for e in data.get('goods', []):
        if not isinstance(e, dict):
            continue
        frm = str(e.get('from_stn') or '').strip()
        to = str(e.get('to_stn') or '').strip()
        e['from_stn'] = resolve_station(frm) or frm.upper() if frm else ''
        e['to_stn'] = resolve_station(to) or to.upper() if to else hint or ''
        e['commodity'] = _commodity_with_party(e.get('commodity'), e.get('party'))
        wtype = str(e.get('wagon_type') or '').upper().strip()
        e['wagon_type'] = wtype
        if _is_container('', wtype):
            e['commodity'] = 'CONTAINER'
        wg = _clean_num(e.get('wagons'))
        e['wagons'] = int(wg) if wg is not None else None
        ln = e.get('line')
        if ln is not None:
            e['line'] = _norm_line(ln)
        e['remark'] = clean_remark(e.get('remark'))
        new_goods.append(e)
    data['goods'] = new_goods
    up = msg.upper()
    has_uts = bool(re.search('\\bUTS\\b', up))
    has_prs = bool(re.search('\\bPRS\\b', up))
    only_uts_label = has_uts and (not has_prs)
    no_label = not has_uts and (not has_prs)
    if autoclassify and (only_uts_label or no_label) and data['prs'] and (not data['goods']) and (not data['osop']):
        for st in list(data['prs'].keys()):
            vals = data['prs'][st]
            if isinstance(vals, dict) and (only_uts_label or not any((k in vals for k in PRS_ONLY_FIELDS))):
                existing = data['uts'].get(st) or {}
                merged = dict(vals)
                merged.update(existing)
                data['uts'][st] = merged
                del data['prs'][st]
                print(f'ℹ️ {st}: label na hone se PRS → UTS me move kiya')
    for vals in data['uts'].values():
        for k in [k for k in vals if k in PRS_ONLY_FIELDS]:
            del vals[k]
    for vals in data['prs'].values():
        for k in [k for k in vals if k in UTS_ONLY_FIELDS]:
            del vals[k]
    return data

def _merge_goods(entries):
    if not entries:
        return entries
    merged = {}
    order = []
    for e in entries:
        t = parse_time_flexible(e.get('placement_time'))
        d = parse_date_flexible(e.get('placement_date'))
        key = (str(e.get('from_stn') or '').upper().strip(), str(e.get('to_stn') or '').upper().strip(), abbreviate_commodity(e.get('commodity')), t.strftime('%H:%M') if t else str(e.get('placement_time') or '').strip(), d.isoformat() if d else str(e.get('placement_date') or '').strip(), str(e.get('party') or '').upper().strip())
        if key not in merged:
            merged[key] = dict(e)
            order.append(key)
        else:
            ex = merged[key]
            a, b = (_clean_num(ex.get('wagons')), _clean_num(e.get('wagons')))
            if a is not None or b is not None:
                ex['wagons'] = int((a or 0) + (b or 0))
            ex['line'] = _norm_line(','.join((str(x) for x in (ex.get('line'), e.get('line')) if x not in (None, ''))))
            if not ex.get('wagon_type') and e.get('wagon_type'):
                ex['wagon_type'] = e['wagon_type']
            r2 = str(e.get('remark') or '').strip()
            if r2 and r2.lower() not in str(ex.get('remark') or '').lower():
                ex['remark'] = (str(ex.get('remark') or '').strip() + '; ' + r2).strip('; ')
    return [merged[k] for k in order]
_FF_TOKEN = '(?!\\d)[A-Z(][A-Z0-9()/.\\-&]*'
_FF_STN = '[A-Z][A-Z ]{1,28}?'
_FF_STOP = '(?=\\s+(?:PLACED|PLACE|PLCD|AT|ON|IN|LINE|LN|L\\s*/|DT|DATE|DATED|WITH|VIDE|FOR|AND|LOADED|HRS|WEIGHT|WT|FREIGHT|PARTY)\\b|\\s+\\d|\\s*[,;.]|\\s*$)'
_FF_EX_TO = 'EX\\s*[-:.=]*\\s*(?P<f>' + _FF_STN + ')\\s+TO\\s*[-:.=]*\\s*(?P<t>' + _FF_STN + ')' + _FF_STOP

def is_cell_empty(value):
    if value is None:
        return True
    s = str(value).strip().replace(',', '').replace(' ', '').replace('₹', '')
    if s in ('', '-', '0', '0.0', '0.00'):
        return True
    if s.lower() in ('nil', 'none', 'null', 'n/a', 'na'):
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
    if v == 0:
        return False
    if fld in NEGATIVE_ALLOWED_FIELDS:
        return True
    return v > 0

def _fmt_num(v):
    n = _clean_num(v)
    return str(n) if n is not None else str(v)

def _find_group_row(matrix, code, name_cols, r1, r2):
    for r in range(r1, min(r2, len(matrix)) + 1):
        row = matrix[r - 1]
        for name_col in name_cols:
            if len(row) >= name_col:
                val = row[name_col - 1]
                if str(val).strip() and resolve_station(val, quiet=True) == code:
                    return r
    return None

def _verify_batch_updates(ws, updates):
    if not updates:
        return (True, [])
    ranges = [item.get('range') for item in updates if item.get('range')]
    if len(ranges) != len(updates):
        return (False, ['Write verification failed: invalid update range'])
    try:
        values = gs_retry(ws.batch_get, ranges)
    except Exception as exc:
        return (False, [f'Write was sent but read-back verification failed: {type(exc).__name__}: {exc}'])
    failures = []
    for item, block in zip(updates, values):
        expected_rows = item.get('values') or []
        expected = expected_rows[0][0] if expected_rows and expected_rows[0] else ''
        actual = block[0][0] if block and block[0] else ''
        en, an = (_clean_num(expected), _clean_num(actual))
        equal = abs(en - an) < 0.005 if en is not None and an is not None else str(expected).strip() == str(actual).strip()
        if not equal:
            failures.append(f"{item['range']}: expected {expected!r}, read back {actual!r}")
    if failures:
        return (False, ['Write verification mismatch: ' + '; '.join(failures[:12])])
    return (True, [])

def update_google_sheet(data):
    lines = []
    with file_lock(SHEET_LOCK_FILE):
        sheet = get_sheet()
        if not sheet:
            return (False, ['❌ Google Sheet connect nahi ho payi (credentials/sheet name check karein)'])
        t_read = time.time()
        print('📥 UTS&PRS sheet padh rahe hain...')
        try:
            matrix = gs_retry(sheet.get_all_values)
        except Exception as e:
            print(f'❌ Sheet read error: {e}')
            reset_caches()
            return (False, [f'❌ Sheet read error: {e}'])
        print(f'📥 UTS&PRS sheet padhi ({time.time() - t_read:.1f}s)')
        smap = get_station_map(sheet, matrix)

        def get_current(r, c):
            try:
                return matrix[r - 1][c - 1]
            except Exception:
                return ''
        updates = []
        queued = set()
        written, same, skipped = ({}, {}, {})
        queued_vals = {}

        def queue(r, c, val):
            key = (r, c)
            if key in queued:
                if abs(queued_vals.get(key, val) - val) > 0.005:
                    lines.append(f'⚠️ {rowcol_to_a1(r, c)}: ek hi cell ke liye do alag value mili ({queued_vals.get(key)} / {val}) — pehli rakhi')
                return False
            queued_vals[key] = val
            queued.add(key)
            updates.append({'range': rowcol_to_a1(r, c), 'values': [[val]]})
            return True
        for kind, cols in (('prs', PRS_COLS), ('uts', UTS_COLS_NU)):
            for st, vals in data.get(kind, {}).items():
                group_cols = None
                name_col = None
                if st in GROUP_A_SET:
                    row = _find_group_row(matrix, st, GROUP_A_NAME_COLS, *GROUP_A_ROWS)
                    group_cols, where = (GROUP_A_COLS, GROUP_A_LABEL)
                elif st in GROUP_B_SET and kind == 'uts':
                    row = _find_group_row(matrix, st, GROUP_B_NAME_COLS, *GROUP_B_ROWS)
                    group_cols, where = (GROUP_B_COLS, GROUP_B_LABEL)
                else:
                    info = smap.get(st)
                    row = info['row'] if info else None
                    name_col = info['nameCol'] if info else None
                    where = 'B/C column'
                if not row:
                    lines.append(f'❌ {kind.upper()} {st}: sheet me {where} me station nahi mila')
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
                    elif kind == 'uts' and name_col == 'C':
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
                            print(f'✅ {kind.upper()} {st} {fld}: wrote {v} → {rowcol_to_a1(row, col)}')
                    else:
                        cv = _clean_num(cur)
                        if cv is not None and abs(cv - v) < 0.005:
                            same.setdefault(tag, []).append(fld)
                        else:
                            lines.append(f'⚠️ {kind.upper()} {st} {fld}: sheet me {cur} pehle se hai, naya {_fmt_num(v)} — overwrite nahi kiya')
                            print(f'⏭️ {kind.upper()} {st} {fld}: cell already filled ({cur})')
        op_check_cancel()
        if updates:
            try:
                gs_retry(sheet.batch_update, updates)
                verified, verify_notes = _verify_batch_updates(sheet, updates)
                if not verified:
                    reset_caches()
                    return (False, ['❌ UTS/PRS: ' + note for note in verify_notes])
                print(f'✅ Batch update + read-back verified ({len(updates)} cells)')
            except Exception as e:
                print(f'❌ Batch update failed: {e}')
                reset_caches()
                return (False, [f'❌ Sheet write fail: {e}'])
        out = []
        for st, flds in skipped.items():
            out.append(f"ℹ️ {st}: {', '.join(dict.fromkeys(flds))} ke liye sheet me column nahi — skip kiya")
        for (kind, st), flds in written.items():
            out.append(f"✅ {st} {kind}: {', '.join(flds)}")
        for (kind, st), flds in same.items():
            out.append(f"↩️ {st} {kind}: pehle se bhara (same value) — {', '.join(flds)}")
        return (True, out + lines)

def osop_units(amount):
    a = _clean_num(amount)
    if a is None or a <= 0:
        return None
    return max(1, round(a / 100))

def update_osop_sheet(entries):
    lines = []
    if not entries:
        return (True, lines)
    with file_lock(OSOP_LOCK_FILE):
        sh = get_spreadsheet()
        if not sh:
            return (False, ['❌ OSOP: Google Sheet connect nahi ho payi'])
        try:
            ws = get_ws(sh, 'OSOP')
        except gspread.WorksheetNotFound:
            print("❌ 'OSOP' worksheet nahi mili")
            return (False, ["❌ 'OSOP' tab sheet me nahi mili"])
        except Exception as ex:
            reset_caches()
            return (False, [f'❌ OSOP tab error: {ex}'])
        try:
            matrix = [list(r) for r in gs_retry(ws.get_all_values)]
        except Exception as ex:
            print(f'❌ OSOP read error: {ex}')
            reset_caches()
            return (False, [f'❌ OSOP read error: {ex}'])
        if len(matrix) < 6:
            return (False, ['❌ OSOP tab me header/station rows nahi mili'])

        def get_current(r, c):
            try:
                return matrix[r - 1][c - 1]
            except Exception:
                return ''

        def set_local(r, c, v):
            while len(matrix) < r:
                matrix.append([])
            row = matrix[r - 1]
            while len(row) < c:
                row.append('')
            row[c - 1] = v
        row5 = matrix[4]
        date_cols = {}
        c = 3
        max_cols = max(len(row5), 40)
        while c <= max_cols:
            raw = row5[c - 1] if c - 1 < len(row5) else ''
            if not str(raw).strip() and c < len(row5):
                raw = row5[c]
            d = parse_date_flexible(raw)
            if d:
                date_cols[d] = (c, c + 1)
            c += 2
        if not date_cols:
            return (False, ['❌ OSOP: row 5 me date columns nahi mile'])
        station_rows = {}
        for r in range(6, len(matrix) + 1):
            cell = matrix[r - 1][1] if len(matrix[r - 1]) > 1 else ''
            if not str(cell).strip():
                continue
            code = resolve_station(cell, quiet=True)
            if code:
                station_rows.setdefault(code, []).append(r)
        updates = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            code = e.get('station')
            d = parse_date_flexible(e.get('date')) or ist_now().date()
            label = f"OSOP {code} {d.strftime('%d/%m')}"
            if code not in station_rows:
                lines.append(f'❌ {label}: sheet me station nahi mila')
                continue
            if d not in date_cols:
                lines.append(f'❌ {label}: row 5 me ye date nahi hai')
                continue
            rows = station_rows[code]
            camt, cunit = date_cols[d]
            amt = _clean_num(e.get('amount'))
            dup = False
            if amt is not None:
                for r in rows:
                    cur = _clean_num(get_current(r, camt))
                    if cur is not None and abs(cur - amt) < 0.005:
                        dup = True
                        break
            if dup:
                lines.append(f'↩️ {label}: {amt} pehle se likha hai')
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
                lines.append(f'⚠️ {label}: cells pehle se bhare hain — overwrite nahi kiya')
                continue
            row = chosen_row
            unit = _clean_num(e.get('unit'))
            if unit is None:
                unit = osop_units(amt)
            wrote = []
            if amt is not None and amt != 0 and is_cell_empty(get_current(row, camt)):
                updates.append({'range': rowcol_to_a1(row, camt), 'values': [[amt]]})
                set_local(row, camt, amt)
                wrote.append(f'₹{amt}')
            if unit is not None and is_cell_empty(get_current(row, cunit)):
                updates.append({'range': rowcol_to_a1(row, cunit), 'values': [[unit]]})
                set_local(row, cunit, unit)
                wrote.append(f'unit {unit}')
            if wrote:
                lines.append(f"✅ {label}: {', '.join(wrote)}")
                print(f'✅ OSOP {code} {d}: row {row} {wrote}')
        op_check_cancel()
        if updates:
            try:
                gs_retry(ws.batch_update, updates)
                verified, verify_notes = _verify_batch_updates(ws, updates)
                if not verified:
                    reset_caches()
                    return (False, lines + ['❌ OSOP: ' + note for note in verify_notes])
            except Exception as ex:
                print(f'❌ OSOP write failed: {ex}')
                reset_caches()
                return (False, lines + [f'❌ OSOP write fail: {ex}'])
    return (True, lines)

def _norm_str(v):
    return str(v or '').strip().upper()

def _iwow_key(to, commodity, wagons, ptime, pdate):
    w = _clean_num(wagons)
    return (_norm_str(to), _norm_str(abbreviate_commodity(commodity)), int(w) if w is not None else '', ptime.strftime('%H:%M') if ptime else '', pdate.isoformat() if pdate else '')

def _key_str(key):
    return '|'.join((str(x) for x in key))

def update_iwow_sheet(entries):
    lines = []
    if not entries:
        return (True, lines)
    with file_lock(IWOW_LOCK_FILE):
        sh = get_spreadsheet()
        if not sh:
            return (False, ['❌ IWOW: Google Sheet connect nahi ho payi'])
        try:
            ws = get_ws(sh, 'IWOW')
        except gspread.WorksheetNotFound:
            print("❌ 'IWOW' worksheet nahi mili")
            return (False, ["❌ 'IWOW' tab sheet me nahi mili"])
        except Exception as ex:
            reset_caches()
            return (False, [f'❌ IWOW tab error: {ex}'])
        try:
            try:
                matrix = gs_retry(ws.get_all_values, value_render_option='UNFORMATTED_VALUE')
            except TypeError:
                matrix = gs_retry(ws.get_all_values)
        except Exception as e:
            print(f'❌ IWOW read error: {e}')
            reset_caches()
            return (False, [f'❌ IWOW read error: {e}'])

        def cell(r, c):
            try:
                return matrix[r - 1][c - 1]
            except Exception:
                return ''

        def row_is_free(r):
            return all((is_cell_empty(cell(r, c)) for c in IWOW_CORE_COLS))
        current_row = 4
        while current_row <= len(matrix) and (not row_is_free(current_row)):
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
            existing.setdefault(_iwow_key(cell(r, 2), cell(r, 5), cell(r, 6), parse_time_flexible(cell(r, 11)), parse_date_flexible(cell(r, 12))), r)
        new_rows = set()
        updates = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            from_stn = _norm_str(e.get('from_stn'))
            to_stn = _norm_str(e.get('to_stn'))
            wagons = _clean_num(e.get('wagons'))
            ptime = parse_time_flexible(e.get('placement_time'))
            pdate = parse_date_flexible(e.get('placement_date'))
            commodity = _commodity_with_party(e.get('commodity'), e.get('party'))
            line = _norm_line(e.get('line'))
            party = _norm_str(e.get('party'))
            wtype = _norm_str(e.get('wagon_type'))
            remark = clean_remark(e.get('remark'))
            label = f"IWOW {from_stn or '?'}→{to_stn or '?'} {(wagons if wagons is not None else '?')}W {commodity}".strip()
            if not to_stn:
                lines.append(f'⏭️ {label}: station (to_stn) samajh nahi aaya')
                continue
            if not pdate:
                if ptime and datetime.combine(today, ptime) > now + timedelta(minutes=5):
                    pdate = yesterday
                else:
                    pdate = today
            print(f'🔎 {from_stn}→{to_stn} | date={pdate} time={ptime} wagons={wagons} line={line} commodity={commodity}')
            accept = False
            reason = ''
            if pdate == today:
                if ptime and datetime.combine(pdate, ptime) > now + timedelta(minutes=5):
                    reason = f"placement time {ptime.strftime('%H:%M')} abhi (IST {now.strftime('%H:%M')}) se aage ka hai"
                else:
                    accept = True
            elif pdate == yesterday:
                if ptime and ptime >= dt_time(22, 0) and (now.time() < grace_cutoff):
                    accept = True
                elif not ptime:
                    reason = 'kal ki date bina time ke'
                elif ptime < dt_time(22, 0):
                    reason = f"kal ki date, time {ptime.strftime('%H:%M')} (22:00 se pehle)"
                else:
                    reason = f'kal raat ka data, par grace time ({IWOW_GRACE_HOUR}:00 IST) nikal gaya'
            elif pdate == tomorrow:
                if ptime and datetime.combine(pdate, ptime) <= now + timedelta(minutes=30):
                    accept = True
                else:
                    reason = 'agli date ka pre-report'
            else:
                reason = f"date range se bahar ({pdate.strftime('%d/%m/%Y')})"
            if not accept:
                print(f'⏭️ Rejected ({reason})')
                lines.append(f'⏭️ {label}: {reason}')
                continue
            if _is_container(commodity, wtype):
                commodity = 'CONTAINER'
                if not wtype:
                    wtype = 'CONTAINER'
            key = _iwow_key(to_stn, commodity, wagons, ptime, pdate)
            ks = _key_str(key)
            if key in existing:
                erow = existing[key]
                if remark and erow and (erow not in new_rows) and is_cell_empty(cell(erow, IWOW_REMARK_COL)):
                    updates.append({'range': rowcol_to_a1(erow, IWOW_REMARK_COL), 'values': [[remark]]})
                    print(f'⏭️ Duplicate ({ks}) — sirf remark (col X) row {erow} me likha')
                    lines.append(f'↩️ {label}: sheet me pehle se hai — remark column X me likha: {remark}')
                else:
                    print(f'⏭️ Duplicate — sheet me pehle se hai ({ks})')
                    lines.append(f'↩️ {label}: sheet me pehle se hai (duplicate nahi likha)')
                continue
            existing[key] = None
            ftime = iwow_free_time(wagons, commodity, wtype)
            if not wtype:
                if 'NAPHTHA' in commodity:
                    wtype = 'BTPN'
                elif 'COAL' in commodity:
                    wtype = 'BOXN'
                else:
                    wtype = 'BCN'
            arrival_time_str = ''
            arrival_date_str = pdate.strftime(IWOW_DATE_FMT)
            ptime_str = ptime.strftime('%H:%M') if ptime else ''
            pdate_str = pdate.strftime(IWOW_DATE_FMT)
            if ptime:
                delta = random.choice([25, 30, 35, 40])
                arrival_dt = datetime.combine(pdate, ptime) - timedelta(minutes=delta)
                arrival_time_str = arrival_dt.strftime('%H:%M')
                arrival_date_str = arrival_dt.strftime(IWOW_DATE_FMT)
            while current_row <= len(matrix) and (not row_is_free(current_row)):
                current_row += 1

            def q(col, val):
                if val is not None and str(val).strip() != '':
                    updates.append({'range': rowcol_to_a1(current_row, col), 'values': [[val]]})
            q(2, to_stn)
            q(3, line)
            q(4, wtype)
            q(5, commodity)
            q(6, wagons)
            q(IWOW_ZERO_COL, 0)
            q(8, wagons)
            q(9, arrival_time_str)
            q(10, arrival_date_str)
            q(11, ptime_str)
            q(12, pdate_str)
            q(18, ftime)
            q(21, from_stn)
            q(23, party)
            q(IWOW_REMARK_COL, remark)
            existing[key] = current_row
            new_rows.add(current_row)
            lines.append(f"✅ {label} line {line or '-'} → row {current_row} (free {ftime})" + (f' | remark: {remark}' if remark else ''))
            print(f'✅ IWOW row {current_row}: {from_stn}→{to_stn} | wagons={wagons} | line={line} | {commodity} | free={ftime}')
            current_row += 1
        op_check_cancel()
        if updates:
            try:
                need = current_row + 2
                if need > ws.row_count:
                    gs_retry(ws.add_rows, need - ws.row_count + 20)
                gs_retry(ws.batch_update, updates)
                verified, verify_notes = _verify_batch_updates(ws, updates)
                if not verified:
                    reset_caches()
                    return (False, [l for l in lines if not l.startswith('✅')] + ['❌ IWOW: ' + note for note in verify_notes])
                print(f'✅ IWOW batch update + read-back verified ({len(updates)} cells)')
            except Exception as e:
                print(f'❌ IWOW batch update failed: {e}')
                reset_caches()
                return (False, [l for l in lines if not l.startswith('✅')] + [f'❌ IWOW write fail: {e}'])
    return (True, lines)

def _empty_data():
    return {'prs': {}, 'uts': {}, 'osop': [], 'goods': []}

def _has_content(data):
    return bool(data and (data.get('prs') or data.get('uts') or data.get('osop') or data.get('goods')))

def merge_data(dst, src):
    for kind in ('prs', 'uts'):
        for st, f in (src.get(kind) or {}).items():
            dst[kind].setdefault(st, {}).update(f)
    dst['osop'].extend(src.get('osop') or [])
    dst['goods'].extend(src.get('goods') or [])
    return dst

def _prepare_gemini(data, body, hint):
    d = data if isinstance(data, dict) else _empty_data()
    d = {'prs': d.get('prs') if isinstance(d.get('prs'), dict) else {}, 'uts': d.get('uts') if isinstance(d.get('uts'), dict) else {}, 'osop': d.get('osop') if isinstance(d.get('osop'), list) else [], 'goods': d.get('goods') if isinstance(d.get('goods'), list) else [], 'unmapped': d.get('unmapped') if isinstance(d.get('unmapped'), list) else []}
    d = apply_post_processing(d, body, hint, autoclassify=False)
    d['goods'] = _merge_goods(d.get('goods') or [])
    return d
_IGNORE_LABEL_RE = re.compile('\\b(DATE|DT|STN|STATION|UTS|PRS|PMS|JENNY|JTBS|MISC|INWARD|OUTWARD|SCANNED|BOOKING|PF|PLAT\\w*|FROM|SS|SM|NO|SR|TIME|HRS?|LINE|LOAD|WEIGHT|FREIGHT)\\b')

def extract_block(body, sender='', ts='', use_gemini=True):
    source = str(body or '')
    print(f"\n📩 Block | sender='{sender}' | ts='{ts}'\n{source[:400]}")
    if not use_gemini:
        return (_empty_data(), ['Gemini processing disabled; data was not written.'])
    hint = guess_station_hint(normalize_message(source), sender)
    try:
        raw, error = call_gemini(source, sender, ts, hint, GEMINI_THINK_DEEP)
        if not isinstance(raw, dict):
            return (_empty_data(), [f"Gemini ka valid result nahi mila; data sheet me nahi likha gaya. {error or ''}".strip()])
        data = _prepare_gemini(raw, source, hint)
        if not _has_content(data):
            return (_empty_data(), ['Message se koi usable entry identify nahi hui; sheet me kuch nahi likha gaya.'])
        notes = []
        if raw.get('unmapped'):
            notes.extend((f'Review required: {str(item)[:120]}' for item in raw['unmapped']))
        print('🧠 Extraction engine: Gemini')
        print('✅ Final:', json.dumps(data, ensure_ascii=False, default=str))
        return (data, notes)
    except Exception as exc:
        print(f'⚠️ Gemini extraction failed: {type(exc).__name__}: {exc}')
        return (_empty_data(), [f'Gemini extraction failed; data was not written: {type(exc).__name__}'])

@contextlib.contextmanager
def _process_lock(timeout=120, label=''):
    holder = PROCESS_LOCK.info()
    if holder:
        print(f"⏳ Sheet lock abhi '{holder['label']}' ke paas hai ({holder['held_for']:.0f}s se) — baari ka intezaar")
    token = PROCESS_LOCK.acquire(LEASE_SECS, timeout, label or threading.current_thread().name)
    if token is None:
        raise TimeoutError('Google Sheets processing lock nahi mila; write roka gaya')
    stop_heartbeat = threading.Event()

    def heartbeat():
        interval = max(1.0, LEASE_SECS / 3.0)
        while not stop_heartbeat.wait(interval):
            PROCESS_LOCK.renew(token, LEASE_SECS)
    pulse = threading.Thread(target=heartbeat, name='sheet-lock-heartbeat', daemon=True)
    pulse.start()
    try:
        yield token
    finally:
        stop_heartbeat.set()
        pulse.join(timeout=2)
        PROCESS_LOCK.release(token)

def _extract_text(text):
    blocks = [b for b in split_chat_messages(text) if re.search('\\d', b['body'])]
    print(f'📦 {len(blocks)} message block(s) mile')
    if not blocks:
        return {'early': '⚠️ Message me koi data (number) nahi mila.'}

    def work(b):
        try:
            try:
                return run_with_deadline('extract', extract_block, (b['body'], b['sender'], b['ts']), EXTRACT_TIMEOUT)
            except TimeoutError:
                print('⏱️ Gemini extraction timed out — safe failure; no rule-parser or guessed data')
                return (_empty_data(), ['Gemini timed out; this block was not written. Please retry.'])
        except Exception as e:
            print(f'❌ Block error: {e}')
            return (_empty_data(), [f'Block error: {e}'])
    if len(blocks) == 1:
        results = [work(blocks[0])]
    else:
        with ThreadPoolExecutor(max_workers=min(GEMINI_PARALLEL, len(blocks))) as ex:
            results = list(ex.map(work, blocks))
    agg = _empty_data()
    notes = []
    for data, n in results:
        merge_data(agg, data)
        notes.extend(n)
    if not _has_content(agg):
        msg = '⚠️ Data samajh nahi aaya. Message check karke dobara bhejiye.'
        if notes:
            msg += '\n' + '\n'.join((f'ℹ️ {n}' for n in dict.fromkeys(notes)))
        return {'early': msg}
    return {'agg': agg, 'notes': notes}

def _write_extracted(ex):
    if ex.get('early'):
        return ex['early']
    agg, notes = (ex['agg'], ex['notes'])
    lines = []
    all_ok = True
    with _process_lock(PROCESS_LOCK_TIMEOUT, 'sheet-write') as token:
        for fn, payload, name in ((update_google_sheet, agg if agg['prs'] or agg['uts'] else None, 'UTS/PRS'), (update_osop_sheet, agg['osop'], 'OSOP'), (update_iwow_sheet, agg['goods'], 'IWOW')):
            if not payload:
                continue
            if token is not None:
                PROCESS_LOCK.renew(token, LEASE_SECS)
            t0 = time.time()
            try:
                ok, rep = run_with_deadline(f'sheet:{name}', fn, (payload,), SHEET_OP_TIMEOUT)
                lines.extend(rep)
                if not ok:
                    all_ok = False
                print(f'⏱️ {name} sheet update {time.time() - t0:.1f}s')
            except TimeoutError:
                all_ok = False
                lines.append(f'❌ {name}: Google Sheets {SHEET_OP_TIMEOUT}s me jawab nahi diya — data likha NAHI gaya. Thodi der baad ye message dobara bhejein')
            except _Cancelled:
                all_ok = False
                lines.append(f'❌ {name}: update cancel hua (deadline) — data likha NAHI gaya, dobara bhejein')
            except Exception as e:
                all_ok = False
                print(f'❌ {name} write crashed: {type(e).__name__}: {e}')
                reset_caches()
                lines.append(f'❌ {name} update fail: {e}')
    lines.extend((f'ℹ️ {n}' for n in dict.fromkeys(notes)))
    result = '\n'.join(lines) if lines else '⚠️ Kuch update nahi hua.'
    if not all_ok and '❌' not in result:
        result = '❌ Ek ya zyada sheet updates fail hue; message ID complete mark nahi hui.\n' + result
    return result

def process_incoming(text):
    return _write_extracted(_extract_text(text))

def _chunk_text(text, limit=3800):
    text = str(text or '')
    if len(text) <= limit:
        return [text]
    chunks, cur = ([], '')
    for ln in text.split('\n'):
        if len(cur) + len(ln) + 1 > limit and cur:
            chunks.append(cur)
            cur = ''
        cur += ln[:limit] + '\n'
    if cur.strip():
        chunks.append(cur.rstrip('\n'))
    return chunks
_REPLY_LOCK = threading.Lock()
_LAST_REPLY = {}

def _wa_error_code(r):
    try:
        return int((r.json().get('error') or {}).get('code') or 0)
    except Exception:
        return 0

def send_whatsapp(to, text, phone_id=None):
    pid = str(phone_id or PHONE_NUMBER_ID or '').strip()
    if not (SEND_REPLY and WHATSAPP_TOKEN and pid and to):
        print(f"ℹ️ Reply skip: SEND_REPLY={SEND_REPLY} token={bool(WHATSAPP_TOKEN)} phone_id={pid or 'missing'} to={bool(to)}")
        return False
    url = f'https://graph.facebook.com/{GRAPH_VERSION}/{pid}/messages'
    headers = {'Authorization': f'Bearer {WHATSAPP_TOKEN}', 'Content-Type': 'application/json'}
    ok_all = True
    with _REPLY_LOCK:
        for chunk in _chunk_text(text):
            wait = _LAST_REPLY.get(to, 0) + REPLY_GAP - time.time()
            if wait > 0:
                time.sleep(wait)
            payload = {'messaging_product': 'whatsapp', 'to': to, 'type': 'text', 'text': {'body': chunk}}
            sent = False
            for attempt in range(3):
                try:
                    r = requests.post(url, headers=headers, json=payload, timeout=30)
                except Exception as e:
                    print(f'❌ WhatsApp reply exception: {e}')
                    time.sleep(2)
                    continue
                _LAST_REPLY[to] = time.time()
                if r.status_code < 300:
                    sent = True
                    break
                code = _wa_error_code(r)
                print(f'❌ WhatsApp reply error {r.status_code} (phone_id={pid}): {r.text[:300]}')
                if code in (131056, 130429, 131048) and attempt < 2:
                    print('ℹ️ WhatsApp rate limit — 7 sec baad dobara bhej rahe hain')
                    time.sleep(7)
                    continue
                if r.status_code == 400 and 'does not exist' in r.text:
                    print("💡 Hint: PHONE_NUMBER_ID galat hai ya token us number ka access nahi rakhta. Meta → WhatsApp → API Setup me 'Phone number ID' copy karein (WABA ID nahi), aur token me whatsapp_business_messaging permission honi chahiye.")
                if r.status_code == 400 and ('Authorization Error' in r.text or code == 100):
                    print("💡 Hint: Meta 'Authorization Error' — WHATSAPP_TOKEN is phone number (ID {}) ke liye authorized nahi hai. Token usi app/WhatsApp Business Account ka hona chahiye jiska ye number hai: System User token banayein, WhatsApp account asset assign karein, permissions whatsapp_business_messaging + whatsapp_business_management dein.".format(pid))
                if r.status_code in (401, 403):
                    print('💡 Hint: WHATSAPP_TOKEN expire/invalid hai — permanent System User token use karein.')
                break
            if not sent:
                ok_all = False
                break
    return ok_all

def _message_text(m):
    t = m.get('type')
    if t == 'text':
        return ((m.get('text') or {}).get('body') or '').strip()
    if t in ('image', 'document', 'video', 'audio'):
        return ((m.get(t) or {}).get('caption') or '').strip()
    if t == 'button':
        return ((m.get('button') or {}).get('text') or '').strip()
    if t == 'interactive':
        ir = m.get('interactive') or {}
        rep_ = ir.get('button_reply') or ir.get('list_reply') or {}
        return (rep_.get('title') or '').strip()
    return ''

def _remember(text, summary, secs, reply_to=None):
    try:
        RECENT_LOG.append({'time_ist': ist_now().strftime('%d/%m %H:%M:%S'), 'secs': round(secs, 1), 'from': str(reply_to or '')[-4:], 'text': str(text)[:300], 'result': str(summary)[:600]})
    except Exception:
        pass

def handle_message(text, reply_to=None, phone_id=None, msg_id=None):
    t0 = time.time()
    try:
        summary = process_incoming(text)
    except BaseException as e:
        print(f'❌ process_incoming error: {e}')
        summary = f'❌ Processing me error aaya: {e}'
    _remember(text, summary, time.time() - t0, reply_to)
    print('📝 Summary:\n' + summary)
    _finish_message_id(msg_id, _processing_succeeded(summary))
    if reply_to:
        send_whatsapp(reply_to, summary, phone_id)
    return summary
MESSAGE_EXECUTOR = ThreadPoolExecutor(max_workers=max(1, MSG_WORKERS), thread_name_prefix='msg')
_BATCH = {}
_BATCH_LOCK = threading.Lock()

def _safe_extract(text):
    try:
        return _extract_text(text)
    except BaseException as e:
        print(f'❌ extract error: {e}')
        return {'early': f'❌ Processing me error aaya: {e}'}

def _label_for(ex, text):
    names = []
    agg = ex.get('agg')
    if agg:
        names += list(agg['prs'].keys()) + list(agg['uts'].keys())
        names += [str(g.get('to_stn') or '') for g in agg['goods']]
        names += [str(o.get('station') or '') for o in agg['osop']]
    names = [n for n in dict.fromkeys(names) if n]
    if names:
        return ', '.join(names[:6])
    first = next((ln.strip() for ln in str(text).splitlines() if ln.strip()), '')
    return first[:30]

def handle_batch(texts, reply_to=None, phone_id=None, message_ids=None):
    try:
        pairs = [(t.strip(), mid) for t, mid in zip(texts, message_ids or [None] * len(texts)) if t and t.strip()]
        ids_by_text = {}
        for t, mid in pairs:
            ids_by_text.setdefault(t, []).append(mid)
        uniq = list(ids_by_text)
        if not uniq:
            return ''
        if len(uniq) == 1:
            mids = ids_by_text[uniq[0]]
            result = handle_message(uniq[0], reply_to, phone_id, mids[0] if mids else None)
            for mid in mids[1:]:
                _finish_message_id(mid, _processing_succeeded(result))
            return result
        t0 = time.time()
        print(f'📨 Batch: {len(uniq)} messages ek saath')
        with ThreadPoolExecutor(max_workers=min(GEMINI_PARALLEL, len(uniq))) as pool:
            extracted = list(pool.map(_safe_extract, uniq))
        parts = [f'📨 {len(uniq)} messages process hue']
        for i, (text, ex) in enumerate(zip(uniq, extracted), 1):
            t1 = time.time()
            try:
                summary = _write_extracted(ex)
            except BaseException as e:
                print(f'❌ write error: {e}')
                reset_caches()
                summary = f'❌ Sheet update me error aaya: {e}'
            _remember(text, summary, time.time() - t1, reply_to)
            for mid in ids_by_text.get(text, []):
                _finish_message_id(mid, _processing_succeeded(summary))
            parts.append(f'━━ {i}) {_label_for(ex, text)}\n{summary}')
        reply = '\n\n'.join(parts)
        print(f'📝 Batch summary ({time.time() - t0:.0f}s):\n' + reply)
        if reply_to:
            send_whatsapp(reply_to, reply, phone_id)
        return reply
    except BaseException as e:
        print(f'❌ handle_batch error: {e}')
        for mid in message_ids or []:
            _finish_message_id(mid, False)
        return ''

def _batch_waiter(key):
    while True:
        time.sleep(0.4)
        now = time.time()
        with _BATCH_LOCK:
            b = _BATCH.get(key)
            if b is None:
                return
            if now - b['last'] >= BATCH_WINDOW or now - b['first'] >= BATCH_MAX_WAIT or len(b['texts']) >= 60:
                _BATCH.pop(key, None)
                break
    try:
        MESSAGE_EXECUTOR.submit(handle_batch, b['texts'], key, b['pid'], b.get('ids', []))
    except Exception as e:
        print(f'❌ Batch queue submit fail: {e}')
        for mid in b.get('ids', []):
            _finish_message_id(mid, False)

def enqueue_message(text, reply_to, phone_id, msg_id=None):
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
            _BATCH[reply_to] = {'texts': [text], 'ids': [msg_id], 'first': now, 'last': now, 'pid': phone_id}
            start = True
        else:
            b['texts'].append(text)
            b.setdefault('ids', []).append(msg_id)
            b['last'] = now
            start = False
    if start:
        threading.Thread(target=_batch_waiter, args=(reply_to,), daemon=True).start()

@app.route('/', methods=['GET'])
def home():
    return ('Bot is running ✅', 200)

@app.route('/health', methods=['GET'])
def health():
    return (jsonify({'status': 'ok', 'time_ist': ist_now().strftime('%d/%m/%Y %H:%M')}), 200)

@app.route('/recent', methods=['GET'])
def recent():
    if not VERIFY_TOKEN or request.args.get('token') != VERIFY_TOKEN:
        return ('Forbidden', 403)
    return (jsonify(list(RECENT_LOG)), 200)

def _net_check(host):
    out = {'host': host}
    t0 = time.time()
    try:
        infos = socket.getaddrinfo(host, 443, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except Exception as e:
        out['dns'] = f'FAIL {type(e).__name__}: {e}'
        return out
    out['dns'] = f'ok {int((time.time() - t0) * 1000)}ms'
    for fam, label in ((socket.AF_INET, 'ipv4'), (socket.AF_INET6, 'ipv6')):
        addrs = [i[4] for i in infos if i[0] == fam]
        if not addrs:
            out[label] = 'no address'
            continue
        t1 = time.time()
        try:
            so = socket.socket(fam, socket.SOCK_STREAM)
            so.settimeout(4)
            so.connect(addrs[0])
            so.close()
            out[label] = f'ok {int((time.time() - t1) * 1000)}ms'
        except Exception as e:
            out[label] = f'FAIL {type(e).__name__} after {int((time.time() - t1) * 1000)}ms'
    return out

def _diag_gemini():
    t0 = time.time()
    payload = {'contents': [{'parts': [{'text': 'reply with one word: ok'}]}], 'generationConfig': {'maxOutputTokens': 32, 'temperature': 0}}
    if '2.5' in GEMINI_MODEL:
        payload['generationConfig']['thinkingConfig'] = {'thinkingBudget': 0}
    r = _GEMINI_SESSION.post(f'https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent', json=payload, headers={'x-goog-api-key': GEMINI_API_KEY, 'Content-Type': 'application/json'}, timeout=(GEMINI_CONNECT_TIMEOUT, 25))
    return f'HTTP {r.status_code} in {time.time() - t0:.1f}s'

def _diag_sheet():
    t0 = time.time()
    sh = get_sheet()
    if not sh:
        return 'FAIL: sheet connect nahi hui'
    v = sh.acell('A1').value
    return f'ok in {time.time() - t0:.1f}s (A1={str(v)[:20]!r})'

def _diag_payload(deep=False):
    hosts = ['generativelanguage.googleapis.com', 'sheets.googleapis.com', 'oauth2.googleapis.com', 'graph.facebook.com']
    with ThreadPoolExecutor(max_workers=len(hosts)) as ex:
        futs = [ex.submit(_net_check, h) for h in hosts]
        net = []
        for h, f in zip(hosts, futs):
            try:
                net.append(f.result(timeout=15))
            except Exception as e:
                net.append({'host': h, 'error': f'{type(e).__name__}'})
    now = time.time()
    with _OPS_LOCK:
        ops = [{'name': v['name'], 'age_s': round(now - v['start'], 1), 'thread': v['tname']} for v in _OPS.values()]
    try:
        backlog = MESSAGE_EXECUTOR._work_queue.qsize()
    except Exception:
        backlog = None
    out = {'time_ist': ist_now().strftime('%d/%m/%Y %H:%M:%S'), 'network': net, 'ops_in_flight': ops, 'sheet_lock': PROCESS_LOCK.info(), 'executor_backlog': backlog, 'threads': threading.active_count(), 'gemini_cooldown_s': round(_gemini_cooldown_remaining(), 1), 'config': {'ipv4_only': os.environ.get('FORCE_IPV4', '1') != '0', 'gemini_models': _gemini_models(), 'gemini_budget_s': GEMINI_TOTAL_BUDGET, 'sheet_op_timeout_s': SHEET_OP_TIMEOUT, 'lease_s': LEASE_SECS, 'batch_window_s': BATCH_WINDOW, 'google_timeout_s': GOOGLE_TIMEOUT}, 'recent_failed': sum((1 for r in list(RECENT_LOG) if '❌' in str(r.get('result', ''))))}
    if deep:
        for key, fn, tmo in (('gemini_ping', _diag_gemini, 30), ('sheet_ping', _diag_sheet, 40)):
            try:
                out[key] = run_with_deadline(f'diag-{key}', fn, (), tmo)
            except BaseException as e:
                out[key] = f'FAIL {type(e).__name__}: {e}'
    return out

@app.route('/diag', methods=['GET'])
def diag():
    if not VERIFY_TOKEN or request.args.get('token') != VERIFY_TOKEN:
        return ('Forbidden', 403)
    return (jsonify(_diag_payload(request.args.get('deep') == '1')), 200)

@app.route('/webhook', methods=['GET'])
def webhook_verify():
    mode = request.args.get('hub.mode')
    token = request.args.get('hub.verify_token')
    challenge = request.args.get('hub.challenge')
    if mode == 'subscribe' and challenge and VERIFY_TOKEN and (token == VERIFY_TOKEN):
        print('✅ Webhook verified')
        return (challenge, 200)
    return ('Forbidden', 403)

@app.route('/webhook', methods=['POST'])
def webhook():
    payload = request.get_json(silent=True) or {}
    try:
        for entry in payload.get('entry', []):
            for change in entry.get('changes', []):
                value = change.get('value', {}) or {}
                incoming_pid = (value.get('metadata') or {}).get('phone_number_id') or ''
                if incoming_pid and PHONE_NUMBER_ID and (incoming_pid != PHONE_NUMBER_ID):
                    print(f'⚠️ Env PHONE_NUMBER_ID ({PHONE_NUMBER_ID}) webhook ID ({incoming_pid}) se alag hai — webhook wali use hogi')
                for m in value.get('messages', []):
                    text = _message_text(m)
                    if not text:
                        print(f"ℹ️ Message type '{m.get('type')}' me text nahi — skip")
                        continue
                    if already_processed(m.get('id', '')):
                        continue
                    msg_id = m.get('id', '')
                    try:
                        enqueue_message(text, m.get('from'), incoming_pid or None, msg_id)
                    except Exception:
                        _finish_message_id(msg_id, False)
                        raise
    except Exception as e:
        print(f'❌ Webhook Error: {e}')
        return (jsonify({'status': 'retry', 'error': 'message enqueue failed'}), 503)
    return (jsonify({'status': 'ok'}), 200)

def _startup_sheet_check():

    def _check():
        s = get_sheet()
        if s:
            print(f"✅ Google Sheet connected: tab '{s.title}'")
            smap = get_station_map(s)
            print(f"✅ NTSK in station map: {'NTSK' in smap}")
            if 'NTSK' in smap:
                print(f"   → NTSK row = {smap['NTSK']['row']}")
    try:
        run_with_deadline('startup-sheet-check', _check, (), 60)
    except BaseException as e:
        print(f'⚠️ Startup sheet check failed: {type(e).__name__}: {e}')

def startup_check():
    print('========== STARTUP CHECK ==========')
    try:
        print(f'SHEET_NAME      : {SHEET_NAME}')
        print(f'GEMINI_API_KEY  : {bool(GEMINI_API_KEY)}  models={_gemini_models()} think={GEMINI_THINK_FAST}/{GEMINI_THINK_DEEP}')
        print(f'CREDENTIALS     : {bool(GOOGLE_CREDENTIALS_STR or GOOGLE_CREDENTIALS_B64)}')
        print(f'IWOW_GRACE_HOUR : {IWOW_GRACE_HOUR}:00 IST')
        print(f"WA REPLY        : {SEND_REPLY and bool(WHATSAPP_TOKEN)} (phone_id env={('set' if PHONE_NUMBER_ID else 'not set — webhook se auto lega')})")
        print(f"IST_NOW         : {ist_now().strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"NETWORK         : ipv4_only={os.environ.get('FORCE_IPV4', '1') != '0'} gemini_budget={GEMINI_TOTAL_BUDGET}s google_timeout={GOOGLE_TIMEOUT}s")
        print(f'BATCH           : window={BATCH_WINDOW}s workers={MSG_WORKERS} gemini_parallel={GEMINI_PARALLEL}')
        _load_processed()
        print(f'PROCESSED_MSGS  : {len(PROCESSED_MSG_IDS)} IDs loaded (7 din tak yaad)')
    except Exception as e:
        print(f'⚠️ Startup info print failed: {e}')
    threading.Thread(target=_startup_sheet_check, daemon=True).start()
    threading.Thread(target=_watchdog, daemon=True, name='watchdog').start()
    print('===================================')
startup_check()
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 10000))
    app.run(host='0.0.0.0', port=port)
