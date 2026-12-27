"""Sprint 10: emails to students when a request is accepted or declined, and the calendar file."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from unittest import mock

from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings

from core.components import APPOINTMENT_SLOT_MINUTES, EMERGENCY_NUMBER
from core.email_utils import EmailSendError
from core.utils import format_appointment_time, make_appointment_ics

# A time a month from now at 10:00, as the professional's date picker posts it (the view rejects dates over a year away).
WHEN = (datetime.now() + timedelta(days=30)).replace(hour=10, minute=0, second=0, microsecond=0)
FUTURE = WHEN.strftime('%Y-%m-%dT%H:%M')
WHEN_UTC = WHEN.replace(tzinfo=ZoneInfo('Asia/Dhaka')).astimezone(timezone.utc)
# (the calendar property STATUS:CONFIRMED is part of the file format, so the word "status" is not listed here)
HEALTH_WORDS = ('critical', 'challenged', 'stable', 'result', 'phq', 'gad', 'pss', 'score', 'self-harm', 'final')


def unfold(text):
    return text.replace('\r\n ', '').split('\r\n')


class IcsTests(SimpleTestCase):
    def make(self, name='Dr Nadia Islam', when=datetime(2030, 3, 5, 10, 0), appointment_id=7):
        return make_appointment_ics(appointment_id, when, name, APPOINTMENT_SLOT_MINUTES,
                                    now=datetime(2030, 3, 1, 8, 30, tzinfo=timezone.utc))

    def fields(self, text):
        return dict(line.split(':', 1) for line in unfold(text) if ':' in line)

    def test_it_is_a_well_formed_calendar_with_crlf_lines(self):
        text = self.make()
        self.assertTrue(text.startswith('BEGIN:VCALENDAR\r\n'))
        self.assertTrue(text.endswith('END:VCALENDAR\r\n'))
        self.assertNotIn('\n', text.replace('\r\n', ''))
        for needed in ('VERSION:2.0', 'BEGIN:VEVENT', 'END:VEVENT', 'METHOD:PUBLISH', 'STATUS:CONFIRMED'):
            self.assertIn(needed, text)

    @override_settings(TIME_ZONE='Asia/Dhaka')
    def test_a_local_dhaka_time_becomes_the_right_utc_time(self):
        f = self.fields(self.make(when=datetime(2030, 3, 5, 10, 0)))
        self.assertEqual(f['DTSTART'], '20300305T040000Z')          # Dhaka is UTC+6
        self.assertEqual(f['DTEND'], '20300305T050000Z')            # 60-minute slot
        self.assertEqual(f['DTSTAMP'], '20300301T083000Z')

    @override_settings(TIME_ZONE='Asia/Dhaka')
    def test_a_time_just_after_midnight_rolls_back_a_day_in_utc(self):
        f = self.fields(self.make(when=datetime(2030, 3, 5, 2, 30)))
        self.assertEqual(f['DTSTART'], '20300304T203000Z')

    @override_settings(SITE_DOMAIN='ryo-baymax.vercel.app')
    def test_the_uid_is_stable_per_appointment(self):
        self.assertEqual(self.fields(self.make())['UID'], 'baymax-appointment-7@ryo-baymax.vercel.app')
        self.assertEqual(self.fields(self.make())['UID'], self.fields(self.make())['UID'])
        self.assertNotEqual(self.fields(self.make(appointment_id=8))['UID'], self.fields(self.make())['UID'])

    @override_settings(SITE_DOMAIN='')
    def test_it_still_works_when_no_site_domain_is_set(self):
        self.assertIn('@baymax.local', self.make())

    def test_commas_semicolons_and_backslashes_in_a_name_are_escaped(self):
        text = self.make(name='Dr. Rahman, Anika; MD \\ PhD')
        self.assertIn('SUMMARY:Baymax appointment with Dr. Rahman\\, Anika\\; MD \\\\ PhD', text)

    def test_a_name_cannot_inject_new_calendar_lines(self):
        text = self.make(name='Dr X\r\nATTENDEE:mailto:evil@example.com')
        self.assertNotIn('\r\nATTENDEE', text)
        self.assertEqual(sum(1 for line in unfold(text) if line.startswith('ATTENDEE')), 0)

    def test_long_lines_are_folded_to_75_bytes_without_splitting_a_character(self):
        text = self.make(name='ডাঃ ' + 'আনিকা রহমান ' * 12)
        for raw in text.split('\r\n'):
            self.assertLessEqual(len(raw.encode('utf-8')), 75)
        rebuilt = '\r\n'.join(unfold(text)).encode('utf-8').decode('utf-8')      # still valid UTF-8
        self.assertIn('আনিকা রহমান', rebuilt)

    def test_nothing_about_health_is_in_the_file(self):
        text = self.make().lower()
        for word in HEALTH_WORDS:
            self.assertNotIn(word, text)

    @override_settings(TIME_ZONE='Asia/Dhaka')
    def test_the_time_text_names_the_time_zone(self):
        self.assertEqual(format_appointment_time(datetime(2030, 3, 5, 10, 0)),
                         'Tuesday 05 March 2030, 10:00 AM (Asia/Dhaka time)')


# ── Views, with a stand-in database ─────────────────────────────────────────

class FakeAppointmentDb:
    """Answers the handful of queries the accept/decline/release views run."""

    def __init__(self, status='pending', accept_clash=False, owner_id=5, in_session=False, withdrawn=0):
        self.in_session = in_session
        self.withdrawn = withdrawn
        self.status = status
        self.accept_clash = accept_clash
        self.owner_id = owner_id
        self.commits = 0
        self.events = []

    def connect(self):
        owner = self
        conn = mock.MagicMock()

        def commit():
            owner.commits += 1
            owner.events.append('commit')
        conn.commit.side_effect = commit

        class Cursor:
            result = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=()):
                if 'SELECT is_active FROM users' in sql:
                    self.result = {'is_active': True}
                elif 'SELECT a.id, a.status' in sql:
                    self.result = None if params[1] != owner.owner_id else {
                        'id': params[0], 'status': owner.status, 'is_new': False, 'created_at': None,
                        'scheduled_at': None, 'student_id': 40, 'student_name': 'Anika Rahman',
                        'student_email': 'anika@student.example.edu', 'department': 'CSE', 'student_code': 'S-1'}
                elif 'pg_advisory_xact_lock' in sql:
                    self.result = None
                elif "a.status = 'accepted' AND u.is_active" in sql:
                    self.result = {'id': 3, 'professional_name': 'Dr Other'} if owner.in_session else None
                elif sql.startswith("UPDATE appointments SET status = 'cancelled'"):
                    self.result = [{'id': 20 + i} for i in range(owner.withdrawn)]
                elif sql.startswith('DELETE FROM availability_slots'):
                    self.result = None
                elif sql.startswith('UPDATE appointments SET status = \'accepted\''):
                    ok = owner.status == 'pending' and not owner.accept_clash
                    self.result = {'id': params[1]} if ok else None
                elif sql.startswith('UPDATE appointments SET status = %s'):
                    to_status, appointment_id, _, from_status = params
                    ok = owner.status == from_status
                    self.result = {'id': appointment_id} if ok else None
                else:
                    raise AssertionError(f'unexpected SQL: {sql}')

            def fetchone(self):
                return self.result

            def fetchall(self):
                return self.result

        conn.cursor.side_effect = Cursor
        return mock.Mock(return_value=conn)


@override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False, TIME_ZONE='Asia/Dhaka')
class ViewBase(TestCase):
    def setUp(self):
        session = self.client.session
        session.update({'user_id': 5, 'role': 'professional', 'user_name': 'Dr Nadia Islam',
                        'email': 'nadia@baymax.edu'})
        session.save()

    def use(self, **kwargs):
        self.db = FakeAppointmentDb(**kwargs)
        connect = self.db.connect()
        for target in ('core.views.professional.connect_db', 'core.views.auth.connect_db'):
            patcher = mock.patch(target, connect)
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, action, **data):
        return self.client.post(f'/professional/appointments/9/{action}/', data, secure=True, follow=False)

    def stored_messages(self, response):
        from django.contrib.messages import get_messages
        return [(m.level_tag, str(m)) for m in get_messages(response.wsgi_request)]


class AcceptEmailTests(ViewBase):
    def test_accepting_emails_the_student_with_a_calendar_file(self):
        self.use()
        r = self.post('accept', scheduled_at=FUTURE)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['anika@student.example.edu'])
        self.assertEqual(message.cc + message.bcc, [])
        self.assertEqual(message.subject, 'Your Baymax appointment is confirmed')
        for text in ('Hi Anika Rahman', 'Dr Nadia Islam accepted', format_appointment_time(WHEN),
                     'https://testserver/student/help/'):
            self.assertIn(text, message.body)
        (filename, content, mimetype), = message.attachments
        self.assertEqual((filename, mimetype), ('baymax-appointment.ics', 'text/calendar'))
        self.assertIn(f"DTSTART:{WHEN_UTC:%Y%m%dT%H%M%SZ}", content)
        self.assertIn('UID:baymax-appointment-9@', content)

    def test_the_email_carries_no_health_information(self):
        self.use()
        self.post('accept', scheduled_at=FUTURE)
        message = mail.outbox[0]
        text = (message.subject + message.body + message.attachments[0][1]).lower()
        for word in HEALTH_WORDS:
            self.assertNotIn(word, text)

    def test_the_email_goes_out_only_after_the_accept_is_saved(self):
        self.use()

        def send(*args, **kwargs):
            self.db.events.append('email')
        with mock.patch('core.views.professional.send_appointment_accepted_email', side_effect=send):
            self.post('accept', scheduled_at=FUTURE)
        self.assertEqual(self.db.events, ['commit', 'email'])

    def test_a_clash_sends_nothing(self):
        self.use(accept_clash=True)
        self.post('accept', scheduled_at=FUTURE)
        self.assertEqual(mail.outbox, [])

    def test_an_already_answered_request_sends_nothing(self):
        self.use(status='accepted')
        self.post('accept', scheduled_at=FUTURE)
        self.assertEqual(mail.outbox, [])

    def test_a_bad_or_past_time_sends_nothing(self):
        self.use()
        self.post('accept', scheduled_at='2001-01-01T10:00')
        self.post('accept', scheduled_at='nonsense')
        self.assertEqual(mail.outbox, [])

    def test_another_professionals_request_is_a_404_and_sends_nothing(self):
        self.use(owner_id=99)
        self.assertEqual(self.post('accept', scheduled_at=FUTURE).status_code, 404)
        self.assertEqual(mail.outbox, [])

    def test_a_mail_failure_keeps_the_accept_and_warns_the_professional(self):
        self.use()
        with mock.patch('core.views.professional.send_appointment_accepted_email', side_effect=EmailSendError('smtp down')):
            r = self.post('accept', scheduled_at=FUTURE)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.db.commits, 1)                       # the accept was saved
        levels = dict((level, text) for level, text in self.stored_messages(r))
        self.assertIn('Accepted.', levels['success'])
        self.assertIn('could not email Anika Rahman', levels['warning'])
        self.assertNotIn('smtp', levels['warning'])


class DeclineEmailTests(ViewBase):
    def test_declining_emails_the_student_a_kind_note_with_support_links(self):
        self.use()
        r = self.post('decline')
        self.assertEqual(r.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['anika@student.example.edu'])
        self.assertEqual(message.subject, 'An update on your Baymax request')
        self.assertEqual(message.attachments, [])
        for text in ('Dr Nadia Islam is not able to take your request', 'not about you',
                     'https://testserver/student/help/', 'https://testserver/help-now/',
                     f"call {EMERGENCY_NUMBER['number']}."):
            self.assertIn(text, message.body)

    def test_the_declined_email_carries_no_health_information(self):
        self.use()
        self.post('decline')
        text = (mail.outbox[0].subject + mail.outbox[0].body).lower()
        for word in HEALTH_WORDS:
            self.assertNotIn(word, text)

    def test_declining_something_already_answered_sends_nothing(self):
        self.use(status='declined')
        self.post('decline')
        self.assertEqual(mail.outbox, [])

    def test_a_mail_failure_keeps_the_decline_and_warns(self):
        self.use()
        with mock.patch('core.views.professional.send_appointment_declined_email', side_effect=EmailSendError('smtp down')):
            r = self.post('decline')
        self.assertEqual(self.db.commits, 1)
        levels = dict(self.stored_messages(r))
        self.assertIn('declined', levels['success'])
        self.assertIn('could not email', levels['warning'])

    def test_releasing_a_student_sends_no_email(self):
        self.use(status='accepted')
        self.post('release')
        self.assertEqual(mail.outbox, [])