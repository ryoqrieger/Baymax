"""
One professional per student (Sprint 11).

A student is "in a session" while they have an accepted appointment with an
active professional. Every change that could start one takes the student's lock
first, so two professionals cannot accept the same student at the same moment.
Lock order everywhere: professional first, then student.
"""
from core.components import STUDENT_SESSION_LOCK


def lock_student(cur, student_id: int) -> None:
    """Held until the transaction ends."""
    cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (STUDENT_SESSION_LOCK, student_id))


def current_session(cur, student_id: int):
    """The student's open session (id, professional, time), or None."""
    cur.execute(
        "SELECT a.id, a.professional_id, a.scheduled_at, u.full_name AS professional_name, "
        "       u.email AS professional_email "
        "FROM appointments a JOIN users u ON u.id = a.professional_id "
        "WHERE a.student_id = %s AND a.status = 'accepted' AND u.is_active = TRUE "
        "ORDER BY a.scheduled_at DESC NULLS LAST, a.id DESC",
        (student_id,),
    )
    return cur.fetchone()


def withdraw_pending_requests(cur, student_id: int, keep_id: int) -> int:
    """Close the student's other waiting requests. Returns how many."""
    cur.execute(
        "UPDATE appointments SET status = 'cancelled', is_new = FALSE "
        "WHERE student_id = %s AND status = 'pending' AND id <> %s RETURNING id",
        (student_id, keep_id),
    )
    return len(cur.fetchall())