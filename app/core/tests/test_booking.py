"""Booking a free time and cancelling it (Sprint 11)."""
from datetime import datetime, timedelta
from unittest import mock

from django.core import mail
from django.test import TestCase

from core.booking import BookingError, book_slot, open_slots
from core.components import (
    APPOINTMENT_CANCELLED_BADGE, BOOKING_CLOSES_HOURS, BOOKING_MAX_CANCELS_PER_HOUR, QUESTION_COLS,
    STUDENT_SESSION_LOCK,
)
from core.email_utils import EmailSendError
from core.tests.test_session_rule import IN_SESSION, SESSION, Base, FakeDb
from core.utils import appointment_badge, make_appointment_ics

NOW = datetime(2035, 1, 1, 9, 0)
WHEN = datetime(2035, 1, 3, 10, 0)
PRO = ('SELECT sl.professional_id', {'professional_id': 8, 'full_name': 'Dr Other', 'email': 'o@x.edu'})
NO_CANCELS = ("status = 'cancelled' AND scheduled_at IS NOT NULL", {'n': 0})
MADE = ('INSERT INTO appointments', {'id': 31, 'scheduled_at': WHEN})
HEALTH_WORDS = ('stress', 'anxiety', 'depress', 'critical', 'challenged', 'score', 'assessment')


def run_booking(*answers):
    db = FakeDb(*answers)
    cur = db.connect()().cursor()
    return db, book_slot(cur, 40, 6, NOW)


class BookSlotTests(TestCase):
    def test_a_booking_is_accepted_at_once_and_takes_the_time(self):
        db, booking = run_booking(PRO, NO_CANCELS, MADE, ("SET status = 'cancelled'", [{'id': 1}]))
        self.assertEqual((booking['id'], booking['when'], booking['withdrawn']), (31, WHEN, 1))
        (sql, _), = db.matching('INSERT INTO appointments')
        self.assertIn("'accepted', sl.starts_at", sql)
        (_, params), = db.matching('UPDATE availability_slots')
        self.assertEqual(params, (31, 6))

    def test_the_professional_is_locked_first_then_the_student_before_writing(self):
        db, _ = run_booking(PRO, NO_CANCELS, MADE)
        statements = [sql for sql, _ in db.calls]
        locks = [params for _, params in db.matching('pg_advisory_xact_lock')]
        self.assertEqual(locks, [(8,), (STUDENT_SESSION_LOCK, 40)])
        last_lock = max(i for i, sql in enumerate(statements) if 'advisory' in sql)
        insert = next(i for i, sql in enumerate(statements) if 'INSERT' in sql)
        self.assertLess(last_lock, insert)

    def test_the_insert_rechecks_free_time_and_the_closing_time(self):
        db, _ = run_booking(PRO, NO_CANCELS, MADE)
        (sql, params), = db.matching('INSERT INTO appointments')
        self.assertIn('sl.appointment_id IS NULL', sql)
        self.assertIn("o.status = 'accepted'", sql)
        self.assertEqual(params[:3], (40, 6, NOW + timedelta(hours=BOOKING_CLOSES_HOURS)))

    def test_a_taken_time_is_refused_and_nothing_else_changes(self):
        db = FakeDb(PRO, NO_CANCELS)
        with self.assertRaises(BookingError):
            book_slot(db.connect()().cursor(), 40, 6, NOW)
        self.assertEqual(db.matching('UPDATE'), [])

    def test_a_student_in_a_session_cannot_book(self):
        db = FakeDb(PRO, IN_SESSION, NO_CANCELS, MADE)
        with self.assertRaises(BookingError) as caught:
            book_slot(db.connect()().cursor(), 40, 6, NOW)
        self.assertIn('already in a session', str(caught.exception))
        self.assertEqual(db.matching('INSERT'), [])

    def test_too_many_recent_cancellations_are_refused(self):
        db = FakeDb(PRO, (NO_CANCELS[0], {'n': BOOKING_MAX_CANCELS_PER_HOUR}), MADE)
        with self.assertRaises(BookingError):
            book_slot(db.connect()().cursor(), 40, 6, NOW)
        self.assertEqual(db.matching('INSERT'), [])

    def test_an_inactive_professional_cannot_be_booked(self):
        db = FakeDb()
        with self.assertRaises(BookingError):
            book_slot(db.connect()().cursor(), 40, 6, NOW)
        self.assertIn('u.is_active = TRUE', db.calls[0][0])

    def test_open_slots_are_grouped_and_hide_those_closing_soon(self):
        rows = [{'id': 1, 'professional_id': 8, 'starts_at': WHEN}, {'id': 2, 'professional_id': 8, 'starts_at': WHEN}]
        db = FakeDb(('FROM availability_slots', rows))
        grouped = open_slots(db.connect()().cursor(), NOW)
        self.assertEqual(list(grouped), [8])
        self.assertEqual(len(grouped[8]), 2)
        self.assertEqual(db.calls[0][1][0], NOW + timedelta(hours=BOOKING_CLOSES_HOURS))


class BookViewTests(Base):
    URL = '/student/help/book/'

    def test_both_people_get_a_calendar_file_with_the_other_name(self):
        self.use(PRO, NO_CANCELS, MADE)
        r = self.post(self.URL, slot_id='6')
        self.assertIn('Booked. You are seeing Dr Other', self.said(r))
        student, pro = mail.outbox
        self.assertEqual((student.to, pro.to), (['anika@student.example.edu'], ['o@x.edu']))
        self.assertIn('appointment with Dr Other', student.attachments[0][1])
        self.assertIn('appointment with Anika Rahman', pro.attachments[0][1])
        for message in mail.outbox:
            text = (message.subject + message.body + message.attachments[0][1]).lower()
            for word in HEALTH_WORDS:
                self.assertNotIn(word, text)

    def test_a_refusal_saves_nothing_and_sends_nothing(self):
        self.use(PRO, NO_CANCELS)
        r = self.post(self.URL, slot_id='6')
        self.assertIn('no longer available', self.said(r))
        self.assertEqual((self.db.commits, mail.outbox), (0, []))

    def test_a_mail_failure_keeps_the_booking(self):
        self.use(PRO, NO_CANCELS, MADE)
        with mock.patch('core.views.student.send_booking_email', side_effect=EmailSendError('down')):
            r = self.post(self.URL, slot_id='6')
        self.assertEqual(self.db.commits, 1)
        self.assertIn('booking is saved', self.said(r))

    def test_bad_input_and_get_are_refused(self):
        self.use()
        self.assertIn('choose a time', self.said(self.post(self.URL, slot_id='x')))
        self.assertEqual(self.client.get(self.URL, secure=True).status_code, 405)


class HelpPageSlotTests(Base):
    PROS = ('u.id, u.full_name, p.specialization', [{'id': 8, 'full_name': 'Dr Other', 'specialization': 'CBT'}])
    FREE = ('FROM availability_slots', [{'id': 6, 'professional_id': 8, 'starts_at': WHEN}])

    def page(self, *answers):
        self.use(self.PROS, *answers)
        with mock.patch('core.views.student.get_current_semester', return_value=None):
            return self.client.get('/student/help/', secure=True).content.decode()

    def test_free_times_replace_the_request_button(self):
        html = self.page(self.FREE)
        self.assertIn('<option value="6">Wed 3 Jan 2035, 10:00 AM</option>', html)
        self.assertNotIn('>Request appointment<', html)

    def test_a_student_can_ask_for_a_different_time(self):
        html = self.page(self.FREE)
        self.assertIn('/student/help/request/8/', html)
        self.assertIn('>Ask for a different time<', html)

    def test_no_second_request_while_one_is_waiting(self):
        waiting = ('SELECT DISTINCT ON (professional_id)',
                   [{'professional_id': 8, 'status': 'pending', 'scheduled_at': None}])
        html = self.page(self.FREE, waiting)
        self.assertNotIn('/student/help/request/8/', html)
        self.assertIn('name="slot_id"', html)

    def test_without_free_times_the_request_button_stays(self):
        self.assertIn('/student/help/request/8/', self.page())

    def test_in_a_session_no_times_are_offered(self):
        html = self.page(('SELECT a.id, a.scheduled_at', [dict(SESSION)]), self.FREE)
        self.assertNotIn('name="slot_id"', html)
        self.assertIn('Cancel this appointment', html)

    def test_after_the_start_the_button_ends_sessions_instead(self):
        past = dict(SESSION, scheduled_at=datetime(2020, 1, 2, 10, 0))
        html = self.page(('SELECT a.id, a.scheduled_at', [past]))
        self.assertIn('End sessions with this professional', html)
        self.assertNotIn('Cancel this appointment', html)


class StudentCancelTests(Base):
    def test_cancelling_before_the_start_reopens_the_time(self):
        self.use(('SELECT professional_id FROM appointments', {'professional_id': 8}),
                 ('UPDATE appointments SET status = CASE', {'professional_id': 8, 'scheduled_at': WHEN}),
                 ('SELECT full_name, email, is_active', {'full_name': 'Dr Other', 'email': 'o@x.edu',
                                                         'is_active': True}))
        self.post('/student/help/end/31/')
        (sql, params), = self.db.matching('UPDATE availability_slots')
        self.assertIn('SET appointment_id = NULL', sql)
        self.assertEqual(params, (31,))
        self.assertIn('METHOD:CANCEL', mail.outbox[0].attachments[0][1])

    def test_ending_after_the_start_does_not_reopen_it(self):
        self.use(('UPDATE appointments SET status = CASE',
                  {'professional_id': 8, 'scheduled_at': datetime(2020, 1, 1, 10, 0)}),
                 ('SELECT full_name, email, is_active', {'full_name': 'D', 'email': 'o@x.edu', 'is_active': True}))
        self.post('/student/help/end/31/')
        self.assertEqual(self.db.matching('availability_slots'), [])


def own_row(status='accepted', scheduled_at=WHEN):
    return ('SELECT a.id, a.status', {
        'id': 9, 'status': status, 'is_new': False, 'created_at': None, 'scheduled_at': scheduled_at,
        'student_id': 40, 'student_name': 'Anika Rahman', 'student_email': 'anika@student.example.edu',
        'department': 'CSE', 'student_code': 'S-1'})


class ProfessionalCancelTests(Base):
    role = 'professional'
    user_id = 5
    target = 'core.views.professional.connect_db'
    URL = '/professional/appointments/9/cancel/'
    DONE = ("SET status = 'cancelled'", {'scheduled_at': WHEN})

    def test_cancelling_emails_both_and_removes_the_time(self):
        self.use(own_row(), self.DONE)
        self.post(self.URL)
        self.assertEqual(len(self.db.matching('DELETE FROM availability_slots')), 1)
        student, pro = mail.outbox
        self.assertIn('cancelled this appointment with you', student.body)
        self.assertIn('You cancelled your appointment with Anika Rahman', pro.body)
        self.assertIn('STATUS:CANCELLED', student.attachments[0][1])

    def test_only_an_upcoming_accepted_appointment_can_be_cancelled(self):
        self.use(own_row())
        r = self.post(self.URL)
        (sql, params), = self.db.matching("SET status = 'cancelled'")
        self.assertIn("professional_id = %s AND status = 'accepted' AND scheduled_at > %s", sql)
        self.assertEqual(params[:2], (9, 5))
        self.assertEqual(self.db.matching('DELETE'), [])
        self.assertEqual(mail.outbox, [])
        self.assertIn('has not started', self.said(r))

    def test_someone_elses_appointment_is_not_found(self):
        self.use()
        self.assertEqual(self.post(self.URL).status_code, 404)
        self.assertEqual(self.db.matching('UPDATE'), [])

    def test_release_is_refused_before_the_start(self):
        self.use(own_row())
        r = self.post('/professional/appointments/9/release/')
        self.assertEqual(self.db.matching('UPDATE'), [])
        self.assertIn('Cancel appointment', self.said(r))

    def test_release_still_works_after_the_start(self):
        self.use(own_row(scheduled_at=datetime(2020, 1, 1)), ('UPDATE appointments SET status = %s', {'id': 9}))
        self.post('/professional/appointments/9/release/')
        self.assertEqual(self.db.commits, 1)


class CalendarAndBadgeTests(TestCase):
    def test_a_cancellation_file_matches_the_booking_it_cancels(self):
        booked = make_appointment_ics(31, WHEN, 'Dr Other', 60)
        gone = make_appointment_ics(31, WHEN, 'Dr Other', 60, cancelled=True)
        uid = next(line for line in booked.split('\r\n') if line.startswith('UID:'))
        self.assertIn(uid, gone)
        for text in ('METHOD:CANCEL', 'STATUS:CANCELLED', 'SEQUENCE:1'):
            self.assertIn(text, gone)
        self.assertIn('STATUS:CONFIRMED', booked)

    def test_a_withdrawn_request_and_a_cancelled_appointment_read_differently(self):
        self.assertEqual(appointment_badge({'status': 'cancelled', 'scheduled_at': None})[0], 'Withdrawn')
        self.assertEqual(appointment_badge({'status': 'cancelled', 'scheduled_at': WHEN}), APPOINTMENT_CANCELLED_BADGE)


class StatusPageTests(Base):
    def page(self, slots):
        row = {column: 1 for column in QUESTION_COLS}
        row.update(semester='Fall 2034', final_status='Challenged', status_description='Saved.', submitted_at=NOW)
        self.use(('status_description, submitted_at', [row]), ('FROM availability_slots', slots))
        pro = {'id': 8, 'full_name': 'Dr Other', 'specialization': 'CBT'}
        with mock.patch('core.views.student.get_current_semester', return_value='Fall 2034'), \
             mock.patch('core.views.student.TriageAgent.recommend_professional', return_value=pro):
            return self.client.get('/student/status/', secure=True).content.decode()

    def test_a_recommended_professional_with_free_times_is_booked_not_requested(self):
        html = self.page([{'id': 6, 'professional_id': 8, 'starts_at': WHEN}])
        self.assertIn('Book a free time', html)
        self.assertNotIn('/student/help/request/8/', html)

    def test_without_free_times_the_request_button_is_offered(self):
        html = self.page([])
        self.assertIn('/student/help/request/8/', html)
        self.assertNotIn('Book a free time', html)