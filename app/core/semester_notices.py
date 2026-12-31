"""
Emails for appointments cancelled by a semester transition (Sprint 12).

They go out after the transition has committed, so a mail problem never undoes
it. Sending stops after a time budget (the server ends long requests), and
whoever was not reached is returned so the admin can tell them.
"""
import logging
import time

from core.components import APPOINTMENT_SLOT_MINUTES, SEMESTER_EMAIL_BUDGET_SECONDS
from core.email_utils import EmailSendError, send_cancellation_email
from core.utils import format_appointment_time, make_appointment_ics

logger = logging.getLogger(__name__)


def send_closure_emails(cancelled: list, student_url: str, professional_url: str) -> list:
    """Email both people for each cancelled row. Returns a line for every one not reached."""
    deadline = time.monotonic() + SEMESTER_EMAIL_BUDGET_SECONDS
    missed = []
    for row in cancelled:
        when_text = format_appointment_time(row['scheduled_at'])
        for reader, other, url in (('student', 'professional', student_url),
                                   ('professional', 'student', professional_url)):
            if not row[f'{reader}_active']:
                continue
            name, other_name = row[f'{reader}_name'], row[f'{other}_name']
            line = f'{name} (appointment with {other_name}, {when_text})'
            if time.monotonic() >= deadline:
                missed.append(line)
                continue
            try:
                send_cancellation_email(
                    row[f'{reader}_email'], name, other_name, when_text,
                    make_appointment_ics(row['id'], row['scheduled_at'], other_name, APPOINTMENT_SLOT_MINUTES,
                                         cancelled=True),
                    url, by_reader=False, semester_closed=True,
                )
            except EmailSendError:
                logger.warning('Semester closure email for appointment %s was not sent', row['id'])
                missed.append(line)
    return missed