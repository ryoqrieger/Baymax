"""Closing a semester cancels appointments that have not started, and tells both people (Sprint 12)."""
from datetime import datetime
from unittest import mock

from django.conf import settings
from django.core import mail
from django.test import SimpleTestCase

from core.agents.reset_agent import ResetAgent
from core.components import EMAIL_TIMEOUT_SECONDS, SEMESTER_EMAIL_BUDGET_SECONDS
from core.email_utils import EmailSendError
from core.semester_notices import send_closure_emails
from core.tests.test_session_rule import Base, FakeDb

NOW = datetime(2035, 1, 1, 9, 0)
WHEN = datetime(2035, 1, 3, 10, 0)


def row(number=31, **changes):
    base = {'id': number, 'scheduled_at': WHEN,
            'student_name': 'Anika', 'student_email': 'a@x.edu', 'student_active': True,
            'professional_name': 'Dr Other', 'professional_email': 'o@x.edu', 'professional_active': True}
    return {**base, **changes}


def send(rows):
    return send_closure_emails(rows, 'https://x/student', 'https://x/pro')


class ApplyTests(SimpleTestCase):
    DATA = {'total': 0, 'stable': 0, 'challenged': 0, 'critical': 0, 'at_risk_pct': 0}

    def apply(self, cancelled):
        db = FakeDb(('FOR UPDATE', {'id': 1}), ("SET status = 'cancelled'", cancelled))
        cur = db.connect()().cursor()
        cur.rowcount = 0
        with mock.patch('core.agents.reset_agent.get_current_semester', return_value='Fall'), \
             mock.patch('core.agents.reset_agent.local_now', return_value=NOW):
            result = ResetAgent._apply(cur, 'Fall', 'Spring', self.DATA, 'summary')
        return db, result

    def test_only_appointments_that_have_not_started_are_cancelled_before_the_rest_complete(self):
        db, result = self.apply([row()])
        statements = [sql for sql, _ in db.calls]
        (sql, params), = db.matching("SET status = 'cancelled'")
        self.assertIn("a.status = 'accepted' AND a.scheduled_at > %s", sql)
        self.assertEqual(params, (NOW,))
        completed = next(i for i, s in enumerate(statements) if "SET status = 'completed'" in s)
        self.assertLess(statements.index(sql), completed)
        self.assertEqual(result['cancelled'], [row()])

    def test_their_booked_times_open_again(self):
        db, _ = self.apply([row(31), row(32)])
        (_, params), = db.matching('UPDATE availability_slots')
        self.assertEqual(params, ([31, 32],))

    def test_nothing_to_cancel_touches_no_times(self):
        db, result = self.apply([])
        self.assertEqual((db.matching('availability_slots'), result['cancelled']), ([], []))


class NoticeTests(SimpleTestCase):
    def test_both_people_are_told_why_with_a_calendar_cancellation(self):
        self.assertEqual(send([row()]), [])
        student, pro = mail.outbox
        self.assertEqual((student.to, pro.to), (['a@x.edu'], ['o@x.edu']))
        for message, other, url in ((student, 'Dr Other', 'https://x/student'), (pro, 'Anika', 'https://x/pro')):
            self.assertIn(f'semester has closed, so your appointment with {other}', message.body)
            self.assertIn(url, message.body)
            self.assertNotIn('cancelled this appointment with you', message.body)
            self.assertIn('METHOD:CANCEL', message.attachments[0][1])

    def test_a_deactivated_person_is_skipped(self):
        send([row(professional_active=False)])
        self.assertEqual([m.to for m in mail.outbox], [['a@x.edu']])

    def test_a_failed_email_is_reported_and_the_others_still_go(self):
        with mock.patch('core.semester_notices.send_cancellation_email', side_effect=[EmailSendError('x'), None]) as s:
            missed = send([row()])
        self.assertEqual(s.call_count, 2)
        self.assertEqual(len(missed), 1)
        self.assertTrue(missed[0].startswith('Anika (appointment with Dr Other,'))

    def test_sending_stops_at_the_time_budget_and_lists_who_is_left(self):
        clock = [0, 1, SEMESTER_EMAIL_BUDGET_SECONDS, SEMESTER_EMAIL_BUDGET_SECONDS + 1, SEMESTER_EMAIL_BUDGET_SECONDS + 2]
        with mock.patch('core.semester_notices.time.monotonic', side_effect=clock):
            missed = send([row(31), row(32)])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(len(missed), 3)

    def test_the_mail_server_cannot_hang_a_request(self):
        self.assertEqual(settings.EMAIL_TIMEOUT, EMAIL_TIMEOUT_SECONDS)


class AdminViewTests(Base):
    role = 'admin_it'
    user_id = 2
    target = 'core.views.admin.connect_db'

    def close(self, cancelled, missed=()):
        self.use()
        result = {'closed_semester': 'Fall', 'target': 'Spring', 'summary': '', 'from_ai': False,
                  'declined': 0, 'completed': 0, 'cancelled': cancelled}
        with mock.patch('core.views.admin.ResetAgent.run', return_value=result), \
             mock.patch('core.views.admin.send_closure_emails', return_value=list(missed)) as sender:
            r = self.post('/admin/semester/', target='Spring', confirm='Spring', from_semester='Fall')
        return r, sender

    def test_the_admin_is_told_and_emails_are_sent(self):
        r, sender = self.close([row()])
        self.assertIn('1 upcoming appointment(s) were cancelled', self.said(r))
        rows, student_url, pro_url = sender.call_args.args
        self.assertEqual(rows, [row()])
        self.assertTrue(student_url.endswith('/student/help/'))
        self.assertTrue(pro_url.endswith('/professional/appointments/'))

    def test_whoever_was_missed_is_listed(self):
        r, _ = self.close([row()], ['Anika (appointment with Dr Other, soon)'])
        self.assertIn('please tell them: Anika (appointment with Dr Other, soon)', self.said(r))

    def test_nothing_is_sent_when_nothing_was_cancelled(self):
        _, sender = self.close([])
        sender.assert_not_called()