"""No figure is shown for fewer than STATS_MIN_GROUP students (Sprint 12)."""
from pathlib import Path
from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from core.agents.analytics_agent import find_alerts
from core.agents.reset_agent import ResetAgent, build_stats_data
from core.components import STATS_MIN_GROUP
from core.tests.test_session_rule import Base, FakeDb
from core.utils import hide_small_groups, semester_trend, visible_alerts


def dept(name, total, critical=0):
    return {'department': name, 'total': total, 'stable': total - critical, 'challenged': 0, 'critical': critical,
            'at_risk_pct': round(100 * critical / total), 'is_at_risk': critical * 2 > total}


def overview(*departments, total=None):
    total = sum(d['total'] for d in departments) if total is None else total
    return {'total': total, 'split': [{'label': 'Critical', 'count': 1, 'pct': 1, 'fill': 'x', 'badge': 'b'}],
            'critical_pct': 50, 'at_risk_pct': 50, 'departments': list(departments),
            'symptoms': [{'label': 'poor sleep', 'count': 1, 'pct': 1}], 'self_harm_count': 1, 'self_harm_pct': 1}


def hidden(result):
    return sorted(d['department'] for d in result['departments'] if d.get('hidden'))


class HideTests(TestCase):
    def test_a_small_campus_total_hides_everything(self):
        for total in range(1, STATS_MIN_GROUP):
            result = hide_small_groups(overview(dept('CSE', total, 1)))
            self.assertTrue(result['too_few'], total)
            self.assertEqual((result['total'], result['split'], result['departments'], result['symptoms'],
                              result['self_harm_count']), (0, [], [], [], 0))

    def test_the_minimum_itself_is_shown_and_nothing_is_too_few(self):
        result = hide_small_groups(overview(dept('CSE', STATS_MIN_GROUP)))
        self.assertNotIn('too_few', result)
        self.assertEqual(hidden(result), [])
        self.assertNotIn('too_few', hide_small_groups(overview(total=0)))

    def test_one_small_department_takes_another_with_it(self):
        result = hide_small_groups(overview(dept('CSE', 20), dept('EEE', 8), dept('BBA', 1, 1)))
        self.assertEqual(hidden(result), ['BBA', 'EEE'])

    def test_hidden_departments_together_reach_the_minimum(self):
        result = hide_small_groups(overview(dept('A', 1), dept('B', 2), dept('C', 9), dept('D', 30)))
        self.assertEqual(hidden(result), ['A', 'B', 'C'])

    def test_two_small_departments_that_are_big_enough_together_hide_alone(self):
        result = hide_small_groups(overview(dept('A', 3), dept('B', 4), dept('C', 30)))
        self.assertEqual(hidden(result), ['A', 'B'])

    def test_hidden_rows_carry_no_numbers(self):
        result = hide_small_groups(overview(dept('A', 1, 1), dept('B', 9)))
        for row in result['departments']:
            self.assertEqual(sorted(row), ['department', 'hidden', 'is_at_risk'])

    def test_applying_it_twice_changes_nothing_and_the_input_is_untouched(self):
        for raw in (overview(dept('A', 1), dept('B', 9), dept('C', 30)), overview(dept('A', 2))):
            before = str(raw)
            once = hide_small_groups(raw)
            self.assertEqual(hide_small_groups(once), once)
            self.assertEqual(str(raw), before)

    def test_trend_blanks_small_semesters(self):
        rows = [{'semester': 'S1', 'total': 4, 'stable': 3, 'challenged': 0, 'critical': 1},
                {'semester': 'S2', 'total': 5, 'stable': 4, 'challenged': 0, 'critical': 1}]
        small, big = semester_trend(FakeDb(('FROM questionnaire_responses', rows)).connect()().cursor())
        self.assertTrue(small['hidden'])
        self.assertEqual((small['total'], small['critical'], small.get('at_risk_pct')), (None, None, None))
        self.assertEqual(big['critical_pct'], 20)

    def test_stored_alerts_for_hidden_departments_are_dropped(self):
        shown = hide_small_groups(overview(dept('A', 1), dept('B', 9), dept('C', 30)))
        alerts = [{'department': None}, {'department': 'A'}, {'department': 'B'}, {'department': 'C'},
                  {'department': 'GONE'}]
        self.assertEqual([a['department'] for a in visible_alerts(alerts, shown)], [None, 'C'])
        self.assertEqual(visible_alerts(alerts, {'too_few': True}), [])

    def test_new_alerts_and_summaries_never_name_a_hidden_department(self):
        raw = overview(dept('A', 3, 3), dept('B', 6, 6), dept('C', 30))
        self.assertEqual([a for a in find_alerts('S', raw) if a['alert_type'] == 'department_at_risk'], [])
        self.assertEqual(build_stats_data('S', raw)['top_department'], 'C')

    def test_no_ai_summary_of_a_tiny_semester(self):
        llm = mock.Mock()
        text, from_ai = ResetAgent(llm=llm)._summary({'semester': 'S', 'total': 2})
        self.assertIn('too few', text)
        self.assertFalse(from_ai)
        llm.chat_with_strategy.assert_not_called()

    def test_views_never_use_the_unfiltered_figures(self):
        views = Path(__file__).resolve().parent.parent / 'views'
        for path in views.glob('*.py'):
            text = path.read_text(encoding='utf-8')
            self.assertNotRegex(text, r'(?<!public_)semester_overview\(', path.name)


class PageBase(Base):
    role = 'authority'
    target = 'core.views.authority.connect_db'

    def setUp(self):
        super().setUp()
        cache.clear()

    def page(self, url, raw, alerts=()):
        self.use(('FROM analytics_alerts', [dict(a) for a in alerts]),
                 ('SELECT llm_summary', {'llm_summary': 'SECRET SUMMARY', 'compiled_at': None}))
        module = self.target.rsplit('.', 1)[0]
        with mock.patch(module + '.get_current_semester', return_value='Fall'), \
             mock.patch(module + '.list_semesters', return_value=['Fall'], create=True), \
             mock.patch('core.utils.semester_overview', return_value=raw), \
             mock.patch('core.agents.analytics_agent.AnalyticsAgent.run', return_value=0):
            return self.client.get(url, secure=True).content.decode()


ALERT = {'alert_type': 'department_at_risk', 'message': 'BBA IS STRUGGLING', 'department': 'BBA', 'dismissed': False,
         'id': 1, 'created_at': None}


class AuthorityPageTests(PageBase):
    def test_stats_hides_a_small_department_and_its_alert(self):
        raw = overview(dept('BBA', 1, 1), dept('CSE', 9), dept('EEE', 30))
        html = self.page('/authority/stats/', raw, [ALERT])
        self.assertIn('Hidden to protect students', html)
        self.assertNotIn('BBA IS STRUGGLING', html)

    def test_stats_with_a_tiny_campus_shows_no_figures_or_summary(self):
        html = self.page('/authority/stats/', overview(dept('BBA', 2, 1)), [ALERT])
        self.assertIn('Fewer than 5 students', html)
        for leak in ('BBA', 'SECRET SUMMARY', 'poor sleep', 'Poor sleep'):
            self.assertNotIn(leak, html)

    def test_dashboard_hides_them_too(self):
        html = self.page('/authority/dashboard/', overview(dept('BBA', 1, 1), dept('CSE', 9)), [ALERT])
        self.assertNotIn('BBA', html)
        html = self.page('/authority/dashboard/', overview(dept('BBA', 2, 1)))
        self.assertIn('Under 5', html)


class ProfessionalPageTests(PageBase):
    role = 'professional'
    target = 'core.views.professional.connect_db'

    def test_professional_stats_follow_the_same_rule(self):
        raw = overview(dept('BBA', 1, 1), dept('CSE', 9), dept('EEE', 30))
        html = self.page('/professional/stats/', raw, [ALERT])
        self.assertIn('Hidden to protect students', html)
        self.assertNotIn('BBA IS STRUGGLING', html)
        self.assertIn('Fewer than 5 students', self.page('/professional/stats/', overview(dept('BBA', 2))))