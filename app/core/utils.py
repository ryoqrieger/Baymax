"""
Shared helpers (architecture rule 6: all shared helpers live here).
Sprint 4 adds get_page_range() for pagination.
"""
import hashlib
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core import signing

from django.urls import NoReverseMatch, reverse

from core.db import connect_db

from core.components import (
    STATS_MIN_GROUP,
    APPOINTMENT_CANCELLED_BADGE,
    APPOINTMENT_STATUS_BADGES,
    PASSWORD_LINK_SALT,
    PASSWORD_LINK_TTL_SECONDS,
    ALERT_TYPE_LABELS,
    DEPARTMENT_AT_RISK_PCT,
    STATS_TOP_SYMPTOMS,
    SYMPTOM_LABELS,
    STATUS_CHALLENGED,
    STATUS_CRITICAL,
    STATUS_STABLE,
    GAD_BANDS,
    PHQ_BANDS,
    PSS_BANDS,
    PSS_REVERSED_COLUMNS,
    QUESTIONS,
    SCALE_MAX_SCORES,
    SCALE_TITLES,
    SELF_HARM_COLUMN,
    PAGE_SIZE,
    PAGE_WINDOW,
    ROLE_DASHBOARD,
    ROLE_PROFESSIONAL,
    ROLE_LABELS,
    ROLE_NAV,
    ROLE_TINT,
)


def safe_reverse(name, **kwargs):
    """reverse() that returns None instead of raising when a URL isn't built yet."""
    try:
        return reverse(name, kwargs=kwargs or None)
    except NoReverseMatch:
        return None


# ── Pagination ────────────────────────────────────────────────────────────────

def parse_page(request) -> int:
    """The ?page= value as a positive int. Anything invalid means page 1."""
    try:
        page = int(request.GET.get('page', 1))
    except (TypeError, ValueError):
        return 1
    return page if page >= 1 else 1


def total_pages_for(total_rows: int, page_size: int = PAGE_SIZE) -> int:
    """How many pages `total_rows` need (an empty list still has 1 page)."""
    return max(1, -(-total_rows // page_size))


def get_page_range(current: int, total_pages: int, window: int = PAGE_WINDOW) -> list:
    """
    Page numbers to show, with None where numbers are skipped (shown as "…").
    Always includes the first and last page and `window` pages around the current one.
        get_page_range(10, 20) -> [1, None, 8, 9, 10, 11, 12, None, 20]
    """
    shown = {1, total_pages}
    shown.update(range(max(1, current - window), min(total_pages, current + window) + 1))
    pages, previous = [], 0
    for number in sorted(shown):
        if number - previous > 1:
            pages.append(None)
        pages.append(number)
        previous = number
    return pages


def count_new_requests(professional_id: int) -> int:
    """Appointment requests this professional has not opened yet (the notification badge)."""
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM appointments "
                "WHERE professional_id = %s AND status = 'pending' AND is_new = TRUE",
                (professional_id,),
            )
            return cur.fetchone()['n']
    finally:
        conn.close()


def mask_email(email: str) -> str:
    """'alex.johnson@gmail.com' -> 'a***@gmail.com' (for on-screen confirmation)."""
    local, _, domain = email.partition('@')
    if not domain:
        return email
    return f"{local[:1]}***@{domain}"


def nav_context(request):
    """
    Template context processor: everything base.html needs for the navbar.

    Reads the session keys set at login (Sprint 1):
        request.session['role']       one of the ROLE_* values
        request.session['user_name']  display name
    """
    session = getattr(request, 'session', None)
    role = session.get('role') if session is not None else None
    user_name = session.get('user_name', '') if session is not None else ''

    new_requests = 0
    if role == ROLE_PROFESSIONAL and session.get('user_id'):
        try:
            new_requests = count_new_requests(session['user_id'])
        except Exception:      # a badge must never break a page
            new_requests = 0

    nav_items = []
    for label, url_name in ROLE_NAV.get(role, []):
        url = safe_reverse(url_name)
        if url is None:
            continue
        nav_items.append({
            'label': label,
            'url': url,
            'active': request.path == url or (url != '/' and request.path.startswith(url)),
            'badge': new_requests if url_name == 'professional_appointments' else 0,
            'urgent': url_name == 'help_now',
        })

    home_url = safe_reverse(ROLE_DASHBOARD.get(role, '')) or safe_reverse('landing') or '/'

    return {
        'role': role,
        'role_label': ROLE_LABELS.get(role, ''),
        'user_name': user_name,
        'role_tint': ROLE_TINT.get(role, 'bg-gradient-soft'),
        'nav_items': nav_items,
        'home_url': home_url,
        'login_url': safe_reverse('login'),
        'help_now_url': safe_reverse('help_now'),
        'logout_url': safe_reverse('logout'),
        'password_url': safe_reverse('change_password'),
        'current_year': date.today().year,
    }


# ── Assessment scoring (shared by the AI layer and the professional portal) ──

def band_word(total: int, bands) -> str:
    """The level word for a scale total, e.g. band_word(12, GAD_BANDS) -> 'moderate'."""
    for minimum, word in bands:
        if total >= minimum:
            return word
    return bands[-1][1]


def scale_scores(answers: dict) -> list:
    """Totals and level words for the three scales (PSS items 5-8 are reverse-scored)."""
    pss = sum((4 - answers[c]) if c in PSS_REVERSED_COLUMNS else answers[c]
              for c in answers if c.startswith('pss'))
    gad = sum(answers[c] for c in answers if c.startswith('gad'))
    phq = sum(answers[c] for c in answers if c.startswith('phq'))
    rows = []
    for scale, total, bands in (('PSS-10', pss, PSS_BANDS), ('GAD-7', gad, GAD_BANDS), ('PHQ-9', phq, PHQ_BANDS)):
        rows.append({
            'scale': scale,
            'title': SCALE_TITLES[scale],
            'total': total,
            'max': SCALE_MAX_SCORES[scale],
            'level': band_word(total, bands),
        })
    return rows


def answer_groups(answers: dict) -> list:
    """All 26 answers grouped by scale: [{'title', 'items': [{number, text, answer, flagged}]}]."""
    groups = {}
    for question in QUESTIONS:
        value = answers[question['column']]
        label = next(text for number, text in question['options'] if number == value)
        group = groups.setdefault(question['scale'], {'title': f"{question['scale_title']} ({question['scale']})", 'items': []})
        group['items'].append({
            'number': question['number'],
            'text': question['text'],
            'answer': label,
            'flagged': question['column'] == SELF_HARM_COLUMN and value > 0,
        })
    return list(groups.values())


def percent(part, whole) -> int:
    """part as a whole-number percentage of whole (0 when whole is 0)."""
    return round(part * 100 / whole) if whole else 0


# ── Semester statistics (shared by the professional and authority portals) ───

def _symptom_thresholds() -> dict:
    """column -> the lowest answer that counts as "halfway up the scale" (e.g. 2 on a 0-4 or 0-3 scale)."""
    thresholds = {}
    for question in QUESTIONS:
        column = question['column']
        if column in SYMPTOM_LABELS:
            top = max(question['valid_values'])
            thresholds[column] = min(v for v in question['valid_values'] if v / top >= 0.5)
    return thresholds


def list_semesters(cur) -> list:
    """Semester names that have check-ins (plus the current one), newest first."""
    cur.execute(
        "SELECT semester FROM semester_schedule "
        "WHERE is_current OR semester IN (SELECT DISTINCT semester FROM questionnaire_responses) "
        "ORDER BY start_date DESC"
    )
    return [row['semester'] for row in cur.fetchall()]


def pick_semester(requested, semesters, current):
    """The ?semester= value if it is a known semester, otherwise the current (or newest) one."""
    if requested in semesters:
        return requested
    return current or (semesters[0] if semesters else None)


def semester_overview_empty() -> dict:
    return {'total': 0, 'split': [], 'departments': [], 'symptoms': [], 'self_harm_count': 0, 'self_harm_pct': 0}


def hide_small_groups(overview: dict) -> dict:
    """
    The same figures with every group under STATS_MIN_GROUP taken out, so nobody's
    status can be worked out from them. Safe to apply twice. Returns a new dict.

    A campus total under the minimum hides everything. A small department is hidden,
    and more are hidden with it until the hidden ones hold at least two departments
    and STATS_MIN_GROUP students: otherwise "campus minus the visible rows" would
    give the small one away.
    """
    total = overview.get('total', 0)
    if overview.get('too_few') or 0 < total < STATS_MIN_GROUP:
        return {**semester_overview_empty(), 'too_few': True}

    rows = overview.get('departments', [])
    by_size = sorted(rows, key=lambda row: (row.get('total') or 0, row['department']))
    hidden = {row['department'] for row in rows if row.get('hidden') or row['total'] < STATS_MIN_GROUP}
    for row in by_size:
        if not hidden:
            break
        held = sum(r.get('total') or 0 for r in rows if r['department'] in hidden)
        already = any(r.get('hidden') for r in rows)          # second pass: nothing left to add
        if already or (len(hidden) >= 2 and held >= STATS_MIN_GROUP):
            break
        hidden.add(row['department'])

    departments = [
        {'department': row['department'], 'hidden': True, 'is_at_risk': False}
        if row['department'] in hidden else row
        for row in rows
    ]
    return {**overview, 'departments': departments}


def public_overview(cur, semester) -> dict:
    """The figures that may be shown on a page. Views use this, never semester_overview."""
    return hide_small_groups(semester_overview(cur, semester))


def visible_alerts(alerts: list, overview: dict) -> list:
    """Drop stored department alerts whose department is hidden now (their text holds figures)."""
    shown = {row['department'] for row in overview.get('departments', []) if not row.get('hidden')}
    return [alert for alert in alerts
            if not overview.get('too_few') and (not alert.get('department') or alert['department'] in shown)]


def semester_overview(cur, semester) -> dict:
    """
    Complete campus-wide figures (small groups included) for storing and for alerts. Three queries:
    status split, per department, and every symptom at once (one aggregated query).
    """
    thresholds = _symptom_thresholds()
    # Column names and thresholds are constants from components.py, never user input.
    symptom_sql = ', '.join(f'COUNT(*) FILTER (WHERE {c} >= {t}) AS {c}' for c, t in thresholds.items())

    cur.execute(
        "SELECT COUNT(*) AS total, "
        "  COUNT(*) FILTER (WHERE final_status = 'Stable')     AS stable, "
        "  COUNT(*) FILTER (WHERE final_status = 'Challenged') AS challenged, "
        "  COUNT(*) FILTER (WHERE final_status = 'Critical')   AS critical "
        "FROM questionnaire_responses WHERE semester = %s",
        (semester,),
    )
    totals = cur.fetchone()
    total = totals['total']
    if not total:
        return semester_overview_empty()

    cur.execute(
        "SELECT s.department, COUNT(*) AS total, "
        "  COUNT(*) FILTER (WHERE q.final_status = 'Stable')     AS stable, "
        "  COUNT(*) FILTER (WHERE q.final_status = 'Challenged') AS challenged, "
        "  COUNT(*) FILTER (WHERE q.final_status = 'Critical')   AS critical "
        "FROM questionnaire_responses q JOIN students s ON s.user_id = q.student_id "
        "WHERE q.semester = %s GROUP BY s.department ORDER BY s.department",
        (semester,),
    )
    departments = cur.fetchall()
    for row in departments:
        row['at_risk_pct'] = percent(row['challenged'] + row['critical'], row['total'])
        row['is_at_risk'] = row['at_risk_pct'] > DEPARTMENT_AT_RISK_PCT

    cur.execute(
        f"SELECT {symptom_sql}, COUNT(*) FILTER (WHERE {SELF_HARM_COLUMN} > 0) AS self_harm "
        "FROM questionnaire_responses WHERE semester = %s",
        (semester,),
    )
    counts = cur.fetchone()
    self_harm_count = counts.pop('self_harm')
    symptoms = sorted(
        ({'label': SYMPTOM_LABELS[c], 'count': n, 'pct': percent(n, total)} for c, n in counts.items() if n),
        key=lambda item: (-item['count'], item['label']),
    )[:STATS_TOP_SYMPTOMS]

    split = [
        {'label': label, 'count': totals[key], 'pct': percent(totals[key], total), 'fill': fill, 'badge': f'badge-{key}'}
        for key, label, fill in (('stable', STATUS_STABLE, 'fill-mint'),
                                 ('challenged', STATUS_CHALLENGED, 'fill-peach'),
                                 ('critical', STATUS_CRITICAL, 'fill-coral'))
    ]
    return {
        'total': total,
        'split': split,
        'critical_pct': percent(totals['critical'], total),
        'at_risk_pct': percent(totals['challenged'] + totals['critical'], total),
        'departments': departments,
        'symptoms': symptoms,
        'self_harm_count': self_harm_count,
        'self_harm_pct': percent(self_harm_count, total),
    }


def semester_alerts(cur, semester, include_dismissed=True) -> list:
    """Stored alerts for a semester, newest first, with display icon/heading added."""
    cur.execute(
        "SELECT id, alert_type, message, department, dismissed, created_at FROM analytics_alerts "
        "WHERE semester = %s" + ("" if include_dismissed else " AND dismissed = FALSE") +
        " ORDER BY dismissed, created_at DESC, id DESC",
        (semester,),
    )
    alerts = cur.fetchall()
    for alert in alerts:
        alert['icon'], alert['heading'] = ALERT_TYPE_LABELS.get(alert['alert_type'], ('🔔', 'Alert'))
    return alerts


def semester_trend(cur) -> list:
    """One row per semester with check-ins, oldest first (one GROUP BY query, no per-semester loop)."""
    cur.execute(
        "SELECT q.semester, COUNT(*) AS total, "
        "  COUNT(*) FILTER (WHERE q.final_status = 'Stable')     AS stable, "
        "  COUNT(*) FILTER (WHERE q.final_status = 'Challenged') AS challenged, "
        "  COUNT(*) FILTER (WHERE q.final_status = 'Critical')   AS critical "
        "FROM questionnaire_responses q JOIN semester_schedule sc ON sc.semester = q.semester "
        "GROUP BY q.semester, sc.start_date ORDER BY sc.start_date"
    )
    rows = cur.fetchall()
    for row in rows:
        if row['total'] < STATS_MIN_GROUP:                 # too few to show without identifying people
            row.update(hidden=True, total=None, stable=None, challenged=None, critical=None)
            continue
        row['critical_pct'] = percent(row['critical'], row['total'])
        row['at_risk_pct'] = percent(row['challenged'] + row['critical'], row['total'])
    return rows


def department_history(cur) -> list:
    """
    (semester, figures) for every semester with check-ins, oldest first. Each one goes
    through hide_small_groups, so a department is hidden here exactly when it is hidden
    on that semester's own page. One query.
    """
    cur.execute(
        "SELECT q.semester, s.department, COUNT(*) AS total, "
        "  COUNT(*) FILTER (WHERE q.final_status = 'Stable')     AS stable, "
        "  COUNT(*) FILTER (WHERE q.final_status = 'Challenged') AS challenged, "
        "  COUNT(*) FILTER (WHERE q.final_status = 'Critical')   AS critical "
        "FROM questionnaire_responses q "
        "JOIN students s ON s.user_id = q.student_id "
        "JOIN semester_schedule sc ON sc.semester = q.semester "
        "GROUP BY q.semester, sc.start_date, s.department ORDER BY sc.start_date, s.department"
    )
    grouped = {}
    for row in cur.fetchall():
        row['at_risk_pct'] = percent(row['challenged'] + row['critical'], row['total'])
        row['is_at_risk'] = row['at_risk_pct'] > DEPARTMENT_AT_RISK_PCT
        grouped.setdefault(row.pop('semester'), []).append(row)
    return [(semester, hide_small_groups({'total': sum(r['total'] for r in rows), 'departments': rows}))
            for semester, rows in grouped.items()]


def department_table(history: list) -> dict:
    """The history as a grid: one row per department, one cell per semester (None = no check-ins)."""
    cells = {(semester, row['department']): row
             for semester, figures in history for row in figures.get('departments', [])}
    too_few = {semester for semester, figures in history if figures.get('too_few')}
    names = sorted({department for _, department in cells})
    return {
        'semesters': [semester for semester, _ in history],
        'rows': [{'department': name,
                  'cells': [{'hidden': True} if semester in too_few else cells.get((semester, name))
                            for semester, _ in history]}
                 for name in names],
    }


CSV_HEADER = ('semester', 'group', 'check_ins', 'stable', 'challenged', 'critical', 'at_risk_percent', 'note')


def figures_csv_rows(trend: list, history: list) -> list:
    """Rows for the authority download: the campus line, then departments, for each semester."""
    departments = dict(history)
    rows = [CSV_HEADER]
    for campus in trend:
        semester = campus['semester']
        if campus.get('hidden'):
            rows.append((semester, 'All students', '', '', '', '', '', 'too few check-ins to show'))
            continue
        rows.append((semester, 'All students', campus['total'], campus['stable'], campus['challenged'],
                     campus['critical'], campus['at_risk_pct'], ''))
        for row in departments.get(semester, {}).get('departments', []):
            if row.get('hidden'):
                rows.append((semester, row['department'], '', '', '', '', '', 'hidden to protect students'))
            else:
                rows.append((semester, row['department'], row['total'], row['stable'], row['challenged'],
                             row['critical'], row['at_risk_pct'], ''))
    return rows


# ── Password-set links (Admin IT creates an account; the person sets their own password) ──

def _password_fingerprint(stored_password: str) -> str:
    """A short fingerprint of the current password hash. It changes when the password changes."""
    return hashlib.sha256((stored_password or '').encode()).hexdigest()[:16]


def make_password_link_token(user_id: int, stored_password: str, salt: str = PASSWORD_LINK_SALT) -> str:
    """A signed token for one user. It stops working once their password changes (single use)."""
    return signing.dumps({'uid': user_id, 'fp': _password_fingerprint(stored_password)}, salt=salt)


def read_password_link_token(token: str, salt: str = PASSWORD_LINK_SALT, max_age: int = None):
    """(user_id, fingerprint) from a valid, unexpired token; None for anything else."""
    if max_age is None:
        max_age = PASSWORD_LINK_TTL_SECONDS      # read at call time, not frozen at import
    try:
        data = signing.loads(token, salt=salt, max_age=max_age)
        return int(data['uid']), str(data['fp'])
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return None


def password_link_matches(fingerprint: str, stored_password: str) -> bool:
    return fingerprint == _password_fingerprint(stored_password)


# ── Appointment emails: time wording and the calendar file (Sprint 10) ────────

def appointment_badge(row):
    """(label, css class). A cancelled row that had a time was a real appointment, not just a request."""
    if row['status'] == 'cancelled' and row.get('scheduled_at'):
        return APPOINTMENT_CANCELLED_BADGE
    return APPOINTMENT_STATUS_BADGES[row['status']]


def format_appointment_time(when: datetime) -> str:
    """A stored (local, naive) appointment time as people read it, with the time zone named."""
    return f"{when:%A %d %B %Y, %I:%M %p} ({settings.TIME_ZONE} time)"


def _ics_escape(text: str) -> str:
    """Escape text for an iCalendar value (RFC 5545 section 3.3.11)."""
    return (text.replace('\\', '\\\\').replace(';', '\\;').replace(',', '\\,')
            .replace('\r\n', '\\n').replace('\n', '\\n').replace('\r', '\\n'))


def _ics_fold(line: str) -> str:
    """Fold a content line at 75 bytes, continuing with CRLF + a space (RFC 5545 section 3.1)."""
    raw = line.encode('utf-8')
    if len(raw) <= 75:
        return line
    parts, current, size = [], '', 0
    for char in line:
        width = len(char.encode('utf-8'))
        limit = 75 if not parts else 74          # continuation lines start with a space
        if size + width > limit:
            parts.append(current)
            current, size = '', 0
        current += char
        size += width
    parts.append(current)
    return '\r\n '.join(parts)


def make_appointment_ics(appointment_id: int, starts_local: datetime, professional_name: str,
                         minutes: int, now: datetime = None, cancelled: bool = False) -> str:
    """
    A calendar file (.ics) for one accepted appointment, or its cancellation.
    `professional_name` is whoever the reader is meeting (a student, in a professional's copy).

    Appointment times are stored as local Asia/Dhaka-style naive timestamps. The file
    uses fixed UTC times, so every calendar app shows the right local time with no
    time-zone definitions to get wrong. The UID is stable per appointment. Nothing
    about the student's results or status goes in here, only who and when.
    """
    start_utc = starts_local.replace(tzinfo=ZoneInfo(settings.TIME_ZONE)).astimezone(timezone.utc)
    end_utc = start_utc + timedelta(minutes=minutes)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    domain = settings.SITE_DOMAIN or 'baymax.local'
    fmt = '%Y%m%dT%H%M%SZ'
    lines = [
        'BEGIN:VCALENDAR',
        'VERSION:2.0',
        'PRODID:-//Baymax//Appointments//EN',
        'CALSCALE:GREGORIAN',
        'METHOD:CANCEL' if cancelled else 'METHOD:PUBLISH',
        'BEGIN:VEVENT',
        f'UID:baymax-appointment-{appointment_id}@{domain}',
        f'DTSTAMP:{stamp.strftime(fmt)}',
        f'DTSTART:{start_utc.strftime(fmt)}',
        f'DTEND:{end_utc.strftime(fmt)}',
        f'SUMMARY:{_ics_escape("Baymax appointment with " + professional_name)}',
        f'DESCRIPTION:{_ics_escape("Your Baymax appointment with " + professional_name + ".")}',
        'STATUS:CANCELLED' if cancelled else 'STATUS:CONFIRMED',
        f'SEQUENCE:{1 if cancelled else 0}',
        'END:VEVENT',
        'END:VCALENDAR',
    ]
    return '\r\n'.join(_ics_fold(line) for line in lines) + '\r\n'