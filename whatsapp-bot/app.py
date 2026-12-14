import os, json, re, time, base64, threading, traceback
from datetime import datetime, timedelta
from flask import Flask, request, jsonify
import requests, gspread
from google.oauth2.service_account import Credentials

app = Flask(__name__)

# ==========================================
# CONFIG - Environment Variables
# ==========================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
SHEET_NAME = os.environ.get("GOOGLE_SHEET_NAME", "Commercial Position TSK Div NEW")
GOOGLE_CREDENTIALS_B64 = os.environ.get("GOOGLE_CREDENTIALS_B64", "")
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "railway_bot_2024")
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID", "")

# ==========================================
# STATION MAPPING - Fixed Rows
# ==========================================
STATION_ROWS = {
    "DBRG": 3, "DBRT": 4, "NTSK": 5, "TSK": 6, "MXN": 7, "JTTN": 8, 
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

PRS_COLS = {"TKT": "C", "PASS": "D", "C/TKT": "E", "C/PASS": "F", "REF": "G", "NET": "H", "VCH": "I", "POS": "J", "UPI": "K"}
UTS_COLS = {"PF": "N", "TKT": "O", "PASS": "P", "NET": "Q", "MR": "R", "MR AMT": "S", "UPI": "T"}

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
                print("❌ GOOGLE_CREDENTIALS_B64 missing!")
                return None
            
            # Decode credentials
            creds_json = base64.b64decode(GOOGLE_CREDENTIALS_B64).decode()
            creds_dict = json.loads(creds_json)
            creds_dict["private_key"] = creds_dict["private_key"].replace("\\n", "\n")
            
            creds = Credentials.from_service_account_info(
                creds_dict, 
                scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"]
            )
            
            _gc = gspread.authorize(creds)
            _sh = _gc.open(SHEET_NAME)
            print(f"✅ Connected to sheet: {SHEET_NAME}")
            return _sh
            
        except Exception as e:
            print(f"❌ Sheet connection error: {e}")
            traceback.print_exc()
            return None

def update_prs_uts(data):
    """Update UTS&PRS tab with retry"""
    sh = get_sheet()
    if not sh:
        print("❌ No sheet connection")
        return False
    
    try:
        ws = sh.worksheet("UTS&PRS")
        updates = []
        
        # Prepare PRS updates
        for station, fields in data.get("prs", {}).items():
            if station in STATION_ROWS and station not in GROUP_B:
                row = STATION_ROWS[station]
                for field, val in fields.items():
                    if field in PRS_COLS and isinstance(val, (int, float)):
                        updates.append({
                            'range': f"{PRS_COLS[field]}{row}",
                            'values': [[val]]
                        })
        
        # Prepare UTS updates
        for station, fields in data.get("uts", {}).items():
            if station in STATION_ROWS and station not in GROUP_A:
                row = STATION_ROWS[station]
                for field, val in fields.items():
                    if field in UTS_COLS and isinstance(val, (int, float)):
                        updates.append({
                            'range': f"{UTS_COLS[field]}{row}",
                            'values': [[val]]
                        })
        
        if updates:
            ws.batch_update(updates)
            print(f"✅ Updated {len(updates)} cells in UTS&PRS")
            return True
        else:
            print("⚠️ No valid updates to make")
            return False
            
    except Exception as e:
        print(f"❌ Update error: {e}")
        traceback.print_exc()
        return False

def update_osop(entries):
    """Update OSOP tab"""
    sh = get_sheet()
    if not sh or not entries:
        return False
    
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
            print(f"✅ Added {len(rows)} OSOP entries")
            return True
    except Exception as e:
        print(f"❌ OSOP error: {e}")
    return False

def update_iwow(goods_list):
    """Update IWOW tab"""
    sh = get_sheet()
    if not sh or not goods_list:
        return False
    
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
            print(f"✅ Added {len(rows)} IWOW entries")
            return True
    except Exception as e:
        print(f"❌ IWOW error: {e}")
    return False

# ==========================================
# GEMINI AI - NATURAL UNDERSTANDING
# ==========================================
def call_gemini(message, sender=""):
    if not GEMINI_API_KEY:
        print("❌ GEMINI_API_KEY missing!")
        return None
    
    prompt = f"""Tum railway data expert ho. WhatsApp message se data nikalo.

STATIONS: DBRG, DBRT, NTSK, TSK, MXN, JTTN, SRTN, SLGR, GLGT, MRHT, NAM, NHK, FKG, AGI, DJG, LEDO, MRG, DBY, MJN, TTB, BOJ, BFD, SPK, CHB, SPTR, DMC, MZS, NLP, CGF, DMGN, TNGN, NSBG, KOWN, NCH, CMA, KXL, BBGN, BLMR, NMGY, KRHT, LBI, BGND, LMY, SRPN, SMCP, TQM, GOM, BDLN, CKW, LHL, DKM, PNT, TII, LXA, SFR, SLX, NMT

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
3. Group A (CGF, DMGN...) sirf PRS: TKT, PASS, NET, UPI
4. Group B (LBI, BGND...) sirf UTS: PF, TKT, PASS, NET, MR, MR AMT, UPI
5. OSOP: date, station, amount, unit
6. Goods: from, to, wagons, commodity, party, time, date

OUTPUT JSON (sirf JSON):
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
        url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 8192, "responseMimeType": "application/json"}
        }
        
        res = requests.post(url, json=payload, headers=headers, timeout=60)
        
        if res.status_code == 200:
            text = res.json()["candidates"][0]["content"]["parts"][0]["text"]
            # Clean markdown if present
            text = re.sub(r'```json\n?', '', text)
            text = re.sub(r'```\n?', '', text).strip()
            return json.loads(text)
        else:
            print(f"❌ Gemini HTTP {res.status_code}: {res.text[:200]}")
            
    except Exception as e:
        print(f"❌ Gemini error: {e}")
        traceback.print_exc()
    
    return None

# ==========================================
# WHATSAPP INTEGRATION
# ==========================================
def send_whatsapp(to, text):
    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        print("⚠️ WhatsApp not configured")
        return False
    
    try:
        url = f"https://graph.facebook.com/v18.0/{PHONE_NUMBER_ID}/messages"
        headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "text": {"body": text}
        }
        res = requests.post(url, json=payload, headers=headers, timeout=10)
        print(f"📱 WhatsApp sent: {res.status_code}")
        return res.status_code == 200
    except Exception as e:
        print(f"❌ WhatsApp error: {e}")
        return False

# ==========================================
# WEBHOOK ENDPOINTS
# ==========================================
@app.route("/webhook", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":
        # Verification
        if request.args.get("hub.verify_token") == VERIFY_TOKEN:
            return request.args.get("hub.challenge")
        return "Error", 403
    
    # POST - Receive message
    data = request.get_json()
    print(f"📩 Webhook received: {json.dumps(data, indent=2)[:500]}")
    
    try:
        entry = data["entry"][0]["changes"][0]["value"]
        
        if "messages" not in entry:
            return "OK", 200
            
        msg = entry["messages"][0]
        from_num = msg["from"]
        
        # Get text
        if msg.get("type") == "text":
            text = msg.get("text", {}).get("body", "")
        else:
            text = ""
            
        sender_name = entry.get("contacts", [{}])[0].get("profile", {}).get("name", "")
        
        print(f"📨 From: {sender_name} ({from_num})")
        print(f"📝 Message: {text[:200]}")
        
        if not text:
            send_whatsapp(from_num, "❌ Text message bhejo")
            return "OK", 200
        
        # Process with Gemini
        result = call_gemini(text, sender_name)
        
        if result:
            print(f"🤖 Gemini result: {json.dumps(result, indent=2)[:500]}")
            
            # Update sheets
            success_prs = update_prs_uts(result)
            success_osop = update_osop(result.get("osop", []))
            success_iwow = update_iwow(result.get("goods", []))
            
            # Reply
            reply = "✅ *Data Update Status:*\n"
            if success_prs:
                stations = list(result.get("prs", {}).keys()) + list(result.get("uts", {}).keys())
                reply += f"• UTS&PRS: {', '.join(stations)}\n"
            if success_osop:
                reply += f"• OSOP: {len(result.get('osop', []))} entries\n"
            if success_iwow:
                reply += f"• IWOW: {len(result.get('goods', []))} goods\n"
            if not any([success_prs, success_osop, success_iwow]):
                reply = "⚠️ Data samajh aaya par sheet update nahi hua"
            
            send_whatsapp(from_num, reply)
        else:
            send_whatsapp(from_num, "❌ Data samajh nahi aaya. Sahi format me bhejo:\nPRS/SLGR 45/89 12500")
            
    except Exception as e:
        print(f"❌ Webhook error: {e}")
        traceback.print_exc()
        try:
            send_whatsapp(from_num, "❌ Error aa gaya, dobara try karo")
        except:
            pass
    
    return "OK", 200

@app.route("/test", methods=["GET"])
def test():
    """Test endpoint"""
    sh = get_sheet()
    if sh:
        return jsonify({"status": "connected", "sheet": SHEET_NAME})
    return jsonify({"status": "failed"}), 500

@app.route("/test-message", methods=["POST"])
def test_message():
    """Test message processing without WhatsApp"""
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

if __name__ == "__main__":
    print("🚀 Railway Bot Starting...")
    print(f"📊 Sheet: {SHEET_NAME}")
    print(f"🤖 Gemini: {'Configured' if GEMINI_API_KEY else 'Missing!'}")
    print(f"📱 WhatsApp: {'Configured' if WHATSAPP_TOKEN else 'Missing!'}")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
