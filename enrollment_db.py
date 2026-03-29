"""
enrollment_db.py — External Enrollment Database
-------------------------------------------------
This is a SEPARATE database from the Stripe/payment DB.
It stores institutional enrollment records including:
  • Student classification (synchronous / asynchronous)
  • Research poster submission status
  • Ethics course enrollment (for distinction eligibility)

In production this would be your LMS or SIS (Student Information System).
The EnrollmentRecord is READ-ONLY from the webhook's perspective —
it is populated by your admissions / registrar system.
"""

import os
from datetime import datetime

from flask_sqlalchemy import SQLAlchemy

# Separate SQLAlchemy instance bound to the enrollment DB
enrollment_db = SQLAlchemy()


def init_enrollment_db(app):
    """Bind the enrollment SQLAlchemy instance to the Flask app."""
    enrollment_db_url = os.getenv("ENROLLMENT_DATABASE_URL", "sqlite:///enrollment.db")
    app.config["ENROLLMENT_DATABASE_URL"] = enrollment_db_url

    # Flask-SQLAlchemy supports multiple binds via SQLALCHEMY_BINDS
    # We add the enrollment DB as a named bind key "enrollment"
    existing_binds = app.config.get("SQLALCHEMY_BINDS") or {}
    existing_binds["enrollment"] = enrollment_db_url
    app.config["SQLALCHEMY_BINDS"] = existing_binds

    enrollment_db.init_app(app)
    with app.app_context():
        enrollment_db.create_all(bind_key="enrollment")


class EnrollmentRecord(enrollment_db.Model):
    """
    Institutional record for a student in the enrollment system.

    classification:
        'synchronous'  — live, scheduled sessions; stricter requirements
        'asynchronous' — self-paced; no attendance requirement

    ethics_enrolled:
        True if the student is registered in at least one ethics course.
        Required to be evaluated for the Ethics Distinction.

    research_poster_submitted:
        Whether the student has submitted their required research poster.
        Required only for synchronous students.
    """
    __tablename__  = "enrollment_records"
    __bind_key__   = "enrollment"   # routes to ENROLLMENT_DATABASE_URL

    id             = enrollment_db.Column(enrollment_db.Integer, primary_key=True)
    email          = enrollment_db.Column(enrollment_db.String(255), unique=True,
                                          nullable=False, index=True)
    full_name      = enrollment_db.Column(enrollment_db.String(255), nullable=False)
    student_id     = enrollment_db.Column(enrollment_db.String(100), nullable=True)

    # ── Classification ────────────────────────────────────────────────────────
    classification = enrollment_db.Column(
        enrollment_db.String(20),
        nullable=False,
        default="asynchronous",
    )  # 'synchronous' | 'asynchronous'

    # ── Research poster ───────────────────────────────────────────────────────
    research_poster_submitted    = enrollment_db.Column(enrollment_db.Boolean,
                                                         nullable=False, default=False)
    research_poster_submitted_at = enrollment_db.Column(enrollment_db.DateTime,
                                                         nullable=True)

    # ── Ethics distinction eligibility ────────────────────────────────────────
    ethics_enrolled              = enrollment_db.Column(enrollment_db.Boolean,
                                                         nullable=False, default=False)

    created_at  = enrollment_db.Column(enrollment_db.DateTime, default=datetime.utcnow)
    updated_at  = enrollment_db.Column(enrollment_db.DateTime, default=datetime.utcnow,
                                        onupdate=datetime.utcnow)

    @property
    def is_synchronous(self) -> bool:
        return self.classification.lower() == "synchronous"

    @property
    def is_asynchronous(self) -> bool:
        return self.classification.lower() == "asynchronous"

    def __repr__(self):
        return (
            f"<EnrollmentRecord {self.email} "
            f"classification={self.classification} "
            f"poster={self.research_poster_submitted}>"
        )
