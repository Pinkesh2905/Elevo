"""
Timing and grading for assessment attempts.

Scoring: 1 point per correct aptitude answer; each coding task is worth
CODING_POINTS, scaled by the share of its test cases that pass.
"""
import logging
import time
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import AssessmentAttempt

logger = logging.getLogger(__name__)

CODING_POINTS = 10
CODING_LANGUAGE = "python3"
# Allowance for the auto-submit request to arrive after the clock hits zero
SUBMIT_GRACE = timedelta(seconds=60)
# Grading runs inside a web request, so it must finish well before that times out
MAX_GRADING_SECONDS = 60
MAX_CODE_LENGTH = 50_000


def clean_answers(assessment, data):
    """Keep only answers to this assessment's own questions, in the shape we store."""
    answers = {}
    for pk in assessment.aptitude_problems.values_list("id", flat=True):
        value = data.get(f"ap_{pk}")
        if value in {"A", "B", "C", "D"}:
            answers[f"ap_{pk}"] = value
    for pk in assessment.coding_problems.values_list("id", flat=True):
        value = data.get(f"cp_{pk}")
        if isinstance(value, str) and value.strip():
            answers[f"cp_{pk}"] = value[:MAX_CODE_LENGTH]
    return answers


def _grade_code(problem, code, deadline):
    """Return {'passed', 'total', 'graded'} for one coding task."""
    from practice.views import execute_code_jdoodle, outputs_match

    cases = list(problem.test_cases.all())
    result = {"passed": 0, "total": len(cases), "graded": True}
    template = problem.code_templates.filter(language=CODING_LANGUAGE).first()
    if not code.strip() or (template and code.strip() == template.template_code.strip()):
        return result  # left blank

    for case in cases:
        if time.monotonic() > deadline:
            result["graded"] = False
            break
        run = execute_code_jdoodle(code, CODING_LANGUAGE, case.input_data)
        if run.get("service_error"):
            result["graded"] = False
            break
        if run["error"]:
            break  # crashes and timeouts repeat on every case
        if outputs_match(run["output"], case.expected_output.strip(), problem=problem, test_input=case.input_data):
            result["passed"] += 1
    return result


def finalize_attempt(attempt, answers=None, auto=False):
    """
    Close an attempt and grade it. Safe to call twice: only the first call wins.
    `answers` defaults to whatever was autosaved.
    """
    with transaction.atomic():
        attempt = AssessmentAttempt.objects.select_for_update().get(pk=attempt.pk)
        if attempt.status != "IN_PROGRESS":
            return attempt
        if answers is not None:
            attempt.answers = answers
        attempt.status = "AUTO_SUBMITTED" if auto else "SUBMITTED"
        attempt.submit_time = min(timezone.now(), attempt.deadline) if auto else timezone.now()
        attempt.save(update_fields=["answers", "status", "submit_time"])

    # Outside the lock: running code is slow and must not hold a database row
    grade_attempt(attempt)
    return attempt


def grade_attempt(attempt):
    assessment = attempt.assignment.assessment
    answers = attempt.answers or {}

    aptitude = sum(
        1 for pk, correct in assessment.aptitude_problems.values_list("id", "correct_option")
        if answers.get(f"ap_{pk}") == correct
    )

    coding = 0.0
    details = {}
    deadline = time.monotonic() + MAX_GRADING_SECONDS
    for problem in assessment.coding_problems.all():
        try:
            outcome = _grade_code(problem, answers.get(f"cp_{problem.pk}", ""), deadline)
        except Exception:
            logger.exception("Grading failed for attempt %s, problem %s", attempt.pk, problem.pk)
            outcome = {"passed": 0, "total": 0, "graded": False}
        details[str(problem.pk)] = {"title": problem.title, **outcome}
        if outcome["total"]:
            coding += CODING_POINTS * outcome["passed"] / outcome["total"]

    attempt.aptitude_score = aptitude
    attempt.coding_score = round(coding, 2)
    attempt.total_score = round(aptitude + coding, 2)
    attempt.max_score = assessment.max_score
    attempt.grading_details = details
    attempt.save(update_fields=["aptitude_score", "coding_score", "total_score", "max_score", "grading_details"])
    return attempt


def close_if_expired(attempt):
    """Submit an attempt whose time ran out while the student was away."""
    if attempt.status == "IN_PROGRESS" and timezone.now() > attempt.deadline + SUBMIT_GRACE:
        return finalize_attempt(attempt, auto=True)
    return attempt
