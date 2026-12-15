import os
import re
import json
import time
import base64
import threading
import random
import requests
import gspread
from datetime import datetime, timedelta
from flask import Flask, request, jsonify
from google.oauth2.service_account import Credentials
from gspread.utils import rowcol_to_a1

app = Flask(__name__)

# ==========================================
# CONFIG
# ==========================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
SHEET_NAME = os.environ.get("GOOGLE_SHEET_NAME", "Commercial Position TSK Div NEW")
GOOGLE_CREDENTIALS_B64 = os.environ.get("GOOGLE_CREDENTIALS_B64", "")
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "railway_bot_2024")
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID", "")

GEMINI_MODEL = "gemini-2.5-flash"
GEMINI_TIMEOUT = 60

# ==========================================
# STATION MAPPING - FIXED ROWS & COLUMNS
# ==========================================
STATION_ROWS = {
    "DBRT": 3, "DBRG": 4, "NTSK": 5, "TSK": 6, "MXN": 7, "JTTN": 8,
    "SRTN": 9, "SLGR": 10, "GLGT": 11, "MRHT": 12, "NAM": 13, "NHK": 14,
    "FKG": 15, "AGI": 16, "DJG": 17, "LEDO": 18, "MRG": 19, "DBY": 20,
    "MJN": 21, "TTB": 22, "BOJ": 23, "BFD": 24, "SPK": 25, "CHB": 26,
    "SPTR": 27, "DMC": 28, "MZS": 29, "NLP": 30,
    "CGF": 36, "DMGN": 37, "TNGN": 38, "NSBG": 39, "KOWN": 40,
    "NCH": 41, "CMA": 42, "KXL": 43, "BBGN": 44, "BLMR": 45,
    "NMGY": 46, "KRHT": 47,
    "LBI": 31, "BGND": 32, "LMY": 33, "SRPN": 34, "SMCP": 35,
    "TQM": 36, "GOM": 37, "BDLN": 38, "CKW": 39, "LHL": 40,
    "DKM": 41, "PNT": 42, "TII": 43, "LXA": 44, "SFR": 45,
    "SLX": 46, "NMT": 47
}

GROUP_A = {"CGF", "DMGN", "TNGN", "NSBG", "KOWN", "NCH", "CMA", "KXL", "BBGN", "BLMR", "NMGY", "KRHT"}
GROUP_B = {"LBI", "BGND", "LMY", "SRPN", "SMCP", "TQM", "GOM", "BDLN", "CKW", "LHL", "DKM", "PNT", "TII", "LXA", "SFR", "SLX", "NMT"}

PRS_COLS = {"TKT": 4, "PASS": 5, "C/TKT": 6, "C/PASS": 7, "REF": 8, "NET": 9, "VCH": 10, "POS": 11, "UPI": 12}
UTS_COLS = {"PF": 14, "TKT": 16, "PASS": 17, "NET": 18, "MR": 19, "MR AMT": 20, "UPI": 21}
GROUP_A_COLS = {"TKT": 4, "PASS": 5, "NET": 9, "UPI": 12}
GROUP_B_COLS = {"PF": 14, "TKT": 16, "PASS": 17, "NET": 18, "MR": 19, "MR AMT": 20, "UPI": 21}

# ==========================================
# GEMINI - FULLY INDEPENDENT THINKING
# ==========================================
GEMINI_PROMPT = """Tum ek experienced railway commercial officer ho — 20 saal se ye kaam kar rahe ho. WhatsApp pe jo bhi aata hai, tum usse insaan ki tarah samajhte ho, machine ki tarah nahi.

SOCHNE KA TARIQA:
- Message tuta-futa ho, Hinglish ho, voice typing ki galtiyan ho — tum samajh jaate ho kya kehna chahta hai
- "PRS/SLGR 45/89 12500" = SLGR station, 45 tickets, 89 passengers, ₹12500 net cash
- "UTS TSK PF 23 T 45 P 89 N 12500 U 8500" = TSK UTS data, platform 23, tickets 45, passengers 89, net 12500, UPI 8500
- "CGF 12/25 5000" = CGF ka PRS (Group A station hai, sirf PRS hota hai)
- "LBI PF 15 T 30 P 55" = LBI ka UTS (Group B hai, sirf UTS)

STATION PEHCHANO:
- Code: DBRG, NTSK, TSK, SLGR, MXN, CGF, LBI etc.
- Full name: Dibrugarh, New Tinsukia, Simaluguri, Chariali, Lilabari
- Local spelling: "Tinsukia", "Simaluguri", "Dibrugarh Town"
- Sender name me station ho to wo use karo

FIELD KA MATLAB:
- TKT, Tkt, Ticket, T/TKT, "tickets" → ticket count
- PASS, Pass, Passenger, P/Pass, "pax" → passenger count  
- NET, Net Cash, Cash, N/Cash, "collection" → net cash amount
- UPI, Digi, Digital, E-cash, QR, "online" → UPI collection
- PF, Platform, "PF tkt" → platform ticket count
- MR, "Money Receipt" → MR count; MR AMT → MR rupee amount
- C/TKT, Cancel Ticket, "C/T" → cancelled tickets; C/PASS → cancelled passengers
- REF, Refund, RFD → refund amount
- VCH, Voucher → voucher count
- POS → POS amount

GROUP YAAD RAKHO:
- Group A (CGF, DMGN, TNGN, NSBG, KOWN, NCH, CMA, KXL, BBGN, BLMR, NMGY, KRHT): Inke sheet me sirf PRS columns hain — TKT, PASS, NET, UPI. Agar inka UTS jaisa data aaye (PF, MR), to wo bhi inhi columns me daal do (PF→ ignore kar do, MR AMT→ NET me jod do agar alag se NET nahi hai)
- Group B (LBI, BGND, LMY, SRPN, SMCP, TQM, GOM, BDLN, CKW, LHL, DKM, PNT, TII, LXA, SFR, SLX, NMT): Inke sheet me sirf UTS columns hain — PF, TKT, PASS, NET, MR, MR AMT, UPI. Agar inka PRS jaisa data aaye (C/TKT, VCH), to ignore kar do
- Baaki sab stations (DBRG, NTSK, TSK etc.): Dono PRS aur UTS columns available hain

OSOP SAMAJHO:
- "OSOP NTSK 15/11/26 ₹5000 50unit" → NTSK station, date 15/11/26, amount 5000, unit 50
- Date kisi bhi format me ho — DD/MM/YY, DD-MM-YYYY, "15 Nov"

GOODS/IWOW SAMAJHO:
- "21 BCN RICE EX SNLR TO NTSK PLACED 23:40 DT 23/11/26 LINE 10" → 21 wagons, BCN type, RICE commodity, SNLR se NTSK, time 23:40, date 23/11/26, line 10
- "42 wagons coal from Ledo to Tinsukia" → 42 wagons, COAL, LEDO→TSK
- Party name, weight, freight agar ho to pakad lo
- Remark chhota rakho: "unloading due to rain", "labour shortage"

OUTPUT FORMAT (STRICT JSON):
{
  "prs": {"STATION": {"TKT": 45, "PASS": 89, "NET": 12500, "UPI": 8500, ...}},
  "uts": {"STATION": {"PF": 23, "TKT": 45, "PASS": 89, "NET": 12500, "MR": 5, "MR AMT": 2500, "UPI": 8500}},
  "osop": [{"station": "NTSK", "date": "15/11/26", "amount": 5000, "unit": 50}],
  "goods": [{"from_stn": "SNLR", "to_stn": "NTSK", "wagons": 21, "commodity": "RICE", "wagon_type": "BCN", "placement_time": "23:40", "placement_date": "23/11/26", "line": "10", "party": "", "weight": null, "freight": null, "remark": ""}],
  "unmapped": []
}

TUMHARA KAAM:
1. Poora message padho — har line, har number
2. Samjho kya kehna chahta hai — context se, railway knowledge se
3. Sahi station me, sahi field me data daalo
4. Jo samajh na aaye → "unmapped" me likho, mat chhodo
5. Total/Grand Total ko field mat banao — wo check ke liye hai

STATION LIST: DBRT, DBRG, NTSK, TSK, MXN, JTTN, SRTN, SLGR, GLGT, MRHT, NAM, NHK, FKG, AGI, DJG, LEDO, MRG, DBY, MJN, TTB, BOJ, BFD, SPK, CHB, SPTR, DMC, MZS, NLP, LBI, BGND, LMY, SRPN, SMCP, TQM, GOM, BDLN, CKW, LHL, DKM, PNT, TII, LXA, SFR, SLX, NMT, CGF, DMGN, TNGN, NSBG, KOWN, NCH, CMA, KXL, BBGN, BLMR, NMGY, KRHT

=== MESSAGE ===
"""

def call_gemini(message, sender=""):
    """Gemini API call with fully independent thinking"""
    if not GEMINI_API_KEY:
        return None
    
    prompt = GEMINI_PROMPT + message + "\n\nSENDER: " + sender
    
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.3,
                "maxOutputTokens": 8192,
                "responseMimeType": "application/json"
            }
        }
        
        res = requests.post(url, json=payload, headers=headers, timeout=GEMINI_TIMEOUT)
        
        if res.status_code == 200:
            text = res.json()["candidates"][0]["content"]["parts"][0]["text"]
            # Clean markdown if present
            text = re.sub(r'```json\n?', '', text)
            text = re.sub(r'```\n?', '', text).strip()
            return json.loads(text)
        else:
            print(f"Gemini HTTP {res.status_code}: {res.text[:200]}")
            
    except Exception as e:
        print(f"Gemini error: {e}")
    
    return None

# ==========================================
# GOOGLE SHEETS CONNECTION
# ==========================================
_gc = None
_sh = None
_lock = threading.Lock()

def get_sheet():
    global _gc, _sh
    with _lock:
        if _sh:
            return _sh
        try:
            if not GOOGLE_CREDENTIALS_B64:
                print("GOOGLE_CREDENTIALS_B64 missing!")
                return None
            
            creds_json = base64.b64decode(GOOGLE_CREDENTIALS_B64).decode()
            creds_dict = json.loads(creds_json)
            creds_dict["private_key"] = creds_dict["private_key"].replace("\\n", "\n")
            
            creds = Credentials.from_service_account_info(
                creds_dict,
                scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
            )
            
            _gc = gspread.authorize(creds)
            _sh = _gc.open(SHEET_NAME)
            print(f"Connected to sheet: {SHEET_NAME}")
            return _sh
            
        except Exception as e:
            print(f"Sheet connection error: {e}")
            return None

def is_cell_empty(value):
    if value is None:
        return True
    s = str(value).strip().replace(",", "").replace(" ", "").replace("₹", "")
    return s in ("", "-", "0", "0.0", "0.00") or s.lower() in ("nil", "none", "null", "n/a", "na")

def update_prs_uts(data):
    """Update UTS&PRS tab with perfect mapping"""
    sh = get_sheet()
    if not sh:
        return False, ["Sheet not connected"]
    
    try:
        ws = sh.worksheet("UTS&PRS")
        matrix = ws.get_all_values()
        updates = []
        
        # Process PRS data
        for station, fields in data.get("prs", {}).items():
            if station not in STATION_ROWS:
                continue
            if station in GROUP_B:
                continue  # Group B has no PRS columns
            
            row = STATION_ROWS[station]
            cols = GROUP_A_COLS if station in GROUP_A else PRS_COLS
            
            for field, val in fields.items():
                if field not in cols:
                    continue
                col = cols[field]
                v = float(val) if val else 0
                if v == 0:
                    continue
                
                try:
                    cur = matrix[row-1][col-1]
                except:
                    cur = ""
                
                if is_cell_empty(cur):
                    updates.append({
                        "range": rowcol_to_a1(row, col),
                        "values": [[int(v) if v.is_integer() else v]]
                    })
        
        # Process UTS data
        for station, fields in data.get("uts", {}).items():
            if station not in STATION_ROWS:
                continue
            if station in GROUP_A:
                continue  # Group A has no UTS columns
            
            row = STATION_ROWS[station]
            cols = GROUP_B_COLS if station in GROUP_B else UTS_COLS
            
            for field, val in fields.items():
                if field not in cols:
                    continue
                col = cols[field]
                v = float(val) if val else 0
                if v == 0:
                    continue
                
                try:
                    cur = matrix[row-1][col-1]
                except:
                    cur = ""
                
                if is_cell_empty(cur):
                    updates.append({
                        "range": rowcol_to_a1(row, col),
                        "values": [[int(v) if v.is_integer() else v]]
                    })
        
        if updates:
            ws.batch_update(updates)
            return True, [f"Updated {len(updates)} cells in UTS&PRS"]
        return True, ["No new data to update"]
        
    except Exception as e:
        print(f"PRS/UTS update error: {e}")
        return False, [f"Update error: {e}"]

def update_osop(entries):
    """Update OSOP tab"""
    if not entries:
        return True, []
    
    sh = get_sheet()
    if not sh:
        return False, ["Sheet not connected"]
    
    try:
        ws = sh.worksheet("OSOP")
        next_row = len(ws.get_all_values()) + 1
        rows = []
        
        for e in entries:
            if isinstance(e, dict):
                rows.append([
                    e.get("date", ""),
                    e.get("station", ""),
                    e.get("amount", ""),
                    e.get("unit", "")
                ])
        
        if rows:
            ws.update(f"A{next_row}:D{next_row + len(rows) - 1}", rows)
            return True, [f"Added {len(rows)} OSOP entries"]
        return True, []
        
    except Exception as e:
        print(f"OSOP error: {e}")
        return False, [f"OSOP error: {e}"]

def update_iwow(goods_list):
    """Update IWOW tab"""
    if not goods_list:
        return True, []
    
    sh = get_sheet()
    if not sh:
        return False, ["Sheet not connected"]
    
    try:
        ws = sh.worksheet("IWOW")
        next_row = len(ws.get_all_values()) + 1
        rows = []
        
        for g in goods_list:
            if isinstance(g, dict):
                rows.append([
                    g.get("placement_date", ""),
                    g.get("from_stn", ""),
                    g.get("to_stn", ""),
                    g.get("wagons", ""),
                    g.get("commodity", ""),
                    g.get("wagon_type", ""),
                    g.get("party", ""),
                    g.get("weight", ""),
                    g.get("freight", ""),
                    g.get("placement_time", ""),
                    g.get("remark", "")
                ])
        
        if rows:
            ws.update(f"A{next_row}:K{next_row + len(rows) - 1}", rows)
            return True, [f"Added {len(rows)} IWOW entries"]
        return True, []
        
    except Exception as e:
        print(f"IWOW error: {e}")
        return False, [f"IWOW error: {e}"]

# ==========================================
# WHATSAPP INTEGRATION
# ==========================================
def send_whatsapp(to, text, phone_id=None):
    """Send WhatsApp reply"""
    pid = phone_id or PHONE_NUMBER_ID
    if not WHATSAPP_TOKEN or not pid or not to:
        return False
    
    try:
        url = f"https://graph.facebook.com/v18.0/{pid}/messages"
        headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "text": {"body": text[:4000]}
        }
        res = requests.post(url, json=payload, headers=headers, timeout=30)
        return res.status_code == 200
    except Exception as e:
        print(f"WhatsApp send error: {e}")
        return False

# ==========================================
# MESSAGE PROCESSING
# ==========================================
def process_message(text, sender=""):
    """Process incoming WhatsApp message"""
    print(f"\n📩 Message from {sender}:\n{text[:300]}")
    
    # Call Gemini
    result = call_gemini(text, sender)
    
    if not result:
        return "❌ Data samajh nahi aaya. Dobarа bhejo."
    
    print(f"🤖 Gemini result: {json.dumps(result, indent=2)[:500]}")
    
    # Update sheets
    replies = []
    
    ok, msg = update_prs_uts(result)
    replies.extend(msg)
    
    ok, msg = update_osop(result.get("osop", []))
    replies.extend(msg)
    
    ok, msg = update_iwow(result.get("goods", []))
    replies.extend(msg)
    
    # Add unmapped notes
    if result.get("unmapped"):
        replies.append(f"⚠️ Unmapped: {len(result['unmapped'])} items")
    
    return "\n".join(replies) if replies else "✅ Data processed"

# ==========================================
# WEBHOOK ENDPOINTS
# ==========================================
@app.route("/", methods=["GET"])
def home():
    return "Railway Bot Running ✅", 200

@app.route("/webhook", methods=["GET"])
def webhook_verify():
    if request.args.get("hub.verify_token") == VERIFY_TOKEN:
        return request.args.get("hub.challenge")
    return "Forbidden", 403

@app.route("/webhook", methods=["POST"])
def webhook():
    try:
        data = request.get_json()
        
        for entry in data.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                phone_id = value.get("metadata", {}).get("phone_number_id", "")
                
                for msg in value.get("messages", []):
                    text = ""
                    if msg.get("type") == "text":
                        text = msg.get("text", {}).get("body", "")
                    elif msg.get("type") in ["image", "document", "video"]:
                        text = msg.get(msg["type"], {}).get("caption", "")
                    
                    if not text:
                        continue
                    
                    sender = value.get("contacts", [{}])[0].get("profile", {}).get("name", "")
                    from_num = msg.get("from", "")
                    
                    # Process in thread
                    def process():
                        reply = process_message(text, sender)
                        send_whatsapp(from_num, reply, phone_id)
                    
                    threading.Thread(target=process).start()
        
        return jsonify({"status": "ok"}), 200
        
    except Exception as e:
        print(f"Webhook error: {e}")
        return jsonify({"status": "error"}), 500

@app.route("/test", methods=["GET"])
def test():
    sh = get_sheet()
    if sh:
        return jsonify({"status": "connected", "sheet": SHEET_NAME})
    return jsonify({"status": "failed"}), 500

@app.route("/test-message", methods=["POST"])
def test_message():
    data = request.get_json()
    text = data.get("message", "")
    sender = data.get("sender", "Test")
    
    result = call_gemini(text, sender)
    if result:
        update_prs_uts(result)
        update_osop(result.get("osop", []))
        update_iwow(result.get("goods", []))
        return jsonify({"success": True, "data": result})
    return jsonify({"success": False}), 400

# ==========================================
# STARTUP
# ==========================================
if __name__ == "__main__":
    print("🚀 Railway Bot Starting...")
    print(f"📊 Sheet: {SHEET_NAME}")
    print(f"🤖 Gemini: {'✅' if GEMINI_API_KEY else '❌ Missing!'}")
    print(f"📱 WhatsApp: {'✅' if WHATSAPP_TOKEN else '❌ Missing!'}")
    
    # Test sheet connection
    sh = get_sheet()
    if sh:
        print("✅ Google Sheets connected")
    else:
        print("❌ Google Sheets connection failed")
    
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
