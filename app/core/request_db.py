"""
One database connection per web request (Sprint 8).

Before this, every call to connect_db() opened a brand-new connection to Neon, and a
single page did that three or four times (session check, nav badge, the view itself).
Opening a TLS connection to a far-away database costs real time, so now:

  * RequestDatabaseMiddleware (core/middleware.py) calls begin_request() / end_request().
  * Inside a request, core.db.connect_db() hands out ONE shared connection through
    checkout(). The view's own conn.close() just rolls back anything uncommitted, which
    is exactly what closing a real connection would have done to it.
  * If the shared connection is already checked out (one piece of code calling another
    while both hold a connection), the second caller gets its own private connection, so
    two transactions never get mixed.
  * Outside a request (management commands, tests, scripts) nothing changes: every call
    opens and really closes its own connection.
"""
import threading

_state = threading.local()


class RequestConnection:
    """Looks like a psycopg2 connection; close() gives it back instead of closing it."""

    def __init__(self, real):
        self._real = real
        self._given_back = False

    def __getattr__(self, name):
        return getattr(self._real, name)

    def close(self):
        if self._given_back:
            return
        self._given_back = True
        try:
            if not self._real.closed:
                self._real.rollback()      # same effect as closing: uncommitted work is dropped
        finally:
            _state.busy = False


def begin_request():
    _state.active = True
    _state.conn = None
    _state.busy = False
    _state.opened = 0
    _state.open_seconds = 0.0


def end_request():
    """Really close the shared connection. Returns (connections opened, seconds spent opening)."""
    conn = getattr(_state, 'conn', None)
    opened = getattr(_state, 'opened', 0)
    seconds = getattr(_state, 'open_seconds', 0.0)
    _state.active = False
    _state.conn = None
    _state.busy = False
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    return opened, seconds


def checkout(open_new, clock):
    """
    The shared connection for this request, or None when the caller should open its own
    (no request running, or the shared one is already in use).
    `open_new` opens a raw connection; `clock` is time.perf_counter (passed in so tests can fake it).
    """
    if not getattr(_state, 'active', False) or _state.busy:
        return None
    conn = _state.conn
    if conn is None or conn.closed:
        started = clock()
        conn = open_new()
        _state.open_seconds += clock() - started
        _state.opened += 1
        _state.conn = conn
    _state.busy = True
    return RequestConnection(conn)