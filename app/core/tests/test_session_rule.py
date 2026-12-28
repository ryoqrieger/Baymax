"""One professional per student, ending a session, and publishing free times (Sprint 11)."""
from datetime import datetime, timedelta
from unittest import mock

from django.contrib.messages import get_messages
from django.core import mail
from django.test import TestCase, override_settings

from core.agents.triage_agent import TriageAgent

from core.components import (
    ADMIN_APPOINTMENT_TABS, APPOINTMENT_STATUS_BADGES, APPOINTMENT_TABS, SLOT_MAX_REPEAT_WEEKS,
    STUDENT_SESSION_LOCK,
)


class FakeDb:
    """Records every statement and answers by the first matching piece of SQL."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []
        self.commits = 0

    def connect(self):
        db = self
        conn = mock.MagicMock()

        def commit():
            db.commits += 1
        conn.commit.side_effect = commit

        class Cursor:
            result = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=()):
                sql = ' '.join(sql.split())
                db.calls.append((sql, tuple(params)))
                self.result = None
                for fragment, answer in db.answers:
                    if fragment in sql:
                        self.result = answer(params) if callable(answer) else answer
                        return

            def fetchone(self):
                return self.result

            def fetchall(self):
                return self.result or []

        conn.cursor.side_effect = Cursor
        return mock.Mock(return_value=conn)

    def matching(self, fragment):
        return [(sql, params) for sql, params in self.calls if fragment in sql]


ACTIVE = ('SELECT is_active FROM users', {'is_active': True})
SESSION = {'id': 3, 'professional_id': 8, 'professional_name': 'Dr Other', 'professional_email': 'o@x.edu',
           'scheduled_at': datetime(2035, 1, 2, 10, 0)}
IN_SESSION = ("a.status = 'accepted' AND u.is_active", SESSION)


@override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False, TIME_ZONE='Asia/Dhaka')
class Base(TestCase):
    role = 'student'
    user_id = 40
    target = 'core.views.student.connect_db'

    def setUp(self):
        session = self.client.session
        session.update({'user_id': self.user_id, 'role': self.role, 'user_name': 'Anika Rahman',
                        'email': 'anika@student.example.edu'})
        session.save()

    def use(self, *answers):
        self.db = FakeDb(ACTIVE, *answers)
        connect = self.db.connect()
        for target in (self.target, 'core.views.auth.connect_db'):
            patcher = mock.patch(target, connect)
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, url, **data):
        return self.client.post(url, data, secure=True)

    def said(self, response):
        return ' | '.join(str(m) for m in get_messages(response.wsgi_request))


class RequestRuleTests(Base):
    URL = '/student/help/request/7/'
    PRO = ("u.role = 'professional' AND u.is_active", {'full_name': 'Dr Nadia'})

    def test_a_student_in_a_session_cannot_send_another_request(self):
        self.use(self.PRO, IN_SESSION)
        r = self.post(self.URL)
        self.assertIn('already in a session with Dr Other', self.said(r))
        self.assertEqual(self.db.matching('INSERT INTO appointments'), [])

    def test_a_free_student_can_send_a_request(self):
        self.use(self.PRO, ('INSERT INTO appointments', {'id': 1}))
        r = self.post(self.URL)
        self.assertIn('Your request was sent to Dr Nadia', self.said(r))
        self.assertEqual(self.db.commits, 1)

    def test_the_student_is_locked_before_the_session_is_checked(self):
        self.use(self.PRO, ('INSERT INTO appointments', {'id': 1}))
        self.post(self.URL)
        statements = [sql for sql, _ in self.db.calls]
        lock = next(i for i, sql in enumerate(statements) if 'pg_advisory_xact_lock' in sql)
        check = next(i for i, sql in enumerate(statements) if "a.status = 'accepted'" in sql)
        insert = next(i for i, sql in enumerate(statements) if 'INSERT INTO appointments' in sql)
        self.assertLess(lock, check)
        self.assertLess(check, insert)
        self.assertEqual(self.db.calls[lock][1], (STUDENT_SESSION_LOCK, 40))

    def test_a_deactivated_professional_does_not_lock_the_student(self):
        self.use(self.PRO, ('INSERT INTO appointments', {'id': 1}))
        self.post(self.URL)
        (sql, _), = self.db.matching("a.status = 'accepted'")
        self.assertIn('u.is_active = TRUE', sql)


class HelpPageTests(Base):
    PROS = ("u.id, u.full_name, p.specialization", [{'id': 7, 'full_name': 'Dr Nadia', 'specialization': 'CBT'}])

    def page(self, *answers):
        self.use(self.PROS, *answers)
        with mock.patch('core.views.student.get_current_semester', return_value=None):
            return self.client.get('/student/help/', secure=True).content.decode()

    def test_in_a_session_there_are_no_request_buttons_but_there_is_an_end_button(self):
        html = self.page(('SELECT a.id, a.scheduled_at', [SESSION]))
        self.assertNotIn('/student/help/request/7/', html)
        self.assertIn('/student/help/end/3/', html)
        self.assertIn('Not available while you are in a session.', html)

    def test_without_a_session_the_request_button_is_there(self):
        html = self.page()
        self.assertIn('/student/help/request/7/', html)
        self.assertNotIn('/student/help/end/', html)
        self.assertNotIn('Your current session', html)

    def test_the_emergency_box_stays_in_a_session(self):
        html = self.page(('SELECT a.id, a.scheduled_at', [SESSION]))
        self.assertIn('In an emergency', html)
        self.assertIn('/help-now/', html)


class EndSessionTests(Base):
    URL = '/student/help/end/3/'
    PRO = ('SELECT full_name, email, is_active', {'full_name': 'Dr Other', 'email': 'o@x.edu', 'is_active': True})

    def ended(self, scheduled_at):
        return ('UPDATE appointments SET status = CASE', {'professional_id': 8, 'scheduled_at': scheduled_at})

    def test_only_the_students_own_accepted_appointment_can_be_ended(self):
        self.use()
        r = self.post(self.URL)
        (sql, params), = self.db.matching('UPDATE appointments')
        self.assertIn("WHERE id = %s AND student_id = %s AND status = 'accepted'", sql)
        self.assertEqual(params[1:], (3, 40))
        self.assertIn('already ended', self.said(r))
        self.assertEqual(mail.outbox, [])

    def test_ending_before_the_time_tells_the_professional_it_will_not_happen(self):
        self.use(self.ended(datetime(2035, 1, 2, 10, 0)), self.PRO)
        self.post(self.URL)
        message, copy = mail.outbox
        self.assertEqual(copy.to, ['anika@student.example.edu'])
        self.assertIn('You cancelled your appointment with Dr Other', copy.body)
        self.assertEqual(message.to, ['o@x.edu'])
        self.assertIn('Anika Rahman has ended', message.body)
        self.assertIn('will not take place', message.body)
        self.assertEqual(self.db.commits, 1)

    def test_ending_after_the_time_does_not_mention_an_appointment(self):
        self.use(self.ended(datetime(2020, 1, 2, 10, 0)), self.PRO)
        self.post(self.URL)
        self.assertNotIn('will not take place', mail.outbox[0].body)

    def test_a_deactivated_professional_is_not_emailed(self):
        self.use(self.ended(datetime(2035, 1, 2, 10, 0)),
                 ('SELECT full_name, email, is_active', {'full_name': 'D', 'email': 'o@x.edu', 'is_active': False}))
        self.post(self.URL)
        self.assertEqual([m.to for m in mail.outbox], [['anika@student.example.edu']])

    def test_it_must_be_a_post(self):
        self.use()
        self.assertEqual(self.client.get(self.URL, secure=True).status_code, 405)


class AcceptRuleTests(Base):
    role = 'professional'
    user_id = 5
    target = 'core.views.professional.connect_db'
    URL = '/professional/appointments/9/accept/'
    WHEN = (datetime.now() + timedelta(days=3)).strftime('%Y-%m-%dT%H:%M')
    ROW = ('SELECT a.id, a.status', {
        'id': 9, 'status': 'pending', 'is_new': False, 'created_at': None, 'scheduled_at': None, 'student_id': 40,
        'student_name': 'Anika Rahman', 'student_email': 'anika@student.example.edu', 'department': 'CSE',
        'student_code': 'S-1'})
    OK = ("UPDATE appointments SET status = 'accepted'", {'id': 9})

    def test_another_professionals_session_blocks_the_accept_without_naming_them(self):
        self.use(self.ROW, IN_SESSION, self.OK)
        r = self.post(self.URL, scheduled_at=self.WHEN)
        self.assertEqual(self.db.matching("SET status = 'accepted'"), [])
        self.assertIn('not available for new sessions', self.said(r))
        self.assertNotIn('Dr Other', self.said(r))
        self.assertEqual(mail.outbox, [])

    def test_accepting_withdraws_the_other_requests_and_says_so_in_the_email(self):
        self.use(self.ROW, self.OK, ("SET status = 'cancelled'", [{'id': 11}, {'id': 12}]))
        self.post(self.URL, scheduled_at=self.WHEN)
        (sql, params), = self.db.matching("SET status = 'cancelled'")
        self.assertIn("WHERE student_id = %s AND status = 'pending' AND id <> %s", sql)
        self.assertEqual(params, (40, 9))
        self.assertIn('your other waiting requests were withdrawn', mail.outbox[0].body)

    def test_the_email_says_nothing_about_requests_when_there_were_none(self):
        self.use(self.ROW, self.OK)
        self.post(self.URL, scheduled_at=self.WHEN)
        self.assertNotIn('withdrawn', mail.outbox[0].body)

    def test_a_clash_withdraws_nothing(self):
        self.use(self.ROW)
        self.post(self.URL, scheduled_at=self.WHEN)
        self.assertEqual(self.db.matching("SET status = 'cancelled'"), [])
        self.assertEqual(self.db.matching('DELETE FROM availability_slots'), [])

    def test_the_professional_is_locked_first_then_the_student(self):
        self.use(self.ROW, self.OK)
        self.post(self.URL, scheduled_at=self.WHEN)
        locks = [params for _, params in self.db.matching('pg_advisory_xact_lock')]
        self.assertEqual(locks, [(5,), (STUDENT_SESSION_LOCK, 40)])


class AvailabilityTests(Base):
    role = 'professional'
    user_id = 5
    target = 'core.views.professional.connect_db'
    URL = '/professional/availability/'
    FREE = ('AS taken', {'taken': False})

    def start(self, days=3):
        return (datetime.now() + timedelta(days=days)).replace(second=0, microsecond=0)

    def add(self, start, weeks='1'):
        return self.post(self.URL, starts_at=start.strftime('%Y-%m-%dT%H:%M'), weeks=weeks)

    def test_a_free_time_is_saved_for_the_signed_in_professional(self):
        self.use(self.FREE)
        start = self.start()
        r = self.add(start)
        (_, params), = self.db.matching('INSERT INTO availability_slots')
        self.assertEqual(params, (5, start))
        self.assertIn('Added 1 free time.', self.said(r))

    def test_repeating_weekly_adds_one_per_week(self):
        self.use(self.FREE)
        start = self.start()
        self.add(start, weeks='3')
        self.assertEqual([p[1] for _, p in self.db.matching('INSERT INTO availability_slots')],
                         [start, start + timedelta(weeks=1), start + timedelta(weeks=2)])

    def test_the_repeat_count_is_capped_and_bad_input_means_once(self):
        for raw, expected in (('999', SLOT_MAX_REPEAT_WEEKS), ('abc', 1), ('-4', 1)):
            self.use(self.FREE)
            self.add(self.start(), weeks=raw)
            self.assertEqual(len(self.db.matching('INSERT INTO availability_slots')), expected, raw)

    def test_an_overlapping_time_is_skipped_and_reported(self):
        self.use(('AS taken', {'taken': True}))
        r = self.add(self.start())
        self.assertEqual(self.db.matching('INSERT INTO availability_slots'), [])
        self.assertIn('Not added', self.said(r))

    def test_the_overlap_check_covers_one_hour_on_both_sides(self):
        self.use(self.FREE)
        start = self.start()
        self.add(start)
        (_, params), = self.db.matching('AS taken')
        hour = timedelta(minutes=60)
        self.assertEqual(params, (5, start - hour, start + hour, 5, start - hour, start + hour))

    def test_a_past_time_is_refused(self):
        self.use(self.FREE)
        r = self.add(self.start(days=-1))
        self.assertEqual(self.db.matching('INSERT'), [])
        self.assertIn('in the future', self.said(r))

    def test_only_an_own_unbooked_time_can_be_removed(self):
        self.use()
        self.post('/professional/availability/4/delete/')
        (sql, params), = self.db.matching('DELETE FROM availability_slots')
        self.assertIn('professional_id = %s AND appointment_id IS NULL', sql)
        self.assertEqual(params, (4, 5))

    def test_the_page_lists_open_times_with_a_remove_button(self):
        self.use(('SELECT id, starts_at', [{'id': 4, 'starts_at': datetime(2035, 1, 2, 10, 0)}]))
        html = self.client.get(self.URL, secure=True).content.decode()
        self.assertIn('2 Jan 2035, 10:00 AM', html)
        self.assertIn('/professional/availability/4/delete/', html)

    def test_a_student_cannot_open_it(self):
        session = self.client.session
        session['role'] = 'student'
        session.save()
        self.use()
        self.assertEqual(self.client.get(self.URL, secure=True).status_code, 302)


class WithdrawnStatusTests(TestCase):
    def test_the_new_status_is_known_everywhere(self):
        self.assertEqual(APPOINTMENT_STATUS_BADGES['cancelled'][0], 'Withdrawn')
        self.assertIn('cancelled', APPOINTMENT_TABS['completed'][1])
        self.assertIn('cancelled', ADMIN_APPOINTMENT_TABS['declined'][1])
        self.assertIn('cancelled', ADMIN_APPOINTMENT_TABS['all'][1])


class RecommendationTests(TestCase):
    def test_nobody_is_recommended_while_the_student_is_in_a_session(self):
        db = FakeDb()
        with mock.patch('core.agents.triage_agent.connect_db', db.connect()):
            TriageAgent.recommend_professional(40)
        (sql, params), = db.calls
        self.assertIn("held.student_id = %s AND held.status = 'accepted'", sql)
        self.assertIn('holder.is_active = TRUE', sql)
        self.assertEqual(params, (40, 40))