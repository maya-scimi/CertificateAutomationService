"""
student_service.py -- Certificate eligibility + issuance pipeline
-----------------------------------------------------------------
Purpose:
  Payment triggers certificate generation IF the student passes criteria.
  All students are already enrolled in the enrollment DB -- no new
  enrollment happens here.

Data sources:
  Enrollment DB        -> student lookup, classification, poster, ethics flag
  Google Classroom API -> live grade / attendance metrics
  Certificate DB       -> duplicate certificate guard

Pipeline per payment:
  1. Look up student in enrollment DB (must exist)
  2. Verify no certificate already issued for this payment
  3. Fetch live metrics from Google Classroom
  4. Run classification-specific eligibility checks
  5. Evaluate distinctions independently
  6. If eligible: render + email certificate, record CertificateRecord
  7. If ineligible: record CertificateRecord with status='ineligible'

Eligibility rules
==================
SYNCHRONOUS:
  attendance_pct            >= 65%
  assignment_completion_pct >= 70%
  discussion_pct            >= 70%
  research_poster_submitted == True

ASYNCHRONOUS:
  assignment_completion_pct >= 70%
  discussion_pct            >= 70%

Ethics Distinction (independent):
  ethics_enrolled == True  AND
  ethics_attendance_pct >= 65%
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime

from certificate_service import CertificateService
from classroom_client import GoogleClassroomClient, ClassroomProfile
from enrollment_db import EnrollmentRecord
from models import CertificateRecord

logger = logging.getLogger(__name__)

# ── Thresholds ────────────────────────────────────────────────────────────────
SYNC_ATTENDANCE_MIN        = 65.0
SYNC_ASSIGNMENT_MIN        = 70.0
SYNC_DISCUSSION_MIN        = 70.0

ASYNC_ASSIGNMENT_MIN       = 70.0
ASYNC_DISCUSSION_MIN       = 70.0

ETHICS_DISTINCTION_MIN     = 65.0


# ── Internal result types ─────────────────────────────────────────────────────
@dataclass
class EligibilityResult:
    eligible:     bool
    failures:     list[str]              = field(default_factory=list)
    distinctions: list[str]              = field(default_factory=list)
    profile:      ClassroomProfile | None = None


# ── Service ───────────────────────────────────────────────────────────────────
class StudentService:
    def __init__(
        self,
        cert_session,                        # SQLAlchemy session for CertificateRecord / ProcessedEvent
        enrollment_session,                  # SQLAlchemy session for EnrollmentRecord
        classroom_client: GoogleClassroomClient,
        certificate_service: CertificateService,
    ):
        self.cert_db             = cert_session
        self.enrollment_db       = enrollment_session
        self.classroom           = classroom_client
        self.certificate_service = certificate_service

    # ── Public entry point ────────────────────────────────────────────────────
    def process_payment(
        self,
        email: str,
        payment_intent_id: str,
        metadata: dict,
    ) -> dict:
        """
        Full certificate pipeline triggered by a successful Stripe payment.

        Returns a result dict with at minimum:
          { "status": str, ... }

        status values:
          "issued"              -- certificate passed criteria and was emailed
          "ineligible"          -- criteria not met; details in "failures"
          "duplicate"           -- certificate already issued for this email
          "enrollment_not_found"-- email not found in enrollment DB
          "failed"              -- unexpected error
        """
        classroom_course_id = metadata.get("classroom_course_id")
        course_name         = metadata.get("course_name")

        # ── 1. Enrollment DB lookup ───────────────────────────────────────────
        enrollment = (
            self.enrollment_db.query(EnrollmentRecord).filter_by(email=email).first()
        )
        if not enrollment:
            logger.warning("No enrollment record: email=%s", email)
            return {
                "status": "enrollment_not_found",
                "reason": "email not found in enrollment database",
                "email":  email,
            }

        classification = enrollment.classification.lower()
        if classification not in ("synchronous", "asynchronous"):
            return {
                "status": "failed",
                "reason": f"unknown_classification: {classification}",
                "email":  email,
            }

        # ── 2. Duplicate certificate guard ────────────────────────────────────
        # Check if a certificate was already issued for this student's email
        existing = (
            self.cert_db.query(CertificateRecord)
            .filter_by(email=email, status="issued")
            .first()
        )
        if existing:
            logger.info("Certificate already issued: email=%s", email)
            return {
                "status":      "duplicate",
                "reason":      "certificate already issued for this student",
                "certificate": existing.to_dict(),
            }

        # ── 3. Fetch Google Classroom metrics ─────────────────────────────────
        try:
            profile = self.classroom.get_student_profile(
                student_email=email,
                course_id=classroom_course_id,
            )
        except Exception as exc:
            logger.error("Classroom API error for email=%s: %s", email, exc)
            return {"status": "failed", "reason": f"classroom_api_error: {exc}", "email": email}

        if profile is None:
            logger.warning("Student not in Classroom: email=%s", email)
            return {"status": "ineligible", "reason": "not_found_in_classroom", "email": email}

        # ── 4 & 5. Eligibility + distinctions ─────────────────────────────────
        eligibility = self._check_eligibility(profile, enrollment)

        if not eligibility.eligible:
            logger.info(
                "Ineligible for certificate: email=%s classification=%s failures=%s",
                email, classification, eligibility.failures,
            )
            record = self._record_certificate(
                email             = email,
                full_name         = enrollment.full_name,
                google_user_id    = profile.google_user_id,
                payment_intent_id = payment_intent_id,
                course_id         = metadata.get("course_id"),
                classification    = classification,
                profile           = profile,
                enrollment        = enrollment,
                distinctions      = [],
                status            = "ineligible",
                failure_reasons   = eligibility.failures,
            )
            return {
                "status":         "ineligible",
                "classification": classification,
                "failures":       eligibility.failures,
                "email":          email,
                "metrics":        _metrics_snapshot(profile, enrollment),
            }

        # ── 6. Issue certificate ──────────────────────────────────────────────
        cert_result = self.certificate_service.issue_certificate(
            student_name    = enrollment.full_name,
            recipient_email = email,
            distinctions    = eligibility.distinctions,
            course_name     = course_name,
            issued_date     = datetime.utcnow(),
        )

        cert_status = "issued" if cert_result["status"] == "sent" else "failed"
        record = self._record_certificate(
            email             = email,
            full_name         = enrollment.full_name,
            google_user_id    = profile.google_user_id,
            payment_intent_id = payment_intent_id,
            course_id         = metadata.get("course_id"),
            classification    = classification,
            profile           = profile,
            enrollment        = enrollment,
            distinctions      = eligibility.distinctions,
            status            = cert_status,
            failure_reasons   = [],
        )

        if cert_status == "issued":
            logger.info(
                "Certificate issued: email=%s classification=%s distinctions=%s",
                email, classification, eligibility.distinctions,
            )
            return {
                "status":         "issued",
                "email":          email,
                "distinctions":   eligibility.distinctions,
                "certificate":    record.to_dict(),
            }
        else:
            logger.error("Certificate render/email failed: email=%s reason=%s",
                         email, cert_result.get("reason"))
            return {
                "status": "failed",
                "reason": cert_result.get("reason"),
                "email":  email,
            }

    # ── Eligibility logic ─────────────────────────────────────────────────────
    def _check_eligibility(
        self,
        profile: ClassroomProfile,
        enrollment: EnrollmentRecord,
    ) -> EligibilityResult:
        if enrollment.is_synchronous:
            failures = self._check_synchronous(profile, enrollment)
        else:
            failures = self._check_asynchronous(profile)

        distinctions = self._evaluate_distinctions(profile, enrollment)

        return EligibilityResult(
            eligible=len(failures) == 0,
            failures=failures,
            distinctions=distinctions,
            profile=profile,
        )

    def _check_synchronous(
        self,
        profile: ClassroomProfile,
        enrollment: EnrollmentRecord,
    ) -> list[str]:
        failures = []
        if profile.attendance_pct < SYNC_ATTENDANCE_MIN:
            failures.append(
                f"attendance_too_low ({profile.attendance_pct:.1f}% < {SYNC_ATTENDANCE_MIN}% required)"
            )
        if profile.assignment_completion_pct < SYNC_ASSIGNMENT_MIN:
            failures.append(
                f"assignment_completion_too_low ({profile.assignment_completion_pct:.1f}% < {SYNC_ASSIGNMENT_MIN}% required)"
            )
        if profile.discussion_pct < SYNC_DISCUSSION_MIN:
            failures.append(
                f"discussion_participation_too_low ({profile.discussion_pct:.1f}% < {SYNC_DISCUSSION_MIN}% required)"
            )
        if not enrollment.research_poster_submitted:
            failures.append("research_poster_not_submitted")
        return failures

    def _check_asynchronous(self, profile: ClassroomProfile) -> list[str]:
        failures = []
        if profile.assignment_completion_pct < ASYNC_ASSIGNMENT_MIN:
            failures.append(
                f"assignment_completion_too_low ({profile.assignment_completion_pct:.1f}% < {ASYNC_ASSIGNMENT_MIN}% required)"
            )
        if profile.discussion_pct < ASYNC_DISCUSSION_MIN:
            failures.append(
                f"discussion_participation_too_low ({profile.discussion_pct:.1f}% < {ASYNC_DISCUSSION_MIN}% required)"
            )
        return failures

    def _evaluate_distinctions(
        self,
        profile: ClassroomProfile,
        enrollment: EnrollmentRecord,
    ) -> list[str]:
        earned = []
        if enrollment.ethics_enrolled:
            if profile.ethics_attendance_pct >= ETHICS_DISTINCTION_MIN:
                earned.append("ethics")
                logger.info("Ethics Distinction earned: email=%s (%.1f%%)",
                            enrollment.email, profile.ethics_attendance_pct)
            else:
                logger.info("Ethics Distinction NOT earned: email=%s (%.1f%% < %.1f%%)",
                            enrollment.email, profile.ethics_attendance_pct, ETHICS_DISTINCTION_MIN)
        return earned

    # ── DB record helpers ─────────────────────────────────────────────────────
    def _record_certificate(
        self,
        email: str,
        full_name: str,
        google_user_id: str | None,
        payment_intent_id: str,
        course_id: str | None,
        classification: str,
        profile: ClassroomProfile,
        enrollment: EnrollmentRecord,
        distinctions: list[str],
        status: str,
        failure_reasons: list[str],
    ) -> CertificateRecord:
        record = CertificateRecord(
            email                              = email,
            full_name                          = full_name,
            google_user_id                     = google_user_id,
            payment_intent_id                  = payment_intent_id,
            course_id                          = course_id,
            status                             = status,
            issued_at                          = datetime.utcnow() if status == "issued" else None,
            classification                     = classification,
            distinctions                       = ",".join(distinctions),
            avg_grade_pct_snapshot             = profile.avg_grade_pct,
            attendance_pct_snapshot            = profile.attendance_pct,
            assignment_completion_pct_snapshot = profile.assignment_completion_pct,
            discussion_pct_snapshot            = profile.discussion_pct,
            ethics_attendance_pct_snapshot     = profile.ethics_attendance_pct,
            research_poster_submitted_snapshot = enrollment.research_poster_submitted,
            failure_reasons                    = "\n".join(failure_reasons),
        )
        self.cert_db.add(record)
        self.cert_db.flush()
        return record


# ── Module helpers ────────────────────────────────────────────────────────────
def _metrics_snapshot(profile: ClassroomProfile, enrollment: EnrollmentRecord) -> dict:
    return {
        "classification":           enrollment.classification,
        "avg_grade_pct":            profile.avg_grade_pct,
        "attendance_pct":           profile.attendance_pct,
        "assignment_completion_pct": profile.assignment_completion_pct,
        "discussion_pct":           profile.discussion_pct,
        "ethics_attendance_pct":    profile.ethics_attendance_pct,
        "research_poster_submitted": enrollment.research_poster_submitted,
        "thresholds": {
            "synchronous": {
                "attendance_min":  SYNC_ATTENDANCE_MIN,
                "assignment_min":  SYNC_ASSIGNMENT_MIN,
                "discussion_min":  SYNC_DISCUSSION_MIN,
                "research_poster": "required",
            },
            "asynchronous": {
                "assignment_min":  ASYNC_ASSIGNMENT_MIN,
                "discussion_min":  ASYNC_DISCUSSION_MIN,
            },
            "ethics_distinction_min": ETHICS_DISTINCTION_MIN,
        },
    }
