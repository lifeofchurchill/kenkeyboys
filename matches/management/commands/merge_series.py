"""
Turn several single-game fixtures against one club on one day into ONE best-of series.

For nights entered game by game before series fixtures existed. Every game's score is kept
(including ones typed in by hand), EA links move onto the series' games, and the player
stats are combined.

Preview first (changes nothing):
    live.bat merge_series --opponent "Over 400 Dreams" --date 2026-11-30
Then, if the list is right, do it:
    live.bat merge_series --opponent "Over 400 Dreams" --date 2026-11-30 --apply
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import ProtectedError
from django.utils import timezone

from matches.models import Match, PlayerMatchStat, SeriesGame


class Command(BaseCommand):
    help = "Merge one day's single-game fixtures against a club into one best-of series."

    def add_arguments(self, parser):
        parser.add_argument("--opponent", required=True, help='The club\'s name, e.g. "Over 400 Dreams".')
        parser.add_argument("--date", required=True, help="The day the games were played, e.g. 2026-11-30.")
        parser.add_argument("--best-of", type=int, default=5, choices=[3, 5, 7], help="The series format (default 5).")
        parser.add_argument("--apply", action="store_true", help="Make the change. Without it, only a preview is shown.")

    def handle(self, *args, **options):
        best_of = options["best_of"]
        try:
            day = date.fromisoformat(options["date"])
        except ValueError:
            raise CommandError("Write the date like 2026-11-30.")

        # The day's fixtures against that club, in the order they were played (cancelled ones left out)
        matches = list(
            Match.objects.filter(opponent__name__iexact=options["opponent"].strip(), kickoff__date=day)
            .exclude(status=Match.Status.CANCELLED)
            .order_by("kickoff")
        )

        # Safety checks before anything changes
        if len(matches) < 2:
            raise CommandError(f"Found {len(matches)} fixture(s) against that club on {day}. A series needs at least 2.")
        if len(matches) > best_of:
            raise CommandError(f"Found {len(matches)} games, more than best of {best_of}. "
                               "Use --best-of 7, or set the extra ones to Cancelled first.")
        for match in matches:
            if match.is_series:
                raise CommandError(f"{match} is already a series.")
            if match.result is None:
                raise CommandError(f"{match} has no result yet. Fill in its score first.")

        # ---------- Preview ----------
        self.stdout.write(f"These {len(matches)} fixtures become one best of {best_of}:")
        for number, match in enumerate(matches, start=1):
            self.stdout.write(
                f"  Game {number}: {timezone.localtime(match.kickoff):%H:%M}  "
                f"{match.our_score}-{match.opponent_score}  (match {match.pk}, {match.stats.count()} player stat lines)"
            )
        won = sum(1 for m in matches if m.our_score > m.opponent_score)
        lost = sum(1 for m in matches if m.our_score < m.opponent_score)
        self.stdout.write(f"Series score: {won}-{lost} in games won (draws count for neither side).")

        if not options["apply"]:
            self.stdout.write(self.style.WARNING("Preview only, nothing changed. Add --apply to do it."))
            return

        # ---------- Merge ----------
        try:
            # atomic: everything happens, or (on any error) nothing does
            with transaction.atomic():
                keep = self.merge(matches, best_of)
        except ProtectedError:
            raise CommandError("One of these fixtures is linked to something that blocks deleting it "
                               "(e.g. a news post). Nothing was changed.")

        self.stdout.write(self.style.SUCCESS(
            f"Done: match {keep.pk} is now a best of {best_of}, {keep.our_score}-{keep.opponent_score} in games won, "
            f"locked as confirmed. Removed {len(matches) - 1} old fixture(s)."
        ))

    def merge(self, matches, best_of):
        keep = matches[0]   # the first fixture becomes the series, so its page address stays the same

        # Read everything we need before deleting anything
        games = [(number, m.kickoff, m.our_score, m.opponent_score, m.ea_match_id)
                 for number, m in enumerate(matches, start=1)]
        totals = {}
        for match in matches:
            for line in match.stats.select_related("player"):
                t = totals.setdefault(line.player_id, {"player": line.player, "goals": 0, "assists": 0,
                                                       "ratings": [], "motm": 0})
                t["goals"] += line.goals
                t["assists"] += line.assists
                t["ratings"].append(line.rating)
                t["motm"] += line.is_motm

        # Remove the other fixtures (their stats go with them; the numbers are saved above)
        for match in matches[1:]:
            match.delete()

        # Turn the first fixture into the series
        keep.stats.all().delete()
        keep.ea_match_id = None           # a series keeps its EA links on its games instead
        keep.best_of = best_of
        keep.status = Match.Status.FINISHED
        keep.result_confirmed = True      # so the automatic import never changes it
        keep.save(update_fields=["ea_match_id", "best_of", "status", "result_confirmed"])

        for number, played_at, ours, theirs, ea_id in games:
            SeriesGame.objects.create(match=keep, number=number, played_at=played_at,
                                      our_score=ours, opponent_score=theirs, ea_match_id=ea_id)
        keep.update_series_score()        # score = games won by each side

        # One combined stat line per player: totals, average rating, and one man of the series
        def average(t):
            return sum(t["ratings"]) / len(t["ratings"])

        motm = max(totals.values(), key=lambda t: (t["motm"], average(t)), default=None)
        for t in totals.values():
            PlayerMatchStat.objects.create(
                match=keep,
                player=t["player"],
                goals=t["goals"],
                assists=t["assists"],
                rating=round(average(t), 1),
                is_motm=t is motm and t["motm"] > 0,
            )
        return keep