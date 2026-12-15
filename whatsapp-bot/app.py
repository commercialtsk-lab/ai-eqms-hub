"""Railway WhatsApp bot (lean): Gemini message ko samajhta hai, code sirf 'kaunsa number kis cell me' likhta hai."""
import os, sys, re, json, time, base64, threading, contextlib, random, fcntl, traceback
import requests
import gspread
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, time as dt_time
from gspread.utils import rowcol_to_a1
from google.oauth2.service_account import Credentials
from flask import Flask, request, jsonify

# Render par IPv6 route aksar black-hole hota hai → sirf IPv4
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
_S = requests.Session()             # Gemini ke liye: proxy/netrc env ignore, har call nayi connection
_S.trust_env = False
_S.headers.update({"Connection": "close"})

# ==============================================
# SETTINGS (env)
# ==============================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_REVIEW_MODEL = os.environ.get("GEMINI_REVIEW_MODEL", "gemini-2.5-pro")
GEMINI_FALLBACK_MODELS = os.environ.get("GEMINI_FALLBACK_MODELS", "gemini-2.5-flash-lite,gemini-2.0-flash")
GEMINI_THINK = int(os.environ.get("GEMINI_THINK_DEEP", "-1"))     # -1 = Gemini khud tay kare kitna sochna hai
GEMINI_MAX_OUT = int(os.environ.get("GEMINI_MAX_OUT", "32768"))
GEMINI_TIMEOUT = int(os.environ.get("GEMINI_TIMEOUT", "60"))
GEMINI_BUDGET = int(os.environ.get("GEMINI_TOTAL_BUDGET", "100"))     # ek Gemini call ka kul time (sec)
SHEET_NAME = os.environ.get("GOOGLE_SHEET_NAME", "") or os.environ.get("SHEET_NAME", "Commercial Position TSK Div NEW")
GOOGLE_TIMEOUT = int(os.environ.get("GOOGLE_TIMEOUT", "30"))
GOOGLE_CREDENTIALS_B64 = os.environ.get("GOOGLE_CREDENTIALS_B64", "")
GOOGLE_CREDENTIALS_STR = os.environ.get("GOOGLE_CREDENTIALS", "")
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "") or os.environ.get("SECRET_TOKEN", "")
WHATSAPP_TOKEN = os.environ.get("META_TOKEN") or os.environ.get("WHATSAPP_TOKEN") or os.environ.get("BOT_TOKEN") or ""
PHONE_NUMBER_ID = (os.environ.get("PHONE_NUMBER_ID") or os.environ.get("WHATSAPP_PHONE_NUMBER_ID") or "").strip()
SEND_REPLY = os.environ.get("SEND_REPLY", "0") != "0"        # default OFF
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v20.0")
MSG_WORKERS = int(os.environ.get("MSG_WORKERS", "3"))
SHEET_OP_TIMEOUT = int(os.environ.get("SHEET_OP_TIMEOUT", "90"))      # ek sheet-update ka hard deadline (sec)
IWOW_GRACE_HOUR = int(os.environ.get("IWOW_GRACE_HOUR", "2"))
IWOW_DATE_FMT = "%d-%m-%y"
IWOW_CORE_COLS = (2, 5, 6, 11, 12)
IWOW_REMARK_COL = 24          # column X
RECENT_LOG = []

# ==============================================
# MAPPING: station aur cell kahan hai (yahi code ka asli kaam)
# ==============================================
STATIONS = {
    "DBRT": "Dibrugarh Town", "DBRG": "Dibrugarh", "NTSK": "New Tinsukia Jn", "TSK": "Tinsukia Jn",
    "MXN": "Mariani Jn", "JTTN": "Jorhat Town", "SRTN": "Sibsagar Town", "SLGR": "Simaluguri Jn",
    "GLGT": "Golaghat", "MRHT": "Moranhat", "NAM": "Namrup", "NHK": "Naharkatiya", "FKG": "Furkating Jn",
    "AGI": "Amguri", "DJG": "Duliajan", "LEDO": "Ledo", "MRG": "Margherita", "DBY": "Digboi",
    "MJN": "Makum Jn", "TTB": "Titabar", "BOJ": "Bhojo", "BFD": "Borhat", "SPK": "Sapekhati",
    "CHB": "Chabua", "SPTR": "Silapathar", "DMC": "Dhemaji", "MZS": "Murkongselek",
    "NLP": "North Lakhimpur", "LBI": "Lilabari", "BGND": "Baginadi", "LMY": "Laimekuri",
    "SRPN": "Sripani", "SMCP": "Simen Chapari", "TQM": "Telam", "GOM": "Gogamukh", "BDLN": "Bordoloni",
    "CKW": "Chalkhoa", "LHL": "Lahoal", "DKM": "Dikom", "PNT": "Panitola", "TII": "Tingrai",
    "LXA": "Lakua", "SFR": "Safrai", "SLX": "Seleng Hat", "NMT": "Namtiali", "ROING": "Roing",
    "TEZU": "Tezu", "CGF": "Chariali", "DMGN": "Dhamalgaon Jn", "TNGN": "Tangani",
    "NSBG": "New Sisiborgaon", "KOWN": "Khowang", "NCH": "Nakachari", "CMA": "Cinnamara",
    "KXL": "Kamarbandha Ali", "BBGN": "Barua Bamungaon", "BLMR": "Bhalukmara", "NMGY": "Numaligarh",
    "KRHT": "Kharahat", "CCIB": "CCIB", "MRLB": "Mal Bazar", "BLZ": "Badarpur Jn",
    "FCGC": "FCI Siding", "KNNN": "Kanun",
}
# Sheet / message me station ke jitne bhi naam chalte hain (code, poora naam, local spelling)
STATION_ALIASES = {
    "DBRT": ["DIBRUGARH TOWN"], "DBRG": ["DIBRUGARH", "DIBRUGARH JN"],
    "NTSK": ["NEW TINSUKIA", "NEW TINSUKIA JN", "NEWTINSUKIA", "NEW TINSUKIA JUNCTION"],
    "TSK": ["TINSUKIA", "TINSUKIA JN", "TIN SUKIA", "TINSUKIA TOWN"], "MXN": ["MARIANI", "MARIANI JN"],
    "JTTN": ["JORHAT TOWN", "JORHAT"], "SRTN": ["SIBSAGAR TOWN", "SIVASAGAR TOWN", "SIBSAGAR", "SIVASAGAR"],
    "SLGR": ["SIMALUGURI", "SIMALUGURI JN"], "GLGT": ["GOLAGHAT"], "MRHT": ["MORANHAT", "MORAN HAT"],
    "NAM": ["NAMRUP"], "NHK": ["NAHARKATIYA", "NAHARKATIA"], "FKG": ["FURKATING", "FURKATING JN"],
    "AGI": ["AMGURI", "AMGURI JN", "AMGURI JUNCTION"], "DJG": ["DULIAJAN"], "LEDO": [], "MRG": ["MARGHERITA"],
    "DBY": ["DIGBOI"], "MJN": ["MAKUM", "MAKUM JN"], "TTB": ["TITABAR"], "BOJ": ["BHOJO"], "BFD": ["BORHAT"],
    "SPK": ["SAPEKHATI"], "CHB": ["CHABUA"], "SPTR": ["SILAPATHAR"], "DMC": ["DHEMAJI"],
    "MZS": ["MURKONGSELEK", "MURKONG SELEK"], "NLP": ["NORTH LAKHIMPUR", "N LAKHIMPUR", "NORTHLAKHIMPUR"],
    "LBI": ["LILABARI"], "BGND": ["BAGINADI", "BOGINADI"], "LMY": ["LAIMEKURI"], "SRPN": ["SRIPANI"],
    "SMCP": ["SIMEN CHAPARI", "SIMENCHAPARI"], "TQM": ["TELAM"], "GOM": ["GOGAMUKH"], "BDLN": ["BORDOLONI"],
    "CKW": ["CHALKHOA"], "LHL": ["LAHOAL"], "DKM": ["DIKOM"], "PNT": ["PANITOLA"], "TII": ["TINGRAI"],
    "LXA": ["LAKSWA", "LAKUA"], "SFR": ["SAFRAI"], "SLX": ["SELENG HAT", "SELENGHAT"], "NMT": ["NAMTIALI"],
    "ROING": [], "TEZU": [], "CGF": ["CHARIALI"], "DMGN": ["DHAMALGAON", "DHAMALGAON JN"], "TNGN": ["TANGANI"],
    "NSBG": ["NEW SISIBORGAON", "SISIBORGAON"], "KOWN": ["KHOWANG"], "NCH": ["NAKACHARI"], "CMA": ["CINNAMARA"],
    "KXL": ["KAMARBANDHA ALI", "KAMARBANDHAALI"], "BBGN": ["BARUA BAMUNGAON", "BARUABAMUNGAON"],
    "BLMR": ["BHALUKMARA"], "NMGY": ["NUMALIGARH"], "KRHT": ["KHARAHAT"], "CCIB": ["CHANDI CHOWK", "CHANDICHOWKI"],
    "MRLB": ["MAL BAZAR", "MALBAZAR", "MAL JUNCTION", "MAL JN"], "BLZ": ["BADARPUR", "BADARPUR JN"],
    "FCGC": ["FCI SIDING"], "KNNN": ["KANNN", "KANUN"],
}

# Sheet "UTS&PRS": kaunsa field kis column me
PRS_COLS = {"TKT": 4, "PASS": 5, "C/TKT": 6, "C/PASS": 7, "REF": 8, "NET": 9, "VCH": 10, "POS": 11, "UPI": 12}
UTS_COLS = {"PF": 14, "TKT": 16, "PASS": 17, "NET": 18, "MR": 19, "MR AMT": 20, "UPI": 21}
FIELDS = {"PRS": list(PRS_COLS), "UTS": list(UTS_COLS)}
# Group A: naam C36:C47, PRS/UTS dono ka data sirf D(TKT) E(PASS) I(NET) L(UPI) me
GROUP_A = ["CGF", "DMGN", "TNGN", "NSBG", "KOWN", "NCH", "CMA", "KXL", "BBGN", "BLMR", "NMGY", "KRHT"]
GROUP_A_COLS = {"TKT": 4, "PASS": 5, "NET": 9, "UPI": 12}
GROUP_A_NAME_COLS, GROUP_A_ROWS = (3, 2), (36, 47)
# Group B: naam M31:M47, sirf UTS, usi row me N(PF) P(TKT) Q(PASS) R(NET) S(MR) T(MR AMT) U(UPI)
GROUP_B = ["LBI", "BGND", "LMY", "SRPN", "SMCP", "TQM", "GOM", "BDLN", "CKW", "LHL", "DKM", "PNT", "TII", "LXA", "SFR", "SLX", "NMT"]
GROUP_B_COLS = UTS_COLS
GROUP_B_NAME_COLS, GROUP_B_ROWS = (13,), (31, 47)
# Baaki stations: naam column B (row 3 se) ya column C (row 30-55; ROING, TEZU). Column C wale stations ka UTS mapping alag hai
C_COL_UTS = {"TKT": 4, "PASS": 5, "NET": 9, "UPI": 12, "PF": 8, "MR": 19, "MR AMT": 20}
CONTAINER_WAGON_CODES = {"BLC", "BFKN", "BLL", "BLH", "BLCN", "BLCA", "BLLA", "CFN", "CONTR", "CONT"}

def _norm_name(s):
    s = re.sub(r"[^A-Z0-9 ]", " ", str(s).upper())
    s = re.sub(r"\b(STATION|STN|JUNCTION|JN|RAILWAY|RLY)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()

_ALIAS_INDEX = {}
for _c, _n in STATIONS.items():
    for _a in [_c, _n] + STATION_ALIASES.get(_c, []):
        _ALIAS_INDEX.setdefault(_norm_name(_a), _c)
        _ALIAS_INDEX.setdefault(_norm_name(_a).replace(" ", ""), _c)

def resolve_station(x):
    """Station code / poora naam / local spelling → code (nahi mila to None)."""
    n = _norm_name(x)
    if not n:
        return None
    if n in STATIONS:
        return n
    for k in (n, n.replace(" ", "")):
        if k in _ALIAS_INDEX:
            return _ALIAS_INDEX[k]
    k = n.replace(" ", "")
    if len(k) >= 5:                                     # thoda alag spelling: sirf tab jab ek hi station match kare
        hits = {c for a, c in _ALIAS_INDEX.items() if len(a) >= 4 and (k in a or a in k)}
        if len(hits) == 1:
            return next(iter(hits))
    return None

# ==============================================
# SMALL HELPERS
# ==============================================
def ist_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
    except Exception:
        return datetime.utcnow() + timedelta(hours=5, minutes=30)

def clean_num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        s = str(v).replace(",", "").replace("₹", "")
        m = re.search(r"-?\d+(?:\.\d+)?", s)
        if not m:
            return None
        f = float(m.group())
    if f != f:
        return None
    return int(f) if f.is_integer() else round(f, 2)

def fmt(v):
    n = clean_num(v)
    return str(n) if n is not None else str(v)

_DATE_FMTS = ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y", "%d.%m.%y",
              "%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d-%b-%y")

def parse_date(s):
    if s is None or isinstance(s, bool):
        return None
    if isinstance(s, (int, float)):
        return (datetime(1899, 12, 30) + timedelta(days=int(s))).date() if 20000 < s < 80000 else None
    s = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", str(s).strip(), flags=re.I)
    if not s:
        return None
    for f in _DATE_FMTS:
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            pass
    for f in ("%d/%m", "%d-%m", "%d.%m"):
        try:
            return datetime.strptime(f"{s} {ist_now().year}", f + " %Y").date()
        except ValueError:
            pass
    return None

def parse_time(s):
    if s is None or isinstance(s, bool):
        return None
    if isinstance(s, dt_time):
        return s
    if isinstance(s, (int, float)):
        if 0 <= s < 1:
            m = int(round(s * 1440)) % 1440
            return dt_time(m // 60, m % 60)
        return None
    t = re.sub(r"\b(HRS?|HOURS?)\b", "", str(s).upper()).strip()
    m = re.fullmatch(r"(\d{1,2})\s*[:./]\s*(\d{2})(?::\d{2})?\s*([AP]M)?", t)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
    else:
        m = re.fullmatch(r"(\d{3,4})", t)
        if not m:
            return None
        v = m.group(1).zfill(4)
        hh, mm, ap = int(v[:2]), int(v[2:]), None
        return dt_time(hh, mm) if hh < 24 and mm < 60 else None
    ap = m.group(3)
    if ap == "PM" and hh < 12:
        hh += 12
    if ap == "AM" and hh == 12:
        hh = 0
    return dt_time(hh, mm) if hh < 24 and mm < 60 else None

def cell_empty(v):
    s = str(v if v is not None else "").strip().replace(",", "").replace(" ", "").replace("₹", "")
    return s in ("", "-", "0", "0.0", "0.00") or s.lower() in ("nil", "none", "null", "n/a", "na")

@contextlib.contextmanager
def file_lock(path, timeout=5):
    """Cross-process lock; kisi ke na chhodne par bhi max `timeout` sec baad aage badh jaata hai."""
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
                    break
                time.sleep(0.1)
        yield
    finally:
        try:
            if locked:
                fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()

_WRITE_LOCK = threading.Lock()
_dry = threading.local()                       # /test me bina likhe sirf dikhane ke liye

def is_dry():
    return bool(getattr(_dry, "on", False))

def run_with_deadline(name, fn, *args, timeout=60):
    """fn ko alag thread me chalao. timeout tak na ho to: kahan atka hai wo stack log karo, kaam ko cancel mark karo, TimeoutError uthao."""
    box, cancel = {}, threading.Event()
    dry, plan = is_dry(), getattr(_dry, "plan", None)
    def target():
        _dry.on, _dry.plan, _dry.cancel = dry, plan, cancel
        try:
            box["v"] = fn(*args)
        except BaseException as e:
            box["e"] = e
    t = threading.Thread(target=target, name=f"op-{name}", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        cancel.set()
        frame = sys._current_frames().get(t.ident)
        stack = "".join(traceback.format_stack(frame)) if frame else "(thread khatam ho chuka)"
        print(f"🚨 '{name}' {timeout}s me poora nahi hua — wo yahan atka hai:\n{stack}")
        reset_caches()
        raise TimeoutError(f"{name} {timeout}s me poora nahi hua (Google Sheets/network atka)")
    if "e" in box:
        raise box["e"]
    return box.get("v")

@contextlib.contextmanager
def write_lock(wait=120):
    got = _WRITE_LOCK.acquire(timeout=wait)
    try:
        with file_lock("/tmp/bot_sheet.lock"):
            yield
    finally:
        if got:
            _WRITE_LOCK.release()

# ==============================================
# GOOGLE SHEETS
# ==============================================
def _creds_dict():
    raw = GOOGLE_CREDENTIALS_B64.strip().strip("'\"")
    if raw:
        try:
            raw = re.sub(r"\s+", "", raw)
            raw += "=" * (-len(raw) % 4)
            try:
                d = json.loads(base64.b64decode(raw).decode("utf-8"))
            except Exception:
                d = json.loads(base64.urlsafe_b64decode(raw).decode("utf-8"))
            d["private_key"] = d.get("private_key", "").replace("\\n", "\n")
            return d
        except Exception as e:
            print(f"❌ B64 credentials fail: {e}")
    raw = (GOOGLE_CREDENTIALS_STR or "").strip()
    if len(raw) > 1 and raw[0] in "'\"" and raw[-1] == raw[0]:
        raw = raw[1:-1]
    if raw:
        for cand in (raw, raw.replace("\n", "\\n")):
            try:
                d = json.loads(cand)
                d["private_key"] = d.get("private_key", "").replace("\\n", "\n")
                return d
            except Exception:
                pass
    print("❌ Google credentials nahi mile / galat hain")
    return None

if _GRequest is not None:
    class _TimedRequest(_GRequest):
        def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kw):
            return super().__call__(url, method=method, body=body, headers=headers, timeout=(8, 20), **kw)

_GC = _SH = _CREDS = None
_GC_TIME = 0.0
_WS = {}
_GC_LOCK = threading.Lock()

@contextlib.contextmanager
def _gc_guard():
    if not _GC_LOCK.acquire(timeout=45):
        raise RuntimeError("Google Sheet connection pichle kaam me atki hui hai (45s intezaar kiya)")
    try:
        yield
    finally:
        _GC_LOCK.release()

def reset_caches():
    global _GC, _SH
    _GC = _SH = None                    # lock nahi lete: atka hua kaam lock pakde ho to bhi reset ho jaye
    _WS.clear()

def gs(fn, *a, **k):
    """Sheets call: 429/5xx/network par 3 baar dobara."""
    last = None
    for i in range(3):
        try:
            return fn(*a, **k)
        except gspread.exceptions.APIError as e:
            last = e
            if getattr(getattr(e, "response", None), "status_code", 0) in (429, 500, 502, 503, 504):
                time.sleep(2 ** i * 2 + random.random())
                continue
            raise
        except (gspread.exceptions.GSpreadException, TypeError, ValueError, KeyError, AttributeError, IndexError):
            raise
        except Exception as e:
            last = e
            print(f"⚠️ Sheets transient error: {type(e).__name__}: {e}")
            time.sleep(2 ** i + random.random())
    raise last

def get_spreadsheet():
    global _GC, _SH, _CREDS, _GC_TIME
    with _gc_guard():
        try:
            if _SH is not None and time.time() - _GC_TIME < 2700:
                if _CREDS is not None and _GRequest is not None and not getattr(_CREDS, "valid", True):
                    _CREDS.refresh(_TimedRequest())
                return _SH
            print("🔌 Google Sheet se connect ho raha hoon...")
            t_conn = time.time()
            d = _creds_dict()
            if not d:
                return None
            _CREDS = Credentials.from_service_account_info(
                d, scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])
            if _GRequest is not None:
                _CREDS.refresh(_TimedRequest())
            _GC = gspread.authorize(_CREDS)
            for tmo in ((8, GOOGLE_TIMEOUT), GOOGLE_TIMEOUT):
                try:
                    _GC.set_timeout(tmo)
                    break
                except Exception:
                    pass
            try:
                sess = getattr(_GC, "session", None) or getattr(getattr(_GC, "http_client", None), "session", None)
                if sess is not None:
                    sess.headers["Connection"] = "close"
            except Exception:
                pass
            _SH = gs(_GC.open, SHEET_NAME)
            _GC_TIME = time.time()
            _WS.clear()
            print(f"🔌 Google Sheet connect ho gayi ({time.time() - t_conn:.1f}s)")
            return _SH
        except Exception as e:
            print(f"❌ Google Sheet connection error: {e}")
            reset_caches()
            return None

def commit(ws, updates, label):
    """Cells likho (dry-run me sirf plan note karo) aur Google ke jawab se confirm karo ki kitne cells bane."""
    if not updates:
        return
    ev = getattr(_dry, "cancel", None)
    if ev is not None and ev.is_set():
        raise RuntimeError(f"{label}: deadline nikal chuki thi — kuch likha nahi")
    if is_dry():
        _dry.plan.extend(f"{label}  {u['range']} ← {u['values'][0][0]}" for u in updates)
        return
    resp = gs(ws.batch_update, updates)
    got = resp.get("totalUpdatedCells") if isinstance(resp, dict) else None
    print(f"✅ {label}: {len(updates)} cell bheje, Google ne {got if got is not None else '?'} update bataye")
    if got is not None and got != len(updates):
        raise RuntimeError(f"{label}: {len(updates)} me se sirf {got} cells likhe gaye")

def get_ws(name):
    sh = get_spreadsheet()
    if not sh:
        return None
    if name not in _WS:
        _WS[name] = gs(sh.worksheet, name)
    return _WS[name]

# ---- processed WhatsApp message IDs (Meta retry se double entry na ho) — Google Sheet me yaad rehte hain
_DONE, _PENDING, _IDS_LOCK, _IDS_LOADED = {}, set(), threading.Lock(), [False]
_IDS_MAX_AGE = 5 * 24 * 3600

def _meta_ws():
    sh = get_spreadsheet()
    if not sh:
        return None
    try:
        return get_ws("BotMeta")
    except gspread.WorksheetNotFound:
        try:
            ws = gs(sh.add_worksheet, title="BotMeta", rows=10, cols=3)
            gs(ws.update, "A1", [["{}"]])
            _WS["BotMeta"] = ws
            return ws
        except Exception as e:
            print(f"⚠️ BotMeta tab nahi bana: {e}")
    except Exception as e:
        print(f"⚠️ BotMeta error: {e}")
    return None

def load_done_ids():
    if _IDS_LOADED[0]:
        return
    try:
        ws = _meta_ws()
        if ws:
            raw = gs(ws.acell, "A1").value or "{}"
            data = json.loads(raw) if raw.strip().startswith("{") else {}
            now = time.time()
            with _IDS_LOCK:
                _DONE.update({k: float(v) for k, v in data.items() if now - float(v) < _IDS_MAX_AGE})
    except Exception as e:
        print(f"⚠️ processed IDs load fail: {e}")
    _IDS_LOADED[0] = True

def already_done(mid):
    """Webhook me turant jawab ke liye sirf memory dekhta hai (sheet ka intezaar nahi)."""
    if not mid:
        return False
    with _IDS_LOCK:
        if mid in _DONE or mid in _PENDING:
            return True
        _PENDING.add(mid)
    return False

def finish_id(mid, success):
    if not mid:
        return
    with _IDS_LOCK:
        _PENDING.discard(mid)
        if success:
            _DONE[mid] = time.time()
        now = time.time()
        for k in [k for k, t in _DONE.items() if now - t > _IDS_MAX_AGE]:
            del _DONE[k]
        payload = json.dumps(dict(sorted(_DONE.items(), key=lambda x: -x[1])[:1500]))
    if success:
        try:
            ws = _meta_ws()
            if ws:
                gs(ws.update, "A1", [[payload]])
        except Exception as e:
            print(f"⚠️ processed IDs save fail: {e}")
    else:
        print(f"↩️ Message {mid}: poora nahi hua — dobara process ho sakta hai")

# ==============================================
# GEMINI: message ko samajhna (poora faisla Gemini ka)
# ==============================================
PROMPT = r"""You are the data-reading brain of a railway commercial bot. Read the WhatsApp text below exactly as an experienced railway commercial/accounts colleague would, and decide yourself what every number means. The text can be messy: misspelt or broken labels, Hinglish, abbreviations, several stations and reports in one message, pasted chats with sender/time headers, values on a different line from their label. Use meaning, order, arithmetic and railway knowledge. Never invent a number. Your only job is to say, for every number, which field of which station it belongs to. A separate program writes the cells; it understands nothing, so be exact.

WHERE THINGS GO (sheet "UTS&PRS"; "sheet" is PRS or UTS)
- PRS fields: TKT (tickets), PASS (passengers), C/TKT (cancelled tickets), C/PASS (cancelled passengers), REF (refund amount in rupees; cash refund, UPI refund and POS refund are separate numbers, each gets its own entry with field REF), NET (net cash collection in rupees), VCH (vouchers), POS (POS collection), UPI (digital collection: UPI, QR, E-cash, Digi, online).
- UTS fields: PF (platform tickets), TKT, PASS, NET (net cash), MR (number of MRs), MR AMT (rupees of those MRs), UPI. UTS has no VCH, REF, C/TKT, C/PASS or POS.
- Stations CGF, DMGN, TNGN, NSBG, KOWN, NCH, CMA, KXL, BBGN, BLMR, NMGY, KRHT have only TKT, PASS, NET, UPI (no MR; an amount there is NET).
- Stations LBI, BGND, LMY, SRPN, SMCP, TQM, GOM, BDLN, CKW, LHL, DKM, PNT, TII, LXA, SFR, SLX, NMT exist only in UTS. If the message does not say PRS or UTS for them, it is UTS.
- A compact message with a station, a date, ticket and passenger counts, cash, UPI and a total is a station earnings report even if it never says PRS or UTS (UTS for small stations, otherwise decide from context).
- Cash, digital, refund and count are different things. A "Total"/"G.Total"/"Grand total" that merely repeats the sum of the collections is not data: put it in "ignored". "Total/Cash" next to a separate digital line is the cash collection (NET). Judge by arithmetic.
- A label may carry two values ("T/P 29/46" = tickets 29, passengers 46; cancel "01/01" = cancelled tickets 1, cancelled passengers 1). Give each number its own entry. NIL / NILL / - / blank means nothing to write. Misc tickets and the PMS blocks (inward, outward, scanned, booking) are ignored.
- Shorthand seen in real messages: n/p or Psg = passengers; Tick/Tkt/Tckt = tickets; TTL or T beside a passenger count (when no ticket count is given) = tickets; Ecash, E-cash, Digi, QR, UPI = digital (UPI); Cash, Net cash, Amt, Amount (alone) = net cash (NET). A dash, colon or = after a label is only a separator, never a minus sign ("Amount -5970" is 5970); use a negative value only if the sender clearly means a negative amount.
- Messages are often pasted WhatsApp chats with headers like "[14/12, 3:45 pm] Name:" (date and time are not data); one pasted chat can hold many stations and many messages.
- The station heading applies to the report until another station is named. Never move a number to another station or section to make output look complete.

OSOP: station, date, amount (rupees) and unit (only if stated).
GOODS / IWOW (inward goods placements; sentence style or key-value list): from_stn, to_stn (codes), wagons, placement_time (24h HH:MM), placement_date (YYYY-MM-DD, only if a date is written; two-digit years are 20xx), commodity (UPPERCASE; use FCI/W for wheat and FCI/R for rice when the party is FCI, PUB/W and PUB/R for public-distribution wheat/rice, NAPHTHA, CONTAINER for container rakes, otherwise the plain name), line (line numbers, e.g. "10" or "3,4"), party (UPPERCASE), wagon_type (e.g. BCN, BOXN, BTPN, BCNAHS), weight, freight, remark. Combine lines of one placement into one entry; keep different placements separate. remark = the actual cause/status the sender gave (unloading not started, rain...) in short lowercase English, never invented.

ACCOUNTING RULE
Every number in the message (except calendar dates, clock times, list numbering and goods details) must appear exactly once, either as an entry in "entries" (one entry per source number, with the number's own value and the source text it came from) or in "ignored" (with value and why). Do not add numbers together or compute anything yourself. Build the list line by line so nothing understood is lost.

OUTPUT: one JSON object only, no markdown:
{
 "entries": [{"sheet": "PRS or UTS", "station": "CODE", "field": "exact field name from the lists above", "value": number, "src": "source text of that number"}],
 "osop": [{"station": "CODE", "date": "YYYY-MM-DD", "amount": number, "unit": number}],
 "goods": [{"from_stn": "CODE", "to_stn": "CODE", "wagons": number, "placement_time": "HH:MM", "placement_date": "YYYY-MM-DD", "commodity": "", "line": "", "party": "", "wagon_type": "", "weight": number, "freight": number, "remark": ""}],
 "ignored": [{"value": number, "src": "source text", "why": "reason"}],
 "unclear": ["fragment you really could not place and why"]
}
All five keys always present (empty list if nothing). Omit goods properties that are not stated. Field names must be exactly: TKT, PASS, C/TKT, C/PASS, REF, NET, VCH, POS, UPI, PF, MR, MR AMT. Station codes from the reference below (a station not listed may still be real: write its code as written, uppercase).

Now (IST): __NOW__
STATION REFERENCE: __STATIONS__

=== MESSAGE ===
__MSG__
"""

def _gemini_models(first=None):
    out = [first] if first else []
    for m in [GEMINI_MODEL] + [x.strip() for x in GEMINI_FALLBACK_MODELS.split(",")]:
        if m and m not in out:
            out.append(m)
    return out

def _gemini_post(prompt, thinking, first_model=None):
    deadline = time.time() + GEMINI_BUDGET
    headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}
    err = ""
    for mi, model in enumerate(_gemini_models(first_model)):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        use_think = True
        for attempt in range(3 if mi == 0 else 2):
            left = deadline - time.time()
            if left < 5:
                return None, err or "Gemini ka time khatam"
            gen = {"temperature": 0.2, "maxOutputTokens": GEMINI_MAX_OUT, "responseMimeType": "application/json"}
            if "2.5" in model and use_think:
                gen["thinkingConfig"] = {"thinkingBudget": 128 if ("pro" in model and thinking == 0) else thinking}
            try:
                r = _S.post(url, json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gen},
                            headers=headers, timeout=(8, max(5.0, min(float(GEMINI_TIMEOUT), left))))
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                print(f"❌ Gemini ({model}): {err}")
                time.sleep(min(2 ** attempt, 6))
                continue
            if r.status_code == 200:
                try:
                    return r.json(), ""
                except Exception as e:
                    err = f"Gemini JSON nahi: {e}"
                    continue
            err = f"HTTP {r.status_code} ({model}): {r.text[:160]}"
            print(f"❌ Gemini {err}")
            low = (r.text or "").lower()
            if r.status_code == 429:
                if "perday" in low.replace(" ", ""):
                    break
                m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', r.text or "")
                time.sleep(min(float(m.group(1)) + 1 if m else 10, 25, max(0, deadline - time.time() - 5)))
                continue
            if r.status_code >= 500:
                time.sleep(min(2 ** attempt, 6))
                continue
            if r.status_code == 400 and "think" in low and use_think:
                use_think = False
                continue
            if r.status_code in (401, 403) and "api key" in low:
                return None, err
            break
    return None, err

def _json_from(resp):
    cands = (resp or {}).get("candidates") or []
    if not cands:
        return None, "Gemini ne jawab nahi diya"
    parts = ((cands[0] or {}).get("content") or {}).get("parts") or []
    txt = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
    txt = re.sub(r"```(?:json)?", "", txt).strip()
    i = txt.find("{")
    if i < 0:
        return None, f"Gemini ne JSON nahi diya (finish={cands[0].get('finishReason')})"
    try:
        obj, _ = json.JSONDecoder().raw_decode(txt[i:])
    except Exception:
        return None, "Gemini ka JSON adhura/kharab tha"
    return (obj, "") if isinstance(obj, dict) else (None, "Gemini ka JSON object nahi tha")

def ask_gemini(text, review=""):
    if not GEMINI_API_KEY:
        return None, "GEMINI_API_KEY set nahi hai"
    prompt = (PROMPT.replace("__NOW__", ist_now().strftime("%A %d/%m/%Y %H:%M"))
              .replace("__STATIONS__", "; ".join(f"{c}={n}" for c, n in STATIONS.items()))
              .replace("__MSG__", text + review))
    err = ""
    for th in (GEMINI_THINK, 0):                   # adhura/khali aaye to thinking band karke dobara
        t0 = time.time()
        print(f"🤖 Gemini ko bhej raha hoon ({'review' if review else 'pehli baar'}, thinking={th})")
        resp, err = _gemini_post(prompt, th, GEMINI_REVIEW_MODEL if review else None)
        print(f"🤖 Gemini ka jawab {'aaya' if resp else 'NAHI aaya'} ({time.time() - t0:.0f}s){'' if resp else ': ' + err}")
        if not resp:
            return None, err
        obj, err = _json_from(resp)
        if obj is not None:
            return obj, ""
        print(f"⚠️ {err} (thinking={th}) — dobara")
    return None, err

# ---- Gemini ke jawab ko saaf karna (sirf format; matlab Gemini ka hi rehta hai)
_COMPACT = {re.sub(r"[^A-Z]", "", f): f for fl in FIELDS.values() for f in fl}
_COMPACT.update({"NETCASH": "NET", "NATCASH": "NET", "ECASH": "UPI", "PLATFORM": "PF", "PFTKT": "PF", "PFTKTS": "PF",
                 "PLATFORMTKT": "PF", "PLATFORMTKTS": "PF", "CTKT": "C/TKT", "CPASS": "C/PASS", "MRAMT": "MR AMT"})

def canon_field(k):
    return _COMPACT.get(re.sub(r"[^A-Z]", "", str(k or "").upper()))

def normalize(raw):
    res = {"rev": {"PRS": {}, "UTS": {}}, "entries": [], "osop": [], "goods": [], "ignored": [],
           "unclear": [], "bad": [], "notes": []}
    seen, cells = set(), {}
    for e in raw.get("entries") or []:
        if not isinstance(e, dict):
            continue
        sheet = str(e.get("sheet") or "").upper().strip()[:3]
        stn = resolve_station(e.get("station")) or re.sub(r"[^A-Z0-9 ]", "", str(e.get("station") or "").upper()).strip()
        fld, v = canon_field(e.get("field")), clean_num(e.get("value"))
        if sheet not in FIELDS or not stn or fld is None or v is None:
            res["bad"].append(f"{sheet or '?'} {e.get('station')} {e.get('field')} = {e.get('value')}")
            continue
        sig = (sheet, stn, fld, v, re.sub(r"\W+", " ", str(e.get("src") or "")).strip().upper())
        if sig in seen:                                  # wahi number do baar likha → ek hi ginna
            continue
        seen.add(sig)
        res["entries"].append({"sheet": sheet, "station": stn, "field": fld, "value": v, "src": str(e.get("src") or "")})
        cells.setdefault((sheet, stn, fld), []).append(v)
    for (sheet, stn, fld), vals in cells.items():
        if fld in ("REF", "UPI"):                        # refund / digital: alag-alag numbers ka jod
            v = clean_num(sum(vals))
        else:
            v = vals[0]
            if len(set(vals)) > 1:
                res["notes"].append(f"{stn} {sheet} {fld}: do alag value mili {vals} — pehli rakhi")
        res["rev"][sheet].setdefault(stn, {})[fld] = v
    for o in raw.get("osop") or []:
        if isinstance(o, dict):
            stn = resolve_station(o.get("station"))
            if stn:
                res["osop"].append({**o, "station": stn})
    res["goods"] = [g for g in (raw.get("goods") or []) if isinstance(g, dict)]
    res["ignored"] = [i for i in (raw.get("ignored") or []) if isinstance(i, dict)]
    un = raw.get("unclear") or []
    res["unclear"] = [str(x) for x in (un if isinstance(un, list) else [un])]
    return res

# ---- hisaab: message ka har number entries/ignored me aaya? (kuch gum ho to Gemini se dobara padhwate hain)
_DATE_RE = re.compile(r"\b\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}\b")
_SKIP_LINE = re.compile(r"\b(WAGONS?|WGNS?|OSOP|LINE|EX|PLACED|UNITS?|TIME|HRS?)\b", re.I)

_CHAT_HDR = re.compile(r"^\s*(?:\[[^\]\n]{3,40}\]|\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4},?\s+\d{1,2}[:.]\d{2}(?::\d{2})?\s*(?:[APap]\.?[Mm]\.?)?\s*-)\s*[^:\n]{1,80}?:\s*")

def message_numbers(text):
    out = []
    for ln in str(text or "").splitlines():
        ln = _CHAT_HDR.sub("", ln.replace("_", " "), count=1)   # "[14/12, 3:45 pm] Sender:" header data nahi hai; "Date____15/12/26" me _ alag
        if _SKIP_LINE.search(ln):
            continue
        t = _DATE_RE.sub(" ", ln)
        if re.search(r"\b(DATE|DATED|DT)\b", t, re.I):
            t = re.sub(r"\b\d{1,2}\s*[/.\-]\s*\d{1,2}\b", " ", t)
        t = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", t)
        t = re.sub(r"^\W*\d{1,2}\s*[).:]\s+", " ", t)
        for x in re.findall(r"\d[\d,]*(?:\.\d+)?", t):
            v = clean_num(x)
            if v:
                out.append((float(v), ln.strip()))
    return out

def unaccounted(text, res):
    if not res["entries"]:
        return []
    left = message_numbers(text)
    used = [e["value"] for e in res["entries"]] + [clean_num(i.get("value")) for i in res["ignored"]]
    for u in res["unclear"]:
        used += [clean_num(x) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", _DATE_RE.sub(" ", u))]
    for v in used:
        if v is None:
            continue
        for i, (n, _l) in enumerate(left):
            if abs(n - float(v)) < 0.005:
                left.pop(i)
                break
    return left

def problems(text, res):
    p = [f"invalid entry (unknown sheet/station/field/value): {b}" for b in res["bad"]]
    p += [f"the number {fmt(n)} on the line \"{ln[:70]}\" is neither in entries nor in ignored" for n, ln in unaccounted(text, res)]
    p += [f"you marked this unclear: {u[:90]}" for u in res["unclear"]]
    return p

def review_note(res, probs):
    prev = json.dumps({k: res[k] for k in ("entries", "osop", "goods", "ignored", "unclear")}, default=str)
    return ("\n\n[REVIEW - not part of the message] Your earlier reading was:\n" + prev +
            "\nA checker found these problems:\n- " + "\n- ".join(probs) +
            "\nRead the WHOLE message again, line by line, and decide each number by its meaning (typos like NAT CASH = net cash, "
            "PF TKTS = platform tickets, pairs like 29/46 = two numbers are all normal). Return the COMPLETE corrected JSON "
            "in the same format. Use only the exact field names; every number needs one entry or an ignored item with a reason.")

def read_message(text):
    """Gemini se padhwao; kuch gum/ghalat lage to ek baar review. (result, notes) lautata hai; result None => Gemini fail."""
    raw, err = ask_gemini(text)
    if raw is None:
        return None, [f"Gemini: {err}"]
    res = normalize(raw)
    probs = problems(text, res)
    if probs:
        print("🔁 Review ke liye dobara Gemini:", probs)
        raw2, err2 = ask_gemini(text, review_note(res, probs))
        if raw2 is not None:
            res2 = normalize(raw2)
            p2 = problems(text, res2)
            if len(p2) < len(probs) or (len(p2) == len(probs) and len(res2["entries"]) > len(res["entries"])):
                res, probs = res2, p2
    notes = list(res["notes"])
    for n, ln in unaccounted(text, res):
        notes.append(f"⚠️ {fmt(n)} (line '{ln[:40]}') message me tha par kisi field me nahi gaya — check karein")
    notes += [f"⚠️ samajh nahi aaya: {u[:80]}" for u in res["unclear"]]
    notes += [f"⚠️ galat entry chhodi: {b}" for b in res["bad"]]
    print("✅ Gemini ne padha:", json.dumps({k: res[k] for k in ("rev", "osop", "goods")}, ensure_ascii=False, default=str))
    return res, list(dict.fromkeys(notes))

# ==============================================
# SHEET LIKHNA (Gemini ne jo kaha, wahi cell me)
# ==============================================
import math

def _find_group_row(matrix, code, name_cols, r1, r2):
    for r in range(r1, min(r2, len(matrix)) + 1):
        row = matrix[r - 1]
        for c in name_cols:
            if len(row) >= c and str(row[c - 1]).strip() and resolve_station(row[c - 1]) == code:
                return r
    return None

def _station_rows(matrix):
    """Normal stations: naam column B (row 3 se) ya column C (row 30-55). {code: (row, 'B'/'C')}"""
    m = {}
    def add(val, row, col):
        raw = str(val).strip().upper()
        if raw and raw not in ("STN", "S/N", "TOTAL", "LINK"):
            m.setdefault(raw, (row, col))
            code = resolve_station(raw)
            if code:
                m.setdefault(code, (row, col))
    for i in range(2, min(60, len(matrix))):
        add(matrix[i][1] if len(matrix[i]) > 1 else "", i + 1, "B")
    for i in range(29, min(55, len(matrix))):
        add(matrix[i][2] if len(matrix[i]) > 2 else "", i + 1, "C")
    return m

def update_revenue(rev):
    lines = []
    with write_lock():
        sh = get_spreadsheet()
        if not sh:
            return False, ["❌ Google Sheet connect nahi ho payi (credentials/sheet name check karein)"]
        try:
            try:
                ws = get_ws("UTS&PRS")
            except gspread.WorksheetNotFound:
                ws = sh.sheet1
            matrix = gs(ws.get_all_values)
        except Exception as e:
            reset_caches()
            return False, [f"❌ Sheet read error: {e}"]
        srow = _station_rows(matrix)
        cur = lambda r, c: matrix[r - 1][c - 1] if r <= len(matrix) and c <= len(matrix[r - 1]) else ""
        updates, queued, wrote, same = [], {}, {}, {}
        for sheet in ("PRS", "UTS"):
            for stn, flds in rev.get(sheet, {}).items():
                if stn in GROUP_A:
                    row, cols, where = _find_group_row(matrix, stn, GROUP_A_NAME_COLS, *GROUP_A_ROWS), GROUP_A_COLS, "C36:C47"
                elif stn in GROUP_B:
                    if sheet == "PRS":
                        lines.append(f"❌ PRS {stn}: ye station sheet me sirf UTS me hai")
                        continue
                    row, cols, where = _find_group_row(matrix, stn, GROUP_B_NAME_COLS, *GROUP_B_ROWS), GROUP_B_COLS, "M31:M47"
                else:
                    row, namecol = srow.get(stn, (None, None))
                    cols = PRS_COLS if sheet == "PRS" else (C_COL_UTS if namecol == "C" else UTS_COLS)
                    where = "B/C column"
                if not row:
                    lines.append(f"❌ {sheet} {stn}: sheet me {where} me station nahi mila")
                    continue
                for fld, v in flds.items():
                    if v == 0 or (v < 0 and fld != "NET"):
                        continue
                    col = cols.get(fld)
                    if not col:
                        lines.append(f"ℹ️ {stn}: {sheet} me {fld} ka column nahi — skip kiya")
                        continue
                    old, a1 = cur(row, col), rowcol_to_a1(row, col)
                    if a1 in queued:
                        if abs(queued[a1] - v) > 0.005:
                            lines.append(f"⚠️ {a1}: ek hi cell ke liye do alag value ({queued[a1]} / {v}) — pehli rakhi")
                        continue
                    if cell_empty(old):
                        queued[a1] = v
                        updates.append({"range": a1, "values": [[v]]})
                        wrote.setdefault((sheet, stn), []).append(fld)
                    else:
                        ov = clean_num(old)
                        if ov is not None and abs(ov - v) < 0.005:
                            same.setdefault((sheet, stn), []).append(fld)
                        else:
                            lines.append(f"⚠️ {sheet} {stn} {fld}: sheet me {old} pehle se hai, naya {fmt(v)} — overwrite nahi kiya")
        if updates:
            try:
                commit(ws, updates, "UTS&PRS")
            except Exception as e:
                reset_caches()
                return False, [f"❌ Sheet write fail: {e}"]
    out = [f"✅ {stn} {sheet.lower()}: {', '.join(f)}" for (sheet, stn), f in wrote.items()]
    out += [f"↩️ {stn} {sheet.lower()}: pehle se bhara (same value) — {', '.join(f)}" for (sheet, stn), f in same.items()]
    return True, out + lines

def osop_units(amount):
    a = clean_num(amount)
    return None if a is None or a <= 0 else max(1, math.ceil((a - 50) / 100))     # 1-150 → 1, 151 → 2 ...

def update_osop(entries):
    lines = []
    with write_lock():
        try:
            ws = get_ws("OSOP")
            if ws is None:
                return False, ["❌ OSOP: Google Sheet connect nahi ho payi"]
            matrix = [list(r) for r in gs(ws.get_all_values)]
        except gspread.WorksheetNotFound:
            return False, ["❌ 'OSOP' tab sheet me nahi mili"]
        except Exception as e:
            reset_caches()
            return False, [f"❌ OSOP read error: {e}"]
        if len(matrix) < 6:
            return False, ["❌ OSOP tab me header/station rows nahi mili"]
        row5, date_cols, c = matrix[4], {}, 3                # row 5: C se (amount, unit) ke jode, har jode ke upar date
        while c <= max(len(row5), 40):
            raw = row5[c - 1] if c - 1 < len(row5) else ""
            if not str(raw).strip() and c < len(row5):
                raw = row5[c]
            d = parse_date(raw)
            if d:
                date_cols[d] = (c, c + 1)
            c += 2
        if not date_cols:
            return False, ["❌ OSOP: row 5 me date columns nahi mile"]
        srows = {}
        for r in range(6, len(matrix) + 1):
            code = resolve_station(matrix[r - 1][1]) if len(matrix[r - 1]) > 1 and str(matrix[r - 1][1]).strip() else None
            if code:
                srows.setdefault(code, []).append(r)
        cur = lambda r, c: matrix[r - 1][c - 1] if r <= len(matrix) and c <= len(matrix[r - 1]) else ""
        def put(r, c, v):
            while len(matrix) < r:
                matrix.append([])
            while len(matrix[r - 1]) < c:
                matrix[r - 1].append("")
            matrix[r - 1][c - 1] = v
        updates = []
        for e in entries:
            code, d = e["station"], parse_date(e.get("date")) or ist_now().date()
            label = f"OSOP {code} {d.strftime('%d/%m')}"
            if code not in srows:
                lines.append(f"❌ {label}: sheet me station nahi mila")
                continue
            if d not in date_cols:
                lines.append(f"❌ {label}: row 5 me ye date nahi hai")
                continue
            ca, cu = date_cols[d]
            amt = clean_num(e.get("amount"))
            if amt is not None and any(clean_num(cur(r, ca)) == amt for r in srows[code]):
                lines.append(f"↩️ {label}: {amt} pehle se likha hai")
                continue
            row = next((r for r in srows[code] if cell_empty(cur(r, ca)) and cell_empty(cur(r, cu))), None) \
                or next((r for r in srows[code] if cell_empty(cur(r, ca))), None)
            if row is None:
                lines.append(f"⚠️ {label}: cells pehle se bhare hain — overwrite nahi kiya")
                continue
            unit = clean_num(e.get("unit")) or osop_units(amt)
            wrote = []
            if amt and cell_empty(cur(row, ca)):
                updates.append({"range": rowcol_to_a1(row, ca), "values": [[amt]]}); put(row, ca, amt); wrote.append(f"₹{amt}")
            if unit is not None and cell_empty(cur(row, cu)):
                updates.append({"range": rowcol_to_a1(row, cu), "values": [[unit]]}); put(row, cu, unit); wrote.append(f"unit {unit}")
            if wrote:
                lines.append(f"✅ {label}: {', '.join(wrote)}")
        if updates:
            try:
                commit(ws, updates, "OSOP")
            except Exception as e:
                reset_caches()
                return False, lines + [f"❌ OSOP write fail: {e}"]
    return True, lines

def _is_container(commodity, wtype):
    toks = set(re.split(r"[^A-Z0-9]+", str(wtype or "").upper()))
    return "CONTAINER" in str(commodity or "").upper() or "CONTAINER" in str(wtype or "").upper() or bool(toks & CONTAINER_WAGON_CODES)

def iwow_free_time(wagons, commodity="", wtype=""):
    w = clean_num(wagons)
    w = int(w) if w is not None else 42
    c = str(commodity or "").upper()
    if w >= 46: return "11 HRS"
    if "NAPHTHA" in c or "NAPTHA" in c: return "8 HRS"
    if _is_container(c, wtype): return "3 HRS"
    if w <= 20: return "5 HRS"
    if w <= 30: return "7 HRS"
    return "9 HRS"

def _iwow_key(to, commodity, wagons, ptime, pdate):
    w = clean_num(wagons)
    return (str(to or "").strip().upper(), str(commodity or "").strip().upper(), int(w) if w is not None else "",
            ptime.strftime("%H:%M") if ptime else "", pdate.isoformat() if pdate else "")

def _norm_line(ln):
    nums = re.findall(r"\d+", str(ln or ""))
    return ",".join(str(n) for n in sorted({int(x) for x in nums})) if nums else str(ln or "").strip().upper()

def _clean_remark(t):
    t = re.sub(r"\s+", " ", re.sub(r"[\r\n]+", "; ", str(t or ""))).lower().strip(" ;,.-:*")
    return t[:120].strip(" ;,.")

def update_iwow(entries):
    lines = []
    with write_lock():
        try:
            ws = get_ws("IWOW")
            if ws is None:
                return False, ["❌ IWOW: Google Sheet connect nahi ho payi"]
            try:
                matrix = gs(ws.get_all_values, value_render_option="UNFORMATTED_VALUE")
            except TypeError:
                matrix = gs(ws.get_all_values)
        except gspread.WorksheetNotFound:
            return False, ["❌ 'IWOW' tab sheet me nahi mili"]
        except Exception as e:
            reset_caches()
            return False, [f"❌ IWOW read error: {e}"]
        cell = lambda r, c: matrix[r - 1][c - 1] if r <= len(matrix) and c <= len(matrix[r - 1]) else ""
        free = lambda r: all(cell_empty(cell(r, c)) for c in IWOW_CORE_COLS)
        row = 4
        while row <= len(matrix) and not free(row):
            row += 1
        now = ist_now()
        today, yesterday, tomorrow = now.date(), now.date() - timedelta(days=1), now.date() + timedelta(days=1)
        existing = {}
        for r in range(4, len(matrix) + 1):
            if not cell_empty(cell(r, 2)):
                existing.setdefault(_iwow_key(cell(r, 2), cell(r, 5), cell(r, 6), parse_time(cell(r, 11)), parse_date(cell(r, 12))), r)
        new_rows, updates = set(), []
        for e in entries:
            frm, to = str(e.get("from_stn") or "").strip().upper(), str(e.get("to_stn") or "").strip().upper()
            frm, to = resolve_station(frm) or frm, resolve_station(to) or to
            wagons = clean_num(e.get("wagons"))
            ptime, pdate = parse_time(e.get("placement_time")), parse_date(e.get("placement_date"))
            commodity = str(e.get("commodity") or "").strip().upper()
            wtype = str(e.get("wagon_type") or "").strip().upper()
            party = str(e.get("party") or "").strip().upper()
            line, remark = _norm_line(e.get("line")), _clean_remark(e.get("remark"))
            label = f"IWOW {frm or '?'}→{to or '?'} {wagons if wagons is not None else '?'}W {commodity}".strip()
            if not to:
                lines.append(f"⏭️ {label}: station (to_stn) samajh nahi aaya")
                continue
            if not pdate:                       # date na likhi ho: time abhi se aage ka ho to kal ka, warna aaj ka
                pdate = yesterday if (ptime and datetime.combine(today, ptime) > now + timedelta(minutes=5)) else today
            reason = ""
            if pdate == today:
                if ptime and datetime.combine(pdate, ptime) > now + timedelta(minutes=5):
                    reason = f"placement time {ptime.strftime('%H:%M')} abhi (IST {now.strftime('%H:%M')}) se aage ka hai"
            elif pdate == yesterday:
                if ptime and ptime >= dt_time(22, 0) and now.time() < dt_time(IWOW_GRACE_HOUR, 0):
                    pass
                elif not ptime:
                    reason = "kal ki date bina time ke"
                elif ptime < dt_time(22, 0):
                    reason = f"kal ki date, time {ptime.strftime('%H:%M')} (22:00 se pehle)"
                else:
                    reason = f"kal raat ka data, par grace time ({IWOW_GRACE_HOUR}:00 IST) nikal gaya"
            elif pdate == tomorrow:
                if not (ptime and datetime.combine(pdate, ptime) <= now + timedelta(minutes=30)):
                    reason = "agli date ka pre-report"
            else:
                reason = f"date range se bahar ({pdate.strftime('%d/%m/%Y')})"
            if reason:
                lines.append(f"⏭️ {label}: {reason}")
                continue
            if _is_container(commodity, wtype):
                commodity, wtype = "CONTAINER", wtype or "CONTAINER"
            key = _iwow_key(to, commodity, wagons, ptime, pdate)
            if key in existing:
                erow = existing[key]
                if remark and erow and erow not in new_rows and cell_empty(cell(erow, IWOW_REMARK_COL)):
                    updates.append({"range": rowcol_to_a1(erow, IWOW_REMARK_COL), "values": [[remark]]})
                    lines.append(f"↩️ {label}: sheet me pehle se hai — remark column X me likha: {remark}")
                else:
                    lines.append(f"↩️ {label}: sheet me pehle se hai (duplicate nahi likha)")
                continue
            ftime = iwow_free_time(wagons, commodity, wtype)
            if not wtype:
                wtype = "BTPN" if "NAPHTHA" in commodity else ("BOXN" if "COAL" in commodity else "BCN")
            arr_t, arr_d = "", pdate.strftime(IWOW_DATE_FMT)
            if ptime:
                adt = datetime.combine(pdate, ptime) - timedelta(minutes=random.choice([25, 30, 35, 40]))
                arr_t, arr_d = adt.strftime("%H:%M"), adt.strftime(IWOW_DATE_FMT)
            while row <= len(matrix) and not free(row):
                row += 1
            vals = {2: to, 3: line, 4: wtype, 5: commodity, 6: wagons, 7: 0, 8: wagons, 9: arr_t, 10: arr_d,
                    11: ptime.strftime("%H:%M") if ptime else "", 12: pdate.strftime(IWOW_DATE_FMT),
                    18: ftime, 21: frm, 23: party, IWOW_REMARK_COL: remark}
            for col, v in vals.items():
                if v is not None and str(v).strip() != "":
                    updates.append({"range": rowcol_to_a1(row, col), "values": [[v]]})
            existing[key] = row
            new_rows.add(row)
            lines.append(f"✅ {label} line {line or '-'} → row {row} (free {ftime})" + (f" | remark: {remark}" if remark else ""))
            row += 1
        if updates:
            try:
                if row + 2 > ws.row_count and not is_dry():
                    gs(ws.add_rows, row + 2 - ws.row_count + 20)
                commit(ws, updates, "IWOW")
            except Exception as e:
                reset_caches()
                return False, [l for l in lines if not l.startswith("✅")] + [f"❌ IWOW write fail: {e}"]
    return True, lines

# ==============================================
# PIPELINE + WHATSAPP
# ==============================================
def process_text(text, dry=False):
    if dry:
        _dry.on, _dry.plan = True, []
    try:
        return _process_text(text)
    finally:
        _dry.on = False

def _process_text(text):
    res, notes = read_message(text)
    if res is None:
        return "❌ " + "; ".join(notes) + " — thodi der baad ye message dobara bhejein"
    if not (res["rev"]["PRS"] or res["rev"]["UTS"] or res["osop"] or res["goods"]):
        return "⚠️ Data samajh nahi aaya. Message check karke dobara bhejiye." + "".join(f"\nℹ️ {n}" for n in notes)
    lines = []
    for fn, payload, name in ((update_revenue, res["rev"] if (res["rev"]["PRS"] or res["rev"]["UTS"]) else None, "UTS/PRS"),
                              (update_osop, res["osop"], "OSOP"), (update_iwow, res["goods"], "IWOW")):
        if not payload:
            continue
        try:
            print(f"✍️ {name}: sheet me likh raha hoon...")
            t_w = time.time()
            ok, rep = run_with_deadline(name, fn, payload, timeout=SHEET_OP_TIMEOUT)
            print(f"✍️ {name}: {time.time() - t_w:.1f}s me ho gaya")
            lines += rep
            if not ok and not any("❌" in x for x in rep):
                lines.append(f"❌ {name} update fail")
        except Exception as e:
            print(f"❌ {name} crashed: {type(e).__name__}: {e}")
            reset_caches()
            lines.append(f"❌ {name} update fail: {e}")
    lines += [f"ℹ️ {n}" for n in notes]
    return "\n".join(lines) if lines else "⚠️ Kuch update nahi hua."

def succeeded(summary):
    s = str(summary or "")
    return bool(s.strip()) and "❌" not in s and "Data samajh nahi aaya" not in s and "Kuch update nahi hua" not in s

_REPLY_LOCK, _LAST_REPLY = threading.Lock(), {}

def send_whatsapp(to, text, phone_id=None):
    pid = str(phone_id or PHONE_NUMBER_ID or "").strip()
    if not (SEND_REPLY and WHATSAPP_TOKEN and pid and to):
        print(f"ℹ️ Reply skip: SEND_REPLY={SEND_REPLY} token={bool(WHATSAPP_TOKEN)} phone_id={pid or 'missing'}")
        return False
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{pid}/messages"
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}", "Content-Type": "application/json"}
    chunks, cur_c = [], ""
    for ln in str(text).split("\n"):
        if len(cur_c) + len(ln) + 1 > 3800 and cur_c:
            chunks.append(cur_c); cur_c = ""
        cur_c += ln[:3800] + "\n"
    chunks.append(cur_c.rstrip("\n"))
    with _REPLY_LOCK:
        for ch in chunks:
            time.sleep(max(0, _LAST_REPLY.get(to, 0) + 2 - time.time()))
            for attempt in range(3):
                try:
                    r = requests.post(url, headers=headers, timeout=30, json={
                        "messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": ch}})
                except Exception as e:
                    print(f"❌ WhatsApp reply exception: {e}")
                    time.sleep(2)
                    continue
                _LAST_REPLY[to] = time.time()
                if r.status_code < 300:
                    break
                print(f"❌ WhatsApp reply error {r.status_code}: {r.text[:300]}")
                if '"code":131056' in r.text.replace(" ", "") or '"code":130429' in r.text.replace(" ", ""):
                    time.sleep(7)
                    continue
                break
    return True

def handle_message(text, reply_to=None, phone_id=None, msg_id=None):
    t0 = time.time()
    try:
        with _IDS_LOCK:                                   # purane IDs startup me load hote hain; yahan sheet ka intezaar nahi
            seen = msg_id in _DONE
            if seen:
                _PENDING.discard(msg_id)
        if seen:
            print(f"↩️ Message {msg_id} pehle process ho chuka hai — skip")
            return "skip"
        print(f"⚙️ Processing shuru ({len(text)} akshar)")
        summary = process_text(text)
    except BaseException as e:
        print(f"❌ process error: {type(e).__name__}: {e}")
        summary = f"❌ Processing me error aaya: {e}"
    RECENT_LOG.append({"time_ist": ist_now().strftime("%d/%m %H:%M:%S"), "secs": round(time.time() - t0, 1),
                       "text": str(text)[:300], "result": summary[:600]})
    del RECENT_LOG[:-40]
    print(f"📝 Summary ({time.time() - t0:.0f}s me poora):\n" + summary)
    finish_id(msg_id, succeeded(summary))
    if reply_to:
        send_whatsapp(reply_to, summary, phone_id)
    return summary

EXECUTOR = ThreadPoolExecutor(max_workers=max(1, MSG_WORKERS), thread_name_prefix="msg")

def _message_text(m):
    t = m.get("type")
    if t == "text":
        return ((m.get("text") or {}).get("body") or "").strip()
    if t in ("image", "document", "video", "audio"):
        return ((m.get(t) or {}).get("caption") or "").strip()
    if t == "button":
        return ((m.get("button") or {}).get("text") or "").strip()
    if t == "interactive":
        ir = m.get("interactive") or {}
        return ((ir.get("button_reply") or ir.get("list_reply") or {}).get("title") or "").strip()
    return ""

@app.route("/", methods=["GET"])
def home():
    return "Bot is running ✅", 200

@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "time_ist": ist_now().strftime("%d/%m/%Y %H:%M")}), 200

@app.route("/recent", methods=["GET"])
def recent():
    """Pichle 40 messages ka natija: /recent?token=<VERIFY_TOKEN>"""
    if not VERIFY_TOKEN or request.args.get("token") != VERIFY_TOKEN:
        return "Forbidden", 403
    return jsonify(RECENT_LOG), 200

@app.route("/webhook", methods=["GET"])
def webhook_verify():
    if (request.args.get("hub.mode") == "subscribe" and request.args.get("hub.challenge") and VERIFY_TOKEN
            and request.args.get("hub.verify_token") == VERIFY_TOKEN):
        return request.args.get("hub.challenge"), 200
    return "Forbidden", 403

@app.route("/webhook", methods=["POST"])
def webhook():
    payload = request.get_json(silent=True) or {}
    try:
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {}) or {}
                pid = (value.get("metadata") or {}).get("phone_number_id") or ""
                for m in value.get("messages", []):
                    text, mid = _message_text(m), m.get("id", "")
                    if not text:
                        print(f"ℹ️ Message type '{m.get('type')}' me text nahi — skip")
                        continue
                    print(f"📥 Message mila ({m.get('from')}): {text[:80]!r}")
                    if already_done(mid):
                        print("↩️ Ye message pehle process ho chuka hai — skip")
                        continue
                    try:
                        EXECUTOR.submit(handle_message, text, m.get("from"), pid or None, mid)
                    except Exception:
                        finish_id(mid, False)
                        raise
    except Exception as e:
        print(f"❌ Webhook error: {e}")
    return jsonify({"status": "ok"}), 200

def _json_out(obj, code=200):
    return app.response_class(json.dumps(obj, ensure_ascii=False, indent=1, default=str),
                              mimetype="application/json; charset=utf-8", status=code)

def sheet_report():
    """Sheet / tabs / stations ka check: kya bot sheet me har station ki row dhundh sakta hai?"""
    out = {"sheet_name": SHEET_NAME}
    sh = get_spreadsheet()
    if not sh:
        out["error"] = "Google Sheet khuli hi nahi — GOOGLE_CREDENTIALS / sheet ka naam / sheet ko service-account email se share karna check karein"
        return out
    tabs = [w.title for w in gs(sh.worksheets)]
    out["tabs"] = tabs
    out["missing_tabs"] = [t for t in ("UTS&PRS", "OSOP", "IWOW") if t not in tabs]
    if "UTS&PRS" in tabs:
        matrix = gs(get_ws("UTS&PRS").get_all_values)
        rows = _station_rows(matrix)
        found, missing = [], []
        for code in STATIONS:
            if code in GROUP_A:
                ok = _find_group_row(matrix, code, GROUP_A_NAME_COLS, *GROUP_A_ROWS)
            elif code in GROUP_B:
                ok = _find_group_row(matrix, code, GROUP_B_NAME_COLS, *GROUP_B_ROWS)
            else:
                ok = rows.get(code)
            (found if ok else missing).append(code)
        out["stations_found_in_sheet"] = len(found)
        out["stations_NOT_found_in_sheet"] = missing
    return out

@app.route("/diag", methods=["GET"])
def diag():
    """Poori jaanch: /diag?token=<VERIFY_TOKEN>  (Gemini + Google Sheet + tabs + stations)"""
    if not VERIFY_TOKEN or request.args.get("token") != VERIFY_TOKEN:
        return "Forbidden", 403
    out = {"time_ist": ist_now().strftime("%d/%m/%Y %H:%M:%S"), "gemini_key_set": bool(GEMINI_API_KEY),
           "google_credentials_set": bool(GOOGLE_CREDENTIALS_STR or GOOGLE_CREDENTIALS_B64),
           "send_reply": SEND_REPLY, "models": _gemini_models()}
    try:
        t0 = time.time()
        resp, err = _gemini_post('Reply with the JSON {"ok": true}', 0)
        out["gemini"] = f"ok in {time.time() - t0:.1f}s" if resp else f"FAIL: {err}"
    except Exception as e:
        out["gemini"] = f"FAIL: {type(e).__name__}: {e}"
    try:
        out["sheet"] = run_with_deadline("diag-sheet", sheet_report, timeout=60)
    except Exception as e:
        out["sheet"] = f"FAIL: {type(e).__name__}: {e}"
    return _json_out(out)

@app.route("/test", methods=["GET", "POST"])
def test_message():
    """Bina WhatsApp ke test: /test?token=<VERIFY_TOKEN>&text=<message>  (POST me body bhi chalegi).
    Default me sirf DIKHATA hai ki kaunsa number kis cell me jayega; asli likhne ke liye &write=1 lagayein."""
    if not VERIFY_TOKEN or request.args.get("token") != VERIFY_TOKEN:
        return "Forbidden", 403
    text = (request.values.get("text") or request.get_data(as_text=True) or "").strip()
    if not text:
        return _json_out({"error": "text do: /test?token=...&text=..."}, 400)
    write = request.args.get("write") == "1"
    summary = process_text(text, dry=not write)
    return _json_out({"mode": "ASLI LIKHA" if write else "DRY-RUN (kuch likha nahi)", "summary": summary.split("\n"),
                      "cells_plan": list(getattr(_dry, "plan", [])) if not write else []})

def startup():
    print("========== STARTUP ==========")
    print(f"SHEET={SHEET_NAME} | GEMINI_KEY={bool(GEMINI_API_KEY)} models={_gemini_models()} | CREDS={bool(GOOGLE_CREDENTIALS_STR or GOOGLE_CREDENTIALS_B64)}")
    print(f"WA_REPLY={SEND_REPLY and bool(WHATSAPP_TOKEN)} | IST={ist_now().strftime('%Y-%m-%d %H:%M:%S')} | workers={MSG_WORKERS}")
    def _boot_check():
        try:
            rep_ = run_with_deadline("boot-sheet-check", sheet_report, timeout=60)
            if rep_.get("error") or rep_.get("missing_tabs") or rep_.get("stations_NOT_found_in_sheet"):
                print("🚨 SHEET CHECK:", json.dumps(rep_, ensure_ascii=False))
            else:
                print(f"✅ Sheet theek: {rep_.get('stations_found_in_sheet')} stations mile, tabs {rep_.get('tabs')}")
        except Exception as e:
            print(f"🚨 Sheet check fail: {type(e).__name__}: {e}")
        try:
            run_with_deadline("load-done-ids", load_done_ids, timeout=40)
        except Exception as e:
            print(f"⚠️ purane message IDs load nahi hue ({type(e).__name__}) — duplicate se bachav cell-level par rahega")
    threading.Thread(target=_boot_check, daemon=True).start()        # port turant khule, sheet baad me

startup()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
