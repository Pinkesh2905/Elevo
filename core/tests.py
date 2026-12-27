import re
import subprocess
import sys
from pathlib import Path
from unittest import mock

import requests
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.test import SimpleTestCase, TestCase, override_settings

from elevo import settings_production, settings_staging
from elevo.email_backends import HttpApiEmailBackend
from elevo.storage import cloudinary_location


class PageTests(TestCase):
    def test_brand_and_icons_are_on_the_page(self):
        response = self.client.get("/")
        self.assertContains(response, "core/images/elevo-icon.svg")
        self.assertContains(response, 'rel="apple-touch-icon"')
        self.assertContains(response, "og-banner.jpg")

    def test_landing_page_has_its_numbers(self):
        self.assertIn("total_problems", self.client.get("/landing/").context["stats"])

    def test_health_check_uses_no_database(self):
        with self.assertNumQueries(0):
            self.assertEqual(self.client.get("/healthz/").content, b"ok")

    def test_missing_page_uses_our_design(self):
        response = self.client.get("/no/such/page/")
        self.assertContains(response, "Page not found", status_code=404)


class TemplateTests(SimpleTestCase):
    def test_every_block_a_page_fills_exists_in_the_base_template(self):
        """Django silently drops a block the parent doesn't define, script and all."""
        base = Path(settings.BASE_DIR)
        defined = set(re.findall(r"{% block (\w+)", (base / "templates/base.html").read_text(encoding="utf-8")))
        for path in [*base.glob("templates/**/*.html"), *base.glob("*/templates/**/*.html")]:
            source = path.read_text(encoding="utf-8")
            if '{% extends "base.html" %}' in source or "{% extends 'base.html' %}" in source:
                missing = set(re.findall(r"{% block (\w+)", source)) - defined
                self.assertFalse(missing, f"{path.name} fills {missing}, which base.html never shows")


class ProductionSettingsTests(SimpleTestCase):
    def test_slow_libraries_are_not_loaded_at_startup(self):
        code = (
            "import sys, elevo.wsgi, users.views\n"
            "print([m for m in ('openai', 'google.genai', 'pdfplumber', 'nltk') if m in sys.modules])"
        )
        result = subprocess.run([sys.executable, "-c", code], cwd=settings.BASE_DIR, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.stdout.strip(), "[]", result.stderr[-500:])

    def test_submitted_code_can_never_run_on_the_server(self):
        self.assertIs(settings_production.USE_MOCK_EXECUTOR, False)
        self.assertIs(settings_staging.USE_MOCK_EXECUTOR, False)


class StorageNameTests(SimpleTestCase):
    def test_file_types_map_to_cloudinary_resources(self):
        self.assertEqual(cloudinary_location("avatars/a.PNG"), ("image", "avatars/a", "png"))
        self.assertEqual(cloudinary_location("resumes/cv.pdf"), ("raw", "resumes/cv.pdf", None))
        self.assertEqual(cloudinary_location("chat\\files\\v.webm"), ("video", "chat/files/v", "webm"))


@override_settings(EMAIL_API_KEY="key")
class EmailBackendTests(SimpleTestCase):
    def send(self, status, provider="brevo"):
        message = EmailMultiAlternatives("Hi", "text", "Elevo <a@b.test>", ["u@x.test"])
        message.attach_alternative("<b>hi</b>", "text/html")
        reply = mock.Mock(spec=requests.Response, status_code=status, text='{"message":"sender not verified"}')
        with override_settings(EMAIL_API_PROVIDER=provider), mock.patch("requests.post", return_value=reply) as post:
            HttpApiEmailBackend().send_messages([message])
        return post.call_args

    def test_brevo_payload(self):
        call = self.send(201)
        self.assertEqual(call.kwargs["json"]["sender"], {"email": "a@b.test", "name": "Elevo"})
        self.assertEqual(call.kwargs["json"]["htmlContent"], "<b>hi</b>")

    def test_provider_errors_are_raised_and_logged(self):
        with self.assertLogs("elevo.email_backends", "ERROR"), self.assertRaisesMessage(RuntimeError, "sender not verified"):
            self.send(400)
