from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Post
from .views import FEED_LIMIT


class PostTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("stu", "s@x.test", "pw")
        self.client.force_login(self.user)

    def test_comment_redirect_never_leaves_the_site(self):
        post = Post.objects.create(author=self.user, content="hi")
        url = reverse("posts:add_comment", args=[post.pk])
        response = self.client.post(url, {"content": "x", "next": "https://evil.example/"}, HTTP_REFERER="https://evil.example/")
        self.assertRedirects(response, reverse("posts:feed"), fetch_redirect_response=False)
        response = self.client.post(url, {"content": "x", "next": f"/posts/post/{post.pk}/"})
        self.assertEqual(response["Location"], f"/posts/post/{post.pk}/")

    def test_feed_is_capped(self):
        for i in range(FEED_LIMIT + 5):
            Post.objects.create(author=self.user, content=f"post {i}")
        self.assertEqual(len(self.client.get(reverse("posts:feed")).context["activity_items"]), FEED_LIMIT)
