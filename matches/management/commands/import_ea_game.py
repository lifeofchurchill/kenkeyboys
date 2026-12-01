"""
Put one specific EA game onto one specific match, chosen by hand.

For when the automatic import picks the wrong game or can't find one, e.g. several
games against the same club in one night. Find the game's time with:
    python manage.py ea_recent
then run it against the live database:
    live.bat import_ea_game --match 27 --at 22:06
"""
from datetime import datetime, timezone as dt_timezone

from django.conf import settings
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from club.models import Player
from matches.management.commands.import_ea_matches import Command as ImportCommand
from matches.models import Match


# Built on the normal import, so it saves scores and player stats in exactly the same way
class Command(ImportCommand):
    help = "Import one EA game (picked by its time in ea_recent) onto one match."

    def add_arguments(self, parser):
        parser.add_argument("--match", type=int, required=True,
                            help="The match's number, from its admin address: /admin/matches/match/NUMBER/change/")
        parser.add_argument("--at", required=True,
                            help='The game\'s time exactly as ea_recent shows it, e.g. "22:06".')

    def handle(self, *args, **options):
        our_id = str(settings.EA_CLUB_ID)

        # 1. The match to fill in
        try:
            match = Match.objects.select_related("opponent").get(pk=options["match"])
        except Match.DoesNotExist:
            raise CommandError(f"There is no match number {options['match']}. Check the number in the admin address.")

        # 2. The EA game that ended at that time (EA's times are when a game ended)
        wanted = options["at"].strip()
        games = []
        for raw in self.fetch_friendlies():
            played_at = datetime.fromtimestamp(int(raw["timestamp"]), tz=dt_timezone.utc)
            # localtime: Ghana time, the same clock ea_recent shows
            if timezone.localtime(played_at).strftime("%H:%M") == wanted:
                games.append((played_at, raw))
        if not games:
            raise CommandError(f'No recent EA friendly ended at {wanted}. '
                               'Run "python manage.py ea_recent" and copy a time from that list.')
        # If two days have a game at the same time, take the newest
        _, raw = max(games, key=lambda g: g[0])
        ea_id = str(raw["matchId"])

        # 3. Safety check: the game must be against this match's opponent
        ea_opponent = self.opponent_of(raw, our_id).get("details", {}).get("name", "")
        if ea_opponent.strip().lower() != match.opponent.name.strip().lower():
            raise CommandError(f'The {wanted} game was against "{ea_opponent}", but match {match.pk} '
                               f'is against "{match.opponent.name}". Check the match number.')

        players = {p.gamertag.lower(): p for p in Player.objects.all()}

        # atomic: moving the game and saving the new result happen together or not at all
        with transaction.atomic():
            # 4. If another match is holding this game, take it off that one first
            holder = Match.objects.filter(ea_match_id=ea_id).exclude(pk=match.pk).first()
            if holder:
                holder.ea_match_id = None
                holder.status = Match.Status.UPCOMING
                holder.our_score = None
                holder.opponent_score = None
                holder.save(update_fields=["ea_match_id", "status", "our_score", "opponent_score"])
                holder.stats.all().delete()
                self.stdout.write(self.style.WARNING(f"  Moved this game off: {holder} (it now has no result)"))

            # 5. Save the score and player stats, then lock it so the automatic import never changes it
            self.apply_result(match, raw, ea_id, our_id, players)
            match.result_confirmed = True
            match.save(update_fields=["result_confirmed"])

        self.stdout.write(self.style.SUCCESS(f"Done: match {match.pk} now shows "
                                             f"{match.our_score}-{match.opponent_score}, locked as confirmed."))