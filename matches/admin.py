from django.contrib import admin, messages
from django.utils.html import format_html

from .models import Competition, Match, Opponent, PlayerMatchStat, SeriesGame, TableRow


def logo_thumbnail(image):
    """A small picture for admin lists, or a dash when there isn't one."""
    if not image:
        return "–"
    # format_html builds HTML safely: the address is escaped, so it can never break the page
    return format_html(
        '<img src="{}" alt="" style="width:40px;height:40px;object-fit:contain">',
        image.url,
    )


class SeriesGameInline(admin.TabularInline):
    """Each game of a series, on the Match edit page. Filled in by the import; editable to fix one by hand."""

    model = SeriesGame
    fields = ("number", "played_at", "our_score", "opponent_score", "ea_match_id")
    readonly_fields = ("ea_match_id",)
    extra = 0
    verbose_name_plural = "Series games (best of 3, 5 or 7 only)"


class PlayerMatchStatInline(admin.TabularInline):
    """Shows a table of stat lines on the Match edit page."""

    model = PlayerMatchStat
    # Start with no empty rows; the captain clicks "Add another" as needed
    extra = 0


class TableRowInline(admin.TabularInline):
    """The whole league table on the competition's page: update every team, then Save once."""

    model = TableRow
    fields = (
        "opponent", "won", "drawn", "lost", "goals_for", "goals_against",
        "points_adjustment", "played_col", "gd_col", "points_col",
    )
    # Worked out from the other numbers, so shown but never typed
    readonly_fields = ("played_col", "gd_col", "points_col")
    # A search box for the team. The + beside it adds a brand-new team with its logo
    autocomplete_fields = ("opponent",)

    def get_extra(self, request, obj=None, **kwargs):
        """A brand-new table gets 10 empty lines to fill in; after that, none."""
        if obj is None or not obj.table_rows.exists():
            return 10
        return 0

    @admin.display(description="P")
    def played_col(self, row):
        return row.played

    @admin.display(description="GD")
    def gd_col(self, row):
        return row.goal_difference

    @admin.display(description="Pts")
    def points_col(self, row):
        return row.points


@admin.register(Competition)
class CompetitionAdmin(admin.ModelAdmin):
    list_display = ("logo_preview", "name", "kind", "season")
    list_display_links = ("logo_preview", "name")
    list_filter = ("kind", "season")
    # Also needed for the competition search box on the Match form
    search_fields = ("name",)
    # Newest first, in the list and in the search box. A fixed order also stops Django's
    # "unordered object_list" warning when it pages through the results
    ordering = ("-pk",)
    # The league table sits at the bottom of each competition
    inlines = [TableRowInline]

    @admin.display(description="Logo")
    def logo_preview(self, competition):
        return logo_thumbnail(competition.logo)

    def save_related(self, request, form, formsets, change):
        """
        Runs after the competition and its table lines are saved.

        Django skips spare lines left exactly as they started (no team, all zeros),
        and Kenkey Boys' line looks just like one. So instead of typing it in,
        it's added here automatically once the table has other teams.
        """
        super().save_related(request, form, formsets, change)

        competition = form.instance
        has_teams = competition.table_rows.filter(opponent__isnull=False).exists()
        has_us = competition.table_rows.filter(opponent__isnull=True).exists()

        if has_teams and not has_us:
            # A line with no opponent is Kenkey Boys; every number starts at 0
            TableRow.objects.create(competition=competition)
            self.message_user(request, "Kenkey Boys' line was added to the table.", messages.SUCCESS)


@admin.register(Opponent)
class OpponentAdmin(admin.ModelAdmin):
    list_display = ("logo_preview", "name")
    # Clicking either the logo or the name opens the opponent
    list_display_links = ("logo_preview", "name")
    # Also needed for the opponent search box on the Match form and the league table
    search_fields = ("name",)

    # @admin.display turns a method into a column; description is the column heading
    @admin.display(description="Logo")
    def logo_preview(self, opponent):
        return logo_thumbnail(opponent.logo)


@admin.register(Match)
class MatchAdmin(admin.ModelAdmin):
    list_display = (
        "kickoff", "opponent", "competition", "best_of", "status",
        "our_score", "opponent_score", "result", "result_confirmed",
    )
    # competition__kind filters by a field on the linked competition
    list_filter = ("status", "best_of", "result_confirmed", "competition__kind", "competition")
    # opponent__name searches the name on the linked opponent
    search_fields = ("opponent__name",)
    date_hierarchy = "kickoff"
    # Lets the captain tick "Result confirmed" straight from the list, then press Save
    list_editable = ("result_confirmed",)
    # Shown on the edit page but never editable
    readonly_fields = ("ea_match_id",)
    # Search boxes instead of long dropdowns. The + beside each still adds a new one,
    # e.g. a brand-new opponent with its logo, without leaving the match form
    autocomplete_fields = ("opponent", "competition")
    # Fetch each row's competition and opponent in the same query as the list
    list_select_related = ("competition", "opponent")
    # The series games (if any), then the stats table, at the bottom of each match
    inlines = [SeriesGameInline, PlayerMatchStatInline]

    def save_related(self, request, form, formsets, change):
        """After saving: if this is a series, recount the score as games won, in case a game was edited by hand."""
        super().save_related(request, form, formsets, change)
        match = form.instance
        if match.is_series:
            match.update_series_score()