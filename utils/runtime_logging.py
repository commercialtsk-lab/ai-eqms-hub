"""Centralized, secret-safe runtime logging for Render/Streamlit."""
import logging
import re
import sys
import uuid

_REDACTIONS = (
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"(?i)(api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|private[_-]?key)(\s*[=:]\s*)[^\s,;]+"), r"\1\2[REDACTED]"),
    (re.compile(r"(?<!\d)\d{10}(?!\d)"), "[REDACTED_10_DIGIT_ID]"),
)


class SecretSafeFormatter(logging.Formatter):
    def format(self, record):
        rendered = super().format(record)
        for pattern, replacement in _REDACTIONS:
            rendered = pattern.sub(replacement, rendered)
        return rendered


class RuntimeDefaultsFilter(logging.Filter):
    def filter(self, record):
        if not hasattr(record, "event"):
            record.event = "LOG"
        if not hasattr(record, "request_id"):
            record.request_id = "-"
        return True


def configure_runtime_logging():
    """Attach exactly one INFO+ stdout handler; Render captures stdout/stderr."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(getattr(handler, "_eqms_runtime_handler", False) for handler in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler._eqms_runtime_handler = True
        handler.setLevel(logging.INFO)
        handler.addFilter(RuntimeDefaultsFilter())
        handler.setFormatter(SecretSafeFormatter(
            "%(asctime)s %(levelname)s event=%(event)s request_id=%(request_id)s logger=%(name)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        ))
        root.addHandler(handler)
    return logging.getLogger("ai_eqms_hub")


def new_request_id():
    return uuid.uuid4().hex[:12]


def log_event(event, level=logging.INFO, request_id="-", logger_name="ai_eqms_hub", **fields):
    """Write structured key/value fields; callers must never pass user content or secrets."""
    logger = logging.getLogger(logger_name)
    safe_fields = []
    for key, value in sorted(fields.items()):
        if value is None:
            continue
        value = str(value).replace("\\n", " ").replace("\n", " ").replace("\r", " ")
        safe_fields.append("{}={!r}".format(key, value[:240]))
    logger.log(
        level,
        " ".join(safe_fields) if safe_fields else "operation",
        extra={"event": event, "request_id": request_id or "-"},
        stack_info=False,
    )
