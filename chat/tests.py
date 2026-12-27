from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from . import views
from .models import ChatThread, Message


class ChatSyncTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user(username='alice', password='testpass123')
        self.bob = User.objects.create_user(username='bob', password='testpass123')
        self.thread, _ = ChatThread.get_or_create_thread(self.alice, self.bob)

    def test_fetch_messages_marks_incoming_messages_read_and_returns_status(self):
        message = Message.objects.create(
            thread=self.thread,
            sender=self.bob,
            content='Hello from Bob',
        )
        self.client.force_login(self.alice)

        response = self.client.get(reverse('chat:fetch_messages', args=[self.thread.id]), {'after': 0})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn('messages', payload)
        self.assertIn('status', payload)
        self.assertEqual(len(payload['messages']), 1)
        self.assertIn('timestamp_raw', payload['messages'][0])

        message.refresh_from_db()
        self.assertTrue(message.is_read)
        self.assertIsNotNone(message.read_at)
        self.assertIn('seen_status', payload['status'])

    def test_typing_status_requires_post(self):
        self.client.force_login(self.alice)

        response = self.client.get(reverse('chat:update_typing_status', args=[self.thread.id]))

        self.assertEqual(response.status_code, 405)

    def test_presence_heartbeat_updates_thread_status_presence(self):
        self.client.force_login(self.bob)
        heartbeat_response = self.client.post(reverse('chat:update_presence', args=[self.thread.id]))
        self.assertEqual(heartbeat_response.status_code, 200)

        self.client.force_login(self.alice)
        status_response = self.client.get(reverse('chat:thread_status', args=[self.thread.id]))

        self.assertEqual(status_response.status_code, 200)
        payload = status_response.json()
        self.assertIn('presence', payload)
        self.assertTrue(payload['presence']['is_online'])
        self.assertTrue(payload['presence']['is_active_here'])
        self.assertIsNotNone(payload['presence']['last_seen_raw'])

    def test_presence_heartbeat_requires_post(self):
        self.client.force_login(self.alice)

        response = self.client.get(reverse('chat:update_presence', args=[self.thread.id]))

        self.assertEqual(response.status_code, 405)


class ChatStreamTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user(username='alice', password='testpass123')
        self.bob = User.objects.create_user(username='bob', password='testpass123')
        self.thread, _ = ChatThread.get_or_create_thread(self.alice, self.bob)
        self.client.force_login(self.alice)
        self.sleeps = 0
        # Fake clock: each poll interval advances time instantly
        self.now = 1000.0
        for target, value in (('time.sleep', self._sleep), ('time.monotonic', lambda: self.now), ('close_old_connections', lambda: None)):
            patcher = mock.patch(f'chat.views.{target}', value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _sleep(self, seconds):
        self.sleeps += 1
        self.now += seconds

    def read(self, url):
        return b''.join(self.client.get(url).streaming_content).decode()

    def test_streams_end_by_themselves_and_free_their_slot(self):
        for _ in range(views.MAX_CONCURRENT_STREAMS + 2):  # would block or degrade if slots leaked
            self.sleeps = 0
            self.read(reverse('chat:thread_stream', args=[self.thread.id]))
            self.assertEqual(self.sleeps, views.STREAM_MAX_SECONDS // views.STREAM_POLL_INTERVAL_SECONDS)

    def test_when_full_a_stream_polls_once_and_still_delivers(self):
        Message.objects.create(thread=self.thread, sender=self.bob, content='Hello')
        with mock.patch('chat.views._stream_slots', mock.Mock(acquire=lambda blocking: False)):
            body = self.read(reverse('chat:thread_stream', args=[self.thread.id]))
        self.assertEqual(self.sleeps, 0)
        self.assertIn('Hello', body)

    def test_notifications_only_cover_new_messages_in_my_threads(self):
        carol = User.objects.create_user(username='carol', password='x')
        other, _ = ChatThread.get_or_create_thread(self.bob, carol)
        old = Message.objects.create(thread=self.thread, sender=self.bob, content='old news')
        Message.objects.create(thread=self.thread, sender=self.bob, content='fresh')
        Message.objects.create(thread=other, sender=self.bob, content='secret')
        body = self.read(reverse('chat:notifications_stream') + f'?last_id={old.id}')
        self.assertIn('fresh', body)
        self.assertNotIn('old news', body)
        self.assertNotIn('secret', body)
        self.assertIn('"total": 2', body)


class ChatSafetyTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user(username='alice', password='testpass123')
        self.bob = User.objects.create_user(username='bob', password='testpass123')
        self.thread, _ = ChatThread.get_or_create_thread(self.alice, self.bob)
        self.client.force_login(self.alice)

    def send(self, **data):
        return self.client.post(reverse('chat:send_message', args=[self.thread.id]), data)

    def test_message_text_is_never_placed_inside_a_script_handler(self):
        Message.objects.create(thread=self.thread, sender=self.bob, content="');alert(1);//")
        page = self.client.get(reverse('chat:thread', args=[self.thread.id])).content.decode()
        self.assertIn('data-reply-text="&#x27;);alert(1);//"', page)
        self.assertNotRegex(page, r'onclick="[^"]*alert\(1\)')
        self.assertNotIn('onclick="setReplyTo', page)

    def test_page_script_is_delivered(self):
        # base.html once lacked the block this script lives in, so chat silently did nothing
        page = self.client.get(reverse('chat:thread', args=[self.thread.id]))
        self.assertContains(page, 'function connectThreadStream')

    def test_reactions_must_be_emoji(self):
        message = Message.objects.create(thread=self.thread, sender=self.bob, content='hi')
        url = reverse('chat:toggle_reaction', args=[message.id])
        self.assertEqual(self.client.post(url, {'emoji': "');x('"}).status_code, 400)
        self.assertEqual(self.client.post(url, {'emoji': '👍'}).json()['reactions'][0]['count'], 1)

    def test_unsafe_or_oversized_attachments_are_refused(self):
        self.assertEqual(self.send(file=SimpleUploadedFile('x.html', b'<script>')).status_code, 400)
        self.assertEqual(self.send(image=SimpleUploadedFile('x.png', b'not an image')).status_code, 400)
        with self.settings(CHAT_MAX_UPLOAD_BYTES=4):
            self.assertEqual(self.send(file=SimpleUploadedFile('a.txt', b'12345')).status_code, 400)
        self.assertEqual(Message.objects.count(), 0)

    def test_thread_with_a_deleted_account_does_not_crash(self):
        self.bob.delete()
        self.assertRedirects(self.client.get(reverse('chat:thread', args=[self.thread.id])), reverse('chat:inbox'))
        self.assertEqual(self.client.get(reverse('chat:thread_data_api', args=[self.thread.id])).status_code, 404)

    def test_deleted_message_cannot_be_edited_back(self):
        message = Message.objects.create(thread=self.thread, sender=self.alice, content='x', is_deleted_for_everyone=True)
        response = self.client.post(reverse('chat:edit_message', args=[message.id]), {'content': 'back'})
        self.assertEqual(response.status_code, 400)
