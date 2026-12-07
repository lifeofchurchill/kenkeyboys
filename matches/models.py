import re
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone


class Competition(models.Model):
    """A competition the club plays in during one season: an official one, or friendlies."""

    class Kind(models.TextChoices):
        OFFICIAL = "official", "Official competition"
        FRIENDLY = "friendly", "Friendly"

    name = models.CharField(max_length=100)
    # Free text so it fits any format, e.g. "2026" or "Season 3"
    season = models.CharField(max_length=20)
    # Lets the website show only official games, or only friendlies
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.OFFICIAL)
    # Optional badge shown above the league table, e.g. the league's own emblem
    logo = models.ImageField(upload_to="competitions/", blank=True)

    class Meta:
        # The same competition name can repeat across seasons, but not within one
        constraints = [
            models.UniqueConstraint(fields=["name", "season"], name="unique_competition_per_season")
        ]

    def __str__(self):
        return f"{self.name} ({self.season})"

    def standings(self):
        """
        The league table from top to bottom: points, then goal difference,
        then goals scored, then name (A to Z).

        A league has 10-20 teams, so sorting them in Python is instant, and it
        keeps the points rule in one place: TableRow.points below.
        """
        rows = list(self.table_rows.select_related("opponent"))
        rows.sort(key=lambda row: (-row.points, -row.goal_difference, -row.goals_for, row.team_name.lower()))
        return rows


class Opponent(models.Model):
    """A club we play against, stored once with its logo and reused for every match against them."""

    # Must match the club's name in the game, so the EA import can find the right game
    name = models.CharField(
        max_length=100,
        help_text="Exactly as it appears in the game. Capitals don't matter.",
    )
    # Optional: without a logo, the website shows the first letter of the name in a circle
    logo = models.ImageField(upload_to="opponents/", blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            # No two opponents with the same name, ignoring capitals.
            # Lower("name") compares the names in lower case, so "Agbero United"
            # and "AGBERO UNITED" count as the same club
            models.UniqueConstraint(Lower("name"), name="unique_opponent_name_ignoring_case"),
        ]

    def __str__(self):
        return self.name

    @property
    def initial(self):
        """The first letter of the name, shown in place of a missing logo."""
        return self.name[:1].upper()


# ---- Streaming ----

# Our YouTube channel. EVERY fixture uses it automatically, so nobody pastes a link per game.
# A link typed into a fixture's "stream link" box still wins (e.g. one big game's exact replay)
YOUTUBE_CHANNEL = "https://www.youtube.com/@kenkeyboysfc"

# A YouTube CHANNEL link (not a single video), e.g. https://www.youtube.com/@kenkeyboysfc
# or .../@kenkeyboysfc/live, even with ?si=... on the end. Captures the @name
YOUTUBE_CHANNEL_LINK = re.compile(
    r"^https?://(?:www\.|m\.)?youtube\.com/(@[A-Za-z0-9_.\-]+)(?:/(?:live|streams|videos|featured))?/?(?:\?.*)?$"
)
# A Twitch CHANNEL link, e.g. https://www.twitch.tv/somechannel, for any old Twitch link
TWITCH_CHANNEL = re.compile(r"^https?://(?:www\.|m\.)?twitch\.tv/([A-Za-z0-9_]{3,25})/?$")


class Match(models.Model):
    """One fixture, created by the captain: a single game, or a whole series (e.g. best of 5)."""

    class Status(models.TextChoices):
        UPCOMING = "upcoming", "Upcoming"
        FINISHED = "finished", "Finished"
        CANCELLED = "cancelled", "Cancelled"

    # How many games the fixture is. 1 is a normal game; 3, 5 or 7 is a series
    BEST_OF_CHOICES = [(1, "Single game"), (3, "Best of 3"), (5, "Best of 5"), (7, "Best of 7")]

    # PROTECT: a competition cannot be deleted while it still has matches,
    # so results never lose the competition they belong to
    competition = models.ForeignKey(
        Competition,
        on_delete=models.PROTECT,
        related_name="matches",
    )
    # Now a link to an Opponent entry instead of typed text.
    # PROTECT: an opponent cannot be deleted while matches against them exist
    opponent = models.ForeignKey(
        Opponent,
        on_delete=models.PROTECT,
        related_name="matches",
    )
    kickoff = models.DateTimeField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.UPCOMING)
    # A series is ONE fixture: the import fills in every game, and the score becomes games won
    best_of = models.PositiveSmallIntegerField(
        "format",
        choices=BEST_OF_CHOICES,
        default=1,
        help_text="For a series against one club (e.g. best of 5), create one fixture and pick it here.",
    )

    # Empty until the match is played. null=True lets the database store "no score yet",
    # which is different from a score of 0. For a series, these are games won by each side
    our_score = models.PositiveSmallIntegerField(null=True, blank=True)
    opponent_score = models.PositiveSmallIntegerField(null=True, blank=True)

    # EA's own id for the game whose result is shown. Empty until the import fills it in.
    # A series keeps its EA ids on each game instead. editable=False keeps it out of the admin form
    ea_match_id = models.CharField(max_length=30, unique=True, null=True, blank=True, editable=False)

    # Ticked by the captain once the result is right.
    # From then on, the import never changes this match again
    result_confirmed = models.BooleanField(
        default=False,
        help_text="Tick once the result is correct. The EA import will then never change this match.",
    )

    # Optional now: left empty, the fixture uses our YouTube channel (YOUTUBE_CHANNEL above).
    # Fill it only for something special, e.g. the exact video of a big game's replay
    stream_url = models.URLField(
        "stream link",
        blank=True,
        help_text="Optional. Leave empty to use our YouTube channel. Paste a link only to point this game somewhere else.",
    )

    # The same fixture's ID on the Sunday League website, filled in by the league sync.
    # It lets the sync update THIS fixture later (new kickoff time, cancelled...) instead
    # of adding a copy. Empty for friendlies and anything you add by hand.
    # unique=True: one league fixture can only ever be linked to one of ours
    league_fixture_id = models.PositiveIntegerField(null=True, blank=True, unique=True, editable=False)

    class Meta:
        verbose_name_plural = "matches"  # Django would otherwise write "Matchs"
        # Newest first, which suits a results list
        ordering = ["-kickoff"]

    def __str__(self):
        return f"Kenkey Boys vs {self.opponent} ({self.kickoff:%d %b %Y})"

    @property
    def is_series(self):
        return self.best_of > 1

    @property
    def result(self):
        """W, D or L for a finished match; None if it has not been played."""
        if self.status != self.Status.FINISHED or self.our_score is None or self.opponent_score is None:
            return None
        if self.our_score > self.opponent_score:
            return "W"
        if self.our_score < self.opponent_score:
            return "L"
        return "D"

    def update_series_score(self):
        """For a series: the score becomes games won by each side. Drawn games count for neither."""
        games = list(self.games.all())
        if not games:
            return
        self.our_score = sum(1 for game in games if game.our_score > game.opponent_score)
        self.opponent_score = sum(1 for game in games if game.our_score < game.opponent_score)
        self.save(update_fields=["our_score", "opponent_score"])

    # ---- Stream: what the website shows, depending on the time ----

    @property
    def stream_link(self):
        """The link this game uses: one typed into the fixture wins, otherwise our YouTube channel."""
        return self.stream_url or YOUTUBE_CHANNEL

    @property
    def stream_platform(self):
        """'YouTube' or 'Twitch' for the button's wording ("Watch live on YouTube"), or ''."""
        link = self.stream_link
        if "youtube.com" in link or "youtu.be" in link:
            return "YouTube"
        if "twitch.tv" in link:
            return "Twitch"
        return ""

    @property
    def live_until(self):
        """
        Roughly when the stream ends: about 70 minutes for a single game,
        plus 25 minutes for each extra game of a series (best of 5 is about 3 hours).
        """
        return self.kickoff + timedelta(minutes=45 + 25 * self.best_of)

    @property
    def stream_state(self):
        """
        "upcoming" before kickoff, "live" during the game, "replay" after it,
        or None when there's nothing to show (no link, or the match was cancelled).
        """
        if not self.stream_link or self.status == self.Status.CANCELLED:
            return None
        if self.status == self.Status.FINISHED:
            return "replay"
        now = timezone.now()
        # Ten minutes early: the stream usually starts before kickoff
        if now < self.kickoff - timedelta(minutes=10):
            return "upcoming"
        if now < self.live_until:
            return "live"
        # The time is up even if the result isn't in yet: the game is over
        return "replay"

    @property
    def stream_label(self):
        return {"upcoming": "Watch live", "live": "Live now", "replay": "Watch back"}.get(self.stream_state)

    @property
    def watch_url(self):
        """
        Where the button goes.
          YouTube channel: ALWAYS the channel's Live tab (/streams). It's a list, so it never
          plays anything by itself: a scheduled stream sits at the top before the game, the
          stream that's on now has a red LIVE badge during it, and the replay is first after it.
          (Not /live: when we're not live yet, YouTube plays our LAST stream there instead.)
          Twitch channel: its past broadcasts after the game.
          A single video link (YouTube or Twitch) is always used exactly as it is.
        """
        link = self.stream_link
        youtube = YOUTUBE_CHANNEL_LINK.match(link)
        if youtube:
            return f"https://www.youtube.com/{youtube.group(1)}/streams"
        if self.stream_state == "replay":
            twitch = TWITCH_CHANNEL.match(link)
            if twitch:
                return f"https://www.twitch.tv/{twitch.group(1)}/videos?filter=archives"
        return link


class SeriesGame(models.Model):
    """One game inside a series fixture (e.g. game 3 of a best of 5)."""

    # CASCADE: deleting the fixture removes its games too
    match = models.ForeignKey(Match, on_delete=models.CASCADE, related_name="games")
    number = models.PositiveSmallIntegerField()                 # 1, 2, 3...
    played_at = models.DateTimeField(null=True, blank=True)     # when EA says the game ended
    our_score = models.PositiveSmallIntegerField()
    opponent_score = models.PositiveSmallIntegerField()
    # EA's id for this game, so the import never uses the same game twice
    ea_match_id = models.CharField(max_length=30, unique=True, null=True, blank=True)

    class Meta:
        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(fields=["match", "number"], name="one_game_number_per_series")
        ]

    def __str__(self):
        return f"Game {self.number} of {self.match}"

    @property
    def result(self):
        if self.our_score > self.opponent_score:
            return "W"
        if self.our_score < self.opponent_score:
            return "L"
        return "D"


class PlayerMatchStat(models.Model):
    """What one player did in one match (for a series: added up across all its games)."""

    # CASCADE: deleting a match removes its stat rows too; they mean nothing without it
    match = models.ForeignKey(Match, on_delete=models.CASCADE, related_name="stats")
    # PROTECT: a player with recorded stats cannot be deleted (deactivate him instead).
    # "club.Player" is written as text to avoid importing between apps
    player = models.ForeignKey("club.Player", on_delete=models.PROTECT, related_name="stats")

    goals = models.PositiveSmallIntegerField(default=0)
    assists = models.PositiveSmallIntegerField(default=0)
    # e.g. 7.8: up to 3 digits in total, 1 after the decimal point
    rating = models.DecimalField(max_digits=3, decimal_places=1)
    # The game's own award, copied from the match data
    is_motm = models.BooleanField("man of the match", default=False)

    class Meta:
        # A player can only have one stat line per match
        constraints = [
            models.UniqueConstraint(fields=["match", "player"], name="one_stat_line_per_player_per_match")
        ]
        # Best performers first
        ordering = ["-rating"]

    def __str__(self):
        return f"{self.player.display_name} in {self.match}"


class TableRow(models.Model):
    """One team's line in a competition's league table, copied from the organiser's table."""

    # CASCADE: deleting a competition removes its table too
    competition = models.ForeignKey(Competition, on_delete=models.CASCADE, related_name="table_rows")
    # The team on this line. Left empty, the line is Kenkey Boys.
    # PROTECT: a team can't be deleted while it's in a table
    opponent = models.ForeignKey(
        Opponent,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="table_rows",
        help_text="Leave empty for Kenkey Boys.",
    )

    # Typed in from the organiser's table after each round.
    # The short names ("W", "GF"...) become the column headings in the admin
    won = models.PositiveSmallIntegerField("W", default=0)
    drawn = models.PositiveSmallIntegerField("D", default=0)
    lost = models.PositiveSmallIntegerField("L", default=0)
    goals_for = models.PositiveSmallIntegerField("GF", default=0)
    goals_against = models.PositiveSmallIntegerField("GA", default=0)
    # Points the organiser adds or takes away, e.g. -3 for fielding an ineligible player
    points_adjustment = models.SmallIntegerField(
        "Pts +/-",
        default=0,
        help_text="Points added or taken away by the organiser, e.g. -3.",
    )

    class Meta:
        # In the admin: Kenkey Boys first (no opponent), then the rest A to Z
        ordering = [Lower("opponent__name").asc(nulls_first=True)]
        constraints = [
            # Each team appears once per table
            models.UniqueConstraint(fields=["competition", "opponent"], name="one_row_per_team_per_competition"),
            # Only one Kenkey Boys line per table. "condition" makes this rule
            # apply only to lines with no opponent
            models.UniqueConstraint(
                fields=["competition"],
                condition=Q(opponent__isnull=True),
                name="one_kenkey_row_per_competition",
            ),
        ]

    def __str__(self):
        return f"{self.team_name} in {self.competition}"

    @property
    def is_us(self):
        """True for Kenkey Boys' own line, so the website can highlight it."""
        return self.opponent_id is None

    @property
    def team_name(self):
        return "Kenkey Boys" if self.is_us else self.opponent.name

    @property
    def played(self):
        return self.won + self.drawn + self.lost

    @property
    def goal_difference(self):
        return self.goals_for - self.goals_against

    @property
    def points(self):
        # 3 for a win, 1 for a draw, plus any adjustment from the organiser
        return self.won * 3 + self.drawn + self.points_adjustment


class LeagueSync(models.Model):
    """
    A single row that remembers the last time the club site copied fixtures and the
    table from the Sunday League website. The site refreshes when this is more than
    15 minutes old, and you can read the last error here if the league site was down.
    """

    last_attempt = models.DateTimeField(null=True, blank=True)   # when a sync last started
    last_success = models.DateTimeField(null=True, blank=True)   # when one last finished without errors
    last_error = models.TextField(blank=True)                    # empty when the last sync worked
    last_summary = models.CharField(max_length=200, blank=True)  # e.g. "2 fixtures added, 1 updated, table: 10 clubs"

    class Meta:
        verbose_name = "league sync"

    def __str__(self):
        when = timezone.localtime(self.last_success).strftime("%d %b %H:%M") if self.last_success else "never"
        return f"Last synced: {when}"


# Finds the 11-character video ID in any common YouTube link:
# youtu.be/ID, youtube.com/watch?v=ID, youtube.com/shorts/ID, /embed/ID or /live/ID
YOUTUBE_ID = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/|live/))([A-Za-z0-9_-]{11})"
)


class Highlight(models.Model):
    """A highlights video hosted on YouTube, shown on the Media page and on its match's page."""

    title = models.CharField(max_length=120)
    youtube_url = models.URLField(
        "YouTube link",
        help_text="Copy it from the video's Share button on YouTube, e.g. https://youtu.be/abc123XYZ00",
    )
    # Optional link to the fixture or series. SET_NULL: deleting the match keeps the video
    match = models.ForeignKey(
        Match,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="highlights",
        help_text="Optional: the fixture or series these highlights are from.",
    )
    # A time in the future hides the video until then, like scheduled news
    published_at = models.DateTimeField("show from", default=timezone.now)

    class Meta:
        ordering = ["-published_at"]   # newest first

    def __str__(self):
        return self.title

    def clean(self):
        """Runs when the admin form is saved: refuse links that aren't YouTube videos."""
        if self.youtube_url and not self.youtube_id:
            raise ValidationError({"youtube_url": "That doesn't look like a YouTube video link. "
                                                  "Use the link from the video's Share button."})

    @property
    def youtube_id(self):
        """The video's ID, e.g. "abc123XYZ00", or None if the link isn't a YouTube video."""
        found = YOUTUBE_ID.search(self.youtube_url or "")
        return found.group(1) if found else None

    @property
    def embed_url(self):
        # youtube-nocookie.com: YouTube's privacy mode, no tracking cookies until the video is played
        return