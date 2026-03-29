"""
models.py -- SQLAlchemy ORM models (Payment / Certificate DB)

Purpose shift:
  The payment does NOT enroll the student -- all students are already
  present in the enrollment DB. Payment triggers a CERTIFICATE if the
  student passes their classification-specific criteria.

This database tracks:
  - CertificateRecord  -- one per issued certificate (audit log + status)
  - ProcessedEvent     -- Stripe idempotency log
"""

from datetime import datetime
from database import db


class CertificateRecord(db.Model):
    """
    One record per certificate issuance attempt.

    Lifecycle:
      payment received -> criteria checked -> certificate rendered + emailed
                                           -> status = 'issued'
      payment received -> criteria not met -> status = 'ineligible'
      payment received -> already issued   -> status = 'duplicate'

    The student's eligibility snapshots are stored for audit purposes.
    """
    __tablename__ = "certificate_records"

    id                = db.Column(db.Integer,     primary_key=True)
    email             = db.Column(db.String(255), nullable=False, index=True)
    full_name         = db.Column(db.String(255), nullable=False)
    google_user_id    = db.Column(db.String(255), nullable=True)

    # -- Payment ---------------------------------------------------------------
    payment_intent_id = db.Column(db.String(255), unique=True, nullable=False)
    course_id         = db.Column(db.String(100), nullable=True)

    # -- Certificate status ----------------------------------------------------
    status            = db.Column(db.String(30),  nullable=False, default="pending")
    # status: pending | issued | ineligible | failed | duplicate

    issued_at         = db.Column(db.DateTime,    nullable=True)
    # NULL until the certificate is actually emailed

    # -- Classification (mirrored from enrollment DB at time of check) ---------
    classification    = db.Column(db.String(20),  nullable=True)
    # 'synchronous' | 'asynchronous'

    # -- Distinctions ----------------------------------------------------------
    # Comma-separated distinction codes earned, e.g. "ethics"
    # Empty string = no distinctions
    distinctions      = db.Column(db.String(255), nullable=False, default="")

    # -- Metric snapshots (Google Classroom values at time of payment) ---------
    avg_grade_pct_snapshot             = db.Column(db.Float,   nullable=True)
    attendance_pct_snapshot            = db.Column(db.Float,   nullable=True)
    assignment_completion_pct_snapshot = db.Column(db.Float,   nullable=True)
    discussion_pct_snapshot            = db.Column(db.Float,   nullable=True)
    ethics_attendance_pct_snapshot     = db.Column(db.Float,   nullable=True)
    research_poster_submitted_snapshot = db.Column(db.Boolean, nullable=True)

    # -- Failure detail (when status = 'ineligible') ---------------------------
    failure_reasons   = db.Column(db.Text, nullable=True)
    # Newline-separated list of failed checks

    def distinctions_list(self) -> list[str]:
        return [d.strip() for d in self.distinctions.split(",") if d.strip()]

    def failure_reasons_list(self) -> list[str]:
        if not self.failure_reasons:
            return []
        return [r.strip() for r in self.failure_reasons.split("\n") if r.strip()]

    def to_dict(self) -> dict:
        return {
            "id":                 self.id,
            "email":              self.email,
            "full_name":          self.full_name,
            "payment_intent_id":  self.payment_intent_id,
            "course_id":          self.course_id,
            "status":             self.status,
            "issued_at":          self.issued_at.isoformat() if self.issued_at else None,
            "classification":     self.classification,
            "distinctions":       self.distinctions_list(),
            "failure_reasons":    self.failure_reasons_list(),
            "snapshots": {
                "avg_grade_pct":             self.avg_grade_pct_snapshot,
                "attendance_pct":            self.attendance_pct_snapshot,
                "assignment_completion_pct": self.assignment_completion_pct_snapshot,
                "discussion_pct":            self.discussion_pct_snapshot,
                "ethics_attendance_pct":     self.ethics_attendance_pct_snapshot,
                "research_poster_submitted": self.research_poster_submitted_snapshot,
            },
        }

    def __repr__(self):
        return (
            f"<CertificateRecord {self.email} "
            f"status={self.status} "
            f"classification={self.classification}>"
        )


class ProcessedEvent(db.Model):
    """
    Idempotency log -- every handled Stripe event is recorded here so
    duplicate webhook deliveries are safely ignored.

    status mirrors CertificateRecord.status for the event that created it.
    """
    __tablename__ = "processed_events"

    id                = db.Column(db.Integer,     primary_key=True)
    stripe_event_id   = db.Column(db.String(255), unique=True, nullable=False, index=True)
    payment_intent_id = db.Column(db.String(255), nullable=False, index=True)
    status            = db.Column(db.String(30),  nullable=False)
    reason            = db.Column(db.String(512), nullable=True)
    processed_at      = db.Column(db.DateTime,    default=datetime.utcnow)

    def __repr__(self):
        return f"<ProcessedEvent {self.stripe_event_id} status={self.status}>"
