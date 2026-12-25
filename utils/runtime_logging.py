"""Centralized, secret-safe runtime logging for Streamlit and worker processes."""
import contextvars
import datetime as _dt
import json
import logging
import re
import sys
import threading
import uuid
import atexit
from contextlib import contextmanager

_correlation_id = contextvars.ContextVar("eqms_correlation_id", default="-")
_session_id = contextvars.ContextVar("eqms_session_id", default="-")
_configured = False
_config_lock = threading.Lock()

_SECRET_KEY = re.compile(r"(api[_-]?key|private[_-]?key|password|secret|token|credential|authorization)", re.I)
_SECRET_VALUE = re.compile(r"(?i)(AIza[0-9A-Za-z_\-]{20,}|Bearer\s+[A-Za-z0-9._\-]+)")
_PNR_VALUE = re.compile(r"(?<!\d)\d{10}(?!\d)")


def _redact(value):
    if isinstance(value, dict):
        return {str(k): ("[REDACTED]" if _SECRET_KEY.search(str(k)) else _redact(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        value = re.sub(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", "[REDACTED_PRIVATE_KEY]", value, flags=re.S)
        value = re.sub(r"(?i)([?&](?:key|token|access_token)=)[^&\s]+", r"\1[REDACTED]", value)
        value = _SECRET_VALUE.sub("[REDACTED]", value)
        return _PNR_VALUE.sub("[MASKED_PNR]", value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)


class _JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = {
            "timestamp": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds"),
            "severity": record.levelname,
            "event": _redact(getattr(record, "event_name", record.getMessage())),
            "logger": record.name,
            "correlation_id": getattr(record, "correlation_id", _correlation_id.get()),
            "session_id": getattr(record, "session_id", _session_id.get()),
        }
        fields = getattr(record, "event_fields", None)
        if fields:
            payload["details"] = _redact(fields)
        if record.exc_info:
            payload["exception"] = _redact(self.formatException(record.exc_info))
        elif record.stack_info:
            payload["stack"] = _redact(record.stack_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging():
    """Install exactly one stdout handler, suitable for Render Application Logs."""
    global _configured
    with _config_lock:
        root = logging.getLogger()
        if not _configured:
            handler = next((h for h in root.handlers if getattr(h, "_eqms_handler", False)), None)
            if handler is None:
                handler = logging.StreamHandler(sys.stdout)
                handler._eqms_handler = True
                handler.setFormatter(_JsonFormatter())
                root.addHandler(handler)
            root.setLevel(logging.INFO)
            for name in ("google", "urllib3", "httpx", "httpcore"):
                logging.getLogger(name).setLevel(logging.WARNING)
            _configured = True
        return logging.getLogger("eqms.runtime")


def log_event(event, level=logging.INFO, **fields):
    logger = configure_logging()
    logger.log(level, event, extra={
        "event_name": str(event),
        "event_fields": fields,
        "correlation_id": _correlation_id.get(),
        "session_id": _session_id.get(),
    })


_application_start_logged = False


def log_application_start_once():
    global _application_start_logged
    if not _application_start_logged:
        _application_start_logged = True
        log_event("APPLICATION_START", component="streamlit")


def set_session_id(session_id):
    _session_id.set(str(session_id or "-"))


@contextmanager
def operation_context(session_id=None):
    corr = str(uuid.uuid4())
    corr_token = _correlation_id.set(corr)
    session_token = None
    if session_id:
        session_token = _session_id.set(str(session_id))
    try:
        yield corr
    finally:
        _correlation_id.reset(corr_token)
        if session_token is not None:
            _session_id.reset(session_token)


def new_session_id():
    return str(uuid.uuid4())


def _sys_excepthook(exc_type, exc_value, exc_traceback):
    logging.getLogger("eqms.runtime").error(
        "UNHANDLED_EXCEPTION",
        exc_info=(exc_type, exc_value, exc_traceback),
        extra={"event_name": "UNHANDLED_EXCEPTION"},
    )


def _thread_excepthook(args):
    logging.getLogger("eqms.runtime").error(
        "UNHANDLED_EXCEPTION",
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        extra={"event_name": "UNHANDLED_EXCEPTION", "event_fields": {"thread": args.thread.name if args.thread else "unknown"}},
    )


sys.excepthook = _sys_excepthook
if hasattr(threading, "excepthook"):
    threading.excepthook = _thread_excepthook


def _shutdown():
    if _configured:
        log_event("APPLICATION_SHUTDOWN", logging.INFO)


atexit.register(_shutdown)
configure_logging()
