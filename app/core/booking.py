"""
Booking a free time and cancelling an appointment (Sprint 11).

Every change takes the professional's lock first and then the student's, the same
order as accepting a request, so two clicks can never book one time twice.
"""
from datetime import datetime, timedelta

from core.components import (
    APPOINTMENT_SLOT_MINUTES,
    BOOKING_CLOSES_HOURS,
    BOOKING_MAX_CANCELS_PER_HOUR,
)
from core.session_rule import current_session, lock_student, withdraw_pending_requests


class BookingError(Exception):
    """The booking was refused. The message is safe to show the student."""


def lock_professional(cur, professional_id: int) -> None:
    cur.execute("SELECT pg_advisory_xact_lock(%s)", (professional_id,))


def open_slots(cur, now: datetime) -> dict:
    """{professional_id: [slot, ...]} of the free times a student can still book."""
    cur.execute(
        "SELECT sl.id, sl.professional_id, sl.starts_at FROM availability_slots sl "
        "WHERE sl.appointment_id IS NULL AND sl.starts_at > %s "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM appointments o "
        "  WHERE o.professional_id = sl.professional_id AND o.status = 'accepted' "
        "    AND o.scheduled_at > sl.starts_at - make_interval(mins => %s) "
        "    AND o.scheduled_at < sl.starts_at + make_interval(mins => %s)"
        ") ORDER BY sl.starts_at",
        (now + timedelta(hours=BOOKING_CLOSES_HOURS), APPOINTMENT_SLOT_MINUTES, APPOINTMENT_SLOT_MINUTES),
    )
    grouped = {}
    for slot in cur.fetchall():
        grouped.setdefault(slot['professional_id'], []).append(slot)
    return grouped


def book_slot(cur, student_id: int, slot_id: int, now: datetime) -> dict:
    """
    Book one free time inside the caller's transaction.
    Returns the appointment (id, when, professional name and email, withdrawn count).
    """
    cur.execute(
        "SELECT sl.professional_id, u.full_name, u.email FROM availability_slots sl "
        "JOIN users u ON u.id = sl.professional_id "
        "WHERE sl.id = %s AND u.role = 'professional' AND u.is_active = TRUE",
        (slot_id,),
    )
    pro = cur.fetchone()
    taken = BookingError('That time is no longer available. Please pick another one.')
    if pro is None:
        raise taken

    lock_professional(cur, pro['professional_id'])
    lock_student(cur, student_id)
    session = current_session(cur, student_id)
    if session:
        raise BookingError(f"You are already in a session with {session['professional_name']}. "
                           "You can book again after that session ends.")

    cur.execute(
        "SELECT COUNT(*) AS n FROM appointments WHERE student_id = %s AND status = 'cancelled' "
        "AND scheduled_at IS NOT NULL AND created_at > NOW() - INTERVAL '1 hour'",
        (student_id,),
    )
    if cur.fetchone()['n'] >= BOOKING_MAX_CANCELS_PER_HOUR:
        raise BookingError('You have cancelled several bookings in a short time. Please try again in an hour.')

    # The time must still be free and far enough ahead at the moment of writing.
    cur.execute(
        "INSERT INTO appointments (student_id, professional_id, status, scheduled_at, is_new) "
        "SELECT %s, sl.professional_id, 'accepted', sl.starts_at, FALSE FROM availability_slots sl "
        "WHERE sl.id = %s AND sl.appointment_id IS NULL AND sl.starts_at > %s "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM appointments o "
        "  WHERE o.professional_id = sl.professional_id AND o.status = 'accepted' "
        "    AND o.scheduled_at > sl.starts_at - make_interval(mins => %s) "
        "    AND o.scheduled_at < sl.starts_at + make_interval(mins => %s)"
        ") RETURNING id, scheduled_at",
        (student_id, slot_id, now + timedelta(hours=BOOKING_CLOSES_HOURS),
         APPOINTMENT_SLOT_MINUTES, APPOINTMENT_SLOT_MINUTES),
    )
    made = cur.fetchone()
    if not made:
        raise taken
    cur.execute("UPDATE availability_slots SET appointment_id = %s WHERE id = %s", (made['id'], slot_id))
    withdrawn = withdraw_pending_requests(cur, student_id, made['id'])
    return {
        'id': made['id'], 'when': made['scheduled_at'], 'withdrawn': withdrawn,
        'professional_name': pro['full_name'], 'professional_email': pro['email'],
    }


def reopen_slot(cur, appointment_id: int) -> None:
    """The student cancelled: the professional is still free, so the time can be booked again."""
    cur.execute("UPDATE availability_slots SET appointment_id = NULL WHERE appointment_id = %s", (appointment_id,))


def remove_slot(cur, appointment_id: int) -> None:
    """The professional cancelled: they are not free then."""
    cur.execute("DELETE FROM availability_slots WHERE appointment_id = %s", (appointment_id,))