"""Sprint 9: the "Needs attention" marker in the professional inbox, and who may see it."""
import re
from pathlib import Path
from unittest import mock

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings

from core.components import SELF_HARM_COLUMN
from core.views import professional

TEMPLATES = Path(__file__).resolve().parents[2] / 'templates'


def row(name, needs_attention, status='pending'):
    return {'id': 1, 'student_name': name, 'student_code': 'S1', 'department': 'CSE', 'status': status,
            'status_label': status.title(), 'status_badge': 'badge-pending', 'is_new': False,
            'final_status': 'Critical', 'created_at': None, 'scheduled_at': None,
            'needs_attention': needs_attention, 'detail_url': '/professional/appointments/1/'}


class MarkerSqlTests(SimpleTestCase):
    """The query is the privacy boundary, so pin down what it says."""

    def test_flag_uses_the_self_harm_column_and_only_for_open_requests(self):
        sql = professional._ROW_SELECT
        self.assertIn(f"q.{SELF_HARM_COLUMN} > 0", sql)
        self.assertIn("a.status IN ('pending', 'accepted') AND", sql)   # never after decline / release
        self.assertIn('COALESCE(', sql)                                  # a student with no result is not flagged
        self.assertIn('AS needs_attention', sql)

    def test_every_query_using_the_row_select_is_limited_to_one_professional(self):
        source = Path(professional.__file__).read_text(encoding='utf-8')
        for match in re.finditer(r'_ROW_SELECT \+ "([^"]*)"', source):
            self.assertIn('a.professional_id = %s', match.group(1))

    def test_pending_lists_put_flagged_students_first(self):
        source = Path(professional.__file__).read_text(encoding='utf-8')
        self.assertEqual(source.count('needs_attention DESC, a.is_new DESC, a.created_at DESC'), 2)


class MarkerTemplateTests(SimpleTestCase):

    def render(self, rows):
        return render_to_string('partials/appointment_table.html', {'rows': rows})

    def test_marker_shows_only_for_flagged_rows(self):
        html = self.render([row('Flagged Student', True), row('Other Student', False)])
        self.assertEqual(html.count('Needs attention'), 1)
        flagged_cell = html.split('Flagged Student')[1].split('</td>')[0]
        self.assertIn('Needs attention', flagged_cell)

    def test_marker_never_reveals_the_answer_itself(self):
        html = self.render([row('Flagged Student', True)])
        self.assertNotIn('Nearly every day', html)
        self.assertNotIn('phq9', html.lower())

    def test_marker_has_a_text_label_not_just_a_colour(self):
        self.assertIn('>Needs attention</span>', self.render([row('A', True)]))


class MarkerIsProfessionalOnlyTests(SimpleTestCase):

    def test_only_professional_templates_use_the_marker(self):
        users = {path.relative_to(TEMPLATES).as_posix()
                 for path in TEMPLATES.rglob('*.html') if 'needs_attention' in path.read_text(encoding='utf-8')}
        self.assertEqual(users, {'partials/appointment_table.html'})

    def test_the_marker_partial_is_only_included_by_professional_pages(self):
        for path in TEMPLATES.rglob('*.html'):
            if 'partials/appointment_table.html' in path.read_text(encoding='utf-8'):
                self.assertEqual(path.relative_to(TEMPLATES).parts[0], 'professional', path)

    def test_no_authority_or_admin_view_reads_the_self_harm_column_per_student(self):
        views = Path(professional.__file__).parent
        for name in ('authority.py', 'admin.py'):
            if (views / name).exists():
                text = (views / name).read_text(encoding='utf-8')
                self.assertNotIn('needs_attention', text, name)


@override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class InboxPageTests(TestCase):

    def setUp(self):
        patcher = mock.patch('core.views.auth._account_is_active', return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        session = self.client.session
        session.update({'user_id': 5, 'role': 'professional', 'user_name': 'Dr Test', 'email': 'p@x.edu'})
        session.save()

    def test_inbox_page_shows_the_marker_for_a_flagged_request(self):
        conn = mock.MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.side_effect = [{'semester': 'Fall 2026'}, {'pending': 2, 'active': 0, 'completed': 0}]
        cur.fetchall.return_value = [row('Flagged Student', True), row('Other Student', False)]
        with mock.patch('core.views.professional.connect_db', mock.Mock(return_value=conn)):
            html = self.client.get('/professional/appointments/', secure=True).content.decode()
        self.assertEqual(html.count('Needs attention'), 1)
        self.assertIn('Flagged Student', html)