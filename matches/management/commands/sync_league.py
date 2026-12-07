"""
python manage.py sync_league
Copies Kenkey Boys' fixtures and the league table from the Sunday League website right now.
"""
from django.core.management.base import BaseCommand

from matches.league_sync import run_sync


class Command(BaseCommand):
    help = "Copy Kenkey Boys' fixtures and the league table from the Sunday League website."

    def handle(self, *args, **options):
        self.stdout.write("Syncing from the Sunday League website...")
        summary = run_sync()
        # Red if it failed, green if it worked
        style = self.style.ERROR if summary.startswith("Failed") else self.style.SUCCESS
        self.stdout.write(style(summary))