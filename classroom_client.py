"""
classroom_client.py -- Google Classroom API wrapper
----------------------------------------------------
Fetches and categorises student submissions into four metric buckets:
  attendance   -- session check-ins (synchronous only)
  assignment   -- regular coursework (default bucket)
  discussion   -- discussion posts / forum threads
  ethics       -- ethics-tagged sessions (for Ethics Distinction)

Work items are bucketed by case-insensitive keyword matching against
the courseWork title (see CATEGORY_KEYWORDS).

Auth: Service Account with domain-wide delegation.

Required scopes:
  https://www.googleapis.com/auth/classroom.courses.readonly
  https://www.googleapis.com/auth/classroom.coursework.students.readonly
  https://www.googleapis.com/auth/classroom.rosters.readonly
  https://www.googleapis.com/auth/classroom.student-submissions.students.readonly
"""

import os
import logging
from dataclasses import dataclass, field

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/classroom.courses.readonly",
    "https://www.googleapis.com/auth/classroom.coursework.students.readonly",
    "https://www.googleapis.com/auth/classroom.rosters.readonly",
    "https://www.googleapis.com/auth/classroom.student-submissions.students.readonly",
]

# Keywords used to classify courseWork items into metric buckets.
# Matching is case-insensitive substring search against the courseWork title.
# "assignment" is the default -- anything not matched below.
CATEGORY_KEYWORDS: dict[str, list[str]] = {
    "attendance": ["attendance", "session", "class meeting", "check-in", "checkin"],
    "discussion": ["discussion", "forum", "post", "reply", "thread"],
    "ethics":     ["ethics"],
}


@dataclass
class ClassroomProfile:
    """
    Resolved data for a single student from Google Classroom.

    Metrics are broken out by work category so the eligibility engine
    can apply classification-specific rules (synchronous vs asynchronous).

    Computed metrics (all 0-100 percent):
      avg_grade_pct           -- weighted score across all graded submissions
      attendance_pct          -- check-ins submitted / total check-ins
      assignment_completion_pct -- assignments submitted / total assignments
      discussion_pct          -- discussion posts submitted / total posts
      ethics_attendance_pct   -- ethics sessions submitted / total ethics sessions
    """
    google_user_id: str
    email: str
    full_name: str

    # Raw submission list -- all work items across all courses
    # Each dict: { courseId, courseWorkId, title, category, assigned_grade,
    #              max_points, submission_state, submission_id }
    submissions: list[dict] = field(default_factory=list)

    avg_grade_pct:             float = 0.0
    attendance_pct:            float = 0.0
    assignment_completion_pct: float = 0.0
    discussion_pct:            float = 0.0
    ethics_attendance_pct:     float = 0.0

    course_ids: list[str] = field(default_factory=list)


class GoogleClassroomClient:
    """
    Thin wrapper around the Google Classroom REST API.

    Usage:
        client = GoogleClassroomClient.from_service_account(
            credentials_path="service_account.json",
            impersonate_email="admin@yourdomain.edu"
        )
        profile = client.get_student_profile("student@yourdomain.edu", course_id="12345")
    """

    def __init__(self, service):
        self._svc = service

    # -- Factory ---------------------------------------------------------------
    @classmethod
    def from_service_account(
        cls,
        credentials_path: str | None = None,
        impersonate_email: str | None = None,
    ) -> "GoogleClassroomClient":
        """
        Build a Classroom client using a Service Account JSON key file.
        impersonate_email must be a G-Suite admin (domain-wide delegation).
        """
        credentials_path  = credentials_path  or os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE")
        impersonate_email = impersonate_email or os.getenv("GOOGLE_IMPERSONATE_EMAIL")

        credentials = service_account.Credentials.from_service_account_file(
            credentials_path, scopes=SCOPES
        )
        if impersonate_email:
            credentials = credentials.with_subject(impersonate_email)

        service = build("classroom", "v1", credentials=credentials, cache_discovery=False)
        return cls(service)

    # -- Public API ------------------------------------------------------------
    def get_student_profile(
        self,
        student_email: str,
        course_id: str | None = None,
    ) -> ClassroomProfile | None:
        """
        Fetch and compute all metric buckets for a student.

        Args:
            student_email: The student's Google account email.
            course_id:     If provided, scope to this course only.
                           Otherwise examine all active courses.

        Returns:
            ClassroomProfile or None if the student cannot be found.
        """
        user_id = self._resolve_user_id(student_email)
        if not user_id:
            logger.warning("Could not resolve Google user ID for %s", student_email)
            return None

        full_name  = self._get_full_name(student_email)
        course_ids = [course_id] if course_id else self._get_enrolled_course_ids(user_id)

        if not course_ids:
            logger.warning("No enrolled courses found for %s", student_email)
            return ClassroomProfile(google_user_id=user_id, email=student_email, full_name=full_name)

        # Collect all submissions across courses, tagged with category
        all_submissions: list[dict] = []
        for cid in course_ids:
            all_submissions.extend(self._get_course_submissions(cid, user_id))

        profile = ClassroomProfile(
            google_user_id = user_id,
            email          = student_email,
            full_name      = full_name,
            submissions    = all_submissions,
            course_ids     = course_ids,
            **self._compute_metrics(all_submissions),
        )

        logger.info(
            "Classroom profile: email=%s grade=%.1f%% attend=%.1f%% "
            "assign=%.1f%% discuss=%.1f%% ethics=%.1f%%",
            student_email,
            profile.avg_grade_pct,
            profile.attendance_pct,
            profile.assignment_completion_pct,
            profile.discussion_pct,
            profile.ethics_attendance_pct,
        )
        return profile

    # -- Metric computation ----------------------------------------------------
    @staticmethod
    def _compute_metrics(submissions: list[dict]) -> dict:
        """
        Compute all five metric values from the flat submissions list.
        Returns a dict matching ClassroomProfile field names.
        """
        buckets: dict[str, dict] = {
            "attendance": {"submitted": 0, "total": 0},
            "assignment": {"submitted": 0, "total": 0, "earned": 0.0, "possible": 0.0},
            "discussion": {"submitted": 0, "total": 0},
            "ethics":     {"submitted": 0, "total": 0},
        }

        total_earned   = 0.0
        total_possible = 0.0

        for sub in submissions:
            cat   = sub.get("category", "assignment")
            state = sub.get("submission_state", "NEW")
            b     = buckets[cat]

            b["total"] += 1
            if state in ("TURNED_IN", "RETURNED"):
                b["submitted"] += 1

            # Grade totals (all categories contribute to avg_grade_pct)
            if sub.get("assigned_grade") is not None and sub.get("max_points"):
                total_earned   += sub["assigned_grade"]
                total_possible += sub["max_points"]

        def pct(numerator, denominator):
            return round(numerator / denominator * 100, 2) if denominator else 0.0

        return {
            "avg_grade_pct":             pct(total_earned, total_possible),
            "attendance_pct":            pct(buckets["attendance"]["submitted"],
                                             buckets["attendance"]["total"]),
            "assignment_completion_pct": pct(buckets["assignment"]["submitted"],
                                             buckets["assignment"]["total"]),
            "discussion_pct":            pct(buckets["discussion"]["submitted"],
                                             buckets["discussion"]["total"]),
            "ethics_attendance_pct":     pct(buckets["ethics"]["submitted"],
                                             buckets["ethics"]["total"]),
        }

    # -- Private helpers -------------------------------------------------------
    def _resolve_user_id(self, email: str) -> str | None:
        try:
            resp = self._svc.userProfiles().get(userId=email).execute()
            return resp.get("id")
        except HttpError as e:
            logger.error("userProfiles.get failed for %s: %s", email, e)
            return None

    def _get_full_name(self, email: str) -> str:
        try:
            resp = self._svc.userProfiles().get(userId=email).execute()
            return resp.get("name", {}).get("fullName", email)
        except HttpError:
            return email

    def _get_enrolled_course_ids(self, user_id: str) -> list[str]:
        course_ids, page_token = [], None
        try:
            while True:
                resp = (
                    self._svc.courses()
                    .list(studentId=user_id, courseStates=["ACTIVE"], pageToken=page_token)
                    .execute()
                )
                for c in resp.get("courses", []):
                    course_ids.append(c["id"])
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        except HttpError as e:
            logger.error("courses.list failed for user_id=%s: %s", user_id, e)
        return course_ids

    def _get_course_submissions(self, course_id: str, user_id: str) -> list[dict]:
        """
        Return all submissions for a course with grade info and category tag.
        """
        work_meta   = self._get_coursework_meta(course_id)
        results     = []
        page_token  = None

        try:
            while True:
                resp = (
                    self._svc.courses()
                    .courseWork()
                    .studentSubmissions()
                    .list(
                        courseId=course_id,
                        courseWorkId="-",
                        userId=user_id,
                        pageToken=page_token,
                    )
                    .execute()
                )
                for sub in resp.get("studentSubmissions", []):
                    cw_id = sub.get("courseWorkId", "")
                    meta  = work_meta.get(cw_id, {})
                    title = meta.get("title", cw_id)
                    results.append({
                        "courseId":         course_id,
                        "courseWorkId":     cw_id,
                        "title":            title,
                        "category":         _classify_work(title),
                        "assigned_grade":   sub.get("assignedGrade"),
                        "max_points":       meta.get("maxPoints"),
                        "submission_state": sub.get("state", "NEW"),
                        "submission_id":    sub.get("id"),
                    })
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        except HttpError as e:
            logger.error("studentSubmissions.list failed course=%s user=%s: %s",
                         course_id, user_id, e)
        return results

    def _get_coursework_meta(self, course_id: str) -> dict[str, dict]:
        """Return {courseWorkId: {title, maxPoints}} for all work in a course."""
        meta, page_token = {}, None
        try:
            while True:
                resp = (
                    self._svc.courses()
                    .courseWork()
                    .list(courseId=course_id, pageToken=page_token)
                    .execute()
                )
                for cw in resp.get("courseWork", []):
                    meta[cw["id"]] = {
                        "title":     cw.get("title", cw["id"]),
                        "maxPoints": cw.get("maxPoints"),
                    }
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        except HttpError as e:
            logger.error("courseWork.list failed course=%s: %s", course_id, e)
        return meta


# -- Module-level helpers ------------------------------------------------------

def _classify_work(title: str) -> str:
    """
    Assign a submission to a metric bucket based on its courseWork title.
    Checks ethics first (so 'Ethics Discussion' counts as ethics, not discussion).
    Falls back to 'assignment'.
    """
    lower = title.lower()
    # Ethics takes priority -- an ethics discussion counts toward ethics distinction
    for keyword in CATEGORY_KEYWORDS["ethics"]:
        if keyword in lower:
            return "ethics"
    for category, keywords in CATEGORY_KEYWORDS.items():
        if category == "ethics":
            continue
        for keyword in keywords:
            if keyword in lower:
                return category
    return "assignment"
