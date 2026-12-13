"""/health/ page and the setup_db command."""
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings

from core.components import BAYMAX_TABLES, DJANGO_TABLES


def fake_db(rows=None, boom=False):
    """A stand-in for core.views.auth.connect_db()."""
    conn = mock.MagicMock()
    if boom:
        return mock.Mock(side_effect=RuntimeError('db password is hunter2'))
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = [{'table_name': n} for n in rows]
    return mock.Mock(return_value=conn)


@override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)
class HealthTests(SimpleTestCase):
    ALL = list(BAYMAX_TABLES + DJANGO_TABLES)

    def get(self, connect, method='get'):
        with mock.patch('core.views.auth.connect_db', connect):
            return getattr(self.client, method)('/health/', secure=True)

    def test_ok_when_every_table_is_there(self):
        r = self.get(fake_db(self.ALL))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['status'], 'ok')
        self.assertEqual(r.json()['tables'], 13)
        self.assertEqual(r['Cache-Control'], 'no-store')

    def test_503_and_names_missing_tables(self):
        r = self.get(fake_db([n for n in self.ALL if n not in ('django_session', 'baymax_cache')]))
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()['missing_tables'], ['django_session', 'baymax_cache'])

    def test_503_when_the_database_is_down_without_leaking_the_error(self):
        r = self.get(fake_db(boom=True))
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json(), {'status': 'down', 'database': 'unreachable'})
        self.assertNotIn('hunter2', r.content.decode())

    def test_head_works_and_post_is_refused(self):
        self.assertEqual(self.get(fake_db(self.ALL), 'head').status_code, 200)
        self.assertEqual(self.get(fake_db(self.ALL), 'post').status_code, 405)

    def test_no_sign_in_needed(self):
        self.assertEqual(self.get(fake_db(self.ALL)).status_code, 200)


class SetupDbTests(TestCase):

    def run_command(self, domain):
        out = StringIO()
        with override_settings(SITE_DOMAIN=domain):
            call_command('setup_db', stdout=out)
        return out.getvalue()

    def test_sets_the_site_address(self):
        from django.contrib.sites.models import Site
        text = self.run_command('example-baymax.vercel.app')
        site = Site.objects.get(pk=1)
        self.assertEqual((site.domain, site.name), ('example-baymax.vercel.app', 'Baymax'))
        self.assertIn('Done.', text)

    def test_safe_to_run_twice(self):
        self.run_command('a.vercel.app')
        self.run_command('b.vercel.app')
        from django.contrib.sites.models import Site
        self.assertEqual(Site.objects.count(), 1)
        self.assertEqual(Site.objects.get(pk=1).domain, 'b.vercel.app')

    def test_refuses_an_empty_or_url_shaped_domain(self):
        for bad in ('', '  ', 'https://x.vercel.app', 'x.vercel.app/'):
            with self.assertRaises(CommandError):
                self.run_command(bad)