from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils.text import slugify

from .models import CodeTemplate, Problem, Submission, TestCase as ProblemTestCase, UserProblemProgress
from .views import execute_code_jdoodle, _build_python_harness, _strip_type_annotations


class PracticeExecutionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="pass12345")
        self.problem = Problem.objects.create(
            problem_number=1,
            title="Two Sum",
            slug=slugify("1-Two Sum"),
            difficulty="easy",
            description="Find two numbers.",
            created_by=self.user,
            is_active=True,
        )
        ProblemTestCase.objects.create(
            problem=self.problem,
            input_data="[2,7,11,15]\n9",
            expected_output="[0,1]",
            is_sample=True,
            order=1,
        )
        CodeTemplate.objects.create(
            problem=self.problem,
            language="python3",
            template_code="def two_sum(nums, target):\n    return [0, 1]",
        )

    def test_run_code_rejects_unsupported_language(self):
        self.client.login(username="alice", password="pass12345")
        response = self.client.post(
            f"/practice/problem/{self.problem.slug}/run/",
            {"code": "print('ok')", "language": "brainfuck"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Unsupported language", response.json()["error"])

    @override_settings(JDOODLE_CLIENT_ID="id", JDOODLE_CLIENT_SECRET="secret", USE_MOCK_EXECUTOR=False)
    @patch("practice.views.requests.post")
    def test_execute_code_handles_non_json_response(self, mock_post):
        mock_response = Mock(status_code=200, text="<html>bad gateway</html>")
        mock_response.json.side_effect = ValueError("not json")
        mock_post.return_value = mock_response

        result = execute_code_jdoodle("print(1)", "python3", "")

        self.assertEqual(result["output"], "")
        self.assertTrue(result["service_error"])
        self.assertIn("bad gateway", result["details"])

    def test_harness_code_has_no_annotations_older_python_rejects(self):
        code = (
            "class Solution:\n"
            "    def twoSum(self, nums: list[int], target: int) -> list[int]:\n"
            "        return [0, 1]\n"
        )
        harness = _build_python_harness(_strip_type_annotations(code), "[2,7,11,15]\n9")
        self.assertIn("def twoSum(self, nums, target):", harness)
        self.assertNotIn("list[int]", harness)


class SubmitTests(PracticeExecutionTests):
    def setUp(self):
        super().setUp()
        for i in range(2, 5):
            ProblemTestCase.objects.create(problem=self.problem, input_data="[3,3]\n6", expected_output="[0,1]", is_sample=False, order=i)
        self.client.force_login(self.user)

    def submit(self, results):
        self.runner = Mock(side_effect=results)
        with patch("practice.views.execute_code_jdoodle", self.runner):
            return self.client.post(f"/practice/problem/{self.problem.slug}/submit/", {"code": "x", "language": "python3"})

    @staticmethod
    def out(output="[0,1]", error="", **extra):
        return {"output": output, "error": error, "details": "", **extra}

    def test_accepted_submission_updates_progress_and_stats(self):
        self.assertTrue(self.submit([self.out()] * 4).json()["accepted"])
        self.problem.refresh_from_db()
        self.assertEqual((self.problem.total_submissions, self.problem.total_accepted), (1, 1))
        self.assertEqual(UserProblemProgress.objects.get().status, "solved")

    def test_judging_stops_at_first_failure_and_hides_hidden_cases(self):
        data = self.submit([self.out(), self.out("[1,1]"), self.out(), self.out()]).json()
        self.assertEqual(self.runner.call_count, 2)
        self.assertEqual((data["status"], data["passed_test_cases"]), ("wrong_answer", 1))
        self.assertEqual(data["failed_test_case"]["output"], "Hidden")

    def test_runner_outage_is_not_held_against_the_student(self):
        response = self.submit([self.out("", "down", service_error=True)])
        self.assertEqual(response.status_code, 503)
        self.assertFalse(Submission.objects.exists())
        self.assertFalse(UserProblemProgress.objects.exists())

    def test_compiler_message_reaches_the_student(self):
        data = self.submit([{"output": "", "error": "Compilation Error", "details": "line 1: bad"}]).json()
        self.assertEqual((data["status"], data["error_message"]), ("compilation_error", "line 1: bad"))
