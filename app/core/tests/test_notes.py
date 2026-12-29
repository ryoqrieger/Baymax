"""Private professional notes: encrypted, author only, open only during a session (Sprint 11)."""
from datetime import datetime
from pathlib import Path

from cryptography.fernet import Fernet
from django.core.cache import cache
from django.test import TestCase, override_settings

from core.components import NOTE_MAX
from core.notes import add_note, delete_note, list_notes, notes_available
from core.tests.test_booking import own_row
from core.tests.test_session_rule import Base, FakeDb

KEY = Fernet.generate_key().decode()
NOW = datetime(2035, 1, 1, 9, 0)
SECRET = 'Sleeps badly before exams.\nফলো-আপ দরকার।'


def stored_token(pro=5, student=40, text=SECRET):
    db = FakeDb(('INSERT INTO private_notes', {'id': 1}))
    add_note(db.connect()().cursor(), pro, student, text, NOW)
    return db.calls[0][1][2]


def rows(token):
    return ('FROM private_notes', [{'id': 7, 'body_encrypted': token, 'created_at': NOW}])


def read(token, pro=5, student=40):
    return list_notes(FakeDb(rows(token)).connect()().cursor(), pro, student)[0]['text']


@override_settings(NOTES_KEY=KEY)
class EncryptionTests(TestCase):
    def test_only_ciphertext_is_sent_to_the_database(self):
        token = stored_token()
        self.assertNotIn('Sleeps', token)
        self.assertEqual(read(token), SECRET)

    def test_a_row_moved_to_someone_else_does_not_open(self):
        token = stored_token()
        self.assertIsNone(read(token, pro=6))
        self.assertIsNone(read(token, student=41))

    def test_another_key_cannot_open_it(self):
        token = stored_token()
        with override_settings(NOTES_KEY=Fernet.generate_key().decode()):
            self.assertIsNone(read(token))

    def test_notes_are_off_without_a_usable_key(self):
        for bad in ('', 'not-a-key', 'কী'):
            with override_settings(NOTES_KEY=bad):
                db = FakeDb()
                cur = db.connect()().cursor()
                self.assertFalse(notes_available(), bad)
                self.assertFalse(add_note(cur, 5, 40, 'x', NOW))
                self.assertEqual((list_notes(cur, 5, 40), db.calls), ([], []))

    def test_every_query_is_limited_to_the_author_and_an_open_session(self):
        db = FakeDb()
        cur = db.connect()().cursor()
        list_notes(cur, 5, 40)
        add_note(cur, 5, 40, 'x', NOW)
        delete_note(cur, 5, 40, 7)
        (listed, lp), (added, ap), (deleted, dp) = db.calls
        self.assertIn('professional_id = %s AND student_id = %s', listed)
        self.assertEqual(lp, (5, 40))
        for sql in (added, deleted):
            self.assertIn("a.status = 'accepted'", sql)
        self.assertIn('WHERE id = %s AND professional_id = %s AND student_id = %s', deleted)
        self.assertEqual(ap[-2:], (5, 40))
        self.assertEqual(dp, (7, 5, 40, 5, 40))

    def test_nothing_else_in_the_app_reads_the_notes_table(self):
        core = Path(__file__).resolve().parent.parent
        users = {path.name for path in core.rglob('*.py')
                 if 'tests' not in path.parts and 'private_notes' in path.read_text(encoding='utf-8')}
        self.assertEqual(users, {'notes.py', 'components.py'})


@override_settings(NOTES_KEY=KEY)
class NoteViewTests(Base):
    role = 'professional'
    user_id = 5
    target = 'core.views.professional.connect_db'
    PAGE = '/professional/appointments/9/'
    ADD = '/professional/appointments/9/notes/'
    DELETE = '/professional/appointments/9/notes/7/delete/'
    SAVED = ('INSERT INTO private_notes', {'id': 1})

    def setUp(self):
        super().setUp()
        cache.clear()

    def html(self, status='accepted', token=None):
        self.use(own_row(status=status), rows(token or stored_token(text='<b>calmer</b>\nsecond line')))
        response = self.client.get(self.PAGE, secure=True)
        self.assertIn('no-store', response['Cache-Control'])
        return response.content.decode()

    def test_the_author_sees_the_note_escaped_with_its_line_breaks(self):
        html = self.html()
        self.assertIn('&lt;b&gt;calmer&lt;/b&gt;<br>second line', html)
        self.assertIn('/professional/appointments/9/notes/7/delete/', html)

    def test_notes_are_not_even_fetched_once_the_session_is_over(self):
        for status in ('completed', 'cancelled', 'pending', 'declined'):
            html = self.html(status)
            self.assertNotIn('private notes', html, status)
            self.assertEqual(self.db.matching('private_notes'), [], status)

    def test_saving_a_note(self):
        self.use(own_row(), self.SAVED)
        r = self.post(self.ADD, body='  Better week.  ')
        self.assertIn('Note saved', self.said(r))
        self.assertEqual(self.db.commits, 1)

    def test_empty_or_too_long_notes_are_not_saved(self):
        for body in ('   ', 'x' * (NOTE_MAX + 1)):
            self.use(own_row(), self.SAVED)
            self.post(self.ADD, body=body)
            self.assertEqual(self.db.matching('private_notes'), [])

    def test_the_longest_note_with_windows_line_endings_is_accepted(self):
        self.use(own_row(), self.SAVED)
        r = self.post(self.ADD, body=('a' * 1999 + '\r\n') * 2)
        self.assertIn('Note saved', self.said(r))

    def test_after_release_nothing_can_be_added_or_deleted(self):
        for url in (self.ADD, self.DELETE):
            self.use(own_row(status='completed'), self.SAVED)
            self.post(url, body='late')
            self.assertEqual(self.db.matching('private_notes'), [], url)

    def test_another_professionals_appointment_is_not_found(self):
        for url in (self.ADD, self.DELETE):
            self.use()
            self.assertEqual(self.post(url, body='x').status_code, 404, url)
            self.assertEqual(self.db.matching('private_notes'), [])

    def test_students_and_get_requests_are_refused(self):
        self.use(own_row())
        self.assertEqual(self.client.get(self.ADD, secure=True).status_code, 405)
        session = self.client.session
        session['role'] = 'student'
        session.save()
        self.assertEqual(self.post(self.ADD, body='x').status_code, 302)
        self.assertEqual(self.db.matching('private_notes'), [])

    def test_without_a_key_the_page_says_so_and_nothing_breaks(self):
        token = stored_token()
        with override_settings(NOTES_KEY=''):
            self.assertIn('not set up', self.html(token=token))
            self.assertIn('not set up', self.said(self.post(self.ADD, body='x')))