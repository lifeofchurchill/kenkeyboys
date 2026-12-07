from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from club.models import NewsPost, Player, Trophy
from matches.league_sync import maybe_sync
from matches.models import Competition, Highlight, Match

from .forms import TrialRequestForm
from .models import ClubInfo, Milestone

# The phrases in the scrolling gold band. Edit them here to change the band.
# The list is doubled so one copy is wider than even a large screen
TICKER_PHRASES = ["Rooted in heritage", "Driven by passion", "Kenkey Boys Football Club", "Est. 2026"] * 2

# At most 5 trial requests per hour from one internet connection
TRIAL_LIMIT = 5
TRIAL_WINDOW_SECONDS = 60 * 60

# How many stories the News page shows at a time
NEWS_PER_PAGE = 9

# The longest a fixture can still be "live" after kick-off (a best of 7 series runs about 4 hours).
# Used to find a game that's being played right now
LONGEST_LIVE = timedelta(hours=4)


def countdown_parts(kickoff, now):
    """Split the time until kick-off into days, hours, minutes and seconds."""
    # max(0, ...) stops the countdown going negative once the match has started
    seconds = max(0, int((kickoff - now).total_seconds()))
    days, seconds = divmod(seconds, 86400)     # 86,400 seconds in a day
    hours, seconds = divmod(seconds, 3600)     # 3,600 seconds in an hour
    minutes, seconds = divmod(seconds, 60)
    return [("Days", days), ("Hours", hours), ("Mins", minutes), ("Secs", seconds)]


def home(request):
    """The home page: match report banner, next match, recent form, latest news and honours."""
    # Copy any new fixtures and the latest table from the Sunday League site,
    # at most every 15 minutes, before reading the data
    maybe_sync()

    now = timezone.now()
    # Every match shown on this page needs its competition and opponent,
    # so fetch them in the same query instead of one extra query per match
    matches_with_details = Match.objects.select_related("competition", "opponent")

    # The next match, or the one being played RIGHT NOW: a game stays on the card until
    # its stream window ends (live_until), so fans see "Live now" exactly when they need it.
    # Only games that kicked off in the last 4 hours can still be live, so look at those onwards
    candidates = (
        matches_with_details.filter(status=Match.Status.UPCOMING, kickoff__gte=now - LONGEST_LIVE)
        .order_by("kickoff")[:5]
    )
    # next() takes the first one still live or still to come; None if there isn't one
    next_match = next((match for match in candidates if match.live_until > now), None)

    # Only stories whose publish time has arrived
    published = NewsPost.objects.filter(published_at__lte=now)

    # The four newest match reports: the first gets the big banner, the other three sit under it.
    # list() fetches them once, so slicing it below costs nothing extra
    reports = list(published.filter(category=NewsPost.Category.MATCH_REPORT)[:4])

    context = {
        "active_page": "home",
        "ticker": TICKER_PHRASES,
        # None when there are no match reports yet, which hides the banner
        "featured_report": reports[0] if reports else None,
        "more_reports": reports[1:],
        "next_match": next_match,
        # During a live game the countdown simply shows zeros (countdown_parts never goes negative)
        "countdown": countdown_parts(next_match.kickoff, now) if next_match else None,
        # The five latest results, newest first
        "recent_results": matches_with_details.filter(status=Match.Status.FINISHED)[:5],
        # The rotating news shows everything except match reports, which have the banner above.
        # exclude() is the opposite of filter(): "all of these except..."
        "latest_news": published.exclude(category=NewsPost.Category.MATCH_REPORT)[:5],
        # The three latest honours
        "trophies": Trophy.objects.select_related("player")[:3],
    }
    return render(request, "website/home.html", context)


def news(request):
    """
    Every published story, newest first. Two settings come from the address:
      ?category=match_report, club_news or signings   (default: all)
      ?page=2, 3...                                    (default: 1)
    """
    published = NewsPost.objects.filter(published_at__lte=timezone.now())

    # Only accept a category the model actually defines; anything else means "all"
    category = request.GET.get("category")
    if category not in NewsPost.Category.values:
        category = "all"
    if category != "all":
        published = published.filter(category=category)

    # The Paginator splits the stories into pages of NEWS_PER_PAGE.
    # get_page copes with bad values: ?page=abc gives page 1, ?page=999 gives the last page
    paginator = Paginator(published, NEWS_PER_PAGE)
    page_obj = paginator.get_page(request.GET.get("page"))

    # The stories on this page. On page 1, the newest one is taken out to be the big featured card
    posts = list(page_obj)
    featured = posts.pop(0) if page_obj.number == 1 and posts else None

    context = {
        "active_page": "news",
        "category": category,
        # Every category as (value, label) pairs, e.g. ("signings", "Signings"), for the filter
        "categories": NewsPost.Category.choices,
        "featured": featured,
        "posts": posts,
        "page_obj": page_obj,
    }
    return render(request, "website/news.html", context)


def news_detail(request, pk):
    """One full news story, at /news/<pk>/."""
    now = timezone.now()

    # 404 for a story that does not exist or is scheduled for later
    post = get_object_or_404(NewsPost, pk=pk, published_at__lte=now)

    # Three other recent stories to keep the visitor reading
    more_news = NewsPost.objects.filter(published_at__lte=now).exclude(pk=post.pk)[:3]

    context = {
        "active_page": "news",
        "post": post,
        "more_news": more_news,
    }
    return render(request, "website/news_detail.html", context)


def squad(request):
    """The squad page: every current player with his season totals from EA."""
    context = {
        "active_page": "players",
        # The season_* numbers on each player are copied from EA every time the import runs
        "squad": Player.objects.filter(is_active=True),
        # The season label from settings, e.g. "FC 27"
        "season": settings.EA_SEASON,
    }
    return render(request, "website/squad.html", context)


def join(request):
    """The Join page: shows the trial form (GET) and handles what is sent (POST)."""
    if request.method == "POST":
        # A "bound" form: filled with what the visitor typed, ready to be checked
        form = TrialRequestForm(request.POST)

        # Count requests per internet connection, using Django's cache as a short-term memory.
        # The counter deletes itself after an hour
        visitor_ip = request.META.get("REMOTE_ADDR", "unknown")
        cache_key = f"trial-requests:{visitor_ip}"
        sent_recently = cache.get(cache_key, 0)

        if sent_recently >= TRIAL_LIMIT:
            # add_error(None, ...) attaches a message to the whole form rather than one box
            form.add_error(None, "Too many requests from your connection. Please try again in an hour.")
        elif form.is_valid():
            # The spam trap was left empty, so this is a real person: save the request.
            # A bot gets the same success message, so it never learns it was caught
            if not form.cleaned_data["website"]:
                form.save()

            cache.set(cache_key, sent_recently + 1, TRIAL_WINDOW_SECONDS)
            # A one-time message, shown on the next page load and then gone
            messages.success(request, "Request received. The captain will be in touch with a trial date.")
            # Post/Redirect/Get: a fresh, empty copy of the page, so refresh can never send it twice
            return redirect("website:join")
    else:
        # A first visit: an empty, "unbound" form
        form = TrialRequestForm()

    return render(request, "website/join.html", {"active_page": "join", "form": form})


def matches(request):
    """
    Fixtures, results and league tables. Two settings come from the address:
      ?show=results, fixtures or table     (default: results)
      ?type=all, official or friendly      (default: all; not used by the table)
    """
    # Copy any new fixtures and the latest table from the Sunday League site,
    # at most every 15 minutes, before reading the data
    maybe_sync()

    # request.GET holds the query parameters from the address.
    # Anything unexpected means "results"
    show = request.GET.get("show")
    if show not in ("fixtures", "table"):
        show = "results"

    # Only accept a competition kind the model actually defines; anything else means "all"
    kind = request.GET.get("type")
    if kind not in Competition.Kind.values:
        kind = "all"

    games = Match.objects.select_related("competition", "opponent")
    if kind != "all":
        # competition__kind follows the link to the competition and checks its kind
        games = games.filter(competition__kind=kind)

    finished = games.filter(status=Match.Status.FINISHED)

    if show == "fixtures":
        # Games still to be played, soonest first
        rows = games.filter(status=Match.Status.UPCOMING).order_by("kickoff")
    else:
        # Results, newest first (the order set in the Match model)
        rows = finished

    # The league tables, only fetched when the Table tab is open.
    # Every competition that has at least one table line, newest first.
    # distinct() stops a competition appearing once per line it has
    tables = []
    if show == "table":
        competitions = Competition.objects.filter(table_rows__isnull=False).distinct().order_by("-pk")
        # Pairs of (competition, its lines sorted top to bottom)
        tables = [(competition, competition.standings()) for competition in competitions]

    # The record for whatever is selected, counted by the database in a single query.
    # F("opponent_score") means "the opponent_score of the same row", so the database
    # compares each match's two scores itself
    summary = finished.aggregate(
        played=Count("id"),
        won=Count("id", filter=Q(our_score__gt=F("opponent_score"))),
        drawn=Count("id", filter=Q(our_score=F("opponent_score"))),
        lost=Count("id", filter=Q(our_score__lt=F("opponent_score"))),
        # Coalesce turns "no matches yet" (None) into 0
        scored=Coalesce(Sum("our_score"), 0),
        conceded=Coalesce(Sum("opponent_score"), 0),
    )

    context = {
        "active_page": "matches",
        "show": show,
        "kind": kind,
        "rows": rows,
        "tables": tables,
        "summary": summary,
        # Lets the template tell a fixture still to come from one awaiting its result
        "now": timezone.now(),
        "season": settings.EA_SEASON,
    }
    return render(request, "website/matches.html", context)


def match_detail(request, pk):
    """One match, at /matches/<pk>/: a preview before kick-off, a report after."""
    # get_object_or_404 also accepts a queryset: here, any match except cancelled ones
    match = get_object_or_404(
        Match.objects.select_related("competition", "opponent").exclude(status=Match.Status.CANCELLED),
        pk=pk,
    )

    # Every player's stat line, best rating first, each with its player fetched in the same query
    stats = match.stats.select_related("player")

    # Looping over a queryset stores its rows, so the template reuses them without asking again.
    # Goal scorers for the line under the score, most goals first
    scorers = sorted((line for line in stats if line.goals), key=lambda line: line.goals, reverse=True)
    # The man of the match's line, or None. next() takes the first one found
    motm = next((line for line in stats if line.is_motm), None)

    # This match's highlight videos that are already showing, newest first.
    # Ones scheduled for later, or saved with a bad link, are left out
    highlights = [
        video for video in match.highlights.filter(published_at__lte=timezone.now()) if video.youtube_id
    ]

    context = {
        "active_page": "matches",
        "match": match,
        "stats": stats,
        "scorers": scorers,
        "motm": motm,
        "highlights": highlights,
    }
    return render(request, "website/match_detail.html", context)


def media(request):
    """The Media page, at /highlights/: the newest video big at the top, the rest in a grid below."""
    # Only videos whose "show from" time has arrived, with their match fetched in the same query
    published = Highlight.objects.filter(published_at__lte=timezone.now()).select_related(
        "match__opponent", "match__competition"
    )
    # Skip any saved with a link that isn't a YouTube video, so a typo can never break the page
    videos = [video for video in published if video.youtube_id]

    context = {
        "active_page": "media",
        "featured": videos[0] if videos else None,
        "videos": videos[1:],
    }
    return render(request, "website/media.html", context)


def honours(request):
    """The trophy room and the club story, at /honours/ and /honours/?kind=team or individual."""
    trophies = Trophy.objects.select_related("player")

    # How many of each kind, for the numbers on the filter pills. Counted before
    # filtering, so the pills always show the full totals whichever one is chosen
    counts = trophies.aggregate(
        total=Count("id"),
        team=Count("id", filter=Q(kind=Trophy.Kind.TEAM)),
        individual=Count("id", filter=Q(kind=Trophy.Kind.INDIVIDUAL)),
    )

    # Only accept a kind the model defines; anything else means "all"
    kind = request.GET.get("kind")
    if kind not in Trophy.Kind.values:
        kind = "all"
    if kind != "all":
        trophies = trophies.filter(kind=kind)

    context = {
        "active_page": "honours",
        "trophies": trophies,
        "counts": counts,
        "kind": kind,
        # The club's story, oldest first (the order set in the Milestone model)
        "milestones": Milestone.objects.all(),
    }
    return render(request, "website/honours.html", context)


def about(request):
    """The About page: who the club is, quick facts, and how to get in touch."""
    # The single set of club details, or None if it has not been filled in yet.
    # .first() returns None instead of an error when there is nothing
    info = ClubInfo.objects.first()

    # Quick facts, counted live, so they are always up to date.
    # count() asks the database "how many?" without fetching the rows themselves
    facts = {
        "squad": Player.objects.filter(is_active=True).count(),
        "trophies": Trophy.objects.count(),
    }

    context = {
        "active_page": "about",
        "info": info,
        "facts": facts,
    }
    return render(request, "website/about.html", context)