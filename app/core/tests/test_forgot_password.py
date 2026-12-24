"""Sprint 10: forgot password (request page, emailed link, reset page)."""
from unittest import mock

from django.contrib.auth.hashers import check_password, make_password
from django.core import mail
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from core.components import PASSWORD_LINK_SALT, PASSWORD_RESET_SALT, ROLE_LOGIN
from core.email_utils import EmailSendError
from core.utils import make_password_link_token, read_password_link_token
from core.views.auth import _rate_limit_key

OLD_HASH = make_password('Old-password-1!')


class FakeUsers:
    """A tiny in-memory users table behind core.views.auth.connect_db()."""

    def __init__(self, *users):
        self.users = {u['id']: dict(u) for u in users}
        self.updates = 0

    def connect(self):
        owner = self
        conn = mock.MagicMock()

        class Cursor:
            def __init__(self):
                self.result = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=()):
                if sql.startswith('SELECT') and 'LOWER(email)' in sql:
                    rows = [u for u in owner.users.values() if u['email'].lower() == params[0].lower()
                            and (len(params) < 2 or u['role'] == params[1])]
                    self.result = rows[:1]
                elif sql.startswith('SELECT') and 'WHERE id = %s' in sql:
                    self.result = [owner.users[params[0]]] if params[0] in owner.users else []
                elif sql.startswith('UPDATE users SET password'):
                    new, uid, old = params
                    user = owner.users.get(uid)
                    if user and user['password'] == old:
                        user['password'] = new
                        owner.updates += 1
                        self.result = [{'id': uid}]
                    else:
                        self.result = []
                else:
                    raise AssertionError(f'unexpected SQL: {sql}')

            def fetchone(self):
                return dict(self.result[0]) if self.result else None

        conn.cursor.side_effect = Cursor
        return mock.Mock(return_value=conn)


def user(uid, role='student', email=None, active=True, password=OLD_HASH):
    return {'id': uid, 'role': role, 'full_name': f'Person {uid}', 'email': email or f'p{uid}@example.com',
            'password': password, 'is_active': active}


@override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        sleeper = mock.patch('core.views.auth.time.sleep')    # the timing floor is tested on its own
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def use(self, *users):
        self.db = FakeUsers(*users)
        patcher = mock.patch('core.views.auth.connect_db', self.db.connect())
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, email):
        return self.client.post('/account/forgot-password/', {'email': email}, secure=True)

    def reset_link(self, uid=1):
        token = make_password_link_token(uid, self.db.users[uid]['password'], PASSWORD_RESET_SALT)
        return f'/account/reset-password/{token}/'


class TokenTests(SimpleTestCase):
    def test_a_set_link_does_not_work_as_a_reset_link_and_the_other_way_round(self):
        set_token = make_password_link_token(1, 'x')
        reset_token = make_password_link_token(1, 'x', PASSWORD_RESET_SALT)
        self.assertIsNotNone(read_password_link_token(set_token))
        self.assertIsNone(read_password_link_token(set_token, PASSWORD_RESET_SALT, 3600))
        self.assertIsNone(read_password_link_token(reset_token))
        self.assertEqual(read_password_link_token(reset_token, PASSWORD_RESET_SALT, 3600)[0], 1)

    def test_login_failures_and_forgot_requests_are_counted_apart(self):
        self.assertEqual(_rate_limit_key('A@x.com'), 'rate_limit:a@x.com')        # sign-in key is unchanged
        self.assertEqual(_rate_limit_key('A@x.com', 'forgot'), 'forgot:a@x.com')


class RequestPageTests(Base):
    def test_the_page_opens_without_signing_in(self):
        r = self.client.get('/account/forgot-password/', secure=True)
        self.assertContains(r, 'Send reset link')

    def test_a_known_email_gets_one_email_with_a_working_link(self):
        self.use(user(1))
        r = self.ask('P1@Example.com')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['p1@example.com'])
        self.assertIn('/account/reset-password/', message.body)
        link = [w for w in message.body.split() if '/account/reset-password/' in w][0]
        path = '/' + link.split('/', 3)[3]
        self.assertEqual(self.client.get(path, secure=True).status_code, 200)

    def test_the_email_says_nothing_about_results_or_status(self):
        self.use(user(1))
        self.ask('p1@example.com')
        body = (mail.outbox[0].subject + mail.outbox[0].body).lower()
        for word in ('critical', 'challenged', 'result', 'phq', 'gad', 'appointment', 'status'):
            self.assertNotIn(word, body)

    def test_known_unknown_and_deactivated_get_the_same_answer(self):
        self.use(user(1), user(2, active=False))
        known, unknown, off = self.ask('p1@example.com'), self.ask('nobody@example.com'), self.ask('p2@example.com')
        self.assertEqual({known.status_code, unknown.status_code, off.status_code}, {200})
        self.assertEqual(known.content, unknown.content)
        self.assertEqual(known.content, off.content)
        self.assertEqual(len(mail.outbox), 1)                 # only the active, known account

    def test_every_role_can_ask(self):
        self.use(*[user(i, role) for i, role in enumerate(('student', 'professional', 'authority', 'admin_it'), 1)])
        for i in range(1, 5):
            self.ask(f'p{i}@example.com')
        self.assertEqual(len(mail.outbox), 4)

    def test_the_fourth_request_in_an_hour_sends_nothing_but_looks_the_same(self):
        self.use(user(1))
        answers = [self.ask('p1@example.com') for _ in range(4)]
        self.assertEqual(len(mail.outbox), 3)
        self.assertEqual(len({a.content for a in answers}), 1)

    def test_unknown_emails_count_toward_the_limit_too(self):
        self.use(user(1))
        for _ in range(3):
            self.ask('nobody@example.com')
        self.assertEqual(cache.get('forgot:nobody@example.com'), 3)

    def test_failed_sign_ins_do_not_use_up_forgot_requests(self):
        self.use(user(1))
        cache.set('rate_limit:p1@example.com', 5, 900)       # locked out of sign-in
        self.ask('p1@example.com')
        self.assertEqual(len(mail.outbox), 1)

    def test_a_bad_email_shape_is_rejected_and_not_counted(self):
        self.use(user(1))
        r = self.ask('not-an-email')
        self.assertContains(r, 'valid email address')
        self.assertNotContains(r, 'we sent a reset link')
        self.assertIsNone(cache.get('forgot:not-an-email'))
        self.assertEqual(len(mail.outbox), 0)

    def test_a_mail_failure_looks_like_success(self):
        self.use(user(1))
        with mock.patch('core.views.auth.send_password_reset_email', side_effect=EmailSendError('smtp down')):
            r = self.ask('p1@example.com')
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'we sent a reset link')
        self.assertNotContains(r, 'smtp')

    def test_every_answer_waits_for_the_timing_floor(self):
        self.use(user(1))
        for email in ('p1@example.com', 'nobody@example.com'):
            self.sleep.reset_mock()
            with mock.patch('core.views.auth.FORGOT_MIN_SECONDS', 2.0):
                self.ask(email)
            self.sleep.assert_called_once()
            self.assertGreater(self.sleep.call_args[0][0], 1.0)

    def test_every_sign_in_page_links_to_it(self):
        for name in ROLE_LOGIN.values():
            r = self.client.get(reverse(name), secure=True)
            self.assertContains(r, '/account/forgot-password/', msg_prefix=name)


class ResetPageTests(Base):
    PASSWORD = 'Brand-new-pass-77!'

    def post(self, link, new=PASSWORD, confirm=None):
        return self.client.post(link, {'new_password': new, 'confirm_password': new if confirm is None else confirm},
                                secure=True)

    def test_a_good_link_shows_the_form_and_sets_the_password(self):
        self.use(user(1))
        link = self.reset_link()
        self.assertContains(self.client.get(link, secure=True), 'Reset your password')
        r = self.post(link)
        self.assertEqual(r.status_code, 302)
        self.assertTrue(check_password(self.PASSWORD, self.db.users[1]['password']))

    def test_each_role_lands_on_its_own_sign_in_page(self):
        for i, role in enumerate(('student', 'professional', 'authority', 'admin_it'), 1):
            self.use(user(i, role))
            r = self.post(self.reset_link(i))
            self.assertEqual(r.status_code, 302)
            self.assertEqual(r['Location'], reverse(ROLE_LOGIN[role]))

    def test_the_link_works_only_once(self):
        self.use(user(1))
        link = self.reset_link()
        self.assertEqual(self.post(link).status_code, 302)
        self.assertEqual(self.client.get(link, secure=True).status_code, 410)
        self.assertEqual(self.post(link, 'Another-pass-88!').status_code, 410)
        self.assertEqual(self.db.updates, 1)

    def test_an_old_link_stops_working_when_a_newer_reset_happened(self):
        self.use(user(1))
        old_link = self.reset_link()
        self.post(self.reset_link())                         # a second link used first
        self.assertEqual(self.client.get(old_link, secure=True).status_code, 410)

    def test_an_expired_link_is_refused(self):
        self.use(user(1))
        link = self.reset_link()
        with mock.patch('core.views.auth.PASSWORD_RESET_TTL_SECONDS', -1):
            r = self.client.get(link, secure=True)
        self.assertEqual(r.status_code, 410)
        self.assertContains(r, 'Get a new link', status_code=410)

    def test_the_link_lasts_one_hour(self):
        from core.components import PASSWORD_RESET_TTL_SECONDS
        self.assertEqual(PASSWORD_RESET_TTL_SECONDS, 3600)

    def test_a_deactivated_account_cannot_reset(self):
        self.use(user(1, active=False))
        self.assertEqual(self.client.get(self.reset_link(), secure=True).status_code, 410)

    def test_garbage_and_mixed_up_links_are_refused(self):
        self.use(user(1))
        self.assertEqual(self.client.get('/account/reset-password/garbage/', secure=True).status_code, 410)
        set_token = make_password_link_token(1, OLD_HASH, PASSWORD_LINK_SALT)
        self.assertEqual(self.client.get(f'/account/reset-password/{set_token}/', secure=True).status_code, 410)
        reset_token = make_password_link_token(1, OLD_HASH, PASSWORD_RESET_SALT)
        self.assertEqual(self.client.get(f'/account/set-password/{reset_token}/', secure=True).status_code, 410)

    def test_mismatched_and_weak_passwords_change_nothing(self):
        self.use(user(1))
        link = self.reset_link()
        self.assertContains(self.post(link, self.PASSWORD, 'different'), 'do not match')
        self.assertContains(self.post(link, '12345678'), 'This password')
        self.assertEqual(self.db.updates, 0)

    def test_resetting_clears_a_sign_in_lockout(self):
        self.use(user(1))
        cache.set('rate_limit:p1@example.com', 5, 900)
        self.post(self.reset_link())
        self.assertIsNone(cache.get('rate_limit:p1@example.com'))

    def test_an_account_made_with_google_can_reset_to_get_a_password(self):
        self.use(user(1, password=make_password(None)))        # unusable password, as Google sign-up stores
        self.assertEqual(self.post(self.reset_link()).status_code, 302)
        self.assertTrue(check_password(self.PASSWORD, self.db.users[1]['password']))

    def test_the_admin_set_password_page_still_works(self):
        self.use(user(1))
        token = make_password_link_token(1, OLD_HASH, PASSWORD_LINK_SALT)
        r = self.client.get(f'/account/set-password/{token}/', secure=True)
        self.assertContains(r, 'Set your password')
        self.assertEqual(self.post(f'/account/set-password/{token}/').status_code, 302)