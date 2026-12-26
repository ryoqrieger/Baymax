"""Endpoints called by Vercel's scheduler, not by people."""
import hmac
import logging

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from core.components import CRON_SECRET_MIN_LENGTH, REMINDER_TIME_BUDGET_SECONDS
from core.reminders import public_base_url, send_due_reminders

logger = logging.getLogger(__name__)


def _from_scheduler(request) -> bool:
    """True only when the request carries `Authorization: Bearer <CRON_SECRET>`."""
    secret = settings.CRON_SECRET
    if len(secret) < CRON_SECRET_MIN_LENGTH:
        logger.warning('CRON_SECRET is not set or is shorter than %s characters.', CRON_SECRET_MIN_LENGTH)
        return False
    supplied = request.headers.get('Authorization', '')
    return hmac.compare_digest(supplied.encode('utf-8'), f'Bearer {secret}'.encode('utf-8'))


@never_cache
@require_GET
def reminders(request):
    """Send the appointment reminders that are due. Answers with counts only."""
    if not _from_scheduler(request):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    base_url = public_base_url() or request.build_absolute_uri('/').rstrip('/')
    counts = send_due_reminders(base_url, time_budget=REMINDER_TIME_BUDGET_SECONDS)
    # A run where nothing could be sent shows up as an error in Vercel's logs.
    status = 500 if counts['failed'] and not counts['sent'] else 200
    return JsonResponse(counts, status=status)