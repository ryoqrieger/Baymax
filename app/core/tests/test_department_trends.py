"""Departments over time and the CSV download follow the small-group rule (Sprint 12)."""
import csv
import io

from django.test import SimpleTestCase

from core.tests.test_session_rule import Base, FakeDb
from core.utils import CSV_HEADER, department_history, department_table, figures_csv_rows


def row(semester, department, total, critical=0):
    return {'semester': semester, 'department': department, 'total': total,
            'stable': total - critical, 'challenged': 0, 'critical': critical}


def rows():
    # Fall: ECO is small, so BBA is hidden with it. Spring: everything is shown. Summer: too few at all.
    return [row('Fall', 'BBA', 5, 1), row('Fall', 'CSE', 9, 3), row('Fall', 'ECO', 3, 3),
            row('Spring', 'CSE', 10, 5),
            row('Summer', 'ECO', 2, 2)]


def history():
    return department_history(FakeDb(('GROUP BY q.semester', rows())).connect()().cursor())


TREND = [
    {'semester': 'Fall', 'total': 17, 'stable': 10, 'challenged': 0, 'critical': 7, 'at_risk_pct': 41},
    {'semester': 'Spring', 'total': 10, 'stable': 5, 'challenged': 0, 'critical': 5, 'at_risk_pct': 50},
    {'semester': 'Summer', 'hidden': True, 'total': None},
]


class HistoryTests(SimpleTestCase):
    def test_each_semester_hides_like_its_own_page(self):
        figures = dict(history())
        self.assertEqual([d['department'] for d in figures['Fall']['departments'] if d.get('hidden')], ['BBA', 'ECO'])
        self.assertEqual(figures['Spring']['departments'][0]['at_risk_pct'], 50)
        self.assertTrue(figures['Summer']['too_few'])

    def test_the_grid(self):
        grid = department_table(history())
        self.assertEqual(grid['semesters'], ['Fall', 'Spring', 'Summer'])
        cells = {r['department']: r['cells'] for r in grid['rows']}
        self.assertEqual(sorted(cells), ['BBA', 'CSE', 'ECO'])
        self.assertTrue(cells['ECO'][0]['hidden'])
        self.assertIsNone(cells['ECO'][1])                      # no check-ins that semester
        self.assertTrue(cells['ECO'][2]['hidden'])              # the whole semester is too small
        self.assertEqual(cells['CSE'][0]['total'], 9)

    def test_csv_rows_carry_no_numbers_for_hidden_groups(self):
        table = figures_csv_rows(TREND, history())
        self.assertEqual(table[0], CSV_HEADER)
        lines = {(r[0], r[1]): r for r in table[1:]}
        self.assertEqual(lines['Fall', 'ECO'][2:7], ('', '', '', '', ''))
        self.assertEqual(lines['Fall', 'BBA'][2:7], ('', '', '', '', ''))
        self.assertEqual(lines['Fall', 'CSE'][2:7], (9, 6, 0, 3, 33))
        self.assertEqual(lines['Summer', 'All students'][2:7], ('', '', '', '', ''))
        self.assertNotIn(('Summer', 'ECO'), lines)


class PageAndDownloadTests(Base):
    role = 'authority'
    target = 'core.views.authority.connect_db'
    URL = '/authority/stats/figures.csv'

    def answers(self):
        trend = [dict(r) for r in TREND if not r.get('hidden')]
        return (('GROUP BY q.semester, sc.start_date, s.department', rows()),
                ('GROUP BY q.semester, sc.start_date ORDER BY', trend))

    def test_the_download_is_a_csv_file_with_hidden_groups_blank(self):
        self.use(*self.answers())
        response = self.client.get(self.URL, secure=True)
        self.assertEqual(response['Content-Type'], 'text/csv; charset=utf-8')
        self.assertIn('attachment; filename="baymax-figures.csv"', response['Content-Disposition'])
        table = list(csv.reader(io.StringIO(response.content.decode('utf-8'))))
        self.assertEqual(table[0], list(CSV_HEADER))
        eco = next(r for r in table if r[:2] == ['Fall', 'ECO'])
        self.assertEqual(eco[2:], ['', '', '', '', '', 'hidden to protect students'])

    def test_the_stats_page_shows_the_grid_and_the_link(self):
        self.use(*self.answers())
        from unittest import mock
        with mock.patch('core.views.authority.get_current_semester', return_value=None), \
             mock.patch('core.views.authority.list_semesters', return_value=[]):
            html = self.client.get('/authority/stats/', secure=True).content.decode()
        self.assertIn('Departments over time', html)
        self.assertIn('<td>33% of 9</td>', html)
        self.assertIn('<td>Hidden</td>', html)
        self.assertIn(self.URL, html)

    def test_only_an_authority_can_download_and_only_with_get(self):
        self.use()
        self.assertEqual(self.client.post(self.URL, secure=True).status_code, 405)
        for role in ('student', 'professional', 'admin_it'):
            session = self.client.session
            session['role'] = role
            session.save()
            response = self.client.get(self.URL, secure=True)
            self.assertEqual(response.status_code, 302, role)
        self.assertEqual(self.db.matching('questionnaire_responses'), [])