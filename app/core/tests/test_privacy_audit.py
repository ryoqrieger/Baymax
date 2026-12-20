"""
Sprint 9: privacy audit across the four portals.

These tests read the code itself (SQL strings and templates), so a future change that quietly
lets an authority or admin page see one student's answers, or lets a student page read someone
else's results, fails here before it ships.
"""
import ast
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings

from core.components import QUESTION_COLS

APP = Path(__file__).resolve().parents[2]
VIEWS = APP / 'core' / 'views'
TEMPLATES = APP / 'templates'

ANSWER_WORDS = tuple(QUESTION_COLS) + ('status_description',)
IDENTITY_WORDS = ('full_name', 'email', 'student_code')


def _flatten(node):
    """The text of a SQL argument: string pieces joined, f-string holes shown as {}."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return ''.join(part.value if isinstance(part, ast.Constant) else '{}' for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _flatten(node.left) + _flatten(node.right)
    return ''


def sql_statements(path):
    """Every string passed as the first argument of a .execute(...) call in the file."""
    tree = ast.parse(Path(path).read_text(encoding='utf-8'))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == 'execute' and node.args:
            text = _flatten(node.args[0])
            if text:
                found.append(' '.join(text.split()))
    return found


def mentions(sql, table):
    return table in sql


class AuthorityAndAdminSeeOnlyAggregatesTests(SimpleTestCase):

    def test_authority_and_admin_views_never_read_individual_answers(self):
        for name in ('authority.py', 'admin.py'):
            for sql in sql_statements(VIEWS / name):
                if mentions(sql, 'questionnaire_responses'):
                    self.assertIn('COUNT(', sql, f'{name}: only counts may touch results: {sql}')
                for word in ANSWER_WORDS:
                    self.assertNotIn(word, sql, f'{name} reads {word}: {sql}')

    def test_shared_stats_queries_are_aggregates_without_names(self):
        for sql in sql_statements(APP / 'core' / 'utils.py'):
            if not mentions(sql, 'questionnaire_responses'):
                continue
            if sql.startswith('SELECT semester FROM semester_schedule'):      # list of semester names only
                continue
            self.assertTrue('COUNT(' in sql or 'SUM(' in sql, f'not an aggregate: {sql}')
            self.assertNotIn('status_description', sql)
            for word in IDENTITY_WORDS:
                self.assertNotIn(word, sql, f'{word} next to results: {sql}')

    def test_analytics_agent_reads_only_counts(self):
        for sql in sql_statements(APP / 'core' / 'agents' / 'analytics_agent.py'):
            if mentions(sql, 'questionnaire_responses'):
                self.assertNotIn('status_description', sql)
                for word in IDENTITY_WORDS:
                    self.assertNotIn(word, sql)

    def test_authority_and_admin_templates_have_no_per_student_result_fields(self):
        banned = ('answers', 'groups', 'status_description', 'needs_attention', 'flagged', 'phq9', 'scores')
        for folder in ('authority', 'admin'):
            for path in (TEMPLATES / folder).glob('*.html'):
                text = path.read_text(encoding='utf-8')
                for word in banned:
                    self.assertNotIn('{{ %s' % word, text, f'{path.name} prints {word}')
                    self.assertNotIn('.%s' % word, text, f'{path.name} reads {word}')

    def test_the_item_nine_marker_exists_only_in_the_professional_partial(self):
        for path in TEMPLATES.rglob('*.html'):
            if 'needs_attention' in path.read_text(encoding='utf-8'):
                self.assertEqual(path.name, 'appointment_table.html')


class StudentsSeeOnlyTheirOwnDataTests(SimpleTestCase):

    def test_every_student_query_on_results_or_appointments_is_scoped_to_the_student(self):
        checked = 0
        for sql in sql_statements(VIEWS / 'student.py'):
            if mentions(sql, 'questionnaire_responses') or mentions(sql, 'appointments'):
                checked += 1
                self.assertIn('student_id', sql, f'student query not scoped to the student: {sql}')
        self.assertGreater(checked, 5)          # make sure this audit is really looking at queries

    def test_the_description_endpoint_uses_the_signed_in_student_only(self):
        source = (VIEWS / 'student.py').read_text(encoding='utf-8')
        start = source.index('def status_description')
        body = source[start:source.index('\n@login_required_role', start)]
        self.assertIn("request.session['user_id']", body)
        self.assertNotIn('request.POST', body)
        self.assertNotIn('request.GET', body)


class ProfessionalsSeeOnlyOpenRequestsTests(TestCase):

    def setUp(self):
        patcher = mock.patch('core.views.auth._account_is_active', return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        session = self.client.session
        session.update({'user_id': 5, 'role': 'professional', 'user_name': 'Dr Test', 'email': 'p@x.edu'})
        session.save()

    def detail(self, appointment):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect = [appointment, {'semester': 'Fall 2026'}, None]
        with override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False), \
             mock.patch('core.views.professional.connect_db', mock.Mock(return_value=conn)):
            response = self.client.get('/professional/appointments/9/', secure=True)
        statements = [call.args[0] for call in cur.execute.call_args_list]
        return response, statements

    def appointment(self, status):
        return {'id': 9, 'status': status, 'is_new': False, 'created_at': None, 'scheduled_at': None,
                'student_id': 31, 'student_name': 'S', 'department': 'CSE', 'student_code': 'S1'}

    def test_a_declined_or_released_student_has_no_answers_loaded(self):
        for status in ('declined', 'completed'):
            response, statements = self.detail(self.appointment(status))
            self.assertEqual(response.status_code, 200)
            self.assertFalse(any('questionnaire_responses' in s for s in statements), status)

    def test_an_open_request_does_load_the_answers(self):
        _, statements = self.detail(self.appointment('pending'))
        self.assertTrue(any('questionnaire_responses' in s for s in statements))

    def test_another_professionals_request_is_a_404(self):
        response, statements = self.detail(None)
        self.assertEqual(response.status_code, 404)
        self.assertFalse(any('questionnaire_responses' in s for s in statements))

    def test_the_ownership_check_is_in_the_query(self):
        source = (VIEWS / 'professional.py').read_text(encoding='utf-8')
        self.assertIn('WHERE a.id = %s AND a.professional_id = %s', source)


@override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class PublicPagesShowNoDataTests(TestCase):

    def test_help_now_never_touches_the_database(self):
        with mock.patch('core.views.auth.connect_db', mock.Mock(side_effect=AssertionError('DB used'))):
            self.assertEqual(self.client.get('/help-now/', secure=True).status_code, 200)

    def test_health_shows_table_counts_and_names_only(self):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = []
        with mock.patch('core.views.auth.connect_db', mock.Mock(return_value=conn)):
            body = self.client.get('/health/', secure=True).json()
        self.assertEqual(set(body), {'status', 'database', 'missing_tables'})