"""Centralized, structured, stdout logging for Render and local Streamlit runs."""
import atexit
import contextvars
import json
import logging
import os
import sys
import time
import uuid

_session_id = contextvars.ContextVar("eqms_session_id", default="-")
_request_id = contextvars.ContextVar("eqms_request_id", default="-")
_configured = False
_previous_excepthook = sys.excepthook


class _JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "severity": record.levelname,
            "event": getattr(record, "event", "LOG"),
            "logger": record.name,
            "session_id": getattr(record, "session_id", _session_id.get()),
            "request_id": getattr(record, "request_id", _request_id.get()),
            "message": record.getMessage(),
        }
        for key in ("duration_ms", "worksheet", "row_count", "column_count",
                    "status_code", "error_type", "source", "cache", "operation",
                    "query_length", "model", "service_account", "spreadsheet_id"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging():
    """Install one flushed stdout handler; safe to call repeatedly on Streamlit reruns."""
    global _configured
    root = logging.getLogger()
    root.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    if not any(getattr(h, "_eqms_handler", False) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler._eqms_handler = True
        handler.setLevel(logging.INFO)
        handler.setFormatter(_JsonFormatter())
        root.addHandler(handler)
    for handler in root.handlers:
        if getattr(handler, "_eqms_handler", False):
            handler.flush()
    logging.captureWarnings(True)
    if not _configured:
        def _handle_uncaught(exc_type, exc_value, exc_tb):
            if issubclass(exc_type, KeyboardInterrupt):
                return _previous_excepthook(exc_type, exc_value, exc_tb)
            logging.getLogger("eqms.runtime").error(
                "UNHANDLED_EXCEPTION", extra={"event": "UNHANDLED_EXCEPTION"},
                exc_info=(exc_type, exc_value, exc_tb),
            )
        sys.excepthook = _handle_uncaught
        atexit.register(lambda: log_event("APPLICATION_SHUTDOWN", logging.INFO))
        _configured = True
        log_event("APPLICATION_START", logging.INFO, operation="streamlit")
    return logging.getLogger("eqms")


def set_session_context(session_id):
    _session_id.set(str(session_id or "-"))


def start_request():
    request_id = uuid.uuid4().hex[:12]
    _request_id.set(request_id)
    return request_id


def end_request():
    _request_id.set("-")


def log_event(event, level=logging.INFO, logger=None, exc_info=None, **fields):
    configure_logging()
    target = logger or logging.getLogger("eqms.runtime")
    safe = {k: v for k, v in fields.items() if v is not None}
    target.log(level, event, exc_info=exc_info, extra={
        "event": event,
        "session_id": _session_id.get(),
        "request_id": _request_id.get(),
        **safe,
    })
    for handler in logging.getLogger().handlers:
        if getattr(handler, "_eqms_handler", False):
            handler.flush()


def safe_error_type(exc):
    return type(exc).__name__
