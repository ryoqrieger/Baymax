"""
python manage.py setup_db

One-time (and safe to repeat) setup of the tables Django makes itself, in one go:
  1. migrate            sessions, sites, Google sign-in tables
  2. createcachetable   the rate-limit cache table (baymax_cache)
  3. django_site        written with SITE_DOMAIN from your .env, so Google sign-in knows your address

It does NOT touch the ten Baymax tables: those come from schema/schema.sql, which wipes and
rebuilds them, so you run that yourself, on purpose, in the Neon SQL Editor.
"""
from django.conf import settings
from django.contrib.sites.models import Site
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from core.components import SITE_DISPLAY_NAME


class Command(BaseCommand):
    help = 'Run migrate, createcachetable and set the django_site address (from SITE_DOMAIN).'

    def handle(self, *args, **options):
        domain = settings.SITE_DOMAIN.strip()
        if not domain:
            raise CommandError('SITE_DOMAIN is empty. Put your address in .env, like '
                               'SITE_DOMAIN=ryo-baymax.vercel.app (no https://), then run this again.')
        if '://' in domain or '/' in domain:
            raise CommandError('SITE_DOMAIN must be just the address, like ryo-baymax.vercel.app '
                               '(no https:// and no slashes).')

        self.stdout.write('Step 1 of 3: migrate')
        call_command('migrate', interactive=False, verbosity=0)
        self.stdout.write('Step 2 of 3: createcachetable')
        call_command('createcachetable', verbosity=0)
        self.stdout.write('Step 3 of 3: django_site')
        Site.objects.update_or_create(
            pk=settings.SITE_ID, defaults={'domain': domain, 'name': SITE_DISPLAY_NAME})

        self.stdout.write(self.style.SUCCESS(
            f'Done. Database is ready and the site address is {domain}. '
            'Open /health/ on your site to confirm.'))