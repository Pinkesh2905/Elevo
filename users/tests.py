from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from organizations.models import Membership, OrgInvitation, Organization, Subscription, SubscriptionPlan

PASSWORD = "Str0ng!Pass#1"


def make_org(owner, name="Acme"):
    plan = SubscriptionPlan.objects.create(name="GROWTH", display_name="Growth", price_monthly=0, max_students=100)
    org = Organization.objects.create(name=name, admin=owner)
    Subscription.objects.create(organization=org, plan=plan, end_date=timezone.now() + timedelta(days=30))
    Membership.objects.create(user=owner, organization=org, role="OWNER")
    return org


class AuthFlowTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("asha", "Asha@example.com", PASSWORD)

    def login(self, username, password=PASSWORD, **extra):
        return self.client.post(reverse("login"), {"username": username, "password": password, **extra})

    def test_login_by_username_or_email_in_any_case(self):
        for name in ("asha", "asha@EXAMPLE.com"):
            self.client.logout()
            self.assertEqual(self.login(name).status_code, 302)
            self.assertIn("_auth_user_id", self.client.session)

    def test_wrong_password_shows_an_error_on_every_login_url(self):
        for url in ("/login/", "/accounts/login/", "/users/login/"):
            response = self.client.post(url, {"username": "asha", "password": "nope"})
            self.assertContains(response, "Please enter a correct username and password")

    def test_next_is_kept_but_never_leaves_the_site(self):
        self.assertRedirects(self.login("asha", next="/practice/"), "/practice/", fetch_redirect_response=False)
        self.client.logout()
        self.assertNotIn("evil.example", self.login("asha", next="https://evil.example/")["Location"])

    def test_signed_in_user_without_access_is_not_sent_in_a_loop(self):
        self.client.force_login(self.user)
        response = self.client.get("/tutor/dashboard/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "have access to that page")

    def test_repeated_login_failures_are_throttled(self):
        for _ in range(15):
            self.login("asha", "nope")
        self.assertEqual(self.login("asha").status_code, 429)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_forgot_password_end_to_end(self):
        response = self.client.post(reverse("users:forgot_password"), {"email": "asha@example.com"})
        self.assertRedirects(response, reverse("users:verify_otp"))
        self.assertEqual(self.client.get(reverse("users:reset_password")).status_code, 302)  # not before the code
        otp = self.user.password_reset_tokens.get().otp
        self.assertIn(otp, mail.outbox[0].body)
        self.client.post(reverse("users:verify_otp"), {"otp": otp})
        new = "N3w!Passw0rd#9"
        self.client.post(reverse("users:reset_password"), {"new_password1": new, "new_password2": new})
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(new))

    def test_failed_reset_email_says_so_and_leaves_no_token(self):
        with mock.patch("users.models.send_mail", side_effect=OSError("blocked")), self.assertLogs("users.views", "ERROR"):
            response = self.client.post(reverse("users:forgot_password"), {"email": "asha@example.com"})
        self.assertContains(response, "send the reset email right now")
        self.assertFalse(self.user.password_reset_tokens.exists())

    def test_reset_emails_are_limited(self):
        for _ in range(7):
            self.client.post(reverse("users:forgot_password"), {"email": "asha@example.com"})
        self.assertEqual(len(mail.outbox), 5)

    def test_username_and_email_are_unique_ignoring_case(self):
        for data in ({"username": "ASHA", "email": "new@example.com"}, {"username": "new", "email": "ASHA@example.com"}):
            self.client.post(reverse("users:signup"), {**data, "password1": PASSWORD, "password2": PASSWORD})
        self.assertEqual(User.objects.count(), 1)


class InvitationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.owner = User.objects.create_user("owner", "owner@acme.test", PASSWORD)
        self.org = make_org(self.owner)
        self.invite = OrgInvitation.objects.create(
            organization=self.org, email="new@acme.test", role="TRAINER", invited_by=self.owner,
            expires_at=timezone.now() + timedelta(days=7),
        )

    def test_new_person_joins_by_signing_up_from_the_invite(self):
        page = self.client.get(reverse("organizations:join_org", args=[self.invite.token]), follow=True)
        self.assertContains(page, f'name="invite_token" value="{self.invite.token}"')
        self.assertContains(page, 'value="new@acme.test"')
        self.client.post(reverse("users:signup"), {
            "username": "newbie", "email": "new@acme.test", "password1": PASSWORD, "password2": PASSWORD,
            "invite_token": self.invite.token,
        }, follow=True)
        self.assertTrue(Membership.objects.filter(user__username="newbie", organization=self.org, role="TRAINER", is_active=True).exists())

    def test_existing_person_joins_by_signing_in_from_the_invite(self):
        User.objects.create_user("existing", "new@acme.test", PASSWORD)
        page = self.client.get(reverse("organizations:join_org", args=[self.invite.token]), follow=True)
        join_url = reverse("organizations:join_org", args=[self.invite.token])
        self.assertContains(page, f'name="next" value="{join_url}"')
        self.client.post(reverse("login"), {"username": "existing", "password": PASSWORD, "next": join_url}, follow=True)
        self.assertTrue(Membership.objects.filter(user__username="existing", organization=self.org).exists())


class AccountTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_org_owner_gets_an_explanation_instead_of_a_crash_when_deleting(self):
        owner = User.objects.create_user("owner", "o@x.test", PASSWORD)
        make_org(owner)
        self.client.force_login(owner)
        response = self.client.post(reverse("users:delete_account"), {"password": PASSWORD})
        self.assertContains(response, "Transfer ownership")
        self.assertTrue(User.objects.filter(pk=owner.pk).exists())

    def test_account_deletion_works(self):
        user = User.objects.create_user("bye", "b@x.test", PASSWORD)
        self.client.force_login(user)
        self.client.post(reverse("users:delete_account"), {"password": PASSWORD})
        self.assertFalse(User.objects.filter(username="bye").exists())

    def test_deactivating_a_user_needs_a_post_and_never_yourself(self):
        admin = User.objects.create_superuser("root", "r@x.test", PASSWORD)
        user = User.objects.create_user("u", "u@x.test", PASSWORD)
        self.client.force_login(admin)
        url = reverse("users:toggle_user_status", args=[user.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.client.post(url)
        self.client.post(reverse("users:toggle_user_status", args=[admin.pk]))
        user.refresh_from_db(); admin.refresh_from_db()
        self.assertFalse(user.is_active)
        self.assertTrue(admin.is_active)
