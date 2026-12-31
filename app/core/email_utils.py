"""
All outgoing email lives here (architecture rule 5) — views never send mail.

Emails are plain text on purpose: HTML email requires inline styles, which
this project forbids, and plain text is the most reliable for a one-time code.
"""
import logging

from django.conf import settings
from django.core.mail import EmailMessage, get_connection
from django.template.loader import render_to_string

from core.components import EMAIL_SEND_TIMEOUT_SECONDS, EMERGENCY_NUMBER

logger = logging.getLogger(__name__)


class EmailSendError(Exception):
    """Raised when a message could not be delivered to the mail server."""


def _send(to_email: str, subject: str, body: str, attachments=()) -> None:
    """attachments: (filename, text content, mimetype) tuples."""
    try:
        connection = get_connection(timeout=EMAIL_SEND_TIMEOUT_SECONDS)
        message = EmailMessage(
            subject=subject,
            body=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[to_email],
            connection=connection,
        )
        for filename, content, mimetype in attachments:
            message.attach(filename, content, mimetype)
        message.send(fail_silently=False)
    except Exception as exc:  # SMTP, DNS, timeout, authentication ...
        logger.exception('Could not send "%s" email', subject)
        raise EmailSendError(str(exc)) from exc


def send_otp_email(to_email: str, full_name: str, otp: str, ttl_minutes: int) -> None:
    """Send the registration verification code."""
    body = render_to_string('emails/otp.txt', {
        'full_name': full_name,
        'otp': otp,
        'ttl_minutes': ttl_minutes,
    })
    _send(to_email, f'{otp} is your Baymax verification code', body)


def send_password_set_email(to_email: str, full_name: str, role_label: str, link: str, ttl_days: int) -> None:
    """Send the "set your password" link to a new account created by Admin IT."""
    body = render_to_string('emails/set_password.txt', {
        'full_name': full_name,
        'role_label': role_label,
        'link': link,
        'ttl_days': ttl_days,
    })
    _send(to_email, 'Set your Baymax password', body)


def send_password_reset_email(to_email: str, full_name: str, link: str, ttl_minutes: int) -> None:
    """Send the "forgot password" link. It never says anything about the account beyond the name."""
    body = render_to_string('emails/reset_password.txt', {
        'full_name': full_name,
        'link': link,
        'ttl_minutes': ttl_minutes,
    })
    _send(to_email, 'Reset your Baymax password', body)


def send_appointment_accepted_email(to_email: str, student_name: str, professional_name: str,
                                    when_text: str, ics_text: str, sign_in_url: str, withdrawn: int = 0) -> None:
    """Tell a student a professional accepted their request. Who and when only, no health information."""
    body = render_to_string('emails/appointment_accepted.txt', {
        'student_name': student_name,
        'professional_name': professional_name,
        'when_text': when_text,
        'sign_in_url': sign_in_url,
        'withdrawn': withdrawn,
    })
    _send(to_email, 'Your Baymax appointment is confirmed', body,
          attachments=[('baymax-appointment.ics', ics_text, 'text/calendar')])


def send_appointment_declined_email(to_email: str, student_name: str, professional_name: str,
                                    help_url: str, help_now_url: str) -> None:
    """Tell a student a professional could not take their request, and point to support."""
    body = render_to_string('emails/appointment_declined.txt', {
        'student_name': student_name,
        'professional_name': professional_name,
        'help_url': help_url,
        'help_now_url': help_now_url,
        'emergency_number': EMERGENCY_NUMBER['number'],
    })
    _send(to_email, 'An update on your Baymax request', body)


def send_appointment_reminder_email(to_email: str, student_name: str, professional_name: str,
                                    when_text: str, help_url: str) -> None:
    """Remind a student of an accepted appointment. Who and when only, no health information."""
    body = render_to_string('emails/appointment_reminder.txt', {
        'student_name': student_name,
        'professional_name': professional_name,
        'when_text': when_text,
        'help_url': help_url,
    })
    _send(to_email, 'Reminder: your Baymax appointment', body)


def send_session_ended_email(to_email: str, professional_name: str, student_name: str, when_text: str,
                             ics_text: str = '') -> None:
    """Tell a professional a student ended the sessions. when_text is '' when nothing was upcoming."""
    body = render_to_string('emails/session_ended.txt', {
        'professional_name': professional_name,
        'student_name': student_name,
        'when_text': when_text,
    })
    _send(to_email, 'A student ended their Baymax sessions', body,
          attachments=[('baymax-cancelled.ics', ics_text, 'text/calendar')] if ics_text else ())


def send_booking_email(to_email: str, name: str, other_name: str, when_text: str, ics_text: str,
                       page_url: str, withdrawn: int = 0) -> None:
    """Confirm a booked time, to the student or the professional. Who and when only."""
    body = render_to_string('emails/booking_confirmed.txt', {
        'name': name,
        'other_name': other_name,
        'when_text': when_text,
        'page_url': page_url,
        'withdrawn': withdrawn,
    })
    _send(to_email, 'Your Baymax appointment is booked', body,
          attachments=[('baymax-appointment.ics', ics_text, 'text/calendar')])


def send_cancellation_email(to_email: str, name: str, other_name: str, when_text: str, ics_text: str,
                            page_url: str, by_reader: bool, semester_closed: bool = False) -> None:
    """Say an upcoming appointment is off. by_reader: the person reading this is the one who cancelled."""
    body = render_to_string('emails/booking_cancelled.txt', {
        'name': name,
        'other_name': other_name,
        'when_text': when_text,
        'page_url': page_url,
        'by_reader': by_reader,
        'semester_closed': semester_closed,
    })
    _send(to_email, 'Your Baymax appointment is cancelled', body,
          attachments=[('baymax-cancelled.ics', ics_text, 'text/calendar')])