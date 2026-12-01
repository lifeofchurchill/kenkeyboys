from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from club.models import Player
from matches.ea import EAError, fetch_matches, fetch_member_totals
from matches.models import Match, PlayerMatchStat, SeriesGame


class Command(BaseCommand):
    help = "Fill in results for the captain's fixtures (single games and series) from EA, and update player totals."

    # Official games and friendlies are both played as club friendlies on EA,
    # so that is the only kind of EA match the import looks at. League and playoff games are ignored
    MATCH_TYPE = "friendlyMatch"

    # The five totals EA gives us for each member
    TOTAL_STATS = ("games", "goals", "assists", "rating", "motm")

    # An EA match counts for a fixture if it ended from 1 hour before kick-off
    # (in case the kick-off time was entered a little late)...
    EARLIEST = timedelta(hours=1)
    # ...up to 12 hours after it, which leaves room for a replay or a long series that night
    LATEST = timedelta(hours=12)

    def add_arguments(self, parser):
        # Lets you run e.g. "python manage.py import_ea_matches --days 10"
        # to look further back than usual, for instance after a week away
        parser.add_argument(
            "--days",
            type=int,
            default=3,
            help="How many days after kick-off a fixture keeps being checked (default 3).",
        )

    def handle(self, *args, **options):
        our_id = str(settings.EA_CLUB_ID)
        # Look players up by gamertag, ignoring upper/lower case
        players = {p.gamertag.lower(): p for p in Player.objects.all()}

        # Part 1: fill in the results of the captain's fixtures
        ea_matches = self.fetch_friendlies()
        updated = 0
        for fixture in self.fixtures_to_check(options["days"]):
            if fixture.is_series:
                changed = self.update_series(fixture, ea_matches, our_id, players)
            else:
                changed = self.update_fixture(fixture, ea_matches, our_id, players)
            if changed:
                updated += 1

        # Part 2: each player's overall season and career totals from EA
        self.update_totals(players)

        self.stdout.write(self.style.SUCCESS(f"Updated {updated} fixture(s)."))

    def fetch_friendlies(self):
        """The club's recent friendlies from EA (at most 10), or an empty list if EA fails."""
        try:
            return fetch_matches(self.MATCH_TYPE)
        except EAError as exc:
            self.stderr.write(self.style.ERROR(str(exc)))
            return []

    def fixtures_to_check(self, days):
        """The captain's fixtures that have kicked off recently and are not confirmed."""
        now = timezone.now()
        return (
            Match.objects.select_related("opponent")
            .filter(
                result_confirmed=False,
                kickoff__lte=now,                          # has kicked off
                kickoff__gte=now - timedelta(days=days),   # but not too long ago
            )
            .exclude(status=Match.Status.CANCELLED)
            # Finished but never linked to EA (no EA id, no series games) means the captain
            # typed the result in himself: leave it alone
            .exclude(Q(status=Match.Status.FINISHED) & Q(ea_match_id__isnull=True) & Q(games__isnull=True))
            .order_by("kickoff")
        )

    def window(self, fixture):
        """
        The time span in which an EA game can count for this fixture.

        EA's time is when a game ENDED, so a fixture's game always ends after its kick-off.
        When there are several meetings with the same club close together (a night of
        friendlies, or two legs), each fixture only looks from its own kick-off up to the
        next meeting's kick-off. The games are shared out in order and never mixed up.
        """
        start = fixture.kickoff - self.EARLIEST
        end = fixture.kickoff + self.LATEST

        same_club = (
            Match.objects.filter(opponent=fixture.opponent)
            .exclude(pk=fixture.pk)
            .exclude(status=Match.Status.CANCELLED)
        )
        previous = same_club.filter(kickoff__lt=fixture.kickoff).order_by("-kickoff").first()
        following = same_club.filter(kickoff__gt=fixture.kickoff).order_by("kickoff").first()

        # A meeting just before this one: its game ended before our kick-off, so start AT kick-off
        if previous and previous.kickoff > start:
            start = fixture.kickoff
        # A meeting after this one: its game ends after its kick-off, so stop there
        if following:
            end = min(end, following.kickoff)
        return start, end

    def candidates(self, fixture, ea_matches, our_id):
        """Every EA game against this fixture's club inside its window, oldest first, as (time, raw) pairs."""
        start, end = self.window(fixture)
        # The opponent is an Opponent entry, so its name is fixture.opponent.name
        wanted_opponent = fixture.opponent.name.strip().lower()
        found = []
        for raw in ea_matches:
            played_at = datetime.fromtimestamp(int(raw["timestamp"]), tz=dt_timezone.utc)
            opponent_name = self.opponent_of(raw, our_id).get("details", {}).get("name", "")
            if start <= played_at <= end and opponent_name.strip().lower() == wanted_opponent:
                found.append((played_at, raw))
        found.sort(key=lambda c: c[0])
        return found

    def used_elsewhere(self, ea_id, fixture):
        """True if this EA game is already the result of another fixture, or a game of another series."""
        return (
            Match.objects.filter(ea_match_id=ea_id).exclude(pk=fixture.pk).exists()
            or SeriesGame.objects.filter(ea_match_id=ea_id).exclude(match=fixture).exists()
        )

    # ---------- Single games ----------

    def update_fixture(self, fixture, ea_matches, our_id, players):
        """Give a single-game fixture the result of its game on EA. Returns True if anything changed."""
        candidates = self.candidates(fixture, ea_matches, our_id)
        if not candidates:
            return False  # not played yet, or not on EA yet

        # Prefer games played to the end, falling back to a forfeit only if nothing else fits
        # (e.g. a game quit and then replayed counts as the replay).
        # Among those, the game closest to the kick-off time the captain entered wins
        completed = [c for c in candidates if not self.is_forfeit(c[1])]
        # key=...: compare candidates by how far their time is from kick-off, in either direction
        _, chosen = min(completed or candidates, key=lambda c: abs(c[0] - fixture.kickoff))
        ea_id = str(chosen["matchId"])

        if fixture.ea_match_id == ea_id:
            return False  # already showing this game's result

        if self.used_elsewhere(ea_id, fixture):
            # This EA game already belongs to another fixture; never use it twice
            self.stderr.write(self.style.WARNING(f"  Skipped {fixture}: its EA game is used by another fixture"))
            return False

        self.apply_result(fixture, chosen, ea_id, our_id, players)
        return True

    # atomic: the score and all the stat lines change together or not at all
    @transaction.atomic
    def apply_result(self, fixture, raw, ea_id, our_id, players):
        """Write one EA game's score and stats onto a single-game fixture, replacing any earlier attempt."""
        if fixture.is_series:
            # A series is filled in game by game by update_series, never with one game
            raise CommandError(f"{fixture} is a series. Run import_ea_matches, or fix its games in the admin.")
        replacing = fixture.ea_match_id is not None
        ours = raw["clubs"][our_id]
        opponent = self.opponent_of(raw, our_id)

        fixture.ea_match_id = ea_id
        fixture.status = Match.Status.FINISHED
        # EA sends numbers as text ("3"), so convert them
        fixture.our_score = int(ours["goals"])
        fixture.opponent_score = int(opponent["goals"])
        # update_fields saves only these columns; competition, opponent and kick-off stay as the captain set them
        fixture.save(update_fields=["ea_match_id", "status", "our_score", "opponent_score"])

        # Clear any stat lines from an earlier attempt (e.g. the wrong game) before adding the new ones
        fixture.stats.all().delete()
        self.add_player_stats(fixture, [raw], our_id, players)

        action = "Replaced result for" if replacing else "Completed"
        self.stdout.write(f"{action}: {fixture} ({fixture.our_score}-{fixture.opponent_score})")

    # ---------- Series (best of 3, 5 or 7) ----------

    def update_series(self, fixture, ea_matches, our_id, players):
        """Fill in every game of a series fixture, in the order they were played. Returns True if anything changed."""
        games = [
            (played_at, raw) for played_at, raw in self.candidates(fixture, ea_matches, our_id)
            # Quits don't count: a game abandoned for lag is replayed
            if not self.is_forfeit(raw)
            # Never take a game that already belongs to another fixture
            and not self.used_elsewhere(str(raw["matchId"]), fixture)
        ][: fixture.best_of]
        if not games:
            return False  # not started yet, or not on EA yet

        new_ids = [str(raw["matchId"]) for _, raw in games]
        old_ids = list(fixture.games.order_by("number").values_list("ea_match_id", flat=True))
        if new_ids == old_ids:
            return False  # already showing exactly these games

        self.apply_series(fixture, games, our_id, players)
        return True

    @transaction.atomic
    def apply_series(self, fixture, games, our_id, players):
        """Replace a series' games, score (games won) and stats with the ones found on EA."""
        fixture.games.all().delete()
        for number, (played_at, raw) in enumerate(games, start=1):
            SeriesGame.objects.create(
                match=fixture,
                number=number,
                played_at=played_at,
                our_score=int(raw["clubs"][our_id]["goals"]),
                opponent_score=int(self.opponent_of(raw, our_id)["goals"]),
                ea_match_id=str(raw["matchId"]),
            )
        # Shown as a result as soon as games come in; later runs add the rest of the series
        fixture.status = Match.Status.FINISHED
        fixture.save(update_fields=["status"])
        fixture.update_series_score()          # score = games won by each side

        fixture.stats.all().delete()
        self.add_player_stats(fixture, [raw for _, raw in games], our_id, players)

        self.stdout.write(
            f"Series: {fixture}: {len(games)} of {fixture.best_of} game(s), "
            f"{fixture.our_score}-{fixture.opponent_score} in games won"
        )

    # ---------- Shared helpers ----------

    def opponent_of(self, raw, our_id):
        """The other club in an EA match: the key in "clubs" that is not ours."""
        return next(club for club_id, club in raw["clubs"].items() if club_id != our_id)

    def is_forfeit(self, raw):
        """True if EA says either side won because the other quit or disconnected."""
        # str(...) so it works whether EA sends "1" or 1
        return any(str(club.get("winnerByDnf")) == "1" for club in raw["clubs"].values())

    def add_player_stats(self, match, raws, our_id, players):
        """
        One stat line per squad member, added up across the given games
        (one game for a normal fixture, several for a series):
        goals and assists are totals, the rating is the average, and man of the match
        goes to whoever won it most often (best average rating breaks a tie).
        """
        totals = {}
        skipped = set()
        for raw in raws:
            for ea_player in raw["players"].get(our_id, {}).values():
                name = ea_player["playername"]
                player = players.get(name.lower())
                if player is None:
                    # Someone played who is not in our squad list (a guest or a former player)
                    skipped.add(name)
                    continue
                line = totals.setdefault(player.pk, {"player": player, "goals": 0, "assists": 0, "ratings": [], "motm": 0})
                line["goals"] += int(ea_player["goals"])
                line["assists"] += int(ea_player["assists"])
                line["ratings"].append(Decimal(ea_player["rating"]))
                # str(...) so it works whether EA sends "1" or 1
                line["motm"] += str(ea_player["mom"]) == "1"

        for name in sorted(skipped):
            self.stdout.write(self.style.WARNING(f"  Skipped unknown player: {name}"))

        def average(line):
            return sum(line["ratings"]) / len(line["ratings"])

        # The single man of the match: most awards, then best average rating
        motm = max(totals.values(), key=lambda line: (line["motm"], average(line)), default=None)
        for line in totals.values():
            PlayerMatchStat.objects.create(
                match=match,
                player=line["player"],
                goals=line["goals"],
                assists=line["assists"],
                # e.g. "6.10" -> 6.1, to fit our one-decimal rating field
                rating=round(average(line), 1),
                is_motm=line is motm and line["motm"] > 0,
            )

    def update_totals(self, players):
        """Copy each player's overall season and career totals from EA onto his Player record."""
        for prefix, career in (("season", False), ("career", True)):
            try:
                members = fetch_member_totals(career=career)
            except EAError as exc:
                self.stderr.write(self.style.ERROR(str(exc)))
                continue

            for member in members:
                # EA's "name" is the gamertag, the same key we match on for matches
                player = players.get(member["name"].lower())
                if player is None:
                    continue

                # setattr sets a field by its name as text, so this one block
                # fills season_* on the first pass and career_* on the second
                setattr(player, f"{prefix}_games", int(member["gamesPlayed"]))
                setattr(player, f"{prefix}_goals", int(member["goals"]))
                setattr(player, f"{prefix}_assists", int(member["assists"]))
                setattr(player, f"{prefix}_rating", round(Decimal(member["ratingAve"] or "0"), 1))
                setattr(player, f"{prefix}_motm", int(member["manOfTheMatch"]))

        if players:
            # Save every player in one database query instead of one query each
            Player.objects.bulk_update(
                players.values(),
                [f"{prefix}_{stat}" for prefix in ("season", "career") for stat in self.TOTAL_STATS],
            )
        self.stdout.write("Updated player totals.")