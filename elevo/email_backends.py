"""
Email backend that sends over an HTTPS API instead of SMTP.

Render's free web services block outbound SMTP (ports 25/465/587), so Gmail SMTP
times out there and password-reset emails never leave. HTTPS (port 443) is open,
so we call the provider's REST API instead.

Settings (environment variables):
    EMAIL_BACKEND=elevo.email_backends.HttpApiEmailBackend
    EMAIL_API_PROVIDER=brevo        # or "resend"
    EMAIL_API_KEY=...               # provider API key
    DEFAULT_FROM_EMAIL=...          # must be a sender/domain verified with the provider
"""
import logging
import re

import requests
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.core.mail.backends.base import BaseEmailBackend

logger = logging.getLogger(__name__)

_FROM_RE = re.compile(r"^\s*(?:\"?([^\"<]*?)\"?\s*)?<([^>]+)>\s*$")


def _split_address(value):
    """'Name <a@b.com>' -> ('Name', 'a@b.com'); 'a@b.com' -> ('', 'a@b.com')."""
    match = _FROM_RE.match(value or "")
    if match:
        return (match.group(1) or "").strip(), match.group(2).strip()
    return "", (value or "").strip()


class HttpApiEmailBackend(BaseEmailBackend):
    TIMEOUT = 15

    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently, **kwargs)
        self.provider = (getattr(settings, "EMAIL_API_PROVIDER", "") or "brevo").lower()
        self.api_key = getattr(settings, "EMAIL_API_KEY", "")

    def send_messages(self, email_messages):
        if not email_messages:
            return 0
        if not self.api_key:
            if self.fail_silently:
                return 0
            raise RuntimeError("EMAIL_API_KEY is not set")
        sent = 0
        for message in email_messages:
            try:
                self._send(message)
                sent += 1
            except Exception:
                logger.exception("Email API (%s) send failed", self.provider)
                if not self.fail_silently:
                    raise
        return sent

    @staticmethod
    def _html_body(message):
        if isinstance(message, EmailMultiAlternatives):
            for content, mimetype in message.alternatives:
                if mimetype == "text/html":
                    return content
        return None

    def _send(self, message):
        sender = message.from_email or settings.DEFAULT_FROM_EMAIL
        html = self._html_body(message)
        text = message.body or ""
        if self.provider == "resend":
            payload = {"from": sender, "to": list(message.to), "subject": message.subject, "text": text}
            if html:
                payload["html"] = html
            response = requests.post(
                "https://api.resend.com/emails",
                json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=self.TIMEOUT,
            )
        elif self.provider == "brevo":
            name, address = _split_address(sender)
            from_obj = {"email": address}
            if name:
                from_obj["name"] = name
            payload = {
                "sender": from_obj,
                "to": [{"email": to} for to in message.to],
                "subject": message.subject,
                "textContent": text,
            }
            if html:
                payload["htmlContent"] = html
            response = requests.post(
                "https://api.brevo.com/v3/smtp/email",
                json=payload,
                headers={"api-key": self.api_key, "accept": "application/json"},
                timeout=self.TIMEOUT,
            )
        else:
            raise RuntimeError(f"Unknown EMAIL_API_PROVIDER: {self.provider!r}")

        if response.status_code >= 400:
            # Provider's message says exactly what is wrong (unverified sender, bad key, ...)
            raise RuntimeError(f"{self.provider} API {response.status_code}: {response.text[:300]}")
