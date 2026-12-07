"""
Copies Kenkey Boys' fixtures and the league table from the Sunday League website
(its read-only feed at /api/) into this site's database.

What it changes:
  - Fixtures: adds new ones, moves kickoff times, cancels void games, fills in forfeits.
  - Table: rewrites our Sunday League table rows from the league's own table.
What it leaves alone:
  - Played results: the EA import still fills those in, WITH player stats. Only when the
    league's official score is different (e.g. a draw EA recorded as 3-0) does the
    league's score win, because the league's result is the official one.
  - Anything with "Result confirmed" ticked.
  - Friendlies and anything added by hand that isn't a league game.

It runs by itself when someone opens the home or matches page and the last sync is older
than 15 minutes (maybe_sync), and on demand with:  python manage.py sync_league
"""
import json
import logging
import os
import re
import urllib.request
from datetime import datetime, timedelta

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from .models import Competition, LeagueSync, Match, Opponent, TableRow

log = logging.getLogger(__name__)

# Where the league's feed lives, and our club's ID on EA's servers (how the feed knows which club is us).
# Both can be changed later with environment variables, without touching this code
FEED_URL = os.environ.get("LEAGUE_FEED_URL", "https://sundayproleague.vercel.app/api")
OUR_EA_CLUB_ID = os.environ.get("LEAGUE_EA_CLUB_ID", "78431")

# Our competition's name for the league. Cups become e.g. "Sunday League Football Super Cup"
LEAGUE_NAME = "Sunday League Football"

REFRESH_EVERY = timedelta(minutes=15)   # how stale the data may get before a page visit refreshes it
TIMEOUT = 6                             # seconds per request: never wait long on the league site
EA_GRACE = timedelta(hours=12)          # after this, a game the EA import never found takes the league's score


# ---------------------------------------------------------------- talking to the league site

def _get(path):
    """Fetch one feed address and turn its JSON into Python dicts and lists."""
    request = urllib.request.Request(f"{FEED_URL}{path}", headers={"User-Agent": "KenkeyBoysSite/1.0"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def _copy_logo(opponent, url):
    """Download a club's logo from the league site into our Opponent, once (only if it has none)."""
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "KenkeyBoysSite/1.0"})
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            data = response.read(3_000_000)   # logos are small; refuse anything huge
        opponent.logo.save(f"{slugify(opponent.name) or 'club'}.png", ContentFile(data), save=True)
    except Exception as exc:  # a missing logo must never stop the sync
        log.warning("Couldn't copy the logo for %s: %s", opponent, exc)


# ---------------------------------------------------------------- finding our own records

def _competition(season, cup_name=None):
    """
    Our competition for the league (or one of its cups) in this season.
    Reuses the one you already made, e.g. "Sunday League Football" + "Season 7"
    (any season text with a separate 7 in it matches), or creates it the first time.
    """
    name = f"{LEAGUE_NAME} {cup_name}" if cup_name else LEAGUE_NAME
    number = re.compile(rf"\b{season['number']}\b")
    for competition in Competition.objects.filter(name__iexact=name):
        if number.search(competition.season):
            return competition
    return Competition.objects.create(name=name, season=season["name"], kind=Competition.Kind.OFFICIAL)


def _opponent(club):
    """Our Opponent for a league club, found by name (capitals ignored) or created, with its logo."""
    opponent = Opponent.objects.filter(name__iexact=club["name"]).first()
    if opponent is None:
        opponent = Opponent.objects.create(name=club["name"])
    if not opponent.logo and club.get("crest_url"):
        _copy_logo(opponent, club["crest_url"])
    return opponent


def _find_hand_added(club, kickoff):
    """
    A fixture you already added by hand for this league game, so we link it instead of
    making a copy. Friendlies are never picked, and neither is a fixture already linked.
    """
    unlinked = Match.objects.filter(league_fixture_id__isnull=True).exclude(
        competition__kind=Competition.Kind.FRIENDLY
    )
    # 1. Same opponent (spelled the same, capitals ignored), same evening: within 3 hours
    existing = Opponent.objects.filter(name__iexact=club["name"]).first()
    if existing:
        match = unlinked.filter(
            opponent=existing, kickoff__range=(kickoff - timedelta(hours=3), kickoff + timedelta(hours=3))
        ).first()
        if match:
            return match
    # 2. Opponent spelled differently on our site: an official game within 20 minutes of the league's kickoff.
    #    20 minutes, not hours: league nights have two games 45 minutes apart, and we must pick the right one
    return unlinked.filter(kickoff__range=(kickoff - timedelta(minutes=20), kickoff + timedelta(minutes=20))).first()


# ---------------------------------------------------------------- the two sync jobs

def _sync_fixtures(feed, counts):
    season = feed["season"]
    now = timezone.now()

    for item in feed["fixtures"]:
        we_are_home = item["home"]["ea_club_id"] == OUR_EA_CLUB_ID
        them = item["away"] if we_are_home else item["home"]
        kickoff = datetime.fromisoformat(item["kickoff"])
        competition = _competition(season, item["competition"] if item["is_cup"] else None)

        match = Match.objects.filter(league_fixture_id=item["id"]).first()
        if match is None:
            match = _find_hand_added(them, kickoff)
            if match:
                match.league_fixture_id = item["id"]
                match.save(update_fields=["league_fixture_id"])
                counts["linked"] += 1
            else:
                match = Match.objects.create(
                    competition=competition, opponent=_opponent(them), kickoff=kickoff, league_fixture_id=item["id"]
                )
                counts["added"] += 1
            # No "continue" here: a brand-new fixture for a game already played
            # still needs its result below, in this same run

        # The captain's word is final: a confirmed match is never touched again
        if match.result_confirmed:
            continue

        changed = []
        if match.competition_id != competition.id:
            match.competition = competition
            changed.append("competition")
        # A rescheduled game moves, as long as it hasn't been played yet
        if match.status == Match.Status.UPCOMING and match.kickoff != kickoff:
            match.kickoff = kickoff
            changed.append("kickoff")

        status = item["status"]
        if status == "void":
            if match.status != Match.Status.CANCELLED and match.result is None:
                match.status = Match.Status.CANCELLED
                changed.append("status")
        elif status in ("scheduled", "postponed"):
            # Un-cancelled on the league site: bring it back
            if match.status == Match.Status.CANCELLED:
                match.status = Match.Status.UPCOMING
                changed.append("status")
        elif status in ("played", "forfeit") and item["home_goals"] is not None:
            ours, theirs = (
                (item["home_goals"], item["away_goals"]) if we_are_home else (item["away_goals"], item["home_goals"])
            )
            no_result_yet = match.our_score is None or match.opponent_score is None
            differs = (match.our_score, match.opponent_score) != (ours, theirs)
            # Take the league's score when: it's a forfeit (there's no EA game to import),
            # the EA import never found the game, or the league's official score is different
            if status == "forfeit" or (no_result_yet and now > kickoff + EA_GRACE) or (not no_result_yet and differs):
                match.our_score, match.opponent_score = ours, theirs
                match.status = Match.Status.FINISHED
                changed += ["our_score", "opponent_score", "status"]
            # Once our result matches the league's official one, lock it in
            if (match.our_score, match.opponent_score) == (ours, theirs):
                match.result_confirmed = True
                changed.append("result_confirmed")

        if changed:
            match.save(update_fields=list(dict.fromkeys(changed)))   # dict.fromkeys drops repeats
            counts["updated"] += 1


def _sync_table(feed, counts):
    competition = _competition(feed["season"])
    # Look up (or create) every opponent first, so logo downloads happen outside the database transaction
    lines = []
    for row in feed["rows"]:
        club = row["club"]
        opponent = None if club["ea_club_id"] == OUR_EA_CLUB_ID else _opponent(club)   # None = Kenkey Boys
        lines.append((opponent, row))

    # All-or-nothing: visitors never see a half-updated table
    with transaction.atomic():
        kept = []
        for opponent, row in lines:
            line, _ = TableRow.objects.get_or_create(competition=competition, opponent=opponent)
            line.won = row["won"]
            line.drawn = row["drawn"]
            line.lost = row["lost"]
            line.goals_for = row["goals_for"]
            line.goals_against = row["goals_against"]
            # The league takes points OFF (e.g. 3); ours stores a +/- adjustment (so -3)
            line.points_adjustment = -row["deduction"]
            line.save()
            kept.append(line.pk)
        # Clubs that are no longer in the league's table (e.g. withdrew) leave ours too
        competition.table_rows.exclude(pk__in=kept).delete()
    counts["table"] = len(kept)


# ---------------------------------------------------------------- running it

def run_sync():
    """Run the whole sync now. Returns a one-line summary and records it (or the error) in LeagueSync."""
    state, _ = LeagueSync.objects.get_or_create(pk=1)
    state.last_attempt = timezone.now()
    counts = {"added": 0, "linked": 0, "updated": 0, "table": 0}
    try:
        _sync_fixtures(_get(f"/fixtures/?club={OUR_EA_CLUB_ID}"), counts)
        _sync_table(_get("/table/"), counts)
    except Exception as exc:
        state.last_error = f"{type(exc).__name__}: {exc}"[:2000]
        state.save()
        log.warning("League sync failed: %s", state.last_error)
        return f"Failed: {state.last_error}"

    summary = (f"{counts['added']} fixtures added, {counts['linked']} linked, "
               f"{counts['updated']} updated, table: {counts['table']} clubs")
    state.last_success = timezone.now()
    state.last_error = ""
    state.last_summary = summary[:200]
    state.save()
    return summary


def maybe_sync():
    """
    Called by the home and matches pages. Syncs only if the last attempt is over 15 minutes old,
    and never raises: if anything goes wrong, the page simply shows the data it already has.
    """
    try:
        state, _ = LeagueSync.objects.get_or_create(pk=1)
        now = timezone.now()
        if state.last_attempt and now - state.last_attempt < REFRESH_EVERY:
            return
        # Claim this run: only the visitor whose update moves last_attempt forward does the work,
        # so two people opening the site at the same moment don't both sync
        claimed = LeagueSync.objects.filter(pk=1, last_attempt=state.last_attempt).update(last_attempt=now)
        if claimed:
            run_sync()
    except Exception as exc:
        log.warning("League sync skipped: %s", exc)