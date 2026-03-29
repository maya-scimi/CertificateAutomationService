"""
certificate_service.py -- Certificate generation and delivery
--------------------------------------------------------------
Responsibilities:
  1. Load the certificate PNG template from disk
  2. Autofill the student's name (and optional distinction badge)
     onto the template using Pillow
  3. Save the personalised certificate as a temp PNG
  4. Email it to the student via SMTP (or SendGrid if configured)
  5. Clean up the temp file

Template conventions
--------------------
Place your certificate PNG at the path set by CERT_TEMPLATE_PATH
(default: "certificate_template.png").

The template must have two clearly empty areas:
  • NAME_POSITION   -- where the student name is drawn
  • DISTINCTION_POSITION -- where distinction text is drawn (optional)

All positions and font sizes are configurable via environment variables
or the constants at the top of this file.

Environment variables
---------------------
  CERT_TEMPLATE_PATH      path to the PNG template
  CERT_FONT_PATH          path to a .ttf font file (defaults to Arial/fallback)
  CERT_NAME_X             x pixel position for the student name
  CERT_NAME_Y             y pixel position for the student name
  CERT_NAME_FONT_SIZE     font size for the student name (default 72)
  CERT_DISTINCTION_X      x pixel position for distinction text
  CERT_DISTINCTION_Y      y pixel position for distinction text
  CERT_DISTINCTION_FONT_SIZE  font size for distinction (default 36)
  CERT_NAME_COLOR         hex color for name text  (default #1a1a2e)
  CERT_DISTINCTION_COLOR  hex color for distinction text (default #b8860b)

  SMTP_HOST               SMTP server hostname
  SMTP_PORT               SMTP server port (default 587)
  SMTP_USER               SMTP login username
  SMTP_PASSWORD           SMTP login password
  CERT_FROM_EMAIL         sender address shown on the email
  CERT_FROM_NAME          sender display name (default "Certificate Team")

  SENDGRID_API_KEY        if set, SendGrid is used instead of SMTP
"""

import io
import logging
import os
import smtplib
import tempfile
from datetime import datetime
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

# ── Certificate layout defaults ───────────────────────────────────────────────
CERT_TEMPLATE_PATH     = os.getenv("CERT_TEMPLATE_PATH",     "certificate_template.png")
CERT_FONT_PATH         = os.getenv("CERT_FONT_PATH",         "")          # empty = auto-detect

CERT_NAME_X            = int(os.getenv("CERT_NAME_X",            "960"))  # horizontal center
CERT_NAME_Y            = int(os.getenv("CERT_NAME_Y",            "540"))
CERT_NAME_FONT_SIZE    = int(os.getenv("CERT_NAME_FONT_SIZE",    "72"))
CERT_NAME_COLOR        = os.getenv("CERT_NAME_COLOR",            "#1a1a2e")

CERT_DISTINCTION_X     = int(os.getenv("CERT_DISTINCTION_X",     "960"))
CERT_DISTINCTION_Y     = int(os.getenv("CERT_DISTINCTION_Y",     "640"))
CERT_DISTINCTION_FONT_SIZE = int(os.getenv("CERT_DISTINCTION_FONT_SIZE", "36"))
CERT_DISTINCTION_COLOR = os.getenv("CERT_DISTINCTION_COLOR",     "#b8860b")

# Human-readable labels for each distinction code
DISTINCTION_LABELS: dict[str, str] = {
    "ethics": "Ethics Distinction",
}

# ── Email defaults ────────────────────────────────────────────────────────────
SMTP_HOST       = os.getenv("SMTP_HOST",       "smtp.gmail.com")
SMTP_PORT       = int(os.getenv("SMTP_PORT",   "587"))
SMTP_USER       = os.getenv("SMTP_USER",       "")
SMTP_PASSWORD   = os.getenv("SMTP_PASSWORD",   "")
CERT_FROM_EMAIL = os.getenv("CERT_FROM_EMAIL", SMTP_USER)
CERT_FROM_NAME  = os.getenv("CERT_FROM_NAME",  "Certificate Team")
SENDGRID_API_KEY = os.getenv("SENDGRID_API_KEY", "")


# ── Public service class ──────────────────────────────────────────────────────
class CertificateService:
    """
    Generates and emails a personalised certificate PNG for a student.

    Usage:
        svc = CertificateService()
        result = svc.issue_certificate(
            student_name  = "Jane Smith",
            recipient_email = "jane@example.com",
            distinctions  = ["ethics"],
            course_name   = "Advanced Ethics in AI",
        )
    """

    # ── Public entry point ────────────────────────────────────────────────────
    def issue_certificate(
        self,
        student_name: str,
        recipient_email: str,
        distinctions: list[str],
        course_name: str | None = None,
        issued_date: datetime | None = None,
    ) -> dict:
        """
        Full pipeline:
          1. Render the certificate PNG with student name + distinctions
          2. Email the PNG to recipient_email
          3. Return a result dict

        Returns:
            { "status": "sent" | "failed", "reason": str | None,
              "certificate_path": str | None }
        """
        issued_date = issued_date or datetime.utcnow()
        distinction_labels = [
            DISTINCTION_LABELS.get(d, d.title()) for d in distinctions
        ]

        # Step 1 – render PNG
        try:
            cert_bytes = self._render_certificate(
                student_name       = student_name,
                distinction_labels = distinction_labels,
                course_name        = course_name,
                issued_date        = issued_date,
            )
        except Exception as exc:
            logger.error("Certificate render failed for %s: %s", student_name, exc)
            return {"status": "failed", "reason": f"render_error: {exc}"}

        # Step 2 – email
        filename = _safe_filename(student_name)
        try:
            if SENDGRID_API_KEY:
                self._send_via_sendgrid(
                    recipient_email    = recipient_email,
                    student_name       = student_name,
                    distinction_labels = distinction_labels,
                    cert_bytes         = cert_bytes,
                    filename           = filename,
                    course_name        = course_name,
                )
            else:
                self._send_via_smtp(
                    recipient_email    = recipient_email,
                    student_name       = student_name,
                    distinction_labels = distinction_labels,
                    cert_bytes         = cert_bytes,
                    filename           = filename,
                    course_name        = course_name,
                )
        except Exception as exc:
            logger.error("Certificate email failed for %s -> %s: %s",
                         student_name, recipient_email, exc)
            return {"status": "failed", "reason": f"email_error: {exc}"}

        logger.info(
            "Certificate issued: student=%s email=%s distinctions=%s",
            student_name, recipient_email, distinctions,
        )
        return {
            "status":       "sent",
            "recipient":    recipient_email,
            "distinctions": distinctions,
            "filename":     filename,
        }

    # ── Certificate rendering ─────────────────────────────────────────────────
    def _render_certificate(
        self,
        student_name: str,
        distinction_labels: list[str],
        course_name: str | None,
        issued_date: datetime,
    ) -> bytes:
        """
        Open the template PNG, draw text onto it, and return PNG bytes.

        The name is horizontally centred around CERT_NAME_X / CERT_NAME_Y.
        Each distinction is printed on a new line below CERT_DISTINCTION_Y.
        """
        template_path = Path(CERT_TEMPLATE_PATH)
        if not template_path.exists():
            raise FileNotFoundError(
                f"Certificate template not found: {template_path.resolve()}\n"
                f"Set CERT_TEMPLATE_PATH in your .env to the correct path."
            )

        img  = Image.open(template_path).convert("RGBA")
        draw = ImageDraw.Draw(img)

        name_font        = _load_font(CERT_FONT_PATH, CERT_NAME_FONT_SIZE)
        distinction_font = _load_font(CERT_FONT_PATH, CERT_DISTINCTION_FONT_SIZE)

        # Draw student name (horizontally centred on CERT_NAME_X)
        _draw_centered_text(
            draw   = draw,
            text   = student_name,
            font   = name_font,
            cx     = CERT_NAME_X,
            y      = CERT_NAME_Y,
            color  = CERT_NAME_COLOR,
        )

        # Draw each distinction on its own line
        if distinction_labels:
            distinction_text = "  •  ".join(distinction_labels)
            _draw_centered_text(
                draw  = draw,
                text  = distinction_text,
                font  = distinction_font,
                cx    = CERT_DISTINCTION_X,
                y     = CERT_DISTINCTION_Y,
                color = CERT_DISTINCTION_COLOR,
            )

        # Convert RGBA -> RGB for JPEG compatibility; keep PNG for lossless
        output = io.BytesIO()
        img.save(output, format="PNG", optimize=True)
        return output.getvalue()

    # ── Email via SMTP ────────────────────────────────────────────────────────
    def _send_via_smtp(
        self,
        recipient_email: str,
        student_name: str,
        distinction_labels: list[str],
        cert_bytes: bytes,
        filename: str,
        course_name: str | None,
    ) -> None:
        msg = _build_email_message(
            from_email         = CERT_FROM_EMAIL,
            from_name          = CERT_FROM_NAME,
            to_email           = recipient_email,
            student_name       = student_name,
            distinction_labels = distinction_labels,
            cert_bytes         = cert_bytes,
            filename           = filename,
            course_name        = course_name,
        )

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.ehlo()
            server.starttls()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(CERT_FROM_EMAIL, [recipient_email], msg.as_string())

        logger.info("SMTP: certificate sent to %s", recipient_email)

    # ── Email via SendGrid ────────────────────────────────────────────────────
    def _send_via_sendgrid(
        self,
        recipient_email: str,
        student_name: str,
        distinction_labels: list[str],
        cert_bytes: bytes,
        filename: str,
        course_name: str | None,
    ) -> None:
        """Send via SendGrid API (requires sendgrid package)."""
        try:
            import base64
            from sendgrid import SendGridAPIClient
            from sendgrid.helpers.mail import (
                Mail, Attachment, FileContent, FileName,
                FileType, Disposition, ContentId,
            )
        except ImportError as exc:
            raise ImportError(
                "sendgrid package not installed. "
                "Run: pip install sendgrid"
            ) from exc

        html_body, plain_body = _build_email_body(
            student_name, distinction_labels, course_name
        )

        message = Mail(
            from_email    = f"{CERT_FROM_NAME} <{CERT_FROM_EMAIL}>",
            to_emails     = recipient_email,
            subject       = _email_subject(course_name),
            html_content  = html_body,
        )

        attachment = Attachment(
            file_content = FileContent(base64.b64encode(cert_bytes).decode()),
            file_name    = FileName(filename),
            file_type    = FileType("image/png"),
            disposition  = Disposition("attachment"),
        )
        message.attachment = attachment

        sg = SendGridAPIClient(SENDGRID_API_KEY)
        response = sg.send(message)
        logger.info("SendGrid: certificate sent to %s (status %s)",
                    recipient_email, response.status_code)


# ── Module-level helpers ──────────────────────────────────────────────────────
def _load_font(font_path: str, size: int) -> ImageFont.FreeTypeFont:
    """
    Load a TrueType font. Falls back gracefully:
      1. CERT_FONT_PATH env var
      2. Common system font locations
      3. Pillow's built-in bitmap font (last resort)
    """
    candidates = [font_path] if font_path else []
    candidates += [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",          # Linux
        "/System/Library/Fonts/Helvetica.ttc",                            # macOS
        "C:/Windows/Fonts/arial.ttf",                                     # Windows
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",  # Linux alt
    ]
    for path in candidates:
        if path and Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue

    logger.warning("No TrueType font found -- falling back to Pillow default bitmap font. "
                   "Set CERT_FONT_PATH for a custom font.")
    return ImageFont.load_default()


def _draw_centered_text(
    draw: ImageDraw.Draw,
    text: str,
    font: ImageFont.FreeTypeFont,
    cx: int,
    y: int,
    color: str,
) -> None:
    """Draw text horizontally centred on cx at vertical position y."""
    bbox  = draw.textbbox((0, 0), text, font=font)
    w     = bbox[2] - bbox[0]
    x     = cx - w // 2
    draw.text((x, y), text, font=font, fill=color)


def _safe_filename(student_name: str) -> str:
    """Return a filesystem-safe PNG filename for the certificate."""
    safe = "".join(c if c.isalnum() or c in " _-" else "_" for c in student_name)
    return f"certificate_{safe.strip().replace(' ', '_')}.png"


def _email_subject(course_name: str | None) -> str:
    if course_name:
        return f"Your Certificate of Completion — {course_name}"
    return "Your Certificate of Completion"


def _build_email_body(
    student_name: str,
    distinction_labels: list[str],
    course_name: str | None,
) -> tuple[str, str]:
    """Return (html_body, plain_body) for the certificate email."""
    course_line = f" for <strong>{course_name}</strong>" if course_name else ""
    dist_html   = ""
    dist_plain  = ""

    if distinction_labels:
        items      = "".join(f"<li>{d}</li>" for d in distinction_labels)
        dist_html  = f"<p>You have also earned the following distinction(s):</p><ul>{items}</ul>"
        dist_plain = (
            "\nYou have also earned the following distinction(s):\n"
            + "\n".join(f"  • {d}" for d in distinction_labels)
            + "\n"
        )

    html = f"""
    <html><body>
      <p>Dear {student_name},</p>
      <p>Congratulations! Please find your certificate of completion{course_line} attached.</p>
      {dist_html}
      <p>Well done on your achievement.</p>
    </body></html>
    """

    plain = (
        f"Dear {student_name},\n\n"
        f"Congratulations! Please find your certificate of completion"
        f"{(' for ' + course_name) if course_name else ''} attached.\n"
        f"{dist_plain}\n"
        f"Well done on your achievement.\n"
    )

    return html.strip(), plain.strip()


def _build_email_message(
    from_email: str,
    from_name: str,
    to_email: str,
    student_name: str,
    distinction_labels: list[str],
    cert_bytes: bytes,
    filename: str,
    course_name: str | None,
) -> MIMEMultipart:
    """Assemble a MIME multipart email with the certificate as an attachment."""
    html_body, plain_body = _build_email_body(student_name, distinction_labels, course_name)

    msg = MIMEMultipart("mixed")
    msg["Subject"] = _email_subject(course_name)
    msg["From"]    = f"{from_name} <{from_email}>"
    msg["To"]      = to_email

    # Body (alternative: plain + html)
    body_part = MIMEMultipart("alternative")
    body_part.attach(MIMEText(plain_body, "plain"))
    body_part.attach(MIMEText(html_body,  "html"))
    msg.attach(body_part)

    # Certificate attachment
    attachment = MIMEApplication(cert_bytes, _subtype="png")
    attachment.add_header("Content-Disposition", "attachment", filename=filename)
    msg.attach(attachment)

    return msg
