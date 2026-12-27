import base64
import json
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from aptitude.models import AptitudeCategory, AptitudeProblem, AptitudeTopic
from organizations.models import Membership
from practice.models import CodeTemplate, Problem, TestCase as Case
from users.tests import make_org

from .models import Assessment, AssessmentAssignment, AssessmentAttempt, Cohort

RUNNER = "practice.views.execute_code_jdoodle"


def ran(output="", error="", **extra):
    return {"output": output, "error": error, "details": "", **extra}


class AssessmentTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("owner", "o@x.test", "pw")
        self.student = User.objects.create_user("stu", "s@x.test", "pw")
        self.org = make_org(self.owner)
        Membership.objects.create(user=self.student, organization=self.org, role="STUDENT")
        topic = AptitudeTopic.objects.create(category=AptitudeCategory.objects.create(name="Q"), name="T")
        self.q1, self.q2 = (
            AptitudeProblem.objects.create(
                topic=topic, question_text=f"Q{i}", option_a="apple", option_b="banana", option_c="cherry", option_d="date", correct_option="B")
            for i in range(2)
        )
        self.code = Problem.objects.create(problem_number=901, title="Echo", slug="echo", description="d", difficulty="easy", is_active=True)
        for i in range(4):
            Case.objects.create(problem=self.code, input_data=str(i), expected_output=str(i), order=i)
        CodeTemplate.objects.create(problem=self.code, language="python3", template_code="def echo(x):\n    pass")
        self.cohort = Cohort.objects.create(organization=self.org, name="C")
        self.cohort.members.add(self.student)
        self.assessment = Assessment.objects.create(organization=self.org, title="T", duration_minutes=30)
        self.assessment.aptitude_problems.set([self.q1, self.q2])
        self.assessment.coding_problems.set([self.code])
        now = timezone.now()
        self.assignment = AssessmentAssignment.objects.create(
            assessment=self.assessment, cohort=self.cohort, start_window=now - timedelta(hours=1), end_window=now + timedelta(hours=2))
        self.attempt = AssessmentAttempt.objects.create(assignment=self.assignment, user=self.student)
        self.client.force_login(self.student)

    def url(self, name):
        return reverse(f"assessments:{name}", args=[self.attempt.pk])

    def answers(self, first="B", second="A", code="def echo(x):\n    return x"):
        return {f"ap_{self.q1.pk}": first, f"ap_{self.q2.pk}": second, f"cp_{self.code.pk}": code}

    def start(self, minutes_ago=0):
        self.client.get(self.url("take"))
        if minutes_ago:
            AssessmentAttempt.objects.update(start_time=timezone.now() - timedelta(minutes=minutes_ago))

    def result(self):
        self.attempt.refresh_from_db()
        return self.attempt

    def test_answer_choices_are_shown(self):
        page = self.client.get(self.url("take"))
        for option in ("apple", "banana", "cherry", "date"):
            self.assertContains(page, option)

    def test_submission_is_scored(self):
        self.start()
        # passes 3 of 4 cases
        with mock.patch(RUNNER, side_effect=[ran("0"), ran("1"), ran("2"), ran("wrong")]):
            self.client.post(self.url("submit"), self.answers())
        attempt = self.result()
        self.assertEqual((attempt.status, attempt.aptitude_score, attempt.coding_score), ("SUBMITTED", 1, 7.5))
        self.assertEqual((attempt.total_score, attempt.max_score), (8.5, 12))

    def test_untouched_template_is_not_run(self):
        self.start()
        with mock.patch(RUNNER) as run:
            self.client.post(self.url("submit"), self.answers(code="def echo(x):\n    pass"))
        run.assert_not_called()
        self.assertEqual(self.result().coding_score, 0)

    def test_runner_outage_is_flagged_and_can_be_regraded(self):
        self.start()
        with mock.patch(RUNNER, return_value=ran(error="down", service_error=True)):
            self.client.post(self.url("submit"), self.answers())
        self.assertTrue(self.result().needs_manual_review)
        self.client.force_login(self.owner)
        results = reverse("assessments:assignment_results", args=[self.assignment.pk])
        self.assertContains(self.client.get(results), "graded. Try again")
        with mock.patch(RUNNER, side_effect=[ran(str(i)) for i in range(4)]):
            self.client.post(results, {"attempt_id": self.attempt.pk})
        self.assertEqual(self.result().coding_score, 10)

    def test_refresh_does_not_restart_the_clock_or_lose_answers(self):
        self.start(minutes_ago=20)
        self.client.post(self.url("save_answers"), self.answers(code="saved = 1"))
        page = self.client.get(self.url("take"))
        self.assertLessEqual(page.context["remaining_seconds"], 10 * 60)
        self.assertContains(page, "saved = 1")
        self.assertContains(page, 'value="B" checked')

    def test_late_submission_uses_only_answers_saved_in_time(self):
        self.start()
        self.client.post(self.url("save_answers"), self.answers(first="B", second="A", code=""))
        AssessmentAttempt.objects.update(start_time=timezone.now() - timedelta(minutes=45))
        self.client.post(self.url("submit"), self.answers(first="B", second="B", code=""))
        attempt = self.result()
        self.assertEqual((attempt.status, attempt.aptitude_score), ("AUTO_SUBMITTED", 1))
        self.assertEqual(self.client.post(self.url("save_answers"), self.answers()).status_code, 409)

    def test_abandoned_attempt_is_closed_when_the_student_returns(self):
        self.start(minutes_ago=45)
        self.client.get(reverse("assessments:list"))
        self.assertEqual(self.result().status, "AUTO_SUBMITTED")

    def test_test_cannot_start_outside_its_window(self):
        AssessmentAssignment.objects.update(start_window=timezone.now() + timedelta(hours=1))
        self.assertRedirects(self.client.get(self.url("take")), reverse("assessments:list"))
        self.assertEqual(self.result().status, "PENDING")

    def test_student_added_to_cohort_later_can_take_the_test(self):
        late = User.objects.create_user("late", "l@x.test", "pw")
        Membership.objects.create(user=late, organization=self.org, role="STUDENT")
        self.cohort.members.add(late)
        self.client.force_login(late)
        self.assertContains(self.client.get(reverse("assessments:list")), "Start Test")

    def test_submitting_needs_a_post(self):
        self.start()
        self.assertEqual(self.client.get(self.url("submit")).status_code, 405)

    def test_proctoring_rejects_fake_images_and_unknown_events(self):
        self.start()
        post = lambda body: self.client.post(self.url("log_proctoring"), json.dumps(body), content_type="application/json")
        self.assertEqual(post({"event_type": "HACK"}).status_code, 400)
        self.assertEqual(post([1]).status_code, 400)
        html = base64.b64encode(b"<script>alert(1)</script>").decode()
        post({"event_type": "WEBCAM_SNAPSHOT", "snapshot": f"data:text/html;base64,{html}"})
        self.assertFalse(self.attempt.proctoring_logs.exclude(snapshot="").exclude(snapshot=None).exists())
        post({"event_type": "BLUR"})
        self.assertEqual(self.result().tab_switch_count, 1)

    def test_admin_cannot_add_people_from_outside_the_organization(self):
        outsider = User.objects.create_user("out", "out@x.test", "pw")
        self.client.force_login(self.owner)
        url = reverse("assessments:cohort_detail", args=[self.cohort.pk])
        self.client.post(url, {"action": "add", "user_id": outsider.pk})
        self.client.post(url, {"action": "add", "user_id": "abc"})
        self.assertFalse(self.cohort.members.filter(pk=outsider.pk).exists())

    def test_bad_admin_input_is_explained_not_a_crash(self):
        self.client.force_login(self.owner)
        self.assertContains(self.client.post(reverse("assessments:create_cohort"), {"name": "C"}), "already have a cohort")
        self.assertContains(
            self.client.post(reverse("assessments:create_assessment"), {"title": "x", "duration": "abc", "aptitude_problems": self.q1.pk}), "Duration must be")
        assign = reverse("assessments:assign_assessment", args=[self.assessment.pk])
        for start, end in (("junk", "junk"), ("2030-01-02T10:00", "2030-01-01T10:00")):
            self.assertEqual(self.client.post(assign, {"cohort_id": self.cohort.pk, "start_window": start, "end_window": end}).status_code, 200)
        self.assertEqual(AssessmentAssignment.objects.count(), 1)
