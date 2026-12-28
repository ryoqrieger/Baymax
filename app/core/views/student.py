"""Student portal views. Sprint 2: dashboard, assessment, status, help, events, profile."""
import logging

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods, require_POST

from core import ml
from core.agents.triage_agent import TriageAgent
from django.contrib.auth.hashers import is_password_usable

from core.booking import BookingError, book_slot, lock_professional, open_slots, reopen_slot
from core.components import (
    APPOINTMENT_SLOT_MINUTES,
    SCREENING_NOTICE,
    QUESTION_COLS,
    QUESTION_COUNT,
    QUESTIONS,
    ROLE_STUDENT,
    EVENT_BANNERS,
    SELF_HARM_COLUMN,
    STATUS_CONTENT,
    STATUS_CRITICAL,
    STATUS_STABLE,
)
from core.db import connect_db, get_current_semester
from core.email_utils import (
    EmailSendError,
    send_booking_email,
    send_cancellation_email,
    send_session_ended_email,
)
from core.reminders import local_now
from core.session_rule import current_session, lock_student
from core.utils import format_appointment_time, make_appointment_ics, safe_reverse
from core.views.auth import login_required_role

logger = logging.getLogger(__name__)

ASSESSMENT_KEY = 'assessment'   # session: {'semester': 'Fall 2026', 'answers': {'1': 2, ...}}


@login_required_role(ROLE_STUDENT)
def dashboard(request):
    """Status summary, appointment badge and the next upcoming events."""
    user_id = request.session['user_id']
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            semester = get_current_semester(cur)

            result = None
            if semester:
                cur.execute(
                    "SELECT final_status FROM questionnaire_responses "
                    "WHERE student_id = %s AND semester = %s",
                    (user_id, semester),
                )
                result = cur.fetchone()

            cur.execute(
                "SELECT COUNT(*) FILTER (WHERE status = 'pending')  AS pending, "
                "       COUNT(*) FILTER (WHERE status = 'accepted') AS accepted "
                "FROM appointments WHERE student_id = %s",
                (user_id,),
            )
            counts = cur.fetchone()

            cur.execute(
                "SELECT scheduled_at FROM appointments "
                "WHERE student_id = %s AND status = 'accepted' AND scheduled_at >= NOW() "
                "ORDER BY scheduled_at LIMIT 1",
                (user_id,),
            )
            next_appointment = cur.fetchone()

            cur.execute(
                "SELECT id, title, date, time FROM events "
                "WHERE date >= CURRENT_DATE ORDER BY date, time LIMIT 3"
            )
            events = cur.fetchall()
    finally:
        conn.close()

    status = result['final_status'] if result else None
    return render(request, 'student/dashboard.html', {
        'semester': semester,
        'status': status,
        'status_content': STATUS_CONTENT.get(status),
        'pending_count': counts['pending'],
        'accepted_count': counts['accepted'],
        'next_appointment': next_appointment['scheduled_at'] if next_appointment else None,
        'events': events,
        'help_url': safe_reverse('student_help'),
        'events_url': safe_reverse('student_events'),
    })


@login_required_role(ROLE_STUDENT)
def status(request):
    """This semester's classification and description, plus earlier semesters."""
    user_id = request.session['user_id']
    answer_columns = ', '.join(QUESTION_COLS)    # constant column names, never user input
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            semester = get_current_semester(cur)
            cur.execute(
                f"SELECT semester, final_status, status_description, submitted_at, {answer_columns} "
                "FROM questionnaire_responses WHERE student_id = %s ORDER BY submitted_at DESC",
                (user_id,),
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    current = next((r for r in rows if r['semester'] == semester), None)
    history = [r for r in rows if r is not current]

    content = STATUS_CONTENT.get(current['final_status']) if current else None
    description, is_ai_description, recommended, ai_pending = None, False, None, False
    if current:
        agent = TriageAgent()
        if current['status_description']:
            description, is_ai_description = current['status_description'], True
        else:
            # First visit: show the built-in text right away. The page then asks for the AI text
            # in the background (status_description view), so the page never waits for the AI.
            answers = {column: current[column] for column in QUESTION_COLS}
            description = agent.fallback_description(current['final_status'], answers)
            ai_pending = not agent.is_cooling_down(user_id, semester)
        if current['final_status'] != STATUS_STABLE:
            recommended = agent.recommend_professional(user_id)
    if recommended:
        conn = connect_db()
        try:
            with conn.cursor() as cur:
                recommended['has_free_times'] = recommended['id'] in open_slots(cur, local_now())
        finally:
            conn.close()

    # Support note: a Critical result, or any answer above 0 on the self-harm question.
    needs_support_note = bool(current) and (
        current['final_status'] == STATUS_CRITICAL or (current[SELF_HARM_COLUMN] or 0) > 0
    )

    return render(request, 'student/status.html', {
        'semester': semester,
        'current': current,
        'content': content,
        'description': description,
        'is_ai_description': is_ai_description,
        'ai_pending': ai_pending,
        'description_url': safe_reverse('student_status_description'),
        'recommended': recommended,
        'needs_support_note': needs_support_note,
        'screening_notice': SCREENING_NOTICE,
        'history': history,
        'assessment_url': safe_reverse('chatbot'),
        'help_url': safe_reverse('student_help'),
    })


@login_required_role(ROLE_STUDENT)
@require_POST
def status_description(request):
    """
    Called by static/js/status-description.js after the status page has appeared.
    Returns the AI description of this semester's result as JSON, asking the AI at most once
    (a saved text is returned as it is; an AI failure returns from_ai=false and the page keeps
    its built-in text). Nothing in the reply identifies the student.
    """
    user_id = request.session['user_id']
    answer_columns = ', '.join(QUESTION_COLS)    # constant column names, never user input
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            semester = get_current_semester(cur)
            cur.execute(
                f"SELECT final_status, status_description, {answer_columns} "
                "FROM questionnaire_responses WHERE student_id = %s AND semester = %s",
                (user_id, semester),
            )
            row = cur.fetchone()
    finally:
        conn.close()

    if row is None:
        return JsonResponse({'from_ai': False}, status=404)
    if row['status_description']:
        return JsonResponse({'from_ai': True, 'text': row['status_description']})

    answers = {column: row[column] for column in QUESTION_COLS}
    result = TriageAgent().describe(user_id, semester, row['final_status'], answers)
    if not result.from_ai:
        return JsonResponse({'from_ai': False})
    return JsonResponse({'from_ai': True, 'text': result.text})


@login_required_role(ROLE_STUDENT)
def profile(request):
    """Read-only account details."""
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT u.full_name, u.email, u.created_at, u.password, "
                "       s.student_id, s.department "
                "FROM users u JOIN students s ON s.user_id = u.id WHERE u.id = %s",
                (request.session['user_id'],),
            )
            account = cur.fetchone()
    finally:
        conn.close()

    if account is None:   # removed while signed in
        request.session.flush()
        return redirect('login')

    has_password = is_password_usable(account['password'])
    return render(request, 'student/profile.html', {
        'account': account,
        'sign_in_method': 'Email and password' if has_password else 'Google (no password set)',
        'has_password': has_password,
    })


# ════════════════════════════════════════════════════════════════════
#  ASSESSMENT (chatbot): 26 questions, one per page
#  Answers stay in the session until question 26; only then is one row
#  written to questionnaire_responses (one per student per semester).
# ════════════════════════════════════════════════════════════════════

def _load_state(request, semester):
    """The in-progress assessment for this semester (a fresh one if none/outdated)."""
    state = request.session.get(ASSESSMENT_KEY)
    if not state or state.get('semester') != semester:
        state = {'semester': semester, 'answers': {}}
    return state


def _save_state(request, state):
    request.session[ASSESSMENT_KEY] = state   # reassigned, so the session notices the change


def _first_unanswered(state):
    """Number (1-26) of the first unanswered question, or None when all are answered."""
    for number in range(1, QUESTION_COUNT + 1):
        if str(number) not in state['answers']:
            return number
    return None


def _fetch_result(user_id, semester):
    """This student's saved result for the semester, or None."""
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT final_status, submitted_at FROM questionnaire_responses "
                "WHERE student_id = %s AND semester = %s",
                (user_id, semester),
            )
            return cur.fetchone()
    finally:
        conn.close()


def _current_semester():
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            return get_current_semester(cur)
    finally:
        conn.close()


@login_required_role(ROLE_STUDENT)
def chatbot(request):
    """Assessment home: start, continue, or show the finished result."""
    semester = _current_semester()
    if semester is None:
        messages.error(request, 'No semester is active right now, so the assessment is closed.')
        return redirect('student_dashboard')

    result = _fetch_result(request.session['user_id'], semester)
    state = _load_state(request, semester)
    answered = len(state['answers'])
    next_number = _first_unanswered(state) or QUESTION_COUNT

    return render(request, 'student/chatbot_intro.html', {
        'semester': semester,
        'result': result,
        'answered': answered,
        'next_number': next_number,
        'status_url': safe_reverse('student_status'),
        'question_count': QUESTION_COUNT,
    })


@login_required_role(ROLE_STUDENT)
@require_http_methods(['GET', 'POST'])
def chatbot_question(request, number):
    if not 1 <= number <= QUESTION_COUNT:
        return redirect('chatbot')

    # Question 1 is the entry point: check once (not on every page) that this
    # semester's assessment has not been submitted already.
    if number == 1 and request.method == 'GET':
        semester = _current_semester()
        if semester is None or _fetch_result(request.session['user_id'], semester):
            return redirect('chatbot')
        state = _load_state(request, semester)
        _save_state(request, state)
    else:
        state = request.session.get(ASSESSMENT_KEY)
        if not state:
            return redirect('chatbot')

    # No skipping ahead: you may open any answered question or the next one.
    allowed_up_to = _first_unanswered(state) or QUESTION_COUNT
    if number > allowed_up_to:
        return redirect('chatbot_question', number=allowed_up_to)

    question = QUESTIONS[number - 1]
    key = str(number)

    if request.method == 'POST':
        action = request.POST.get('action', 'next')
        raw = request.POST.get('answer', '')
        chosen = None
        if raw.isdigit() and int(raw) in question['valid_values']:
            chosen = int(raw)
            state['answers'][key] = chosen
            _save_state(request, state)

        if action == 'prev':
            if number == 1:
                return redirect('chatbot')
            return redirect('chatbot_question', number=number - 1)

        if key not in state['answers']:
            messages.error(request, 'Please choose an answer to continue.')
        elif number < QUESTION_COUNT:
            return redirect('chatbot_question', number=number + 1)
        else:
            return _finish(request, state)

    previous = None
    if number > 1 and str(number - 1) in state['answers']:
        prev_q = QUESTIONS[number - 2]
        prev_value = state['answers'][str(number - 1)]
        previous = {
            'number': prev_q['number'],
            'text': prev_q['text'],
            'answer': dict(prev_q['options'])[prev_value],
            'value': prev_value,
        }

    return render(request, 'student/chatbot_question.html', {
        'question': question,
        'selected': state['answers'].get(key),
        'percent': round(number / QUESTION_COUNT * 100),
        'previous': previous,
        'is_last': number == QUESTION_COUNT,
        'question_count': QUESTION_COUNT,
    })


def _finish(request, state):
    """All 26 answered: classify with the SVM, save once, clear the session copy."""
    user_id = request.session['user_id']
    answers = [state['answers'].get(str(n)) for n in range(1, QUESTION_COUNT + 1)]
    if None in answers:
        return redirect('chatbot_question', number=_first_unanswered(state))

    try:
        status = ml.predict(answers)
    except Exception:
        logger.exception('Assessment prediction failed')
        messages.error(request, 'We could not process your answers just now. Please press Finish again.')
        return redirect('chatbot_question', number=QUESTION_COUNT)

    conn = connect_db()
    try:
        with conn.cursor() as cur:
            semester = get_current_semester(cur)
            if semester != state['semester']:
                request.session.pop(ASSESSMENT_KEY, None)
                messages.error(request, 'A new semester has started. Please take the assessment again.')
                return redirect('chatbot')

            columns = ', '.join(QUESTION_COLS)
            placeholders = ', '.join(['%s'] * QUESTION_COUNT)
            cur.execute(
                f"INSERT INTO questionnaire_responses "     # column names come from a constant, never from input
                f"(student_id, semester, {columns}, final_status) "
                f"VALUES (%s, %s, {placeholders}, %s) "
                f"ON CONFLICT (student_id, semester) DO NOTHING RETURNING id",
                (user_id, semester, *answers, status),
            )
            saved = cur.fetchone()
        conn.commit()
    finally:
        conn.close()

    request.session.pop(ASSESSMENT_KEY, None)
    if saved:
        messages.success(request, 'Assessment complete. Thank you for answering all 26 questions.')
    else:
        messages.info(request, 'You had already completed this semester’s assessment.')
    return redirect('chatbot')


# ════════════════════════════════════════════════════════════════════
#  HELP: request an appointment with a professional
# ════════════════════════════════════════════════════════════════════

@login_required_role(ROLE_STUDENT)
def help_page(request):
    user_id = request.session['user_id']
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            semester = get_current_semester(cur)
            cur.execute(
                "SELECT final_status FROM questionnaire_responses WHERE student_id = %s AND semester = %s",
                (user_id, semester),
            )
            result = cur.fetchone()

            cur.execute(
                "SELECT u.id, u.full_name, p.specialization "
                "FROM users u JOIN professionals p ON p.user_id = u.id "
                "WHERE u.role = 'professional' AND u.is_active = TRUE "
                "ORDER BY u.full_name"
            )
            professionals = cur.fetchall()

            cur.execute(
                "SELECT DISTINCT ON (professional_id) professional_id, status, scheduled_at "
                "FROM appointments WHERE student_id = %s "
                "ORDER BY professional_id, created_at DESC, id DESC",
                (user_id,),
            )
            latest = {row['professional_id']: row for row in cur.fetchall()}

            cur.execute(
                "SELECT a.id, a.scheduled_at, u.full_name AS professional_name "
                "FROM appointments a JOIN users u ON u.id = a.professional_id "
                "WHERE a.student_id = %s AND a.status = 'accepted' AND u.is_active = TRUE "
                "ORDER BY a.scheduled_at, a.id",
                (user_id,),
            )
            sessions = cur.fetchall()
            slots = {} if sessions else open_slots(cur, local_now())
    finally:
        conn.close()

    # Challenged / Critical students get one professional highlighted as "Recommended".
    recommended = None
    if not sessions and result and result['final_status'] != STATUS_STABLE:
        recommended = TriageAgent.recommend_professional(user_id)
    recommended_id = recommended['id'] if recommended else None

    for pro in professionals:
        pro['recommended'] = pro['id'] == recommended_id
        last = latest.get(pro['id'])
        pro['last_status'] = last['status'] if last else None
        pro['scheduled_at'] = last['scheduled_at'] if last else None
        pro['slots'] = slots.get(pro['id'], [])
        pro['can_request'] = not sessions and pro['last_status'] not in ('pending', 'accepted')

    now = local_now()
    for item in sessions:
        item['upcoming'] = bool(item['scheduled_at']) and item['scheduled_at'] > now
    return render(request, 'student/help.html', {'professionals': professionals, 'sessions': sessions})


@login_required_role(ROLE_STUDENT)
@require_POST
def help_request(request, professional_id):
    user_id = request.session['user_id']
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT u.full_name FROM users u JOIN professionals p ON p.user_id = u.id "
                "WHERE u.id = %s AND u.role = 'professional' AND u.is_active = TRUE",
                (professional_id,),
            )
            pro = cur.fetchone()
            if pro is None:
                messages.error(request, 'That professional is not available.')
                return redirect('student_help')

            # One professional at a time: no new requests while a session is open.
            lock_student(cur, user_id)
            session = current_session(cur, user_id)
            if session:
                messages.info(request, f"You are already in a session with {session['professional_name']}. "
                                       "You can send a new request after that session ends.")
                return redirect('student_help')

            # One open (pending or accepted) request per professional, checked inside the INSERT itself.
            cur.execute(
                "INSERT INTO appointments (student_id, professional_id, status, is_new) "
                "SELECT %s, %s, 'pending', TRUE WHERE NOT EXISTS ("
                "  SELECT 1 FROM appointments "
                "  WHERE student_id = %s AND professional_id = %s AND status IN ('pending', 'accepted')"
                ") RETURNING id",
                (user_id, professional_id, user_id, professional_id),
            )
            created = cur.fetchone()
        conn.commit()
    finally:
        conn.close()

    if created:
        messages.success(request, f"Your request was sent to {pro['full_name']}. You will see the reply on your dashboard.")
    else:
        messages.info(request, f"You already have an open request with {pro['full_name']}.")
    return redirect('student_help')


@login_required_role(ROLE_STUDENT)
@require_POST
def help_book(request):
    """Book a published free time. It is confirmed straight away."""
    user_id = request.session['user_id']
    try:
        slot_id = int(request.POST.get('slot_id', ''))
    except ValueError:
        messages.error(request, 'Please choose a time.')
        return redirect('student_help')

    conn = connect_db()
    try:
        with conn.cursor() as cur:
            booking = book_slot(cur, user_id, slot_id, local_now())
        conn.commit()
    except BookingError as refusal:
        messages.info(request, str(refusal))
        return redirect('student_help')
    finally:
        conn.close()         # closing without a commit undoes anything half done

    when_text = format_appointment_time(booking['when'])
    messages.success(request, f"Booked. You are seeing {booking['professional_name']} on {when_text}.")
    _email_booking(request, booking, when_text)
    return redirect('student_help')


def _email_booking(request, booking, when_text):
    """Both people get a confirmation. A mail problem never undoes the booking."""
    student_name, pro_name = request.session['user_name'], booking['professional_name']
    copies = (
        (request.session['email'], student_name, pro_name, 'student_help', booking['withdrawn']),
        (booking['professional_email'], pro_name, student_name, 'professional_appointments', 0),
    )
    for to_email, name, other, page, withdrawn in copies:
        try:
            send_booking_email(
                to_email, name, other, when_text,
                make_appointment_ics(booking['id'], booking['when'], other, APPOINTMENT_SLOT_MINUTES),
                request.build_absolute_uri(safe_reverse(page)), withdrawn,
            )
        except EmailSendError:
            messages.warning(request, f'The booking is saved, but the email to {name} could not be sent.')


@login_required_role(ROLE_STUDENT)
@require_POST
def help_end_session(request, appointment_id):
    """
    The student ends their own session, so nobody is ever stuck with one professional.
    Before the start time this cancels the appointment.
    """
    user_id = request.session['user_id']
    now = local_now()
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT professional_id FROM appointments WHERE id = %s AND student_id = %s",
                (appointment_id, user_id),
            )
            own = cur.fetchone()
            if own:
                lock_professional(cur, own['professional_id'])
            lock_student(cur, user_id)
            cur.execute(
                "UPDATE appointments SET status = CASE WHEN scheduled_at > %s THEN 'cancelled' ELSE 'completed' END "
                "WHERE id = %s AND student_id = %s AND status = 'accepted' "
                "RETURNING professional_id, scheduled_at",
                (now, appointment_id, user_id),
            )
            ended = cur.fetchone()
            pro = None
            if ended:
                if ended['scheduled_at'] and ended['scheduled_at'] > now:
                    reopen_slot(cur, appointment_id)
                cur.execute("SELECT full_name, email, is_active FROM users WHERE id = %s", (ended['professional_id'],))
                pro = cur.fetchone()
        conn.commit()
    finally:
        conn.close()

    if not ended:
        messages.info(request, 'That session has already ended.')
        return redirect('student_help')

    student_name = request.session['user_name']
    upcoming = ended['scheduled_at'] if ended['scheduled_at'] and ended['scheduled_at'] > now else None
    if upcoming:
        messages.success(request, f"Your appointment with {pro['full_name']} is cancelled. "
                                  "You can now choose another time or professional.")
    else:
        messages.success(request, f"Your sessions with {pro['full_name']} have ended. "
                                  "You can now request another professional.")

    when_text = format_appointment_time(upcoming) if upcoming else ''
    if pro['is_active']:
        ics = ''
        if upcoming:
            ics = make_appointment_ics(appointment_id, upcoming, student_name, APPOINTMENT_SLOT_MINUTES,
                                       cancelled=True)
        try:
            send_session_ended_email(pro['email'], pro['full_name'], student_name, when_text, ics)
        except EmailSendError:
            if upcoming:
                messages.warning(request, f"We could not email {pro['full_name']}. Please tell them you "
                                          "will not attend.")
    if upcoming:
        try:
            send_cancellation_email(
                request.session['email'], student_name, pro['full_name'], when_text,
                make_appointment_ics(appointment_id, upcoming, pro['full_name'], APPOINTMENT_SLOT_MINUTES,
                                     cancelled=True),
                request.build_absolute_uri(safe_reverse('student_help')), by_reader=True,
            )
        except EmailSendError:
            logger.warning('Cancellation copy for appointment %s was not sent', appointment_id)
    return redirect('student_help')


# ════════════════════════════════════════════════════════════════════
#  EVENTS: upcoming only, RSVP toggle
# ════════════════════════════════════════════════════════════════════

@login_required_role(ROLE_STUDENT)
def events_page(request):
    user_id = request.session['user_id']
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT e.id, e.title, e.date, e.time, e.venue, e.description, e.rsvp_count, "
                "       (r.id IS NOT NULL) AS going "
                "FROM events e LEFT JOIN event_rsvps r ON r.event_id = e.id AND r.student_id = %s "
                "WHERE e.date >= CURRENT_DATE ORDER BY e.date, e.time",
                (user_id,),
            )
            events = cur.fetchall()
    finally:
        conn.close()

    for index, event in enumerate(events):
        event['banner'] = EVENT_BANNERS[index % len(EVENT_BANNERS)]
    return render(request, 'student/events.html', {'events': events})


@login_required_role(ROLE_STUDENT)
@require_POST
def event_rsvp(request, event_id):
    """Toggle this student's RSVP. The count changes in the same transaction."""
    user_id = request.session['user_id']
    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT title FROM events WHERE id = %s AND date >= CURRENT_DATE FOR UPDATE",
                (event_id,),
            )
            event = cur.fetchone()
            if event is None:
                conn.rollback()
                messages.error(request, 'That event is no longer open for RSVPs.')
                return redirect('student_events')

            cur.execute(
                "DELETE FROM event_rsvps WHERE student_id = %s AND event_id = %s RETURNING id",
                (user_id, event_id),
            )
            if cur.fetchone():
                cur.execute("UPDATE events SET rsvp_count = GREATEST(rsvp_count - 1, 0) WHERE id = %s", (event_id,))
                message = f"Your RSVP for “{event['title']}” was cancelled."
            else:
                cur.execute(
                    "INSERT INTO event_rsvps (student_id, event_id) VALUES (%s, %s) RETURNING id",
                    (user_id, event_id),
                )
                cur.execute("UPDATE events SET rsvp_count = rsvp_count + 1 WHERE id = %s", (event_id,))
                message = f"You’re going to “{event['title']}”."
        conn.commit()
    finally:
        conn.close()

    messages.success(request, message)
    return redirect('student_events')