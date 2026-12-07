"""Rebuild the Storage screen's file index from the database and disk.

The admin Storage screen reads a snapshot (`dash.MediaIndex`) so it never has to
stat thousands of files per page. Click "Rescan" on that screen, or run this —
handy on a big site, or from cron:

    python manage.py scan_media
"""
from django.core.management.base import BaseCommand

from dash import storage


class Command(BaseCommand):
    help = 'Rebuild the media file index used by the admin Storage screen.'

    def handle(self, *args, **options):
        r = storage.rebuild_index()
        self.stdout.write(self.style.SUCCESS(
            f"Indexed {r['files']} file(s), {storage.human_bytes(r['bytes'])} in use, "
            f"{r['missing']} missing from storage."))
