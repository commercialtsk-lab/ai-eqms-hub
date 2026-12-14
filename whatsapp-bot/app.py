import os, json, re, time, base64, threading, random
from datetime import datetime, timedelta
from flask import Flask, request, jsonify
import requests, gspread
from google.oauth2.service_account import Credentials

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

# ==========================================
# STATION MAPPING (Row Numbers)
# ==========================================
STATION_ROWS = {
    # Main Stations - PRS (B col) + UTS (M col name, data N-U)
    "DBRG": 3, "DBRT": 4, "NTSK": 5, "TSK": 6, "MXN": 7, "JTTN": 8, 
    "SRTN": 9, "SLGR": 10, "GLGT": 11, "MRHT": 12, "NAM": 13, "NHK": 14,
    "FKG": 15, "AGI": 16, "DJG": 17, "LEDO": 18, "MRG": 19, "DBY": 20,
    "MJN": 21, "TTB": 22, "BOJ": 23, "BFD": 24, "SPK": 25, "CHB": 26,
    "SPTR": 27, "DMC": 28, "MZS": 29, "NLP": 30,
    
    # Group A - PRS Only (C col name, data C-L)
    "CGF": 36, "DMGN": 37, "TNGN": 38, "NSBG": 39, "KOWN": 40, 
    "NCH": 41, "CMA": 42, "KXL": 43, "BBGN": 44, "BLMR": 45, 
    "NMGY": 46, "KRHT": 47,
    
    # Group B - UTS Only (M col name, data N-U)
    "LBI": 31, "BGND": 32, "LMY": 33, "SRPN": 34, "SMCP": 35,
    "TQM": 36, "GOM": 37, "BDLN": 38, "CKW": 39, "LHL": 40,
    "DKM": 41, "PNT": 42, "TII": 43, "LXA": 44, "SFR": 45,
    "SLX": 46, "NMT": 47
}

GROUP_A = {"CGF", "DMGN", "TNGN", "NSBG", "KOWN", "NCH", "CMA", "KXL", "BBGN", "BLMR", "NMGY", "KRHT"}
GROUP_B = {"LBI", "BGND", "LMY", "SRPN", "SMCP", "TQM", "GOM", "BDLN", "CKW", "LHL", "DKM", "PNT", "TII", "LXA", "SFR", "SLX", "NMT"}

# Column mappings
PRS_COLS = {"TKT": "C", "PASS": "D", "C/TKT": "E", "C/PASS": "F", "REF": "G", "NET": "H", "VCH": "I", "POS": "J", "UPI": "K"}
UTS_COLS = {"PF": "N", "TKT": "O", "PASS": "P", "NET": "Q", "MR": "R", "MR AMT": "S", "UPI": "T"}

# ==========================================
# SHEETS CONNECTION
# ==========================================
_gc = None
_sh = None

def get_sheet():
    global _gc, _sh
    if _sh:
        return _sh
    try:
        if GOOGLE_CREDENTIALS_B64:
            creds_json = base64.b64decode(GOOGLE_CREDENTIALS_B64).decode()
            creds_dict = json.loads(creds_json)
            creds_dict["private_key"] = creds_dict["private_key"].replace("\\n", "\n")
            creds = Credentials.from_service_account_info(
                creds_dict, 
                scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
            )
            _gc = gspread.authorize(creds)
            _sh = _gc.open(SHEET_NAME)
            return _sh
    except Exception as e:
        print(f"Sheet error: {e}")
    return None

def update_prs_uts(data):
    """Update UTS&PRS tab"""
    sh = get_sheet()
    if not sh:
        return False
    try:
        ws = sh.worksheet("UTS&PRS")
        for station, fields in data.get("prs", {}).items():
            if station in STATION_ROWS and station not in GROUP_B:
                row = STATION_ROWS[station]
                for field, val in fields.items():
                    if field in PRS_COLS:
                        ws.update(f"{PRS_COLS[field]}{row}", [[val]])
        
        for station, fields in data.get("uts", {}).items():
            if station in STATION_ROWS and station not in GROUP_A:
                row = STATION_ROWS[station]
                for field, val in fields.items():
                    if field in UTS_COLS:
                        ws.update(f"{UTS_COLS[field]}{row}", [[val]])
        return True
    except Exception as e:
        print(f"Update error: {e}")
        return False

def update_osop(entries):
    """Update OSOP tab - columns: A=Date, B=Station, C=Amount, D=Unit"""
    sh = get_sheet()
    if not sh or not entries:
        return False
    try:
        ws = sh.worksheet("OSOP")
        next_row = len(ws.get_all_values()) + 1
        for e in entries:
            ws.update(f"A{next_row}:D{next_row}", [[
                e.get("date", ""), 
                e.get("station", ""), 
                e.get("amount", ""), 
                e.get("unit", "")
            ]])
            next_row += 1
        return True
    except Exception as e:
        print(f"OSOP error: {e}")
        return False

def update_iwow(goods_list):
    """Update IWOW tab"""
    sh = get_sheet()
    if not sh or not goods_list:
        return False
    try:
        ws = sh.worksheet("IWOW")
        next_row = len(ws.get_all_values()) + 1
        for g in goods_list:
            ws.update(f"A{next_row}:K{next_row}", [[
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
            ]])
            next_row += 1
        return True
    except Exception as e:
        print(f"IWOW error: {e}")
        return False

# ==========================================
# GEMINI - NATURAL UNDERSTANDING
# ==========================================
def call_gemini(message, sender=""):
    if not GEMINI_API_KEY:
        return None
    
    prompt = f"""Tum ek railway data expert ho. WhatsApp message se data nikalo.

STATION CODES: DBRG, DBRT, NTSK, TSK, MXN, JTTN, SRTN, SLGR, GLGT, MRHT, NAM, NHK, FKG, AGI, DJG, LEDO, MRG, DBY, MJN, TTB, BOJ, BFD, SPK, CHB, SPTR, DMC, MZS, NLP, CGF, DMGN, TNGN, NSBG, KOWN, NCH, CMA, KXL, BBGN, BLMR, NMGY, KRHT, LBI, BGND, LMY, SRPN, SMCP, TQM, GOM, BDLN, CKW, LHL, DKM, PNT, TII, LXA, SFR, SLX, NMT

FIELD MEANINGS:
- Tkt, Ticket, T/TKT → TKT (count)
- Pass, Passenger, P/Pass → PASS (count)  
- Net Cash, Cash, N/Cash → NET (rupees)
- UPI, Digi, Digital, ECash, QR → UPI (rupees)
- PF Tkt, Platform → PF (count)
- MR, Money Receipt → MR (count), MR Amt → MR AMT (rupees)
- C/Tkt, Cancel Ticket → C/TKT, C/Pass → C/PASS
- Rfd, Refund → REF (rupees)
- Vch, Voucher → VCH (count)
- POS → POS (rupees)

RULES:
1. "PRS/SLGR" matlab SLGR station ka PRS data
2. "UTS/TSK" matlab TSK station ka UTS data
3. Group A stations (CGF, DMGN...) sirf PRS: TKT, PASS, NET, UPI
4. Group B stations (LBI, BGND...) sirf UTS: PF, TKT, PASS, NET, MR, MR AMT, UPI
5. OSOP: date, station, amount, unit
6. Goods: from, to, wagons, commodity, party, time, date

OUTPUT JSON (sirf JSON, kuch aur nahi):
{{
  "prs": {{"STATION_CODE": {{"TKT": number, "PASS": number, "NET": number, "UPI": number, "C/TKT": number, "C/PASS": number, "REF": number, "VCH": number, "POS": number}}}},
  "uts": {{"STATION_CODE": {{"PF": number, "TKT": number, "PASS": number, "NET": number, "MR": number, "MR AMT": number, "UPI": number}}}},
  "osop": [{{"station": "CODE", "date": "DD/MM/YYYY", "amount": number, "unit": number}}],
  "goods": [{{"from_stn": "CODE", "to_stn": "CODE", "wagons": number, "commodity": "UPPER", "party": "UPPER", "placement_time": "HH:MM", "placement_date": "DD/MM/YYYY", "wagon_type": "CODE", "weight": number, "freight": number, "remark": "text"}}]
}}

MESSAGE:
{message}

SENDER: {sender}"""

    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 8192, "responseMimeType": "application/json"}
        }
        res = requests.post(url, json=payload, headers=headers, timeout=60)
        if res.status_code == 200:
            text = res.json()["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(text)
    except Exception as e:
        print(f"Gemini error: {e}")
    return None

# ==========================================
# WHATSAPP WEBHOOK
# ==========================================
@app.route("/webhook", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":
        if request.args.get("hub.verify_token") == VERIFY_TOKEN:
            return request.args.get("hub.challenge")
        return "Error", 403
    
    data = request.get_json()
    try:
        entry = data["entry"][0]["changes"][0]["value"]
        if "messages" in entry:
            msg = entry["messages"][0]
            from_num = msg["from"]
            text = msg.get("text", {}).get("body", "")
            sender_name = entry.get("contacts", [{}])[0].get("profile", {}).get("name", "")
            
            # Process
            result = call_gemini(text, sender_name)
            if result:
                update_prs_uts(result)
                update_osop(result.get("osop", []))
                update_iwow(result.get("goods", []))
                
                # Reply
                reply = "✅ Data update ho gaya:\n"
                if result.get("prs"):
                    reply += f"PRS: {list(result['prs'].keys())}\n"
                if result.get("uts"):
                    reply += f"UTS: {list(result['uts'].keys())}\n"
                if result.get("osop"):
                    reply += f"OSOP: {len(result['osop'])} entries\n"
                if result.get("goods"):
                    reply += f"Goods: {len(result['goods'])} placements"
                
                send_whatsapp(from_num, reply)
            else:
                send_whatsapp(from_num, "❌ Data samajh nahi aaya, dobara bhejo")
    except Exception as e:
        print(f"Webhook error: {e}")
    
    return "OK", 200

def send_whatsapp(to, text):
    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        return
    try:
        url = f"https://graph.facebook.com/v18.0/{PHONE_NUMBER_ID}/messages"
        headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "text": {"body": text}
        }
        requests.post(url, json=payload, headers=headers, timeout=10)
    except Exception as e:
        print(f"WhatsApp send error: {e}")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
