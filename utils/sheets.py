"""Shared, validated Google Sheets authentication and data access."""
import logging
import time

import gspread
import pandas as pd
import requests
import streamlit as st
from utils.runtime_logging import log_event
from google.oauth2.service_account import Credentials

from utils.config import (
    GSPREAD_CREDENTIALS,
    GSPREAD_CREDENTIALS_ERROR,
    SHEET_ID,
)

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


def google_call_with_retry(operation, callback, attempts=3):
    """Retry only transient transport, quota and server failures."""
    for attempt in range(1, attempts + 1):
        try:
            return callback()
        except Exception as exc:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            transient = (
                status == 429
                or (isinstance(status, int) and status >= 500)
                or isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError))
            )
            if not transient or attempt >= attempts:
                raise
            delay = min(2 ** (attempt - 1), 4)
            log_event("GOOGLE_API_RETRY", logging.WARNING, operation=operation, attempt=attempt, status_code=status, delay_seconds=delay)
            time.sleep(delay)


def _credential_fingerprint():
    """Non-secret cache key; key rotation creates a fresh authorized client."""
    if GSPREAD_CREDENTIALS:
        return "{}:{}".format(
            GSPREAD_CREDENTIALS.get("client_email", ""),
            GSPREAD_CREDENTIALS.get("private_key_id", ""),
        )
    return "missing"


def get_service_account_credentials(scopes=None):
    """Create short-lived google-auth credentials from validated service-account data."""
    if GSPREAD_CREDENTIALS_ERROR:
        log_event("GOOGLE_AUTH_FAILED", logging.ERROR, reason="credential_validation_failed")
        raise ValueError(GSPREAD_CREDENTIALS_ERROR)
    if not GSPREAD_CREDENTIALS:
        log_event("GOOGLE_AUTH_FAILED", logging.ERROR, reason="credentials_missing")
        raise RuntimeError("Google Sheets service-account credentials are not configured.")

    try:
        return Credentials.from_service_account_info(
            dict(GSPREAD_CREDENTIALS),
            scopes=scopes or SHEETS_SCOPES,
        )
    except Exception as exc:
        log_event("GOOGLE_AUTH_FAILED", logging.ERROR, error_type=type(exc).__name__)
        logger.exception("Google service-account credential construction failed.")
        raise


@st.cache_resource(show_spinner=False)
def _cached_sheets_client(credential_fingerprint):
    # The fingerprint invalidates this resource cache when the service-account key changes.
    del credential_fingerprint
    log_event("GOOGLE_AUTH_STARTED", operation="create_gspread_client")
    try:
        credentials = get_service_account_credentials(SHEETS_SCOPES)
        client = gspread.authorize(credentials)
        log_event("GOOGLE_CLIENT_CREATED", operation="create_gspread_client", identity=GSPREAD_CREDENTIALS.get("client_email", "unknown"))
        return client
    except Exception as exc:
        log_event("GOOGLE_AUTH_FAILED", logging.ERROR, operation="create_gspread_client", error_type=type(exc).__name__)
        logger.exception("Google Sheets client initialization failed.")
        raise


def init_sheets():
    """Return the shared gspread client, keyed by the active credential version."""
    return _cached_sheets_client(_credential_fingerprint())


@st.cache_data(ttl=10, show_spinner=False)
def _load_sheet_data_cached(sheet_name, sheet_id, credential_fingerprint):
    del credential_fingerprint
    log_event("CACHE_MISS", cache="utility_sheet_data", worksheet=sheet_name)
    gc = init_sheets()
    spreadsheet = google_call_with_retry("open_spreadsheet", lambda: gc.open_by_key(sheet_id))
    log_event("GOOGLE_AUTH_SUCCESS", operation="load_sheet_data", worksheet=sheet_name)
    log_event("SPREADSHEET_OPEN_SUCCESS", worksheet=sheet_name)
    worksheet = google_call_with_retry("open_worksheet", lambda: spreadsheet.worksheet(sheet_name))
    log_event("WORKSHEET_READ_STARTED", worksheet=sheet_name)
    all_data = google_call_with_retry("read_worksheet", worksheet.get_all_values)
    log_event("WORKSHEET_READ_SUCCESS", worksheet=sheet_name, row_count=len(all_data))
    log_event("DATA_PROCESSING_STARTED", worksheet=sheet_name)

    config = SHEET_CONFIG.get(sheet_name, {"start_row": 1})
    start_row = config["start_row"]
    if len(all_data) < start_row:
        return pd.DataFrame()

    headers_raw = all_data[start_row - 2] if start_row > 1 else (all_data[0] if all_data else [])
    data_rows = all_data[start_row - 1:] if start_row <= len(all_data) else []
    if not data_rows:
        return pd.DataFrame()

    seen = {}
    unique_headers = []
    for header in headers_raw:
        header_text = str(header).strip() or "Unnamed"
        if header_text in seen:
            seen[header_text] += 1
            unique_headers.append("{}_{}".format(header_text, seen[header_text]))
        else:
            seen[header_text] = 0
            unique_headers.append(header_text)

    max_cols = len(unique_headers)
    padded_rows = [(list(row) + [""] * max(0, max_cols - len(row)))[:max_cols] for row in data_rows]
    dataframe = pd.DataFrame(padded_rows, columns=unique_headers)
    dataframe["_sheet_row"] = list(range(start_row, start_row + len(dataframe)))
    log_event("DATA_PROCESSING_SUCCESS", worksheet=sheet_name, records=len(dataframe), columns=len(unique_headers))
    return dataframe


def load_sheet_data_cached(sheet_name, sheet_id=SHEET_ID):
    """Load data; failed API calls are logged and are not cached as empty results."""
    try:
        log_event("CACHE_LOOKUP", cache="utility_sheet_data", worksheet=sheet_name)
        return _load_sheet_data_cached(sheet_name, sheet_id, _credential_fingerprint())
    except Exception as exc:
        log_event("WORKSHEET_READ_FAILED", logging.ERROR, worksheet=sheet_name, error_type=type(exc).__name__)
        log_event("DATA_PROCESSING_FAILED", logging.ERROR, worksheet=sheet_name, error_type=type(exc).__name__)
        logger.exception("Google Sheets read failed for worksheet=%s.", sheet_name)
        st.error("Google Sheets could not load the {} worksheet. Check the app logs for the diagnostic.".format(sheet_name))
        return pd.DataFrame()
