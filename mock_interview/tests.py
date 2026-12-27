import json
import re
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import views
from .models import InterviewTurn, MockInterviewSession


class MockInterviewHelpersTests(TestCase):
    def test_parse_json_plain(self):
        data = views._parse_json('{"ok": true, "score": 80}')
        self.assertEqual(data["score"], 80)

    def test_parse_json_code_fence(self):
        payload = """```json\n{"items": [1, 2, 3]}\n```"""
        data = views._parse_json(payload)
        self.assertEqual(data["items"], [1, 2, 3])

    def test_coerce_feedback_defaults(self):
        session = SimpleNamespace(job_role="Software Engineer")
        data = views._coerce_feedback({}, session)
        self.assertIn("overall_score", data)
        self.assertIsInstance(data["strengths"], list)

    def test_coerce_feedback_bounds(self):
        session = SimpleNamespace(job_role="Software Engineer")
        raw = {"overall_score": 999, "communication_score": -40, "strengths": "one"}
        data = views._coerce_feedback(raw, session)
        self.assertEqual(data["overall_score"], 100)
        self.assertEqual(data["communication_score"], 0)
        self.assertEqual(data["strengths"], ["one"])

    def test_question_stage(self):
        self.assertEqual(views._question_stage(1), "introduction")
        self.assertEqual(views._question_stage(4), "technical-depth")
        self.assertEqual(views._question_stage(8), "final-evaluation")
        self.assertEqual(views._question_stage(2, track="hr"), "hr-core")

    def test_response_quality(self):
        q = views._response_quality("I built an API and improved latency by 40% for 10k users.")
        self.assertGreaterEqual(q["quality_score"], 60)
        self.assertTrue(q["has_action_language"])
        self.assertTrue(q["has_metrics"])

    def test_repetitive_question_detection(self):
        turns = SimpleNamespace(
            order_by=lambda *args, **kwargs: [
                SimpleNamespace(ai_question="Thanks. Can you tell me about your most significant data project?")
            ]
        )
        is_repeat = views._is_repetitive_question(
            "Great. Could you tell me about your most significant data project?",
            turns,
        )
        self.assertTrue(is_repeat)

    def test_technical_fundamental_question_from_skills(self):
        session = SimpleNamespace(
            key_skills="Python, SQL",
            parsed_resume_data={"resume_profile": {"skills": ["python"]}},
        )
        turns = SimpleNamespace(
            count=lambda: 0,
            order_by=lambda *args, **kwargs: [],
        )
        q = views._technical_fundamental_question(session, turns)
        self.assertTrue("python" in q.lower() or "list and tuple" in q.lower())

    def test_response_quality_extended(self):
        answer = (
            "I successfully designed and built a robust REST API using Django Rest Framework "
            "because the project required high scalability to handle a large user base. "
            "The final result was a significant 30% improvement in latency for 10,000 active users."
        )
        q = views._response_quality(answer)
        # Score breakdown: Length(20) + Action(25) + Metric(25) + Structure(20) = 90
        self.assertGreaterEqual(q["quality_score"], 80)
        self.assertTrue(q["has_action_language"])
        self.assertTrue(q["has_metrics"])
        self.assertTrue(q["has_structure"])

    def test_generate_personalized_opening_fallback(self):
        from unittest.mock import patch
        session = SimpleNamespace(
            job_role="Software Engineer",
            parsed_resume_data={"interview_track": "technical"},
        )
        # Force the AI call to fail to test the fallback string
        with patch.object(views.AI, 'text', side_effect=RuntimeError("AI Error")):
            opening = views._generate_personalized_opening(session)
            self.assertIn("Elevo", opening)
            self.assertIn("Software Engineer", opening)
            self.assertIn("technical", opening.lower())

    def test_band_transition_promote_and_demote(self):
        self.assertEqual(views._band_transition("standard", [62, 78, 82]), "advanced")
        self.assertEqual(views._band_transition("standard", [40, 44]), "foundation")
        self.assertEqual(views._band_transition("advanced", [80, 83]), "advanced")

    def test_score_turn_returns_structured_metrics(self):
        session = SimpleNamespace(
            key_skills="python,sql",
            parsed_resume_data={"resume_profile": {"skills": ["python"], "tools_tech": ["sql"]}},
        )
        payload = views._score_turn(
            session,
            "I designed and optimized the API because latency was high, and reduced it by 35% for 20k users.",
        )
        self.assertIn("turn_score", payload)
        self.assertIn("communication_score", payload)
        self.assertIn("technical_score", payload)
        self.assertIn("confidence_score", payload)
        self.assertIsInstance(payload["skill_tags"], list)
        self.assertGreaterEqual(payload["turn_score"], 0)
        self.assertLessEqual(payload["turn_score"], 100)

    def test_assign_starting_band_defaults(self):
        user = User.objects.create_user(username="band_user", password="x")
        band, confidence = views._assign_starting_band(user, "technical", ats_score=86)
        self.assertIn(band, {"foundation", "standard", "advanced"})
        self.assertGreaterEqual(confidence, 0)

    def test_difficulty_for_question_by_band(self):
        session = SimpleNamespace(current_band="foundation", performance_band="foundation")
        self.assertEqual(views._difficulty_for_question(session, "technical-core"), "easy")
        session.current_band = "advanced"
        self.assertEqual(views._difficulty_for_question(session, "technical-core"), "hard")

    def test_extract_explicit_skills_from_resume_section(self):
        text = (
            "SKILLS:\nPython, Django, SQL, Docker\n"
            "Projects:\nBuilt APIs for placement platform."
        )
        skills = views._extract_explicit_skills(text)
        self.assertIn("python", skills)
        self.assertIn("django", skills)
        self.assertIn("sql", skills)

    def test_infer_target_role_from_resume_evidence(self):
        text = "Worked on React frontend and TypeScript UI modules, collaborated with design."
        role, confidence = views._infer_target_role(text, "", ["react", "typescript", "javascript"])
        self.assertIn(role, {"Frontend Developer", "Full Stack Developer"})
        self.assertGreaterEqual(confidence, 55)

    def test_extract_jd_requirements(self):
        jd = (
            "Required Skills: Python, Django, SQL, Docker\n"
            "Must have experience with REST API development."
        )
        reqs = views._extract_jd_requirements(jd)
        self.assertIn("python", reqs)
        self.assertIn("django", reqs)
        self.assertIn("sql", reqs)

    def test_compute_jd_fit_insights(self):
        profile = {
            "skills": ["python", "django", "sql"],
            "tools_tech": ["docker"],
            "preferred_role": "Backend Developer",
        }
        jd = "Backend Developer role. Required: Python, Django, SQL, AWS"
        fit = views._compute_jd_fit_insights(profile, jd, role_hint="Backend Developer", track="technical")
        self.assertIsNotNone(fit)
        self.assertGreaterEqual(fit["fit_score"], 60)
        self.assertIn("aws", fit["missing_skills"])


class MockInterviewModelDefaultsTests(TestCase):
    def test_new_session_defaults(self):
        user = User.objects.create_user(username="session_defaults", password="x")
        session = MockInterviewSession.objects.create(user=user, job_role="SE", key_skills="python")
        self.assertEqual(session.performance_band, "standard")
        self.assertEqual(session.current_band, "standard")
        self.assertEqual(session.feedback_status, "pending")


class InterviewPageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("stu", "s@x.test", "pw")
        self.client.force_login(self.user)
        self.session = MockInterviewSession.objects.create(user=self.user, job_role="Dev", key_skills="python", status="STARTED")

    def turn(self, number, question="Why?", answer=None):
        return InterviewTurn.objects.create(session=self.session, turn_number=number, ai_question=question, user_answer=answer)

    def post(self, name, body):
        return self.client.post(reverse(f"mock_interview:{name}", args=[self.session.pk]), json.dumps(body), content_type="application/json")

    def test_quotes_and_tags_in_a_question_survive_a_reload(self):
        question = "Don't use \"C:\\new\" </script><script>alert(1)</script>\nOK?"
        self.turn(1, question)
        page = self.client.get(reverse("mock_interview:main_interview", args=[self.session.pk])).content.decode()
        self.assertNotIn("<script>alert(1)", page)
        embedded = re.search(r'<script id="chat-history" type="application/json">(.*?)</script>', page, re.S).group(1)
        self.assertEqual(json.loads(embedded)[0]["parts"][0]["text"], question)

    def test_ending_early_is_not_recorded_as_an_answer(self):
        self.turn(1)
        response = self.post("ai_interaction_api", {"request_type": "finish", "user_response": "Wrap up the interview."})
        self.assertEqual(response.status_code, 400)
        self.assertIn("at least", response.json()["error"])
        self.assertFalse(self.session.turns.get().user_answer)

    @mock.patch.object(views.AI, "openai_key", "")
    def test_no_speech_service_never_invents_an_answer(self):
        response = self.client.post(
            reverse("mock_interview:voice_interaction_api", args=[self.session.pk]), {"audio": SimpleUploadedFile("a.webm", b"x")})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("transcript", response.json())

    def test_report_downloads_as_a_real_pdf(self):
        self.turn(1, "What’s <b>REST</b> & why? ₹ 😀", "It's an <i>API</i> style")
        MockInterviewSession.objects.update(status="COMPLETED", overall_feedback=json.dumps({"overall_score": 81}))
        response = self.client.get(reverse("mock_interview:download_pdf", args=[self.session.pk]))
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_tutor_notes_sit_beside_the_ai_feedback(self):
        self.turn(1, answer="a")
        MockInterviewSession.objects.update(status="COMPLETED", overall_feedback=json.dumps({"overall_score": 81}), score=81)
        staff = User.objects.create_user("t", "t@x.test", "pw", is_staff=True)
        self.client.force_login(staff)
        self.client.post(reverse("tutor:mock_interview_review_detail", args=[self.session.pk]), {"tutor_feedback": "Speak slower", "status": "REVIEWED"})
        self.client.force_login(self.user)
        page = self.client.get(reverse("mock_interview:review_interview", args=[self.session.pk]))
        self.assertContains(page, "Speak slower")
        self.assertEqual(page.context["ai_feedback"]["overall_score"], 81)

    def test_feedback_stuck_in_processing_recovers(self):
        self.turn(1, answer="a")
        MockInterviewSession.objects.update(
            status="FEEDBACK_PROCESSING", feedback_status="processing", updated_at=timezone.now() - timedelta(minutes=10))
        with mock.patch.object(views, "_generate_feedback", return_value=views._default_feedback(self.session)):
            self.client.get(reverse("mock_interview:review_interview", args=[self.session.pk]))
        self.session.refresh_from_db()
        self.assertEqual((self.session.status, self.session.feedback_status), ("COMPLETED", "ready"))

    def test_deleting_needs_a_post_and_bad_json_is_handled(self):
        self.assertEqual(self.client.get(reverse("mock_interview:delete_session", args=[self.session.pk])).status_code, 405)
        with mock.patch.object(views.AI, "text", side_effect=RuntimeError):
            response = self.client.post(
                reverse("mock_interview:practice_question_api", args=[self.session.pk]), "not json", content_type="application/json")
        self.assertEqual(len(response.json()["questions"]), 4)
