import logging
import os

from flask import Flask, request, jsonify

from utils.logging_config import configure_logging, log_event

configure_logging()
logger = logging.getLogger(__name__)
app = Flask(__name__)

VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN") or os.environ.get("SECRET_TOKEN", "")


@app.route("/webhook", methods=["GET"])
def verify_webhook():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")

    if not VERIFY_TOKEN:
        log_event("WEBHOOK_VERIFICATION_FAILED", logging.ERROR, logger=logger, error_type="MissingVerifyToken")
        return "Webhook verification is not configured", 503

    if mode == "subscribe" and token and token == VERIFY_TOKEN:
        log_event("WEBHOOK_VERIFIED", logging.INFO, logger=logger)
        return challenge or "", 200

    log_event("WEBHOOK_VERIFICATION_FAILED", logging.WARNING, logger=logger, error_type="TokenMismatch")
    return "Verification failed", 403


@app.route("/webhook", methods=["POST"])
def receive_message():
    data = request.get_json(silent=True) or {}
    # Never print/log raw webhook payloads: they can contain phone numbers and message text.
    entries = data.get("entry", []) if isinstance(data, dict) else []
    event_count = sum(len(item.get("changes", [])) for item in entries if isinstance(item, dict))
    log_event("WEBHOOK_EVENT_RECEIVED", logging.INFO, logger=logger,
              operation="webhook", row_count=event_count)
    return jsonify({"status": "success"}), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
