import os
import sys
import re
import json
import time
import base64
import threading
import contextlib
import requests
import gspread
import fcntl
import random
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, time as dt_time
from gspread.utils import rowcol_to_a1
from google.oauth2.service_account import Credentials
from flask import Flask, request, jsonify

# Force IPv4 (Render par IPv6 problem)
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
# ENV
# ==============================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
SHEET_NAME = os.environ.get("GOOGLE_SHEET_NAME") or os.environ.get("SHEET_NAME", "Commercial Position TSK Div NEW")
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN") or os.environ.get("SECRET_TOKEN", "")
WHATSAPP_TOKEN = os.environ.get("META_TOKEN") or os.environ.get("WHATSAPP_TOKEN") or os.environ.get("BOT_TOKEN") or ""
PHONE_NUMBER_ID = (os.environ.get("PHONE_NUMBER_ID") or os.environ.get("WHATSAPP_PHONE_NUMBER_ID") or "").strip()
GOOGLE_CREDENTIALS_B64 = os.environ.get("GOOGLE_CREDENTIALS_B64", "")
GOOGLE_CREDENTIALS_STR = os.environ.get("GOOGLE_CREDENTIALS", "")

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_TIMEOUT = int(os.environ.get("GEMINI_TIMEOUT", "45"))
SEND_REPLY = os.environ.get("SEND_REPLY", "0") != "0"
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v20.0")

LEASE_SECS = 100
SHEET_OP_TIMEOUT = 75
BATCH_WINDOW = 3.0
MSG_WORKERS = 3

SHEET_LOCK_FILE = "/tmp/sheet_update.lock"
OSOP_LOCK_FILE = "/tmp/osop_update.lock"
IWOW_LOCK_FILE = "/tmp/iwow_update.lock"
IWOW_GRACE_HOUR = 2
IWOW_CORE_COLS = (2, 5, 6, 11, 12)
IWOW_REMARK_COL = 24
IWOW_ZERO_COL = 7
IWOW_DATE_FMT = "%d-%m-%y"

# ==============================================
# STATION MAPPING
# ==============================================
STATION_ALIASES = {
    "DBRT": ["DBRT", "DIBRUGARH TOWN"], "DBRG": ["DBRG", "DIBRUGARH", "DIBRUGARH JN"],
    "NTSK": ["NTSK", "NEW TINSUKIA", "NEW TINSUKIA JN", "NEWTINSUKIA"],
    "TSK": ["TSK", "TINSUKIA", "TINSUKIA JN"], "MXN": ["MXN", "MARIANI", "MARIANI JN"],
    "JTTN": ["JTTN", "JORHAT TOWN", "JORHAT"], "SRTN": ["SRTN", "SIBSAGAR TOWN", "SIVASAGAR"],
    "SLGR": ["SLGR", "SIMALUGURI"], "GLGT": ["GLGT", "GOLAGHAT"], "MRHT": ["MRHT", "MORANHAT"],
    "NAM": ["NAM", "NAMRUP"], "NHK": ["NHK", "NAHARKATIYA"], "FKG": ["FKG", "FURKATING"],
    "AGI": ["AGI", "AMGURI"], "DJG": ["DJG", "DULIAJAN"], "LEDO": ["LEDO"],
    "MRG": ["MRG", "MARGHERITA"], "DBY": ["DBY", "DIGBOI"], "MJN": ["MJN", "MAKUM"],
    "TTB": ["TTB", "TITABAR"], "BOJ": ["BOJ", "BHOJO"], "BFD": ["BFD", "BORHAT"],
    "SPK": ["SPK", "SAPEKHATI"], "CHB": ["CHB", "CHABUA"], "SPTR": ["SPTR", "SILAPATHAR"],
    "DMC": ["DMC", "DHEMAJI"], "MZS": ["MZS", "MURKONGSELEK"], "NLP": ["NLP", "NORTH LAKHIMPUR"],
    "LBI": ["LBI", "LILABARI"], "BGND": ["BGND", "BAGINADI"], "LMY": ["LMY", "LAIMEKURI"],
    "SRPN": ["SRPN", "SRIPANI"], "SMCP": ["SMCP", "SIMEN CHAPARI"], "TQM": ["TQM", "TELAM"],
    "GOM": ["GOM", "GOGAMUKH"], "BDLN": ["BDLN", "BORDOLONI"], "CKW": ["CKW", "CHALKHOA"],
    "LHL": ["LHL", "LAHOAL"], "DKM": ["DKM", "DIKOM"], "PNT": ["PNT", "PANITOLA"],
    "TII": ["TII", "TINGRAI"], "LXA": ["LXA", "LAKUA"], "SFR": ["SFR", "SAFRAI"],
    "SLX": ["SLX", "SELENG HAT"], "NMT": ["NMT", "NAMTIALI"], "ROING": ["ROING"],
    "TEZU": ["TEZU"], "CGF": ["CGF", "CHARIALI"], "DMGN": ["DMGN", "DHAMALGAON"],
    "TNGN": ["TNGN", "TANGANI"], "NSBG": ["NSBG", "NEW SISIBORGAON"], "KOWN": ["KOWN", "KHOWANG"],
    "NCH": ["NCH", "NAKACHARI"], "CMA": ["CMA", "CINNAMARA"], "KXL": ["KXL", "KAMARBANDHA ALI"],
    "BBGN": ["BBGN", "BARUA BAMUNGAON"], "BLMR": ["BLMR", "BHALUKMARA"], "NMGY": ["NMGY", "NUMALIGARH"],
    "KRHT": ["KRHT", "KHARAHAT"], "CCIB": ["CCIB"], "MRLB": ["MRLB", "MAL BAZAR"],
    "BLZ": ["BLZ", "BADARPUR"], "FCGC": ["FCGC", "FCI SIDING"], "KNNN": ["KNNN", "KANUN"]
}

STATION_OFFICIAL = {k: v[1] if len(v) > 1 else k for k, v in STATION_ALIASES.items()}

# Sheet column mapping
PRS_COLS = {"TKT": 4, "PASS": 5, "C/TKT": 6, "C/PASS": 7, "REF": 8, "NET": 9, "VCH": 10, "POS": 11, "UPI": 12}
UTS_COLS = {"PF": 14, "TKT": 16, "PASS": 17, "NET": 18, "MR": 19, "MR AMT": 20, "UPI": 21}

GROUP_A = {"CGF", "DMGN", "TNGN", "NSBG", "KOWN", "NCH", "CMA", "KXL", "BBGN", "BLMR", "NMGY", "KRHT"}
GROUP_A_COLS = {"TKT": 4, "PASS": 5, "NET": 9, "UPI": 12}
GROUP_A_ROWS = (36, 47)

GROUP_B = {"LBI", "BGND", "LMY", "SRPN", "SMCP", "TQM", "GOM", "BDLN", "CKW", "LHL", "DKM", "PNT", "TII", "LXA", "SFR", "SLX", "NMT"}
GROUP_B_COLS = {"PF": 14, "TKT": 16, "PASS": 17, "NET": 18, "MR": 19, "MR AMT": 20, "UPI": 21}
GROUP_B_ROWS = (31, 47)

# ==============================================
# HELPERS
# ==============================================
def ist_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
    except:
        return datetime.utcnow() + timedelta(hours=5, minutes=30)

def resolve_station(name):
    if not name:
        return None
    n = re.sub(r'[^A-Z0-9 ]', ' ', str(name).upper()).strip()
    n = re.sub(r'\s+', ' ', n)
    if n in STATION_ALIASES:
        return n
    for code, aliases in STATION_ALIASES.items():
        if n in aliases or n.replace(" ", "") in [a.replace(" ", "") for a in aliases]:
            return code
    return None

def clean_num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(str(v).replace(",", "").replace("₹", "").strip())
        return int(f) if f.is_integer() else round(f, 2)
    except:
        return None

def is_empty(val):
    s = str(val or "").strip().replace(",", "").replace(" ", "").lower()
    return s in ("", "-", "0", "0.0", "nil", "none", "n/a", "null")

# ==============================================
# GOOGLE SHEETS
# ==============================================
_GC = None
_SH = None
_WS_CACHE = {}
_GC_LOCK = threading.RLock()

def load_credentials():
    if GOOGLE_CREDENTIALS_B64:
        try:
            s = re.sub(r"\s+", "", GOOGLE_CREDENTIALS_B64.strip().strip("'\""))
            s += "=" * (-len(s) % 4)
            d = json.loads(base64.b64decode(s).decode())
            if "private_key" in d:
                d["private_key"] = d["private_key"].replace("\\n", "\n")
            return d
        except Exception as e:
            print(f"B64 credentials fail: {e}")
    if GOOGLE_CREDENTIALS_STR:
        try:
            d = json.loads(GOOGLE_CREDENTIALS_STR)
            if "private_key" in d:
                d["private_key"] = d["private_key"].replace("\\n", "\n")
            return d
        except:
            pass
    return None

def get_gc():
    global _GC
    with _GC_LOCK:
        if _GC:
            return _GC
        creds_dict = load_credentials()
        if not creds_dict:
            return None
        creds = Credentials.from_service_account_info(creds_dict, scopes=[
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive"
        ])
        _GC = gspread.authorize(creds)
        return _GC

def get_spreadsheet():
    global _SH
    with _GC_LOCK:
        if _SH:
            return _SH
        gc = get_gc()
        if not gc:
            return None
        try:
            _SH = gc.open(SHEET_NAME)
            return _SH
        except Exception as e:
            print(f"Sheet open error: {e}")
            return None

def get_ws(name):
    if name in _WS_CACHE:
        return _WS_CACHE[name]
    sh = get_spreadsheet()
    if not sh:
        return None
    try:
        ws = sh.worksheet(name)
        _WS_CACHE[name] = ws
        return ws
    except:
        return None

def get_uts_prs_sheet():
    return get_ws("UTS&PRS") or (get_spreadsheet().sheet1 if get_spreadsheet() else None)

# ==============================================
# GEMINI
# ==============================================
PROMPT = """You are a railway commercial data expert. Extract clean structured data from the WhatsApp message.

Return ONLY valid JSON in this exact format:

{
  "prs": {
    "STATION_CODE": {
      "TKT": number,
      "PASS": number,
      "C/TKT": number,
      "C/PASS": number,
      "REF": number,
      "NET": number,
      "VCH": number,
      "POS": number,
      "UPI": number
    }
  },
  "uts": {
    "STATION_CODE": {
      "PF": number,
      "TKT": number,
      "PASS": number,
      "NET": number,
      "MR": number,
      "MR AMT": number,
      "UPI": number
    }
  },
  "osop": [
    {"station": "CODE", "date": "DD/MM/YYYY", "amount": number, "unit": number}
  ],
  "goods": [
    {
      "from_stn": "CODE",
      "to_stn": "CODE",
      "wagons": number,
      "placement_time": "HH:MM",
      "placement_date": "DD/MM/YYYY",
      "commodity": "UPPERCASE",
      "line": "string",
      "party": "UPPERCASE",
      "wagon_type": "CODE",
      "weight": number,
      "freight": number,
      "remark": "short lowercase"
    }
  ]
}

Rules:
- Use only official station codes (e.g. LEDO, NTSK, DBRT).
- "NAT CASH", "NET CASH", "CASH" → NET
- "PF TKTS", "PF", "PLATFORM" → PF
- "UPI RFD", "POS RFD", "RFD CASH", "REFUND" → REF (add them together)
- "CANCEL TKT" / "C/TKT" → C/TKT
- "CANCEL PASS" / "C/PASS" → C/PASS
- NIL / NILL / - / blank = do not include that field
- Numbers only (no commas, no ₹)
- If multiple refunds, sum them under REF
- Keep empty objects/arrays if nothing found
- Do not invent data

STATION LIST:
__STATIONS__

MESSAGE:
__MSG__
"""

def call_gemini(msg):
    if not GEMINI_API_KEY:
        return None, "No GEMINI_API_KEY"

    stations = "\n".join(f"{k} = {v}" for k, v in STATION_OFFICIAL.items())
    prompt = PROMPT.replace("__STATIONS__", stations).replace("__MSG__", msg)

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 8192,
            "responseMimeType": "application/json"
        }
    }

    try:
        res = requests.post(url, json=payload, headers=headers, timeout=(8, GEMINI_TIMEOUT))
        if res.status_code != 200:
            return None, f"HTTP {res.status_code}: {res.text[:200]}"
        data = res.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        # Clean markdown if any
        text = re.sub(r'```json\s*|\s*```', '', text).strip()
        return json.loads(text), ""
    except Exception as e:
        return None, str(e)

# ==============================================
# SHEET WRITERS
# ==============================================
def update_uts_prs(data):
    sheet = get_uts_prs_sheet()
    if not sheet:
        return False, ["Sheet connect nahi hua"]

    matrix = sheet.get_all_values()
    updates = []
    lines = []

    def find_row(code, name_cols, r1, r2):
        for r in range(r1, min(r2, len(matrix)) + 1):
            for c in name_cols:
                if len(matrix[r-1]) >= c and resolve_station(matrix[r-1][c-1]) == code:
                    return r
        return None

    def get_station_row(code):
        # Normal stations in column B
        for i in range(2, min(60, len(matrix))):
            if resolve_station(matrix[i][1] if len(matrix[i]) > 1 else "") == code:
                return i + 1, "B"
        # Column C
        for i in range(29, min(55, len(matrix))):
            if resolve_station(matrix[i][2] if len(matrix[i]) > 2 else "") == code:
                return i + 1, "C"
        return None, None

    for kind, cols_map in [("prs", PRS_COLS), ("uts", UTS_COLS)]:
        for st, fields in (data.get(kind) or {}).items():
            code = resolve_station(st)
            if not code:
                lines.append(f"❌ {kind.upper()} {st}: station nahi mila")
                continue

            row = None
            cols = cols_map

            if code in GROUP_A:
                row = find_row(code, (3, 2), *GROUP_A_ROWS)
                cols = GROUP_A_COLS
            elif code in GROUP_B and kind == "uts":
                row = find_row(code, (13,), *GROUP_B_ROWS)
                cols = GROUP_B_COLS
            else:
                row, _ = get_station_row(code)

            if not row:
                lines.append(f"❌ {kind.upper()} {code}: row nahi mili")
                continue

            written = []
            for field, val in fields.items():
                num = clean_num(val)
                if num is None or num == 0:
                    continue
                col = cols.get(field)
                if not col:
                    continue
                cell_val = matrix[row-1][col-1] if len(matrix[row-1]) >= col else ""
                if is_empty(cell_val):
                    updates.append({"range": rowcol_to_a1(row, col), "values": [[num]]})
                    written.append(field)
                else:
                    lines.append(f"⚠️ {code} {field}: pehle se {cell_val} hai")

            if written:
                lines.append(f"✅ {code} {kind.upper()}: {', '.join(written)}")

    if updates:
        sheet.batch_update(updates)
    return True, lines

def update_osop(entries):
    if not entries:
        return True, []
    ws = get_ws("OSOP")
    if not ws:
        return False, ["OSOP tab nahi mili"]
    # Simple implementation - you can expand if needed
    return True, [f"OSOP: {len(entries)} entries (implement full if required)"]

def update_iwow(entries):
    if not entries:
        return True, []
    ws = get_ws("IWOW")
    if not ws:
        return False, ["IWOW tab nahi mili"]
    # Simple implementation
    return True, [f"IWOW: {len(entries)} entries (implement full if required)"]

# ==============================================
# MAIN PROCESS
# ==============================================
def process_message(text):
    print(f"\n📩 Message:\n{text[:300]}")
    data, err = call_gemini(text)
    if not data:
        return f"❌ Gemini error: {err}"

    # Clean stations
    for kind in ("prs", "uts"):
        cleaned = {}
        for st, fields in (data.get(kind) or {}).items():
            code = resolve_station(st)
            if code:
                cleaned[code] = {k: clean_num(v) for k, v in fields.items() if clean_num(v) is not None}
        data[kind] = cleaned

    lines = []
    ok1, l1 = update_uts_prs(data)
    lines.extend(l1)
    ok2, l2 = update_osop(data.get("osop", []))
    lines.extend(l2)
    ok3, l3 = update_iwow(data.get("goods", []))
    lines.extend(l3)

    if not any([data.get("prs"), data.get("uts"), data.get("osop"), data.get("goods")]):
        return "⚠️ Koi data nahi mila"

    return "\n".join(lines) if lines else "✅ Processed"

# ==============================================
# WHATSAPP
# ==============================================
def send_whatsapp(to, text, phone_id=None):
    pid = phone_id or PHONE_NUMBER_ID
    if not (SEND_REPLY and WHATSAPP_TOKEN and pid and to):
        return False
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{pid}/messages"
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}", "Content-Type": "application/json"}
    payload = {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text[:4000]}}
    try:
        r = requests.post(url, headers=headers, json=payload, timeout=20)
        return r.status_code < 300
    except:
        return False

# ==============================================
# WEBHOOK
# ==============================================
@app.route("/", methods=["GET"])
def home():
    return "Bot running ✅", 200

@app.route("/webhook", methods=["GET"])
def verify():
    if request.args.get("hub.mode") == "subscribe" and request.args.get("hub.verify_token") == VERIFY_TOKEN:
        return request.args.get("hub.challenge"), 200
    return "Forbidden", 403

@app.route("/webhook", methods=["POST"])
def webhook():
    payload = request.get_json(silent=True) or {}
    try:
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                pid = (value.get("metadata") or {}).get("phone_number_id")
                for m in value.get("messages", []):
                    text = (m.get("text") or {}).get("body", "").strip()
                    if not text:
                        continue
                    # Process in background
                    def work():
                        summary = process_message(text)
                        print("📝", summary)
                        send_whatsapp(m.get("from"), summary, pid)
                    threading.Thread(target=work, daemon=True).start()
    except Exception as e:
        print(f"Webhook error: {e}")
    return jsonify({"status": "ok"}), 200

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
