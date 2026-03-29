"""
Stripe Webhook -- Certificate Issuance Pipeline
------------------------------------------------
Payment does NOT enroll students. All students already exist in the
enrollment DB. A successful payment triggers certificate generation
if the student meets their classification-specific criteria.

Full pipeline per payment_intent.succeeded:
  1. Verify Stripe webhook signature
  2. Stripe-level duplicate guard (ProcessedEvent table)
  3. Look up student in enrollment DB (must exist pre-payment)
  4. Duplicate certificate guard (CertificateRecord table)
  5. Fetch live metrics from Google Classroom
  6. Classification-specific eligibility check (sync / async)
  7. Ethics Distinction evaluation (independent)
  8. Render certificate PNG with student name autofilled
  9. Email certificate (+ any distinctions) to Stripe receipt_email
 10. Persist CertificateRecord + ProcessedEvent
"""

import os
import logging
from datetime import datetime

import stripe
from flask import Flask, request, jsonify
from dotenv import load_dotenv

from database import db, init_db
from enrollment_db import enrollment_db, init_enrollment_db
from models import CertificateRecord, ProcessedEvent
from student_service import StudentService
from classroom_client import GoogleClassroomClient
from certificate_service import CertificateService

# ── App setup ─────────────────────────────────────────────────────────────────
load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

app = Flask(__name__)

# Certificate / payment DB
app.config["SQLALCHEMY_DATABASE_URI"]        = os.getenv("DATABASE_URL", "sqlite:///certificates.db")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Stripe
stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
WEBHOOK_SECRET  = os.getenv("STRIPE_WEBHOOK_SECRET")

# Shared service instances (stateless, safe to reuse across requests)
classroom_client    = GoogleClassroomClient.from_service_account()
certificate_service = CertificateService()

# Initialise both databases
init_db(app)
init_enrollment_db(app)


# ── Webhook endpoint ──────────────────────────────────────────────────────────
@app.route("/webhook", methods=["POST"])
def stripe_webhook():
    payload    = request.get_data(as_text=True)
    sig_header = request.headers.get("Stripe-Signature")

    # 1. Verify Stripe signature
    try:
        event = stripe.Webhook.construct_event(payload, sig_header, WEBHOOK_SECRET)
    except stripe.error.SignatureVerificationError:
        logger.warning("Invalid Stripe signature -- rejected")
        return jsonify({"error": "Invalid signature"}), 400
    except Exception as exc:
        logger.error("Webhook parse error: %s", exc)
        return jsonify({"error": "Bad request"}), 400

    logger.info("Stripe event: type=%s id=%s", event["type"], event["id"])

    if event["type"] == "payment_intent.succeeded":
        return handle_payment_succeeded(event)

    if event["type"] == "payment_intent.payment_failed":
        return handle_payment_failed(event)

    return jsonify({"status": "ignored", "event_type": event["type"]}), 200


# ── Handlers ──────────────────────────────────────────────────────────────────
def handle_payment_succeeded(event: dict):
    event_id          = event["id"]
    payment_intent    = event["data"]["object"]
    payment_intent_id = payment_intent["id"]

    with app.app_context():
        # 2. Stripe-level duplicate guard
        if _is_duplicate_event(event_id, payment_intent_id):
            logger.info("Duplicate Stripe event ignored: event_id=%s", event_id)
            return jsonify({"status": "duplicate", "event_id": event_id}), 200

        # Resolve student email:
        #   Priority: metadata.student_email -> receipt_email
        metadata      = payment_intent.get("metadata", {})
        student_email = metadata.get("student_email") or payment_intent.get("receipt_email")

        if not student_email:
            logger.error("No student email found in payment: event_id=%s", event_id)
            _record_event(event_id, payment_intent_id, status="failed", reason="missing_email")
            db.session.commit()
            return jsonify({"error": "Missing student_email in metadata or receipt_email"}), 422

        # 3–10. Full certificate pipeline
        service = StudentService(
            cert_session        = db.session,
            enrollment_session  = enrollment_db.session,
            classroom_client    = classroom_client,
            certificate_service = certificate_service,
        )
        result = service.process_payment(
            email             = student_email,
            payment_intent_id = payment_intent_id,
            metadata          = metadata,
        )

        # Persist idempotency record
        _record_event(
            event_id,
            payment_intent_id,
            status = result["status"],
            reason = (
                "; ".join(result.get("failures", []))
                or result.get("reason")
            ),
        )
        db.session.commit()

        # 2xx for terminal states we handled cleanly; 422 for ineligible/missing data
        ok_statuses = {"issued", "duplicate", "ineligible"}
        http_status = 200 if result["status"] in ok_statuses else 422
        return jsonify(result), http_status


def handle_payment_failed(event: dict):
    pi = event["data"]["object"]
    logger.warning(
        "Payment failed: payment_intent_id=%s error=%s",
        pi["id"],
        pi.get("last_payment_error", {}).get("message"),
    )
    return jsonify({"status": "payment_failed"}), 200


# ── Helpers ───────────────────────────────────────────────────────────────────
def _is_duplicate_event(event_id: str, payment_intent_id: str) -> bool:
    """Return True if we have already processed this Stripe event."""
    return (
        db.session.query(ProcessedEvent)
        .filter(
            (ProcessedEvent.stripe_event_id   == event_id)
            | (ProcessedEvent.payment_intent_id == payment_intent_id)
        )
        .first() is not None
    )


def _record_event(
    event_id: str,
    payment_intent_id: str,
    status: str,
    reason: str | None = None,
) -> None:
    db.session.add(ProcessedEvent(
        stripe_event_id   = event_id,
        payment_intent_id = payment_intent_id,
        status            = status,
        reason            = reason,
        processed_at      = datetime.utcnow(),
    ))


# ── Health check ──────────────────────────────────────────────────────────────
@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200


if __name__ == "__main__":
    with app.app_context():
        db.create_all()
    app.run(port=5000, debug=False)
