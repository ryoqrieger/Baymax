"""Sprint 10: daily appointment reminders."""
import json
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from core.components import REMINDER_WINDOW_HOURS
from core.email_utils import EmailSendError
from core.reminders import local_now, public_base_url, send_due_reminders

NOW = datetime(2030, 3, 5, 6, 0)
SECRET = 'test-secret-0123456789'
BASE = 'https://ryo-baymax.vercel.app'


class FakeDb:
    """Stands in for the appointments table; applies the same filters as the real query."""

    def __init__(self, *rows):
        self.rows = {r['id']: dict(r) for r in rows}
        self.lose_claim = set()
        self.log = []

    def connect(self):
        owner = self
        conn = mock.MagicMock()
        conn.commit.side_effect = lambda: owner.log.append('commit')

        class Cursor:
            result = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=()):
                if sql.startswith('SELECT'):
                    after, until, limit = params
                    due = [r for r in owner.rows.values()
                           if r['status'] == 'accepted' and r['reminder_sent_at'] is None
                           and after < r['scheduled_at'] <= until and r['student_active'] and r['pro_active']]
                    self.result = sorted(due, key=lambda r: r['scheduled_at'])[:limit]
                    owner.select_sql = sql
                elif 'reminder_sent_at = NULL' in sql:
                    owner.release_sql = sql
                    owner.rows[params[0]]['reminder_sent_at'] = None
                    owner.log.append(f'release {params[0]}')
                else:
                    owner.claim_sql = sql
                    stamp, appointment_id = params
                    row = owner.rows[appointment_id]
                    ok = (row['status'] == 'accepted' and row['reminder_sent_at'] is None
                          and appointment_id not in owner.lose_claim)
                    if ok:
                        row['reminder_sent_at'] = stamp
                        owner.log.append(f'claim {appointment_id}')
                    self.result = {'id': appointment_id} if ok else None

            def fetchall(self):
                return [dict(r) for r in self.result]

            def fetchone(self):
                return self.result

        conn.cursor.side_effect = Cursor
        return mock.Mock(return_value=conn)


def appointment(appointment_id, hours=5, **changes):
    row = {'id': appointment_id, 'scheduled_at': NOW + timedelta(hours=hours), 'status': 'accepted',
           'reminder_sent_at': None, 'student_name': f'Student {appointment_id}',
           'student_email': f's{appointment_id}@example.edu', 'professional_name': 'Dr Nadia Islam',
           'student_active': True, 'pro_active': True}
    row.update(changes)
    return row


@override_settings(TIME_ZONE='Asia/Dhaka')
class Base(SimpleTestCase):
    def use(self, *rows):
        self.db = FakeDb(*rows)
        patcher = mock.patch('core.reminders.connect_db', self.db.connect())
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_job(self, **kwargs):
        return send_due_reminders(BASE, now=NOW, **kwargs)


class SendingTests(Base):
    def test_one_email_to_the_student_with_only_who_and_when(self):
        self.use(appointment(1))
        self.assertEqual(self.run_job(), {'sent': 1, 'failed': 0, 'left': 0})
        message, = mail.outbox
        self.assertEqual(message.to, ['s1@example.edu'])
        self.assertEqual(message.subject, 'Reminder: your Baymax appointment')
        for text in ('Hi Student 1', 'Dr Nadia Islam', '11:00 AM (Asia/Dhaka time)', BASE + '/student/help/'):
            self.assertIn(text, message.body)
        lowered = message.body.lower()
        for word in ('critical', 'challenged', 'result', 'status', 'phq', 'gad', 'score'):
            self.assertNotIn(word, lowered)

    def test_running_twice_sends_once(self):
        self.use(appointment(1))
        self.run_job()
        self.assertEqual(self.run_job()['sent'], 0)
        self.assertEqual(len(mail.outbox), 1)

    def test_only_accepted_future_appointments_inside_the_window_with_active_people(self):
        self.use(appointment(1, hours=REMINDER_WINDOW_HOURS), appointment(2, hours=REMINDER_WINDOW_HOURS + 1),
                 appointment(3, hours=-1), appointment(4, hours=0), appointment(5, status='pending'),
                 appointment(6, status='completed'), appointment(7, status='declined'),
                 appointment(8, student_active=False), appointment(9, pro_active=False),
                 appointment(10, reminder_sent_at=NOW))
        self.run_job()
        self.assertEqual([m.to[0] for m in mail.outbox], ['s1@example.edu'])

    def test_the_real_query_has_every_filter(self):
        self.use()
        self.run_job()
        for piece in ("a.status = 'accepted'", 'a.reminder_sent_at IS NULL', 'a.scheduled_at > %s',
                      'a.scheduled_at <= %s', 's.is_active', 'p.is_active'):
            self.assertIn(piece, self.db.select_sql)

    def test_the_claim_and_release_queries_are_exact(self):
        self.use(appointment(1))
        with mock.patch('core.reminders.send_appointment_reminder_email', side_effect=EmailSendError('smtp')), \
                self.assertLogs('core.reminders', 'ERROR'):
            self.run_job()
        self.assertEqual(self.db.claim_sql,
                         "UPDATE appointments SET reminder_sent_at = %s "
                         "WHERE id = %s AND status = 'accepted' AND reminder_sent_at IS NULL RETURNING id")
        self.assertEqual(self.db.release_sql, 'UPDATE appointments SET reminder_sent_at = NULL WHERE id = %s')

    def test_the_claim_is_saved_before_the_email_leaves(self):
        self.use(appointment(1))
        with mock.patch('core.reminders.send_appointment_reminder_email',
                        side_effect=lambda *a: self.db.log.append('email')):
            self.run_job()
        self.assertEqual(self.db.log, ['commit', 'claim 1', 'commit', 'email'])

    def test_a_claim_taken_by_another_run_sends_nothing(self):
        self.use(appointment(1))
        self.db.lose_claim.add(1)
        self.assertEqual(self.run_job()['sent'], 0)
        self.assertEqual(mail.outbox, [])

    def test_a_failed_email_is_released_for_the_next_run_and_others_still_go(self):
        self.use(appointment(1, hours=2), appointment(2, hours=3))
        with mock.patch('core.reminders.send_appointment_reminder_email',
                        side_effect=[EmailSendError('smtp'), None]), self.assertLogs('core.reminders', 'ERROR') as logs:
            counts = self.run_job()
        self.assertEqual((counts['sent'], counts['failed']), (1, 1))
        self.assertIsNone(self.db.rows[1]['reminder_sent_at'])
        self.assertIsNotNone(self.db.rows[2]['reminder_sent_at'])
        self.assertNotIn('example.edu', ' '.join(logs.output))
        self.assertEqual(self.run_job()['sent'], 1)

    def test_the_time_budget_leaves_the_rest_unclaimed(self):
        self.use(appointment(1, hours=2), appointment(2, hours=3))
        self.assertEqual(self.run_job(time_budget=0), {'sent': 0, 'failed': 0, 'left': 2})
        self.assertIsNone(self.db.rows[1]['reminder_sent_at'])

    def test_now_is_local_dhaka_time(self):
        utc_now = datetime.utcnow()
        self.assertAlmostEqual((local_now() - utc_now).total_seconds(), 6 * 3600, delta=60)


@override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False, CRON_SECRET=SECRET,
                   SITE_DOMAIN='ryo-baymax.vercel.app')
class EndpointTests(SimpleTestCase):
    def get(self, header=None, method='get'):
        extra = {'HTTP_AUTHORIZATION': header} if header is not None else {}
        return getattr(self.client, method)('/cron/reminders/', secure=True, **extra)

    def setUp(self):
        patcher = mock.patch('core.views.cron.send_due_reminders', return_value={'sent': 2, 'failed': 0, 'left': 0})
        self.job = patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_right_secret_runs_the_job_and_returns_counts_only(self):
        response = self.get(f'Bearer {SECRET}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'sent': 2, 'failed': 0, 'left': 0})
        self.assertEqual(self.job.call_args.args, (BASE,))
        self.assertIn('no-store', response['Cache-Control'])

    def test_wrong_or_missing_secret_is_refused(self):
        for header in (None, '', 'Bearer wrong', SECRET, f'bearer {SECRET}', f'Bearer {SECRET}x', 'Bearer é'):
            self.assertEqual(self.get(header).status_code, 401, header)
        self.job.assert_not_called()

    def test_with_no_or_a_short_secret_configured_nothing_runs(self):
        for secret in ('', 'short'):
            with override_settings(CRON_SECRET=secret):
                self.assertEqual(self.get(f'Bearer {secret}').status_code, 401)
        self.job.assert_not_called()

    def test_only_get_is_allowed(self):
        self.assertEqual(self.get(f'Bearer {SECRET}', method='post').status_code, 405)
        self.job.assert_not_called()

    def test_a_run_where_everything_failed_is_reported_as_an_error(self):
        self.job.return_value = {'sent': 0, 'failed': 3, 'left': 0}
        self.assertEqual(self.get(f'Bearer {SECRET}').status_code, 500)


class SettingsAndCommandTests(SimpleTestCase):
    def test_the_schedule_points_at_a_real_page_once_a_day(self):
        config = json.loads((Path(settings.BASE_DIR) / 'vercel.json').read_text(encoding='utf-8'))
        self.assertEqual(config['crons'], [{'path': '/cron/reminders/', 'schedule': '0 0 * * *'}])

    def test_the_schema_has_the_new_column(self):
        schema = (Path(settings.BASE_DIR).parent / 'schema' / 'schema.sql').read_text(encoding='utf-8')
        self.assertIn('reminder_sent_at TIMESTAMP', schema)

    def test_the_app_starts_without_the_optional_variables(self):
        source = (Path(settings.BASE_DIR) / 'config' / 'settings.py').read_text(encoding='utf-8')
        for name in ('CRON_SECRET', 'SITE_DOMAIN', 'VERCEL_URL'):
            self.assertIn(f"_get_optional('{name}')", source)

    @override_settings(SITE_DOMAIN='', VERCEL_PRODUCTION_DOMAIN='x.vercel.app')
    def test_links_fall_back_to_the_address_vercel_provides(self):
        self.assertEqual(public_base_url(), 'https://x.vercel.app')

    @override_settings(SITE_DOMAIN='', VERCEL_PRODUCTION_DOMAIN='')
    def test_the_command_refuses_to_send_broken_links(self):
        with self.assertRaises(CommandError):
            call_command('send_reminders')

    @override_settings(SITE_DOMAIN='ryo-baymax.vercel.app')
    def test_the_command_runs_the_job(self):
        out = StringIO()
        with mock.patch('core.management.commands.send_reminders.send_due_reminders',
                        return_value={'sent': 1, 'failed': 0, 'left': 0}) as job:
            call_command('send_reminders', stdout=out)
        job.assert_called_once_with(BASE)
        self.assertIn('Sent 1', out.getvalue())