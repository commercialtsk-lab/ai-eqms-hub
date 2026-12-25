import json
import logging
import os

import streamlit as st

from utils.logging_config import configure_logging, log_event

configure_logging()
logger = logging.getLogger(__name__)


def _read_streamlit_secret(name, default=None):
    try:
        return st.secrets.get(name, default)
    except Exception:
        return default


GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or _read_streamlit_secret("GEMINI_API_KEY")
EXPECTED_GSPREAD_SERVICE_ACCOUNT = "eqms-sheets-bot@brazzaville-518818-s7.iam.gserviceaccount.com"


GSPREAD_CREDENTIALS_SOURCE = "not_loaded"

def _load_gspread_credentials():
    # Dedicated override avoids stale/duplicate GSPREAD_CREDENTIALS values
    # inherited from Render Environment Groups or older service settings.
    global GSPREAD_CREDENTIALS_SOURCE
    raw = os.getenv("EQMS_GOOGLE_SERVICE_ACCOUNT_JSON")
    source = "EQMS_GOOGLE_SERVICE_ACCOUNT_JSON environment"
    if raw is None or raw == "":
        raw = os.getenv("GSPREAD_CREDENTIALS")
        source = "GSPREAD_CREDENTIALS environment"
    if raw is None or raw == "":
        raw = _read_streamlit_secret("EQMS_GOOGLE_SERVICE_ACCOUNT_JSON")
        source = "EQMS_GOOGLE_SERVICE_ACCOUNT_JSON Streamlit secrets"
    if raw is None or raw == "":
        raw = _read_streamlit_secret("GSPREAD_CREDENTIALS")
        source = "GSPREAD_CREDENTIALS Streamlit secrets"
    GSPREAD_CREDENTIALS_SOURCE = source
    if not raw:
        log_event("GOOGLE_AUTH_FAILED", logging.ERROR, logger=logger, error_type="MissingCredentials", source=source)
        return None, "GSPREAD_CREDENTIALS is not configured in the environment or Streamlit secrets."
    try:
        credentials = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        log_event("GOOGLE_AUTH_FAILED", logging.ERROR, logger=logger, error_type="InvalidCredentialJSON", source=source)
        return None, "GSPREAD_CREDENTIALS is not valid JSON."
    if not isinstance(credentials, dict):
        return None, "GSPREAD_CREDENTIALS must contain a service-account JSON object."

    required = ("type", "project_id", "private_key", "client_email", "token_uri", "private_key_id")
    missing = [field for field in required if not credentials.get(field)]
    if missing:
        log_event("GOOGLE_AUTH_FAILED", logging.ERROR, logger=logger, error_type="MissingCredentialFields", source=source)
        return None, "GSPREAD_CREDENTIALS is missing required service-account fields."
    if credentials.get("type") != "service_account":
        return None, "GSPREAD_CREDENTIALS is not a service-account credential."
    if credentials.get("client_email") != EXPECTED_GSPREAD_SERVICE_ACCOUNT:
        log_event("GOOGLE_AUTH_FAILED", logging.ERROR, logger=logger, error_type="UnexpectedServiceAccount", source=source)
        return None, "GSPREAD_CREDENTIALS does not match the configured service account."

    credentials["private_key"] = str(credentials["private_key"]).replace("\\n", "\n").strip()
    if "-----BEGIN PRIVATE KEY-----" not in credentials["private_key"] or "-----END PRIVATE KEY-----" not in credentials["private_key"]:
        return None, "The service-account private-key field is not in valid PEM format."
    log_event("GOOGLE_CREDENTIALS_PARSED", logging.INFO, logger=logger, source=source, service_account=EXPECTED_GSPREAD_SERVICE_ACCOUNT)
    return credentials, None


GSPREAD_CREDENTIALS, GSPREAD_CREDENTIALS_ERROR = _load_gspread_credentials()

# ============================================================
# GOOGLE SHEET CONFIGURATION
# ============================================================

SHEET_ID = "1QcS3ZF3YYxSEykG0KiOUuXbTdBh0DMHdMgoqa9t8yrI"
DRIVE_FOLDER_ID = "1H1gf8WqfoTYFT_pU9WfIDLrHg-NpuUSI"

# ============================================================
# STATION MAPPING
# ============================================================

STATION_MAP = {
    'NTSK': 'New Tinsukia', 'GHY': 'Guwahati', 'NDLS': 'New Delhi', 'HWH': 'Howrah',
    'PNBE': 'Patna', 'BSB': 'Varanasi', 'CNB': 'Kanpur Central', 'LKO': 'Lucknow',
    'DDU': 'Pt. Deen Dayal Upadhyaya', 'GAYA': 'Gaya', 'MGS': 'Mughalsarai',
    'ASN': 'Asansol', 'DHN': 'Dhanbad', 'SC': 'Secunderabad', 'MAS': 'Chennai Central',
    'SBC': 'Bengaluru City', 'CSTM': 'Mumbai CSMT', 'BCT': 'Mumbai Central',
    'PUNE': 'Pune', 'ADI': 'Ahmedabad', 'BRC': 'Vadodara', 'JP': 'Jaipur',
    'AII': 'Ajmer', 'BPL': 'Bhopal', 'INDB': 'Indore', 'JBP': 'Jabalpur',
    'NGP': 'Nagpur', 'HYB': 'Hyderabad', 'BZA': 'Vijayawada', 'GNT': 'Guntur',
    'VSKP': 'Visakhapatnam', 'BBS': 'Bhubaneswar', 'KGP': 'Kharagpur',
    'KOAA': 'Kolkata', 'NJP': 'New Jalpaiguri', 'NBQ': 'New Bongaigaon',
    'KYQ': 'Kamakhya', 'DBRG': 'Dibrugarh', 'MXN': 'Mariani Junction',
    'FKG': 'Furkating', 'JTI': 'Jatinga', 'MFP': 'Muzaffarpur',
    'KIR': 'Katihar Junction', 'DEL': 'Delhi', 'SDAH': 'Sealdah',
    'TBM': 'Tambaram', 'YPR': 'Yesvantpur', 'SMVB': 'SMVT Bengaluru',
    'PRYJ': 'Prayagraj', 'DNR': 'Danapur', 'RE': 'Rewari', 'AY': 'Ayodhya',
    'MLDT': 'Malda Town', 'NNA': 'Naugachia', 'CLG': 'Kahalgaon', 'ROK': 'Rohtak',
    'BGP': 'Bhagalpur', 'JMP': 'Jamalpur', 'JYG': 'Jaynagar', 'BJU': 'Barauni',
    'SPJ': 'Samastipur', 'HJP': 'Hajipur', 'PPTA': 'Patliputra', 'ARA': 'Ara',
    'BXR': 'Buxar', 'TDL': 'Tundla', 'ALJN': 'Aligarh', 'GZB': 'Ghaziabad',
    'BKN': 'Bikaner', 'BME': 'Barmer', 'JU': 'Jodhpur', 'UDZ': 'Udaipur',
    'RTM': 'Ratlam', 'UJN': 'Ujjain', 'ST': 'Surat', 'BL': 'Valsad',
    'TVC': 'Thiruvananthapuram', 'ERS': 'Ernakulam', 'MAQ': 'Mangalore',
    'MS': 'Chennai Egmore', 'AF': 'Agra Fort', 'MTJ': 'Mathura', 'GWL': 'Gwalior',
    'JHS': 'Jhansi', 'BHUJ': 'Bhuj', 'GIMB': 'Gandhidham', 'ANND': 'Anand',
    'ND': 'Nadiad', 'BH': 'Bharuch', 'NVS': 'Navsari', 'BSR': 'Vasai Road',
    'BVI': 'Borivali', 'DDR': 'Dadar', 'KYN': 'Kalyan', 'NK': 'Nashik Road',
    'MMR': 'Manmad', 'BSL': 'Bhusaval', 'AK': 'Akola', 'BPQ': 'Balharshah',
    'SKZR': 'Sirpur Kagaznagar', 'MCI': 'Manchiryal', 'KZJ': 'Kazipet',
    'KCG': 'Kacheguda', 'MBNR': 'Mahbubnagar', 'TEL': 'Tenali', 'OGL': 'Ongole',
    'NLR': 'Nellore', 'GDR': 'Gudur', 'CGL': 'Chengalpattu', 'VM': 'Villupuram',
    'TJ': 'Thanjavur', 'TPJ': 'Tiruchirappalli', 'MDU': 'Madurai',
    'NCJ': 'Nagercoil', 'QLN': 'Kollam', 'ALLP': 'Alappuzha', 'TCR': 'Thrissur',
    'PGT': 'Palakkad', 'CBE': 'Coimbatore', 'SA': 'Salem', 'JTJ': 'Jolarpettai',
    'KPD': 'Katpadi', 'AJJ': 'Arakkonam', 'PER': 'Perambur', 'KMU': 'Kumbakonam',
    'MV': 'Mayiladuthurai', 'CDM': 'Chidambaram', 'TDPR': 'Tirupadripulyur',
    'CTC': 'Cuttack', 'BHC': 'Bhadrak', 'SRC': 'Santragachi', 'GMO': 'Gomoh',
    'KQR': 'Koderma', 'BBK': 'Barabanki', 'GD': 'Gonda', 'BST': 'Basti',
    'GKP': 'Gorakhpur', 'DEOS': 'Deoria Sadar', 'DGR': 'Durgapur',
    'BWN': 'Bardhaman', 'VZM': 'Vizianagaram', 'SLO': 'Samalkot',
    'RJY': 'Rajahmundry', 'WADI': 'Wadi', 'YG': 'Yadgir', 'RC': 'Raichur',
    'GTL': 'Guntakal', 'DHNE': 'Dhone', 'KRNT': 'Kurnool City', 'GWD': 'Gadwal',
    'PNU': 'Palanpur', 'ABR': 'Abu Road', 'FA': 'Falna', 'MJ': 'Marwar Junction',
    'AWR': 'Alwar', 'SUR': 'Solapur', 'GR': 'Gulbarga', 'CSMT': 'Mumbai CSMT',
    'AGC': 'Agra Cantt', 'KOJ': 'Kokrajhar'
}
