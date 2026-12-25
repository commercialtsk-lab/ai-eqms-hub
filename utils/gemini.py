import logging
import time

import streamlit as st
import requests
import json
import re
import base64
from utils.config import GEMINI_API_KEY
from utils.sheets import SHEET_ID, read_worksheet
from utils.logging_config import log_event, start_request, end_request

logger = logging.getLogger(__name__)

def gemini_universal_parser(input_data, input_type, mime_type, progress_callback=None):
    url = 'https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent'
    started = time.monotonic()
    log_event("GEMINI_REQUEST_STARTED", logging.INFO, logger=logger, model="gemini-2.5-flash", operation="document_parser")
    system_prompt = """You are TSKEQ Bot's AI extraction engine. You are an EXPERT at reading messy, handwritten, torn, or low-quality railway forms.

=== FIELDS TO EXTRACT (21 fields) ===
PNR, T_N (Train Number), CLASS, DOJ (DD-MM-YYYY), FROM, TO, BOARDING, PASS_NAME, PASS_PH (10 digits), T_BERTHS, PURPOSE, ADDRESS, DIARY_NO, RECOMMENDATION, DESIGNATION, VIP_STATUS, APPLICATION_DATE, RAILWAY_ZONE, PREFERENCE, PHONE_NUBER, WARRANT_NO

=== SPECIAL RULES ===
1. DIARY_NO: Look for "No." or "Diary No." pattern. Preserve as-is.
2. PREFERENCE: If you see "Lower Berth", "Lower Seat", "Coupe", set PREFERENCE = "Lower Seat".
3. RAIL BOARD: If you see "Office of the Hon'ble Minister Railways", set DIARY_NO="RAIL BOARD", RAILWAY_ZONE="RAIL BOARD".
4. DOJ: If you see "24/25.06.26", return the FIRST date: "24-06-2026".

=== OUTPUT FORMAT ===
Return ONLY a valid JSON array. No explanations.
[
  {
    "PNR": "6307598699",
    "T_N": "20503",
    "CLASS": "1A",
    "DOJ": "12-08-2026",
    "FROM": "HJP",
    "TO": "LKO",
    "BOARDING": "",
    "PASS_NAME": "INDU DUBEY",
    "PASS_PH": "9771425900",
    "T_BERTHS": 1,
    "PURPOSE": "",
    "ADDRESS": "",
    "DIARY_NO": "ECR/CRM/PCCM Cell/EQ/01/2026",
    "RECOMMENDATION": "MRITYUNJAY KUMAR",
    "DESIGNATION": "Secy to PCCM",
    "VIP_STATUS": "",
    "APPLICATION_DATE": "10-08-2026",
    "RAILWAY_ZONE": "ECR",
    "PREFERENCE": "Lower Seat",
    "PHONE_NUBER": "9771425962",
    "WARRANT_NO": ""
  }
]
CRITICAL: Return ONLY the JSON array.
"""
    parts = []
    if input_type in ['image', 'pdf']:
        mime = mime_type or ("image/jpeg" if input_type == 'image' else "application/pdf")
        parts.append({"inline_data": {"mime_type": mime, "data": input_data}})
        parts.append({"text": system_prompt})
    elif input_type == 'audio':
        parts.append({"inline_data": {"mime_type": mime_type or "audio/ogg", "data": input_data}})
        parts.append({"text": system_prompt})
    elif input_type == 'text':
        parts.append({"text": system_prompt + "\n\nINPUT DATA:\n" + input_data})
    else:
        return {'error': 'Unsupported type'}
    
    if progress_callback:
        progress_callback(30, "Sending to Gemini...")
    
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 16384}
    }
    
    try:
        headers = {"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY}
        response = None
        for attempt in range(2):
            try:
                response = requests.post(url, json=payload, headers=headers, timeout=120)
            except requests.RequestException:
                if attempt == 0:
                    log_event("GEMINI_RETRY", logging.WARNING, logger=logger, model="gemini-2.5-flash", operation="document_parser")
                    time.sleep(1.0)
                    continue
                raise
            if response.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                log_event("GEMINI_RETRY", logging.WARNING, logger=logger, model="gemini-2.5-flash", operation="document_parser", status_code=response.status_code)
                time.sleep(1.0)
                continue
            break
        if response.status_code != 200:
            log_event("GEMINI_REQUEST_FAILED", logging.ERROR, logger=logger, model="gemini-2.5-flash", operation="document_parser", status_code=response.status_code, duration_ms=round((time.monotonic()-started)*1000, 2))
            return {'error': f'Gemini API Error: {response.status_code}'}
        data = response.json()
        if not data.get('candidates') or not data['candidates'][0].get('content', {}).get('parts'):
            return {'error': 'Empty response from Gemini'}
        response_text = data['candidates'][0]['content']['parts'][0]['text']
        if progress_callback:
            progress_callback(60, "Parsing Gemini response...")
        json_match = re.search(r'\[\s*\{[\s\S]*\}\s*\]', response_text)
        if not json_match:
            json_match = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', response_text)
            if json_match:
                json_str = json_match.group(1)
            else:
                if progress_callback:
                    progress_callback(80, "Using fallback extraction...")
                return {'error': 'No JSON found in response'}
        else:
            json_str = json_match.group(0)
        json_str = json_str.replace('```json', '').replace('```', '').strip()
        json_str = re.sub(r',\s*}', '}', json_str)
        json_str = re.sub(r',\s*]', ']', json_str)
        json_str = re.sub(r'([a-zA-Z0-9_]+)\s*:', r'"\1":', json_str)
        json_str = json_str.replace("'", '"')
        records = json.loads(json_str)
        if isinstance(records, dict):
            records = [records]
        if progress_callback:
            progress_callback(100, "Complete!")
        log_event("GEMINI_RESPONSE_SUCCESS", logging.INFO, logger=logger, model="gemini-2.5-flash", operation="document_parser", duration_ms=round((time.monotonic()-started)*1000, 2))
        return {'records': records, 'count': len(records)}
    except Exception as e:
        log_event("GEMINI_REQUEST_FAILED", logging.ERROR, logger=logger, model="gemini-2.5-flash", operation="document_parser", error_type=type(e).__name__, duration_ms=round((time.monotonic()-started)*1000, 2), exc_info=True)
        return {'error': f'Parser Error: {type(e).__name__}'}

def chat_with_gemini(user_message, chat_history):
    request_id = start_request()
    started = time.monotonic()
    query = str(user_message or "")
    is_summary = "summary" in query.lower() and "eq" in query.lower()
    log_event("USER_QUERY_RECEIVED", logging.INFO, logger=logger, query_length=len(query))
    if is_summary:
        log_event("EQ_SUMMARY_REQUESTED", logging.INFO, logger=logger)
    log_event("GEMINI_REQUEST_STARTED", logging.INFO, logger=logger, model="gemini-2.5-flash")
    try:
        import google.generativeai as genai
        genai.configure(api_key=GEMINI_API_KEY)
        model = genai.GenerativeModel("gemini-2.5-flash")
        context = get_sheet_context()
        system_prompt = f"""You are TSKEQ Bot - a professional railway EQ assistant. You have access to the EQ sheet data.

Sheet Context:
{context}

Instructions:
1. Answer questions based on the sheet data if relevant.
2. For general railway questions, use your knowledge.
3. Be helpful, concise, and professional.
Previous conversation:
"""
        for msg in (chat_history or [])[-10:]:
            if msg.get("role") == "user":
                system_prompt += f"User: {msg.get('content', '')}\n"
            else:
                system_prompt += f"Assistant: {msg.get('content', '')}\n"
        system_prompt += f"\nUser: {query}\nAssistant:"
        response = None
        for attempt in range(2):
            try:
                response = model.generate_content(system_prompt, request_options={"timeout": 60})
                break
            except Exception as retry_exc:
                retryable = type(retry_exc).__name__ in ("ResourceExhausted", "ServiceUnavailable", "DeadlineExceeded", "TooManyRequests") or any(
                    code in str(retry_exc) for code in ("429", "500", "502", "503", "504")
                )
                if attempt == 0 and retryable:
                    log_event("GEMINI_RETRY", logging.WARNING, logger=logger, model="gemini-2.5-flash")
                    time.sleep(1.0)
                    continue
                raise
        answer = getattr(response, "text", None)
        if not answer:
            raise ValueError("Gemini returned an empty response.")
        log_event("GEMINI_RESPONSE_SUCCESS", logging.INFO, logger=logger, model="gemini-2.5-flash",
                  duration_ms=round((time.monotonic()-started)*1000, 2))
        return answer
    except Exception as exc:
        log_event("GEMINI_REQUEST_FAILED", logging.ERROR, logger=logger, model="gemini-2.5-flash",
                  error_type=type(exc).__name__, duration_ms=round((time.monotonic()-started)*1000, 2), exc_info=True)
        return "⚠️ I couldn't complete that request right now. Please try again shortly."
    finally:
        end_request()


def get_sheet_context():
    started = time.monotonic()
    try:
        log_event("DATA_PROCESSING_STARTED", logging.INFO, logger=logger, worksheet="EQ")
        all_data = read_worksheet("EQ", SHEET_ID)
        total = max(0, len(all_data) - 4)
        if len(all_data) < 4:
            return "EQ sheet is connected, but no data rows are currently available."
        summary = f"EQ Sheet has {total} records.\n"
        for row in (all_data[-5:] if len(all_data) > 5 else all_data[4:]):
            if len(row) > 7:
                # Do not log or otherwise expose passenger identifiers in application logs.
                summary += f"Train: {row[5] if len(row)>5 else ''}, DOJ: {row[7] if len(row)>7 else ''}\n"
        log_event("DATA_PROCESSING_SUCCESS", logging.INFO, logger=logger, worksheet="EQ", row_count=total,
                  duration_ms=round((time.monotonic()-started)*1000, 2))
        return summary
    except Exception as exc:
        log_event("WORKSHEET_READ_FAILED", logging.ERROR, logger=logger, worksheet="EQ",
                  error_type=type(exc).__name__, duration_ms=round((time.monotonic()-started)*1000, 2), exc_info=True)
        return "EQ sheet data is currently unavailable."
