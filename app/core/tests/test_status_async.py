"""The Status page never waits for the AI: built-in text first, AI text loaded afterwards."""
from datetime import datetime
from unittest import mock

from django.test import TestCase, override_settings

from core.agents.llm_client import LLMResult
from core.components import QUESTION_COLS, SELF_HARM_COLUMN

SEMESTER = 'Fall 2026'


def response_row(description=None, status='Challenged'):
    row = {column: 1 for column in QUESTION_COLS}
    row.update(semester=SEMESTER, final_status=status, status_description=description,
               submitted_at=datetime(2026, 11, 20, 10, 0))
    return row


def fake_connect(fetchone=(), fetchall=()):
    conn = mock.MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.side_effect = list(fetchone)
    cur.fetchall.return_value = list(fetchall)
    return mock.Mock(return_value=conn)


@override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class StatusAsyncTests(TestCase):

    def setUp(self):
        patcher = mock.patch('core.views.auth._account_is_active', return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        session = self.client.session
        session.update({'user_id': 7, 'role': 'student', 'user_name': 'Test Student', 'email': 't@x.edu'})
        session.save()

    def page(self, row, cooling=False, describe=None):
        connect = fake_connect(fetchone=[{'semester': SEMESTER}], fetchall=[row])
        with mock.patch('core.views.student.connect_db', connect), \
             mock.patch('core.views.student.TriageAgent.recommend_professional', return_value=None), \
             mock.patch('core.views.student.TriageAgent.is_cooling_down', return_value=cooling), \
             mock.patch('core.views.student.TriageAgent.describe', describe or mock.Mock(side_effect=AssertionError('AI called while rendering'))):
            return self.client.get('/student/status/', secure=True)

    def endpoint(self, row, describe, method='post'):
        connect = fake_connect(fetchone=[{'semester': SEMESTER}, row])
        with mock.patch('core.views.student.connect_db', connect), \
             mock.patch('core.views.student.TriageAgent.describe', describe):
            return getattr(self.client, method)('/student/status/description/', secure=True)

    # ── the page ──
    def test_first_visit_renders_without_calling_the_ai(self):
        r = self.page(response_row())
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('data-describe-url="/student/status/description/"', html)
        self.assertIn('js/status-description.', html)
        self.assertIn('What this means', html)

    def test_saved_text_is_shown_and_nothing_is_fetched(self):
        r = self.page(response_row('A saved AI text.'))
        html = r.content.decode()
        self.assertIn('A saved AI text.', html)
        self.assertIn('Baymax AI Insight', html)
        self.assertNotIn('data-describe-url', html)
        self.assertNotIn('js/status-description.', html)

    def test_no_fetch_while_the_ai_is_cooling_down(self):
        html = self.page(response_row(), cooling=True).content.decode()
        self.assertNotIn('data-describe-url', html)

    # ── the endpoint ──
    def test_endpoint_returns_a_saved_text_without_asking_the_ai(self):
        r = self.endpoint(response_row('Saved.'), mock.Mock(side_effect=AssertionError('AI called')))
        self.assertEqual(r.json(), {'from_ai': True, 'text': 'Saved.'})

    def test_endpoint_asks_the_ai_once_and_returns_its_text(self):
        describe = mock.Mock(return_value=LLMResult('Fresh AI text.', True))
        r = self.endpoint(response_row(), describe)
        self.assertEqual(r.json(), {'from_ai': True, 'text': 'Fresh AI text.'})
        describe.assert_called_once()
        self.assertEqual(describe.call_args.args[:3], (7, SEMESTER, 'Challenged'))

    def test_endpoint_reports_an_ai_failure_quietly(self):
        r = self.endpoint(response_row(), mock.Mock(return_value=LLMResult('built-in text', False)))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {'from_ai': False})

    def test_endpoint_404_without_a_result(self):
        r = self.endpoint(None, mock.Mock())
        self.assertEqual(r.status_code, 404)

    def test_endpoint_is_post_only(self):
        self.assertEqual(self.endpoint(response_row(), mock.Mock(), method='get').status_code, 405)

    def test_endpoint_is_students_only(self):
        session = self.client.session
        session['role'] = 'authority'
        session.save()
        r = self.endpoint(response_row(), mock.Mock())
        self.assertEqual(r.status_code, 302)


@override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class StatusSafetyTextTests(StatusAsyncTests.__bases__[0]):
    """Support note links to the help page; every result shows the screening notice."""

    def setUp(self):
        StatusAsyncTests.setUp(self)

    page = StatusAsyncTests.page

    def test_support_note_mentions_999_and_links_to_the_help_page(self):
        html = self.page(response_row(status='Critical')).content.decode()
        self.assertIn('call 999', html)
        self.assertIn('href="/help-now/"', html)

    def test_screening_notice_shows_on_a_stable_result_too(self):
        row = response_row(status='Stable')
        row[SELF_HARM_COLUMN] = 0                   # item 9 answered "Not at all"
        html = self.page(row).content.decode()
        self.assertIn('not a diagnosis', html)
        self.assertNotIn('You are not alone', html)