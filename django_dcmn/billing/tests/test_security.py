"""Login age, login limit, cookies (DESIGN §1.12)."""

import base64
import time
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import authenticate
from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.signals import user_logged_in
from django.core.cache import cache, caches
from django.test import Client, override_settings
from redis.exceptions import TimeoutError as RedisTimeout

from billing import security
from billing.tests.support import BillingTestCase, make_user
from django_dcmn import settings as base

LOGIN, API = '/admin/login/', '/api/reviews/feedback/'
PASSWORD = 'test-only-password'


class FreshLoginTests(BillingTestCase):
    def fresh(self, stamp, user=None):
        session = {} if stamp is None else {security.AUTH_AT: stamp}
        return security.login_is_fresh(SimpleNamespace(session=session, user=user or make_user()))

    def test_twelve_hours(self):
        now = time.time()
        for stamp, fresh in ((int(now), True), (int(now) - 12 * 3600 + 5, True), (int(now) - 12 * 3600 - 5, False),
                             (None, False), ('today', False), (int(now) + 3600, False)):
            self.assertEqual(self.fresh(stamp), fresh, stamp)
        self.assertFalse(self.fresh(int(now), AnonymousUser()))

    def test_each_login_stamps_the_session(self):
        self.client.force_login(make_user())
        self.assertAlmostEqual(self.client.session[security.AUTH_AT], time.time(), delta=5)

    def test_a_login_without_a_session_is_no_error(self):
        user_logged_in.send(sender=None, request=None, user=make_user())


class StaleLoginFormTests(BillingTestCase):
    """A double click on Create Invoice opens two login windows; the first login makes the form of the second stale."""

    PAGE = '/billing/panel/?module=Apostille_Services&id=1'

    def setUp(self):
        super().setUp()
        self.browser = Client(enforce_csrf_checks=True)

    def send(self, token, user, page=PAGE):
        return self.browser.post(f'{LOGIN}?{urlencode({"next": page})}', {
            'username': user.username, 'password': PASSWORD, 'next': page, 'csrfmiddlewaretoken': token})

    def token(self) -> str:
        return str(self.browser.get(LOGIN).context['csrf_token'])

    def test_the_second_window_goes_on_to_the_page(self):
        user, first, second = make_user('owner'), self.token(), self.token()
        for token in (first, second):
            answer = self.send(token, user)
            self.assertEqual((answer.status_code, answer.headers.get('Location')), (302, self.PAGE))

    def test_everything_else_is_still_refused(self):
        user, token = make_user('owner'), self.token()
        self.assertEqual(self.send('x' * 64, user).status_code, 403)                    # nobody is signed in
        self.assertEqual(self.send(token, user).status_code, 302)
        for page in ('https://evil.example/', '//evil.example/', ''):
            self.assertEqual(self.send(token, user, page).status_code, 403, page)
        self.assertEqual(self.browser.post('/admin/logout/', {}).status_code, 403)      # not the login form


class LoginLimitTests(BillingTestCase):
    """10 failures per user name and address, 50 per user name and 50 per address, in 10 minutes."""

    def attempt(self, name, password, ip='192.0.2.1'):
        return self.client.post(LOGIN, {'username': name, 'password': password}, headers={'x-forwarded-for': ip})

    def basic(self, name, password, ip='192.0.2.1'):
        """HTTP Basic on a public API view; DRF accepts it there."""
        token = base64.b64encode(f'{name}:{password}'.encode()).decode()
        return Client().post(API, {}, headers={'authorization': f'Basic {token}', 'x-forwarded-for': ip})

    def test_installed(self):
        self.assertIs(admin.site.login_form, security.LimitedLoginForm)
        self.assertContains(self.client.get(LOGIN), 'DC Mobile Notary')
        self.assertEqual(settings.AUTHENTICATION_BACKENDS, [
            'billing.security.LoginLimitBackend', 'django.contrib.auth.backends.ModelBackend'])

    def test_per_user_name_and_address(self):
        user = make_user()
        for number in range(10):
            response = self.attempt(user.username.upper() if number % 2 else user.username, 'wrong')
            self.assertNotContains(response, 'Too many failed logins')
        response = self.attempt(user.username, PASSWORD)
        self.assertContains(response, 'Too many failed logins')
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(self.attempt(make_user().username, PASSWORD).status_code, 302)   # a colleague in the office

    def forged(self, name, number, real='203.0.113.50'):
        """What scripts/check_client_ip.py (repo root) sends: another forged X-Forwarded-For each time."""
        return self.client.post(LOGIN, {'username': name, 'password': 'wrong'},
                                headers={'x-real-ip': real, 'x-forwarded-for': f'198.51.100.{number}'})

    def test_a_forged_forwarded_for_does_not_reset_the_limit(self):
        """Railway's X-Real-IP is the caller's; X-Forwarded-For is what the caller sent (BUILD-STATUS §12)."""
        for number in range(10):
            self.assertNotContains(self.forged('zz-ipcheck-nobody', number), 'Too many failed logins')
        self.assertContains(self.forged('zz-ipcheck-nobody', 10), 'Too many failed logins')
        self.assertNotContains(self.forged('zz-ipcheck-nobody', 11, real='203.0.113.51'), 'Too many failed logins')

    @override_settings(QUOTES_CLIENT_IP_HEADER='x-forwarded-for')
    def test_the_old_rule_lets_a_forged_forwarded_for_reset_it(self):
        """The hole the default closes, and what the check script reports as FAIL."""
        for number in range(11):
            self.assertNotContains(self.forged('zz-ipcheck-nobody', number), 'Too many failed logins')

    def test_nobody_locks_a_named_login_from_another_address(self):
        user = make_user()
        for _ in range(200):   # what is refused is not counted
            self.attempt(user.username, 'wrong')
        self.assertEqual(self.attempt(user.username, PASSWORD, ip='192.0.2.2').status_code, 302)

    def test_basic_is_the_same_limit(self):
        user = make_user()
        self.assertEqual(self.basic(user.username, PASSWORD).status_code, 400)   # the password is right
        answers = {self.basic(user.username, 'wrong').status_code for _ in range(10)}
        self.assertEqual(len(answers), 1)
        self.assertIn(self.basic(user.username, PASSWORD).status_code, answers)
        self.assertContains(self.attempt(user.username, PASSWORD), 'Too many failed logins')
        self.assertEqual(self.basic(user.username, PASSWORD, ip='192.0.2.2').status_code, 400)

    def test_failures_of_the_form_count_for_basic(self):
        user = make_user()
        for _ in range(10):
            self.attempt(user.username, 'wrong')
        self.assertIn(self.basic(user.username, PASSWORD).status_code, (401, 403))

    def test_per_user_name_from_many_addresses(self):
        user = make_user()
        for number in range(50):
            self.attempt(user.username, 'wrong', ip=f'192.0.2.{number}')
        self.assertContains(self.attempt(user.username, PASSWORD, ip='192.0.2.200'), 'Too many failed logins')

    def test_per_address(self):
        user = make_user()
        for number in range(50):
            self.assertNotContains(self.attempt(f'nobody{number}', 'wrong'), 'Too many failed logins')
        self.assertContains(self.attempt(user.username, PASSWORD), 'Too many failed logins')
        self.assertEqual(self.attempt(user.username, PASSWORD, ip='192.0.2.2').status_code, 302)

    def test_nine_failures_do_not_lock(self):
        user = make_user()
        for _ in range(9):
            self.attempt(user.username, 'wrong')
        self.assertEqual(self.attempt(user.username, PASSWORD).status_code, 302)

    def test_keys_hold_no_name_and_no_ip(self):
        self.attempt('person@example.com', 'wrong', ip='192.0.2.9')
        keys = [key for key in cache._cache if 'billing:login' in key]
        self.assertEqual(len(keys), 3)
        self.assertFalse([key for key in keys if 'person' in key or '192.0.2.9' in key])

    def test_login_works_without_a_cache(self):
        user = make_user()
        with patch.object(security, 'cache') as broken:
            broken.get.side_effect = broken.add.side_effect = ConnectionError
            with self.assertLogs('billing.security', 'WARNING'):
                self.attempt(user.username, 'wrong')
                self.assertEqual(self.attempt(user.username, PASSWORD).status_code, 302)

    def test_a_cache_that_does_not_answer(self):
        """The login limit has its own cache alias with short timeouts, and a timeout lets the login through."""
        location = urlsplit(base.CACHES['login']['LOCATION'])
        self.assertEqual({name: parse_qs(location.query).get(name) for name in (
            'socket_timeout', 'socket_connect_timeout')}, {'socket_timeout': ['2'], 'socket_connect_timeout': ['2']})
        self.assertIs(security.cache._connections, caches)
        self.assertEqual(security.cache._alias, 'login')
        user = make_user()
        with patch.object(security, 'cache') as hanging:
            hanging.get.side_effect = hanging.add.side_effect = RedisTimeout
            with self.assertLogs('billing.security', 'ERROR'):
                self.assertEqual(self.attempt(user.username, PASSWORD).status_code, 302)

    def test_a_signed_in_session_goes_on(self):
        """The backend that limits is not the one that loads users."""
        user = make_user('owner')
        self.client.force_login(user)
        self.assertEqual(self.client.get('/admin/').status_code, 200)
        self.assertIsNotNone(authenticate(username=user.username, password=PASSWORD))   # without a request
        for number in range(60):
            authenticate(username=user.username, password=f'wrong{number}')
        self.assertIsNone(authenticate(username=user.username, password=PASSWORD))
