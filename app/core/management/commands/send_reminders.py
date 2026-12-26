"""python manage.py send_reminders: send the due appointment reminders by hand."""
from django.core.management.base import BaseCommand, CommandError

from core.reminders import public_base_url, send_due_reminders


class Command(BaseCommand):
    help = 'Email students about accepted appointments starting soon (safe to run twice).'

    def handle(self, *args, **options):
        base_url = public_base_url()
        if not base_url:
            raise CommandError('SITE_DOMAIN is empty, so the email links would be broken. Add it to .env, '
                               'like SITE_DOMAIN=ryo-baymax.vercel.app (no https://).')
        counts = send_due_reminders(base_url)
        self.stdout.write(f"Sent {counts['sent']}, failed {counts['failed']}.")