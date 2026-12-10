"""One shared database connection per request, and the Server-Timing header."""
from unittest import mock

from django.http import HttpResponse
from django.test import SimpleTestCase
from django.test import RequestFactory

from core import request_db
from core.db import connect_db
from core.middleware import RequestDatabaseMiddleware


def fake_connection():
    conn = mock.MagicMock()
    conn.closed = 0
    return conn


class SharedConnectionTests(SimpleTestCase):

    def run_request(self, view, connect):
        middleware = RequestDatabaseMiddleware(view)
        with mock.patch('core.db.psycopg2.connect', connect):
            return middleware(RequestFactory().get('/'))

    def test_many_calls_in_one_request_open_one_connection(self):
        connect = mock.Mock(side_effect=lambda **kw: fake_connection())

        def view(request):
            for _ in range(4):                     # session check, nav badge, the view, a helper
                conn = connect_db()
                conn.close()
            return HttpResponse('ok')

        self.run_request(view, connect)
        self.assertEqual(connect.call_count, 1)

    def test_close_rolls_back_but_keeps_the_connection_open(self):
        real = fake_connection()

        def view(request):
            conn = connect_db()
            conn.close()
            conn.close()                           # closing twice is harmless
            return HttpResponse('ok')

        self.run_request(view, mock.Mock(return_value=real))
        real.rollback.assert_called_once()
        real.close.assert_called_once()            # really closed once, by the middleware

    def test_commit_passes_through(self):
        real = fake_connection()

        def view(request):
            conn = connect_db()
            conn.commit()
            conn.close()
            return HttpResponse('ok')

        self.run_request(view, mock.Mock(return_value=real))
        real.commit.assert_called_once()

    def test_a_second_holder_gets_a_private_connection(self):
        made = []

        def connect(**kw):
            made.append(fake_connection())
            return made[-1]

        def view(request):
            outer = connect_db()
            inner = connect_db()                   # outer is still open: must not share its transaction
            inner.close()
            outer.close()
            return HttpResponse('ok')

        self.run_request(view, connect)
        self.assertEqual(len(made), 2)
        made[1].close.assert_called_once()         # the private one is really closed
        made[0].close.assert_called_once()

    def test_the_shared_connection_is_closed_even_if_the_view_crashes(self):
        real = fake_connection()

        def view(request):
            connect_db()
            raise RuntimeError('boom')

        with self.assertRaises(RuntimeError):
            self.run_request(view, mock.Mock(return_value=real))
        real.close.assert_called_once()
        self.assertFalse(getattr(request_db._state, 'active', False))

    def test_outside_a_request_every_call_is_its_own_connection(self):
        made = []

        def connect(**kw):
            made.append(fake_connection())
            return made[-1]

        with mock.patch('core.db.psycopg2.connect', connect):
            connect_db().close()
            connect_db().close()
        self.assertEqual(len(made), 2)
        for conn in made:
            conn.close.assert_called_once()

    def test_a_dropped_shared_connection_is_reopened(self):
        made = []

        def connect(**kw):
            made.append(fake_connection())
            return made[-1]

        def view(request):
            connect_db().close()
            made[0].closed = 2                     # the server hung up
            connect_db().close()
            return HttpResponse('ok')

        self.run_request(view, connect)
        self.assertEqual(len(made), 2)

    def test_server_timing_header_reports_the_connection_count(self):
        def view(request):
            connect_db().close()
            connect_db().close()
            return HttpResponse('ok')

        response = self.run_request(view, mock.Mock(side_effect=lambda **kw: fake_connection()))
        header = response['Server-Timing']
        self.assertIn('app;dur=', header)
        self.assertIn('dbconn;dur=', header)
        self.assertIn('desc="1 opened"', header)