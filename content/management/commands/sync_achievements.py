"""Create/refresh the sport-by-sport achievement catalog (idempotent).

Run after `seed_sports` on a fresh environment so each badge links to its
sport, and any time content/achievement_catalog.py is edited.

    python manage.py sync_achievements
"""
from django.core.management.base import BaseCommand

from content.achievement_catalog import sync_catalog
from content.models import Achievement
from tournaments.models import Sport


class Command(BaseCommand):
    help = 'Create or update the achievement catalog (safe to re-run).'

    def handle(self, *args, **options):
        created, updated = sync_catalog(Achievement, Sport)
        self.stdout.write(self.style.SUCCESS(
            f'Achievements synced: {created} created, {updated} updated, '
            f'{Achievement.objects.count()} total.'))
