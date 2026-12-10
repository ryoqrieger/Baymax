"""Per-request database connection and the Server-Timing header (Sprint 8)."""
import time

from core import request_db


class RequestDatabaseMiddleware:
    """
    Share one connection for the whole request (see core/request_db.py) and report timings.

    The Server-Timing header shows up in the browser's dev tools (Network tab, Timing):
        app    total time spent in Django for this request
        dbconn time spent opening database connections, with how many were opened
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        started = time.perf_counter()
        request_db.begin_request()
        try:
            response = self.get_response(request)
        finally:
            opened, open_seconds = request_db.end_request()
        total_ms = (time.perf_counter() - started) * 1000
        response['Server-Timing'] = 'app;dur=%.1f, dbconn;dur=%.1f;desc="%d opened"' % (
            total_ms, open_seconds * 1000, opened)
        return response