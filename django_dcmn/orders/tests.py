# orders/tests.py
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from django.urls import reverse
from django.conf import settings
from rest_framework.test import APIClient
from .models import Track
from .constants import STAGE_DEFS


class TrackingApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.token = 'testtoken'
        # monkeypatch token for tests
        settings.ZOHO_WEBHOOK_TOKEN = self.token

    def test_crm_create_and_public_get(self):
        url = reverse('tracking_crm_create')
        payload = {
            'name': 'John Doe',
            'email': 'john@example.com',
            'service': 'translation',
            'current_stage': 'document_received',
        }
        resp = self.client.post(url, payload, format='json', HTTP_X_ZOHO_TOKEN=self.token)
        self.assertEqual(resp.status_code, 201)
        tid = resp.data['tid']
        self.assertTrue(Track.objects.filter(tid=tid).exists())

        pub = reverse('tracking_public', kwargs={'tid': tid})
        r2 = self.client.get(pub)
        self.assertEqual(r2.status_code, 200)
        self.assertIn('timeline', r2.data)

    def test_crm_update_with_mapping(self):
        # prepare track
        Track.objects.create(
            tid='ABC123',
            service='fbi_apostille',
            data={
                'name': 'Jane Doe',
                'email': 'jane@example.com',
                'service': 'fbi_apostille',
                'current_stage': 'document_received',
            },
        )

        url = reverse('tracking_crm_update')
        payload = {
            'tid': 'ABC123',
            'current_stage': 'submitted'
        }
        resp = self.client.post(url, payload, format='json', HTTP_X_ZOHO_TOKEN=self.token)
        self.assertEqual(resp.status_code, 200)
        t = Track.objects.get(tid='ABC123')
        self.assertEqual(t.data['current_stage'], 'submitted')


class CreatedEmailDedupTests(TestCase):
    """A workflow rule that fires again on an edit makes a second Zoho record; the client gets one "Order Received"."""

    def setUp(self):
        self.client = APIClient()
        settings.ZOHO_WEBHOOK_TOKEN = 'testtoken'
        queue = patch('orders.views.tracking.send_tracking_email_task.delay')
        self.queued = queue.start()
        self.addCleanup(queue.stop)

    def create(self, email='peter@example.com', service='fbi_apostille'):
        payload = {'name': 'ZZ TEST Peter', 'email': email, 'service': service, 'current_stage': 'document_received'}
        resp = self.client.post(reverse('tracking_crm_create'), payload, format='json', HTTP_X_ZOHO_TOKEN='testtoken')
        self.assertEqual(resp.status_code, 201)
        return resp.data['tid']

    def emailed(self):
        return [call.args for call in self.queued.call_args_list]

    def test_second_create_for_the_same_client_and_service_sends_no_email(self):
        first = self.create()
        second = self.create(email='Peter@Example.com ')

        self.assertEqual(self.emailed(), [(first, 'created')])
        self.assertTrue(Track.objects.filter(tid=second).exists())          # the TID is still made
        self.assertEqual(Track.objects.get(tid=second).data['created_email_skipped_for'], first)

    def test_an_order_email_already_sent_counts(self):
        Track.objects.create(tid='PAID000001', service='fbi_apostille', data={
            'email': 'peter@example.com', 'created_email_at': timezone.now().isoformat()})

        self.create()

        self.assertEqual(self.emailed(), [])

    def test_other_service_other_client_or_no_email_yet_still_email(self):
        Track.objects.create(tid='NOEMAIL001', service='fbi_apostille', data={'email': 'peter@example.com'})
        first = self.create()
        other_service = self.create(service='translation')
        other_client = self.create(email='maria@example.com')

        self.assertEqual(self.emailed(), [(first, 'created'), (other_service, 'created'), (other_client, 'created')])

    def test_window_is_seven_days(self):
        old = Track.objects.create(tid='OLD0000001', service='fbi_apostille', data={
            'email': 'peter@example.com', 'created_email_at': '2026-01-01T00:00:00+00:00'})
        Track.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=8))

        tid = self.create()

        self.assertEqual(self.emailed(), [(tid, 'created')])

    def test_sent_created_email_is_marked(self):
        from django.core import mail
        from .tasks import send_tracking_email_task
        Track.objects.create(tid='MARK000001', service='fbi_apostille', data={
            'name': 'ZZ TEST Peter', 'email': 'peter@example.com', 'service': 'fbi_apostille',
            'current_stage': 'document_received'})

        send_tracking_email_task('MARK000001', 'created')

        self.assertEqual(len(mail.outbox), 1)
        data = Track.objects.get(tid='MARK000001').data
        self.assertTrue(data['created_email_at'])
        self.assertEqual(data['email'], 'peter@example.com')
