"""
Daily appointment reminders (Sprint 10).

Used by the scheduled web job (/cron/reminders/) and by `manage.py send_reminders`.
Safe to run any number of times: each appointment is claimed in the database
before its email is sent, so two runs at once cannot both send it.
"""
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings

from core.components import REMINDER_BATCH_LIMIT, REMINDER_WINDOW_HOURS
from core.db import connect_db
from core.email_utils import send_appointment_reminder_email
from core.utils import format_appointment_time, safe_reverse

logger = logging.getLogger(__name__)


def public_base_url() -> str:
    """https://<your address> from the settings, or '' when neither variable is set."""
    domain = settings.SITE_DOMAIN or settings.VERCEL_PRODUCTION_DOMAIN
    domain = domain.split('://')[-1].strip('/')
    return f'https://{domain}' if domain else ''


def local_now() -> datetime:
    """Now in the app's time zone, without tzinfo, to match how appointment times are stored."""
    return datetime.now(ZoneInfo(settings.TIME_ZONE)).replace(tzinfo=None)


def send_due_reminders(base_url: str, time_budget: float = None, now: datetime = None) -> dict:
    """
    Email every student with an accepted, not yet reminded appointment in the window.
    Returns counts only: {'sent', 'failed', 'left'}. 'left' were not attempted
    because the time budget ran out.
    """
    now = now or local_now()
    help_url = base_url + safe_reverse('student_help')
    started = time.monotonic()
    counts = {'sent': 0, 'failed': 0, 'left': 0}

    conn = connect_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT a.id, a.scheduled_at, s.full_name AS student_name, s.email AS student_email, "
                "       p.full_name AS professional_name "
                "FROM appointments a "
                "JOIN users s ON s.id = a.student_id "
                "JOIN users p ON p.id = a.professional_id "
                "WHERE a.status = 'accepted' AND a.reminder_sent_at IS NULL "
                "  AND a.scheduled_at > %s AND a.scheduled_at <= %s "
                "  AND s.is_active AND p.is_active "
                "ORDER BY a.scheduled_at LIMIT %s",
                (now, now + timedelta(hours=REMINDER_WINDOW_HOURS), REMINDER_BATCH_LIMIT),
            )
            due = cur.fetchall()
        conn.commit()

        for index, row in enumerate(due):
            if time_budget is not None and time.monotonic() - started >= time_budget:
                counts['left'] = len(due) - index
                break

            # Claim it first. No row back means another run (or a status change) got there.
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE appointments SET reminder_sent_at = %s "
                    "WHERE id = %s AND status = 'accepted' AND reminder_sent_at IS NULL RETURNING id",
                    (now, row['id']),
                )
                claimed = cur.fetchone()
            conn.commit()
            if not claimed:
                continue

            try:
                send_appointment_reminder_email(
                    row['student_email'], row['student_name'], row['professional_name'],
                    format_appointment_time(row['scheduled_at']), help_url,
                )
                counts['sent'] += 1
            except Exception as exc:     # give the claim back so a later run can try again
                logger.error('Reminder for appointment %s failed (%s)', row['id'], type(exc).__name__)
                with conn.cursor() as cur:
                    cur.execute("UPDATE appointments SET reminder_sent_at = NULL WHERE id = %s", (row['id'],))
                conn.commit()
                counts['failed'] += 1
    finally:
        conn.close()

    logger.info('Reminders: %s', counts)
    return counts