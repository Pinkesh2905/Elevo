from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import AptitudeCategory, AptitudeProblem, AptitudeQuizAttempt, AptitudeTopic
from .views import _finalize_attempt


class QuizTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("stu", "s@x.test", "pw")
        self.client.force_login(self.user)
        topic = AptitudeTopic.objects.create(category=AptitudeCategory.objects.create(name="Q"), name="T")
        self.question = AptitudeProblem.objects.create(
            topic=topic, question_text="?", option_a="1", option_b="2", option_c="3", option_d="4", correct_option="C")

    def attempt(self, status):
        return AptitudeQuizAttempt.objects.create(user=self.user, status=status, question_ids=[self.question.pk])

    def test_unfinished_quiz_can_be_resumed_at_the_daily_limit(self):
        self.attempt("completed"), self.attempt("completed")
        current = self.attempt("in_progress")
        response = self.client.post(reverse("aptitude:start_quiz"))
        self.assertRedirects(response, reverse("aptitude:quiz_session", args=[current.pk]))

    def test_daily_limit_still_applies_to_new_quizzes(self):
        for _ in range(3):
            self.attempt("completed")
        self.client.post(reverse("aptitude:start_quiz"))
        self.assertEqual(AptitudeQuizAttempt.objects.count(), 3)

    def test_double_submit_keeps_the_first_result(self):
        attempt = self.attempt("in_progress")
        stale = AptitudeQuizAttempt.objects.get(pk=attempt.pk)
        _finalize_attempt(attempt, {f"question_{self.question.pk}": "C"})
        self.assertEqual(_finalize_attempt(stale, {}).score_percent, 100)
