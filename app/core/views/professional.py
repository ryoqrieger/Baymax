"""Professional portal views (Sprint 4)."""
from datetime import datetime, timedelta

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from core.booking import lock_professional, remove_slot
from core.components import (
    APPOINTMENT_MAX_DAYS_AHEAD,
    APPOINTMENT_SLOT_MINUTES,
    APPOINTMENT_TABS,
    DEFAULT_APPOINTMENT_TAB,
    DATETIME_INPUT_FORMAT,
    DEPARTMENT_AT_RISK_PCT,
    NOTE_MAX,
    PAGE_SIZE,
    QUESTION_COLS,
    ROLE_PROFESSIONAL,
    SLOT_MAX_REPEAT_WEEKS,
    SELF_HARM_COLUMN,
    STATUS_CONTENT,
)
from core.db import connect_db, get_current_semester
from core.email_utils import (
    EmailSendError,
    send_appointment_accepted_email,
    send_appointment_declined_email,
    send_cancellation_email,
)
from core.notes import add_note, delete_note, list_notes, notes_available
from core.reminders import local_now
from core.session_rule import current_session, lock_student, withdraw_pending_requests
from core.utils import (
    appointment_badge,
    answer_groups, format_appointment_time, get_page_range, list_semesters, make_appointment_ics, parse_page,
    pick_semester, safe_reverse,
    scale_scores, semester_alerts, public_overview, semester_overview_empty, visible_alerts, total_pages_for,
)
from core.views.auth import login_required_role

# One appointment row with its student. A student's classification, and whether PHQ-9 item 9
# (the self-harm question) was answered above "Not at all", are only visible while the request
# is pending or accepted (never after decline/release), and only to the professional the
# student asked: every query that uses this select also filters on professional_id.
_ROW_SELECT = (
    "SELECT a.id, a.status, a.is_new, a.created_at, a.scheduled_at, "
    "       u.full_name AS student_name, s.department, s.student_id AS student_code, "
    "       CASE WHEN a.status IN ('pending', 'accepted') THEN q.final_status END AS final_status, "
    f"       COALESCE(a.status IN ('pending', 'accepted') AND q.{SELF_HARM_COLUMN} > 0, FALSE) AS needs_attention "
    "FROM appointments a "
    "JOIN users u ON u.id = a.student_id "
    "JOIN students s ON s.user_id = a.student_id "
    "LEFT JOIN questionnaire_responses q ON q.student_id = a.student_id AND q.semester = %s "
)


def _decorate(rows):
    """Add the display label, badge class and detail link to each appointment row."""
    for row in rows:
        row['status_label'], row['status_badge'] = appointment_badge(row)
        row['detail_url'] = safe_reverse('professional_appointment', appointment_id=row['id'])
    return rows


@login_required_role(ROLE_PROFESSIONAL)
def dashboard(request):
    pro_id = request.session['user_id']
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            semester = get_current_semester(cur)

            cur.execute(
                "SELECT p.specialization, "
                "  (SELECT start_date FROM semester_schedule WHERE semester = %s) AS semester_start "
                "FROM professionals p WHERE p.user_id = %s",
                (semester, pro_id),
            )
            profile = cur.fetchone() or {'specialization': '', 'semester_start': None}

            cur.execute(
                "SELECT COUNT(*) FILTER (WHERE status = 'pending')  AS pending, "
                "       COUNT(*) FILTER (WHERE status = 'pending' AND is_new) AS new_requests, "
                "       COUNT(*) FILTER (WHERE status = 'accepted') AS active, "
                "       COUNT(*) FILTER (WHERE status = 'completed' "
                "                        AND created_at >= COALESCE(%s, TIMESTAMP '-infinity')) AS completed "
                "FROM appointments WHERE professional_id = %s",
                (profile['semester_start'], pro_id),
            )
            counts = cur.fetchone()

            cur.execute(
                _ROW_SELECT + "WHERE a.professional_id = %s AND a.status = 'pending' "
                              "ORDER BY needs_attention DESC, a.is_new DESC, a.created_at DESC LIMIT 5",
                (semester, pro_id),
            )
            recent = _decorate(cur.fetchall())

            cur.execute(
                _ROW_SELECT + "WHERE a.professional_id = %s AND a.status = 'accepted' "
                              "AND a.scheduled_at >= %s ORDER BY a.scheduled_at LIMIT 5",
                (semester, pro_id, datetime.now()),
            )
            upcoming = _decorate(cur.fetchall())
    finally:
        conn.close()

    return render(request, 'professional/dashboard.html', {
        'specialization': profile['specialization'],
        'counts': counts,
        'recent': recent,
        'upcoming': upcoming,
        'appointments_url': safe_reverse('professional_appointments'),
        'stats_url': safe_reverse('professional_stats'),
    })


@login_required_role(ROLE_PROFESSIONAL)
def appointments(request):
    pro_id = request.session['user_id']
    tab = request.GET.get('tab', DEFAULT_APPOINTMENT_TAB)
    if tab not in APPOINTMENT_TABS:
        tab = DEFAULT_APPOINTMENT_TAB
    statuses = list(APPOINTMENT_TABS[tab][1])

    conn = connect_db()
    try:
        with conn.cursor() as cur:
            semester = get_current_semester(cur)

            cur.execute(
                "SELECT COUNT(*) FILTER (WHERE status = 'pending')  AS pending, "
                "       COUNT(*) FILTER (WHERE status = 'accepted') AS active, "
                "       COUNT(*) FILTER (WHERE status IN ('completed', 'declined', 'cancelled')) AS completed "
                "FROM appointments WHERE professional_id = %s",
                (pro_id,),
            )
            tab_counts = cur.fetchone()

            total_rows = tab_counts[tab]
            total_pages = total_pages_for(total_rows)
            page = min(parse_page(request), total_pages)

            order = {
                'pending': "needs_attention DESC, a.is_new DESC, a.created_at DESC",
                'active': "a.scheduled_at ASC NULLS LAST, a.created_at",
                'completed': "COALESCE(a.scheduled_at, a.created_at) DESC",
            }[tab]                                           # fixed strings, never user input
            cur.execute(
                _ROW_SELECT + "WHERE a.professional_id = %s AND a.status = ANY(%s) "
                              f"ORDER BY {order} LIMIT %s OFFSET %s",
                (semester, pro_id, statuses, PAGE_SIZE, (page - 1) * PAGE_SIZE),
            )
            rows = _decorate(cur.fetchall())
    finally:
        conn.close()

    return render(request, 'professional/appointments.html', {
        'tab': tab,
        'show_when': tab != 'pending',
        'tabs': [{'key': key, 'label': label, 'count': tab_counts[key], 'active': key == tab}
                 for key, (label, _) in APPOINTMENT_TABS.items()],
        'rows': rows,
        'page': page,
        'total_pages': total_pages,
        'total_rows': total_rows,
        'page_numbers': get_page_range(page, total_pages),
        'page_query': f'tab={tab}',
    })


# ════════════════════════════════════════════════════════════════════
#  STUDENT DETAIL + ACTIONS
# ════════════════════════════════════════════════════════════════════

def _fetch_own_appointment(cur, appointment_id, pro_id):
    """The appointment with its student, or None if it is not this professional's."""
    cur.execute(
        "SELECT a.id, a.status, a.is_new, a.created_at, a.scheduled_at, a.student_id, "
        "       u.full_name AS student_name, u.email AS student_email, "
        "       s.department, s.student_id AS student_code "
        "FROM appointments a "
        "JOIN users u ON u.id = a.student_id "
        "JOIN students s ON s.user_id = a.student_id "
        "WHERE a.id = %s AND a.professional_id = %s",
        (appointment_id, pro_id),
    )
    return cur.fetchone()


@login_required_role(ROLE_PROFESSIONAL)
@never_cache
def appointment_detail(request, appointment_id):
    pro_id = request.session['user_id']
    answer_columns = ', '.join(QUESTION_COLS)      # constant column names, never user input
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            appointment = _fetch_own_appointment(cur, appointment_id, pro_id)
            if appointment is None:
                raise Http404('Appointment not found')

            # Opening a pending request marks it as seen.
            if appointment['status'] == 'pending' and appointment['is_new']:
                cur.execute(
                    "UPDATE appointments SET is_new = FALSE WHERE id = %s AND professional_id = %s",
                    (appointment_id, pro_id),
                )
                conn.commit()
                appointment['is_new'] = False

            notes = []
            if appointment['status'] == 'accepted':                   # notes open with the relationship
                notes = list_notes(cur, pro_id, appointment['student_id'])

            result = None
            if appointment['status'] in ('pending', 'accepted'):      # answers are visible only while open
                semester = get_current_semester(cur)
                cur.execute(
                    f"SELECT final_status, status_description, submitted_at, {answer_columns} "
                    "FROM questionnaire_responses WHERE student_id = %s AND semester = %s",
                    (appointment['student_id'], semester),
                )
                result = cur.fetchone()
    finally:
        conn.close()

    appointment['status_label'], appointment['status_badge'] = appointment_badge(appointment)
    context = {'appointment': appointment, 'result': None, 'upcoming': _is_upcoming(appointment)}
    if result:
        answers = {column: result[column] for column in QUESTION_COLS}
        content = STATUS_CONTENT.get(result['final_status'], {})
        context.update({
            'result': result,
            'description': result['status_description'] or content.get('summary', ''),
            'is_ai_description': bool(result['status_description']),
            'scores': scale_scores(answers),
            'groups': answer_groups(answers),
        })
    context.update({
        'now_input': datetime.now().strftime(DATETIME_INPUT_FORMAT),
        'slot_minutes': APPOINTMENT_SLOT_MINUTES,
        'list_url': safe_reverse('professional_appointments'),
        'notes': notes,
        'notes_ready': notes_available(),
        'note_max': NOTE_MAX,
    })
    return render(request, 'professional/appointment_detail.html', context)


def _is_upcoming(appointment):
    return (appointment['status'] == 'accepted' and bool(appointment['scheduled_at'])
            and appointment['scheduled_at'] > local_now())


def _back_to(appointment_id):
    return redirect('professional_appointment', appointment_id=appointment_id)


def _parse_future_time(raw):
    """The submitted time as a datetime, or (None, reason) when it can't be used."""
    try:
        when = datetime.strptime((raw or '').strip(), DATETIME_INPUT_FORMAT)
    except ValueError:
        return None, 'Please choose a date and time for the appointment.'
    now = datetime.now()
    if when <= now:
        return None, 'The appointment time must be in the future.'
    if when > now + timedelta(days=APPOINTMENT_MAX_DAYS_AHEAD):
        return None, 'That date is too far ahead. Please pick a closer one.'
    return when, None


@login_required_role(ROLE_PROFESSIONAL)
@require_POST
def appointment_accept(request, appointment_id):
    pro_id = request.session['user_id']
    when, problem = _parse_future_time(request.POST.get('scheduled_at'))
    if problem:
        messages.error(request, problem)
        return _back_to(appointment_id)

    conn = connect_db()
    try:
        with conn.cursor() as cur:
            appointment = _fetch_own_appointment(cur, appointment_id, pro_id)
            if appointment is None:
                raise Http404('Appointment not found')
            if appointment['status'] != 'pending':
                messages.error(request, 'This request has already been answered.')
                return _back_to(appointment_id)

            # One accept at a time per professional, so two clicks cannot both pass the clash check.
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (pro_id,))
            lock_student(cur, appointment['student_id'])
            if current_session(cur, appointment['student_id']):
                messages.error(request, 'This student is not available for new sessions right now.')
                return _back_to(appointment_id)
            cur.execute(
                "UPDATE appointments SET status = 'accepted', scheduled_at = %s, is_new = FALSE "
                "WHERE id = %s AND professional_id = %s AND status = 'pending' "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM appointments o "
                "  WHERE o.professional_id = %s AND o.status = 'accepted' AND o.id <> %s "
                "    AND o.scheduled_at > %s - make_interval(mins => %s) "
                "    AND o.scheduled_at < %s + make_interval(mins => %s)"
                ") RETURNING id",
                (when, appointment_id, pro_id, pro_id, appointment_id,
                 when, APPOINTMENT_SLOT_MINUTES, when, APPOINTMENT_SLOT_MINUTES),
            )
            done = cur.fetchone()
            withdrawn = 0
            if done:
                withdrawn = withdraw_pending_requests(cur, appointment['student_id'], appointment_id)
                # Free times that now overlap this appointment are removed.
                cur.execute(
                    "DELETE FROM availability_slots WHERE professional_id = %s AND appointment_id IS NULL "
                    "AND starts_at > %s - make_interval(mins => %s) AND starts_at < %s + make_interval(mins => %s)",
                    (pro_id, when, APPOINTMENT_SLOT_MINUTES, when, APPOINTMENT_SLOT_MINUTES),
                )
        conn.commit()
    finally:
        conn.close()

    if done:
        messages.success(request, f"Accepted. {appointment['student_name']} is booked for {when:%a %d %b, %I:%M %p}.")
        _email_student_accepted(request, appointment, when, withdrawn)
    else:
        messages.error(request, f'You already have an appointment within {APPOINTMENT_SLOT_MINUTES} minutes of that time. Please choose another.')
    return _back_to(appointment_id)


def _email_student_accepted(request, appointment, when, withdrawn=0):
    """Email the student after the accept is saved. A mail problem never undoes the accept."""
    try:
        send_appointment_accepted_email(
            appointment['student_email'], appointment['student_name'], request.session['user_name'],
            format_appointment_time(when),
            make_appointment_ics(appointment['id'], when, request.session['user_name'], APPOINTMENT_SLOT_MINUTES),
            request.build_absolute_uri(safe_reverse('student_help')),
            withdrawn,
        )
    except EmailSendError:
        messages.warning(request, f"The appointment is saved, but we could not email {appointment['student_name']}. "
                                  "Please let them know the time yourself.")


def _email_student_declined(request, appointment):
    """Email the student after the decline is saved. A mail problem never undoes the decline."""
    try:
        send_appointment_declined_email(
            appointment['student_email'], appointment['student_name'], request.session['user_name'],
            request.build_absolute_uri(safe_reverse('student_help')),
            request.build_absolute_uri(safe_reverse('help_now')),
        )
    except EmailSendError:
        messages.warning(request, f"The request is declined, but we could not email {appointment['student_name']}.")


def _change_status(request, appointment_id, from_status, to_status, success_text, after=None):
    """
    Move an appointment from one status to the next, only if it is still in `from_status`.
    `after(request, appointment)` runs once the change is saved (used to email the student).
    """
    pro_id = request.session['user_id']
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            appointment = _fetch_own_appointment(cur, appointment_id, pro_id)
            if appointment is None:
                raise Http404('Appointment not found')
            cur.execute(
                "UPDATE appointments SET status = %s, is_new = FALSE "
                "WHERE id = %s AND professional_id = %s AND status = %s RETURNING id",
                (to_status, appointment_id, pro_id, from_status),
            )
            done = cur.fetchone()
        conn.commit()
    finally:
        conn.close()
    if done:
        messages.success(request, success_text.format(name=appointment['student_name']))
        if after:
            after(request, appointment)
    else:
        messages.error(request, 'This request has already been answered.')
    return _back_to(appointment_id)


@login_required_role(ROLE_PROFESSIONAL)
@require_POST
def appointment_decline(request, appointment_id):
    return _change_status(request, appointment_id, 'pending', 'declined', 'Request from {name} declined.',
                          after=_email_student_declined)


@login_required_role(ROLE_PROFESSIONAL)
@require_POST
def appointment_release(request, appointment_id):
    # Releasing before the start would drop the appointment without telling the student.
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            appointment = _fetch_own_appointment(cur, appointment_id, request.session['user_id'])
    finally:
        conn.close()
    if appointment and _is_upcoming(appointment):
        messages.error(request, 'This appointment has not started yet. Use “Cancel appointment” instead.')
        return _back_to(appointment_id)
    return _change_status(request, appointment_id, 'accepted', 'completed', '{name} has been released and moved to Completed.')


@login_required_role(ROLE_PROFESSIONAL)
@require_POST
def appointment_cancel(request, appointment_id):
    """Call off an accepted appointment before it starts. Both people are emailed."""
    pro_id = request.session['user_id']
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            appointment = _fetch_own_appointment(cur, appointment_id, pro_id)
            if appointment is None:
                raise Http404('Appointment not found')
            lock_professional(cur, pro_id)
            lock_student(cur, appointment['student_id'])
            cur.execute(
                "UPDATE appointments SET status = 'cancelled', is_new = FALSE "
                "WHERE id = %s AND professional_id = %s AND status = 'accepted' AND scheduled_at > %s "
                "RETURNING scheduled_at",
                (appointment_id, pro_id, local_now()),
            )
            done = cur.fetchone()
            if done:
                remove_slot(cur, appointment_id)
        conn.commit()
    finally:
        conn.close()

    if not done:
        messages.error(request, 'Only an accepted appointment that has not started can be cancelled.')
        return _back_to(appointment_id)

    messages.success(request, f"Cancelled. {appointment['student_name']} can now choose another time.")
    _email_cancelled(request, appointment, done['scheduled_at'])
    return _back_to(appointment_id)


def _email_cancelled(request, appointment, when):
    """Email both people after the cancellation is saved. A mail problem never undoes it."""
    student_name, pro_name = appointment['student_name'], request.session['user_name']
    copies = (
        (appointment['student_email'], student_name, pro_name, 'student_help', False),
        (request.session['email'], pro_name, student_name, 'professional_appointments', True),
    )
    for to_email, name, other, page, by_reader in copies:
        try:
            send_cancellation_email(
                to_email, name, other, format_appointment_time(when),
                make_appointment_ics(appointment['id'], when, other, APPOINTMENT_SLOT_MINUTES, cancelled=True),
                request.build_absolute_uri(safe_reverse(page)), by_reader=by_reader,
            )
        except EmailSendError:
            messages.warning(request, f'The appointment is cancelled, but the email to {name} could not be sent.')


# ════════════════════════════════════════════════════════════════════
#  PRIVATE NOTES
# ════════════════════════════════════════════════════════════════════

def _with_own_appointment(request, appointment_id, change):
    """Run `change(cur, pro_id, student_id)` for the professional's own appointment and save."""
    pro_id = request.session['user_id']
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            appointment = _fetch_own_appointment(cur, appointment_id, pro_id)
            if appointment is None:
                raise Http404('Appointment not found')
            done = appointment['status'] == 'accepted' and change(cur, pro_id, appointment['student_id'])
        conn.commit()
    finally:
        conn.close()
    return done


@login_required_role(ROLE_PROFESSIONAL)
@require_POST
@sensitive_post_parameters('body')
def note_add(request, appointment_id):
    text = request.POST.get('body', '').replace('\r\n', '\n').strip()
    if not text:
        messages.error(request, 'Write something before saving the note.')
    elif len(text) > NOTE_MAX:
        messages.error(request, f'A note can be at most {NOTE_MAX} characters.')
    elif not notes_available():
        messages.error(request, 'Private notes are not set up on this site yet.')
    elif _with_own_appointment(request, appointment_id,
                               lambda cur, pro, student: add_note(cur, pro, student, text, local_now())):
        messages.success(request, 'Note saved.')
    else:
        messages.error(request, 'Notes can only be added while you are seeing this student.')
    return _back_to(appointment_id)


@login_required_role(ROLE_PROFESSIONAL)
@require_POST
def note_delete(request, appointment_id, note_id):
    if _with_own_appointment(request, appointment_id,
                             lambda cur, pro, student: delete_note(cur, pro, student, note_id)):
        messages.success(request, 'Note deleted.')
    else:
        messages.error(request, 'That note could not be deleted.')
    return _back_to(appointment_id)


# ════════════════════════════════════════════════════════════════════
#  CAMPUS STATS (anonymous, campus-wide, one semester at a time)
# ════════════════════════════════════════════════════════════════════

@login_required_role(ROLE_PROFESSIONAL)
def stats(request):
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            current = get_current_semester(cur)
            semesters = list_semesters(cur)
            semester = pick_semester(request.GET.get('semester'), semesters, current)
            overview = public_overview(cur, semester) if semester else semester_overview_empty()
            alerts = semester_alerts(cur, semester) if semester else []
            alerts = visible_alerts(alerts, overview)
    finally:
        conn.close()

    return render(request, 'professional/stats.html', {
        'semester': semester,
        'is_current': semester == current,
        'semesters': [{'name': name, 'active': name == semester} for name in semesters],
        'alerts': alerts,
        'at_risk_threshold': DEPARTMENT_AT_RISK_PCT,
        **overview,
    })


# ════════════════════════════════════════════════════════════════════
#  FREE TIMES
# ════════════════════════════════════════════════════════════════════

def _time_is_taken(cur, pro_id, start):
    """True when the professional already has a free time or an accepted appointment overlapping `start`."""
    gap = timedelta(minutes=APPOINTMENT_SLOT_MINUTES)
    low, high = start - gap, start + gap
    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM availability_slots "
        "               WHERE professional_id = %s AND starts_at > %s AND starts_at < %s) "
        "    OR EXISTS (SELECT 1 FROM appointments WHERE professional_id = %s AND status = 'accepted' "
        "               AND scheduled_at > %s AND scheduled_at < %s) AS taken",
        (pro_id, low, high, pro_id, low, high),
    )
    return cur.fetchone()['taken']


def _parse_weeks(raw):
    try:
        weeks = int(raw or 1)
    except ValueError:
        return 1
    return min(max(weeks, 1), SLOT_MAX_REPEAT_WEEKS)


def _add_free_times(request, pro_id):
    first, problem = _parse_future_time(request.POST.get('starts_at'))
    if problem:
        messages.error(request, problem)
        return
    weeks = _parse_weeks(request.POST.get('weeks'))
    last_allowed = local_now() + timedelta(days=APPOINTMENT_MAX_DAYS_AHEAD)

    added, skipped = 0, []
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            # The same lock as accepting, so a time cannot be published and booked over at once.
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (pro_id,))
            for week in range(weeks):
                start = first + timedelta(weeks=week)
                if start > last_allowed or _time_is_taken(cur, pro_id, start):
                    skipped.append(format_appointment_time(start))
                    continue
                cur.execute(
                    "INSERT INTO availability_slots (professional_id, starts_at) VALUES (%s, %s)",
                    (pro_id, start),
                )
                added += 1
        conn.commit()
    finally:
        conn.close()

    if added:
        messages.success(request, f"Added {added} free time{'s' if added != 1 else ''}.")
    if skipped:
        messages.warning(request, "Not added, because it overlaps another time or is too far ahead: "
                                  f"{'; '.join(skipped)}.")


@login_required_role(ROLE_PROFESSIONAL)
@require_http_methods(['GET', 'POST'])
def availability(request):
    """Publish free 60-minute times and see the ones still open."""
    pro_id = request.session['user_id']
    if request.method == 'POST':
        _add_free_times(request, pro_id)
        return redirect('professional_availability')

    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, starts_at FROM availability_slots "
                "WHERE professional_id = %s AND appointment_id IS NULL AND starts_at > %s "
                "ORDER BY starts_at",
                (pro_id, local_now()),
            )
            slots = cur.fetchall()
            cur.execute(
                "SELECT a.id, a.scheduled_at, u.full_name AS student_name FROM availability_slots sl "
                "JOIN appointments a ON a.id = sl.appointment_id "
                "JOIN users u ON u.id = a.student_id "
                "WHERE sl.professional_id = %s AND a.status = 'accepted' AND a.scheduled_at > %s "
                "ORDER BY a.scheduled_at",
                (pro_id, local_now()),
            )
            booked = cur.fetchall()
    finally:
        conn.close()

    return render(request, 'professional/availability.html', {
        'slots': slots,
        'booked': booked,
        'max_weeks': SLOT_MAX_REPEAT_WEEKS,
        'slot_minutes': APPOINTMENT_SLOT_MINUTES,
    })


@login_required_role(ROLE_PROFESSIONAL)
@require_POST
def availability_delete(request, slot_id):
    pro_id = request.session['user_id']
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM availability_slots "
                "WHERE id = %s AND professional_id = %s AND appointment_id IS NULL RETURNING id",
                (slot_id, pro_id),
            )
            deleted = cur.fetchone()
        conn.commit()
    finally:
        conn.close()

    if deleted:
        messages.success(request, 'Free time removed.')
    else:
        messages.info(request, 'That time is no longer in your list.')
    return redirect('professional_availability')