"""Shared Google Sheets client and resilient worksheet reads."""
import logging
import time

import gspread
import pandas as pd
import streamlit as st
from google.oauth2.service_account import Credentials

from utils.config import GSPREAD_CREDENTIALS, GSPREAD_CREDENTIALS_ERROR, SHEET_ID
from utils.logging_config import log_event

logger = logging.getLogger(__name__)

SHEET_CONFIG = {
    "EQ": {"start_row": 5, "pnr_col": 1, "train_col": 5, "doj_col": 7},
    "DATA": {"start_row": 3, "pnr_col": 1, "train_col": 5, "doj_col": 7},
    "FINAL": {"start_row": 6, "pnr_col": 7, "train_col": 1, "doj_col": 12},
    "DATA2": {"start_row": 4, "pnr_col": 7, "train_col": 1, "doj_col": 12},
}
SHEETS_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]


def _credential_fingerprint():
    if GSPREAD_CREDENTIALS:
        return "{}:{}".format(GSPREAD_CREDENTIALS.get("client_email", ""), GSPREAD_CREDENTIALS.get("private_key_id", ""))
    return "missing"


def get_service_account_credentials(scopes=None):
    if GSPREAD_CREDENTIALS_ERROR:
        raise ValueError(GSPREAD_CREDENTIALS_ERROR)
    if not GSPREAD_CREDENTIALS:
        raise RuntimeError("Google Sheets service-account credentials are not configured.")
    return Credentials.from_service_account_info(dict(GSPREAD_CREDENTIALS), scopes=scopes or SHEETS_SCOPES)


@st.cache_resource(show_spinner=False)
def _cached_sheets_client(credential_fingerprint):
    del credential_fingerprint
    log_event("GOOGLE_AUTH_STARTED", logging.INFO, logger=logger)
    try:
        client = gspread.authorize(get_service_account_credentials(SHEETS_SCOPES))
        log_event("GOOGLE_AUTH_SUCCESS", logging.INFO, logger=logger, service_account=GSPREAD_CREDENTIALS.get("client_email"))
        return client
    except Exception as exc:
        log_event("GOOGLE_AUTH_FAILED", logging.ERROR, logger=logger, error_type=type(exc).__name__, exc_info=True)
        raise


def init_sheets(force_refresh=False):
    if force_refresh:
        _cached_sheets_client.clear()
    return _cached_sheets_client(_credential_fingerprint())


def read_worksheet(sheet_name, sheet_id, retry=True):
    started = time.monotonic()
    log_event("SPREADSHEET_OPEN_STARTED", logging.INFO, logger=logger, worksheet=sheet_name, spreadsheet_id=sheet_id)
    try:
        gc = init_sheets()
        spreadsheet = gc.open_by_key(sheet_id)
        log_event("SPREADSHEET_OPEN_SUCCESS", logging.INFO, logger=logger, worksheet=sheet_name, spreadsheet_id=sheet_id)
    except Exception as exc:
        log_event("SPREADSHEET_OPEN_FAILED", logging.ERROR, logger=logger, worksheet=sheet_name,
                  error_type=type(exc).__name__, duration_ms=round((time.monotonic()-started)*1000, 2), exc_info=True)
        message = str(exc).lower()
        transient = any(token in message for token in ("429", "500", "502", "503", "504", "timeout", "timed out", "connection reset", "temporarily unavailable"))
        if retry and transient:
            log_event("GOOGLE_SHEETS_RETRY", logging.WARNING, logger=logger, worksheet=sheet_name)
            time.sleep(1.0)
            init_sheets(force_refresh=True)
            return read_worksheet(sheet_name, sheet_id, retry=False)
        raise

    try:
        worksheet = spreadsheet.worksheet(sheet_name)
        log_event("WORKSHEET_READ_STARTED", logging.INFO, logger=logger, worksheet=sheet_name)
        values = worksheet.get_all_values()
        log_event("WORKSHEET_READ_SUCCESS", logging.INFO, logger=logger, worksheet=sheet_name,
                  row_count=len(values), column_count=max((len(row) for row in values), default=0),
                  duration_ms=round((time.monotonic()-started)*1000, 2))
        return values
    except Exception as exc:
        log_event("WORKSHEET_READ_FAILED", logging.ERROR, logger=logger, worksheet=sheet_name,
                  error_type=type(exc).__name__, duration_ms=round((time.monotonic()-started)*1000, 2), exc_info=True)
        message = str(exc).lower()
        transient = any(token in message for token in ("429", "500", "502", "503", "504", "timeout", "timed out", "connection reset", "temporarily unavailable"))
        if retry and transient:
            log_event("GOOGLE_SHEETS_RETRY", logging.WARNING, logger=logger, worksheet=sheet_name)
            time.sleep(1.0)
            init_sheets(force_refresh=True)
            return read_worksheet(sheet_name, sheet_id, retry=False)
        raise


@st.cache_data(ttl=10, show_spinner=False)
def _load_sheet_data_cached(sheet_name, sheet_id, credential_fingerprint):
    del credential_fingerprint
    started = time.monotonic()
    log_event("DATA_PROCESSING_STARTED", logging.INFO, logger=logger, worksheet=sheet_name)
    values = read_worksheet(sheet_name, sheet_id)
    start_row = SHEET_CONFIG.get(sheet_name, {"start_row": 1})["start_row"]
    if not values or len(values) < start_row:
        result = pd.DataFrame()
    else:
        headers = values[start_row - 2] if start_row > 1 else values[0]
        data_rows = values[start_row - 1:]
        seen, unique_headers = {}, []
        for header in headers:
            name = str(header).strip() or "Unnamed"
            if name in seen:
                seen[name] += 1
                name = "{}_{}".format(name, seen[name])
            else:
                seen[name] = 0
            unique_headers.append(name)
        width = len(unique_headers)
        rows = [(list(row) + [""] * max(0, width-len(row)))[:width] for row in data_rows]
        result = pd.DataFrame(rows, columns=unique_headers)
        result["_sheet_row"] = list(range(start_row, start_row + len(result)))
    log_event("DATA_PROCESSING_SUCCESS", logging.INFO, logger=logger, worksheet=sheet_name,
              row_count=len(result), duration_ms=round((time.monotonic()-started)*1000, 2))
    return result


def load_sheet_data_cached(sheet_name, sheet_id=SHEET_ID):
    fingerprint = _credential_fingerprint()
    log_event("CACHE_LOOKUP", logging.INFO, logger=logger, worksheet=sheet_name, cache="streamlit_ttl_10s")
    try:
        return _load_sheet_data_cached(sheet_name, sheet_id, fingerprint)
    except Exception as exc:
        error_type = type(exc).__name__
        error_text = str(exc).replace("\\n", " ")[:700]
        print("EQMS_SHEETS_VISIBLE_DIAGNOSTIC [{}]: {}: {}".format(sheet_name, error_type, error_text), flush=True)
        log_event("DATA_PROCESSING_FAILED", logging.ERROR, logger=logger, worksheet=sheet_name,
                  error_type=error_type, exc_info=True)
        st.error("Google Sheets diagnostic — {} worksheet — {}: {}".format(sheet_name, error_type, error_text))
        return pd.DataFrame()
