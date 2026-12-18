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
        queue = patch('orders.tasks.send_tracking_email_task.delay')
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


class CreatedEmailStageTests(TestCase):
    """"Order Received" goes only to a record created as an order; a lead gets its TID silently (18.12: a caller
    logged as an FBI deal in Phone Call Received got "Order Received - FBI Apostille")."""

    def setUp(self):
        self.client = APIClient()
        settings.ZOHO_WEBHOOK_TOKEN = 'testtoken'
        for target in ('orders.tasks.send_tracking_email_task.delay', 'orders.zoho_sync.update_record_fields',
                       'orders.zoho_sync.get_record_by_id'):
            patcher = patch(target)
            setattr(self, target.rsplit('.', 1)[-1], patcher.start())
            self.addCleanup(patcher.stop)
        self.update_record_fields.return_value = True

    def create(self, stage, module='FBI_Background_Checks', service='fbi_apostille', email='caller@example.com'):
        field = {'FBI_Background_Checks': 'Stage', 'Apostille_Services': 'Status', 'Embassy_Legalization': 'Status',
                 'Translation_Services': 'Translation_Status'}[module]
        self.get_record_by_id.return_value = {'id': '6686316000000000001', field: stage}
        payload = {'name': 'ZZ TEST', 'email': email, 'service': service, 'zoho_module': module,
                   'record_id': '6686316000000000001'}
        resp = self.client.post(reverse('tracking_crm_create'), payload, format='json', HTTP_X_ZOHO_TOKEN='testtoken')
        self.assertEqual(resp.status_code, 201)
        return resp.data['tid']

    def update(self, tid, crm_stage_name):
        resp = self.client.post(reverse('tracking_crm_update'), {'tid': tid, 'crm_stage_name': crm_stage_name},
                                format='json', HTTP_X_ZOHO_TOKEN='testtoken')
        self.assertEqual(resp.status_code, 200)

    def emailed(self):
        return [call.args for call in self.delay.call_args_list]

    def test_lead_and_order_stages(self):
        from .created_email import is_lead_stage
        leads = ['Phone Call Received', 'Apostille Requests ( FROM PHONE CALLS)', 'Phone Call Apostille FROM FBI Pipeline',
                 'APOSTILE LEADS FROM GET QUOTE PIPELINE', 'EMBASSY LEADS FROM GET QUOTE PIPELINE',
                 'FBI LEADS FROM GET QUOTE PIPELINE', 'Initial Contact Made - SEND BY GMAIL',
                 'Email 1 DAY 1 AUTOMATED - BY CRM', 'Email 3 DAY 3 BY GMAIL -10% DISCOUNT OFFER',
                 'Send Email 1 (quote) IF No response', 'Call Follow Up', 'Final Follow Up Call and LOST the lead',
                 'Client Lost ❌ (silent or chose another provider)', 'Warm ( Responded Will Get Back )',
                 'Useless Leads ( Wrong Numbers, Blogers, etc)', 'FBI - Federal Apostille Requests',
                 'FROM APOSTILLE REQUEST', '', None, '-None-']
        orders = ['Order Received', 'Client placed the request', 'Client Placed Request', 'Pending Submission',
                  'In Progress ✅ (client agreed to proceed)', 'Order Submission Stage ( Automation Email)',
                  'State Department Submission with Drop-Off/Pick-Up Slip', 'ALL TRIPLE SEAL ORDERS',
                  'TRIPLE SEAL ORDERS FROM APOSTILLE', 'FROM FBI TRANSLATION REQUETS', 'Completed']
        self.assertEqual([s for s in leads if not is_lead_stage(s)], [])
        self.assertEqual([s for s in orders if is_lead_stage(s)], [])

    def test_a_phone_call_gets_a_tid_and_no_email(self):
        tid = self.create('Phone Call Received')

        self.assertEqual(self.emailed(), [])
        self.get_record_by_id.assert_called_once_with('Deals', '6686316000000000001', fields=['Stage'])
        self.update_record_fields.assert_called_once_with('Deals', '6686316000000000001', {'Tracking_ID': tid})
        self.assertEqual(Track.objects.get(tid=tid).data['created_email_held_stage'], 'Phone Call Received')

    def test_an_order_is_emailed(self):
        tid = self.create('Order Received')

        self.assertEqual(self.emailed(), [(tid, 'created')])
        self.assertTrue(Track.objects.get(tid=tid).data['created_email_queued_at'])

    def test_each_module_reads_its_own_stage_field(self):
        held = self.create('APOSTILE LEADS FROM GET QUOTE PIPELINE', module='Apostille_Services', service='apostille')
        apostille = self.create('Client placed the request', module='Apostille_Services', service='apostille',
                                email='order@example.com')
        embassy = self.create('EMBASSY LEADS FROM GET QUOTE PIPELINE', module='Embassy_Legalization', service='embassy')
        translation = self.create('Client Placed Request', module='Translation_Services', service='translation')

        self.assertEqual(self.emailed(), [(apostille, 'created'), (translation, 'created')])
        self.assertIn('created_email_held_stage', Track.objects.get(tid=held).data)
        self.assertIn('created_email_held_stage', Track.objects.get(tid=embassy).data)
        self.assertEqual(self.get_record_by_id.call_args_list[-1].kwargs, {'fields': ['Translation_Status']})

    def test_federal_apostille_deal_from_a_lead_is_not_emailed(self):
        self.create('FROM APOSTILLE REQUEST')
        self.create('FROM APOSTILLE REQUEST')

        self.assertEqual(self.emailed(), [])

    def test_empty_stage_is_a_lead(self):
        tid = self.create(None, module='Apostille_Services', service='apostille')

        self.assertEqual(self.emailed(), [])
        self.assertEqual(Track.objects.get(tid=tid).data['created_email_held_stage'], '-None-')

    def test_unreadable_stage_still_emails(self):
        from .zoho_errors import ZohoTransientError
        self.get_record_by_id.side_effect = ZohoTransientError('Zoho is down')
        payload = {'name': 'ZZ TEST', 'email': 'caller@example.com', 'service': 'fbi_apostille',
                   'zoho_module': 'FBI_Background_Checks', 'record_id': '6686316000000000001'}
        resp = self.client.post(reverse('tracking_crm_create'), payload, format='json', HTTP_X_ZOHO_TOKEN='testtoken')

        self.assertEqual(self.emailed(), [(resp.data['tid'], 'created')])

    def test_lead_that_becomes_an_order_gets_order_received_once(self):
        tid = self.create('Phone Call Received')

        self.update(tid, 'Order Received')
        self.update(tid, 'Order Received')

        self.assertEqual(self.emailed(), [(tid, 'created')])

    def test_lead_moved_past_the_first_stage_gets_only_the_stage_email(self):
        tid = self.create('FROM APOSTILLE REQUEST')

        self.update(tid, 'Initial Contact Made - SEND BY GMAIL')   # still a lead: nothing
        self.update(tid, 'Order Submission Stage ( Automation Email)')
        self.update(tid, 'Order Submission Stage ( Automation Email)')

        self.assertEqual(self.emailed(), [(tid, 'submitted')])

    def test_held_lead_that_becomes_an_order_after_an_emailed_order_is_not_emailed_twice(self):
        order = self.create('Order Received')
        lead = self.create('FROM APOSTILLE REQUEST')

        self.update(lead, 'Order Received')

        self.assertEqual(self.emailed(), [(order, 'created')])
        self.assertEqual(Track.objects.get(tid=lead).data['created_email_skipped_for'], order)
