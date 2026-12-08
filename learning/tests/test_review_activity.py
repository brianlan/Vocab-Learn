"""Rolling 365-day review heatmap: aggregation contract and Progress rendering."""
from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from learning import authoring, review_activity
from learning.models import Attempt, Deck, Presentation, ScoredReview
from .test_learning import ready_card

TODAY = datetime(2026, 11, 29).date()
FIRST = TODAY - timedelta(days=364)


def local_midnight(day):
    return timezone.make_aware(datetime.combine(day, time.min))


class ReviewActivityTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("learner", password="x")
        self.other = get_user_model().objects.create_user("other", password="x")
        self.deck = Deck.objects.create(owner=self.user, name="Heatmap deck")
        self.card = ready_card(self.deck)

    def review(self, when, user=None, card=None, grade="C"):
        user = user or self.user
        card = card or self.card
        p = Presentation.objects.create(user=user, scope_deck=card.deck, card=card,
            source_version=card.source_version, progress_version=card.progress_version,
            snapshot={"explanation": "Fixture."}, budget=60)
        a = Attempt.objects.create(presentation=p, action="speak", state="assessed", submitted_at=when,
            duration=2, grade=grade, reason="Fixture review.")
        return ScoredReview.objects.create(attempt=a, card=card, user=user, grade=grade, reviewed_at=when,
            next_due=when + timedelta(days=2), snapshot={"explanation": "Fixture."}, fsrs_log={}, duration=2, budget=60)

    def activity(self, user=None):
        return review_activity.annual_review_activity(user or self.user, today=TODAY)

    def cells(self, activity):
        return [cell for week in activity["weeks"] for cell in week if cell]

    def assert_month_anchors(self, activity, anchors):
        self.assertEqual([(m["label"], m["start"]) for m in activity["months"]], anchors)
        for month in activity["months"]:  # every label sits over a visible first-of-month in its own column
            week = activity["weeks"][month["start"] - 1]
            self.assertTrue(any(cell and cell["date"].day == 1
                                and cell["date"].strftime("%b") == month["label"] for cell in week))
        column = activity["months"][0]["start"]  # spans tile from the first label to the end, without overlap
        for month in activity["months"]:
            self.assertEqual(month["start"], column)
            column += month["span"]
        self.assertEqual(column, len(activity["weeks"]) + 1)

    def test_empty_year_is_a_full_calendar_of_zero_days(self):
        activity = self.activity()
        self.assertEqual(activity["total"], 0)
        cells = self.cells(activity)
        self.assertEqual(len(cells), 365)
        self.assertEqual(cells[0]["date"], FIRST)
        self.assertEqual(cells[-1]["date"], TODAY)
        self.assertTrue(all(cell["count"] == 0 and cell["level"] == 0 for cell in cells))
        self.assertEqual(activity["weeks"][0][:FIRST.weekday()], [None] * FIRST.weekday())
        self.assertEqual(activity["weeks"][-1][TODAY.weekday() + 1:], [None] * (6 - TODAY.weekday()))

    def test_aggregation_takes_one_query(self):
        self.review(local_midnight(TODAY))
        with CaptureQueriesContext(connection) as context:
            activity = self.activity()
        self.assertEqual(len(context), 1)
        self.assertEqual(activity["total"], 1)

    def test_other_accounts_are_always_excluded(self):
        self.review(local_midnight(TODAY), user=self.other)
        self.assertEqual(self.activity()["total"], 0)
        self.assertEqual(review_activity.annual_review_activity(self.other, today=TODAY)["total"], 1)

    def test_repeated_scores_on_one_card_count_separately(self):
        when = timezone.make_aware(datetime.combine(TODAY, time(9, 30)))
        self.review(when)
        self.review(when + timedelta(hours=1))
        cell = next(cell for cell in self.cells(self.activity()) if cell["date"] == TODAY)
        self.assertEqual((cell["count"], cell["level"]), (2, 1))

    def test_retained_history_survives_archive_and_source_revision(self):
        self.review(local_midnight(TODAY))
        self.deck.archived = True
        self.deck.save()
        self.card.source_version += 1
        self.card.save()
        self.assertEqual(self.activity()["total"], 1)

    def test_unscored_attempts_never_count(self):
        when = local_midnight(TODAY)
        self.review(when)
        for action, state in (("skip", "complete"), ("cancel", "cancelled")):
            p = Presentation.objects.create(user=self.user, scope_deck=self.deck, card=self.card,
                source_version=self.card.source_version, progress_version=self.card.progress_version,
                snapshot={"explanation": "Fixture."}, budget=60)
            Attempt.objects.create(presentation=p, action=action, state=state, submitted_at=when,
                duration=2, grade="", reason="Not scored.")
        self.assertEqual(self.activity()["total"], 1)

    def test_exact_local_day_boundaries(self):
        self.review(local_midnight(FIRST))                                       # oldest in-range instant
        self.review(local_midnight(FIRST) - timedelta(seconds=1))                # one second too old
        self.review(timezone.make_aware(datetime.combine(TODAY, time(23, 59))))  # newest in-range day
        self.review(local_midnight(TODAY + timedelta(days=1)))                   # tomorrow's local midnight
        activity = self.activity()
        self.assertEqual(activity["total"], 2)
        self.assertEqual(self.cells(activity)[0]["count"], 1)
        self.assertEqual(self.cells(activity)[-1]["count"], 1)

    def test_reviews_either_side_of_local_midnight_land_on_different_days(self):
        evening = timezone.make_aware(datetime.combine(TODAY - timedelta(days=1), time(23, 50)))
        morning = evening + timedelta(minutes=20)  # 00:10 the next local day
        self.review(evening)
        self.review(morning)
        counts = {cell["date"]: cell["count"] for cell in self.cells(self.activity())}
        self.assertEqual((counts[evening.date()], counts[morning.date()]), (1, 1))

    def test_leap_day_is_inside_the_year(self):
        today = datetime(2024, 3, 1).date()
        leap = datetime(2024, 2, 29).date()
        self.review(timezone.make_aware(datetime.combine(leap, time(12, 0))))
        activity = review_activity.annual_review_activity(self.user, today=today)
        self.assertEqual(activity["total"], 1)
        self.assertIn(leap, [cell["date"] for cell in self.cells(activity)])

    def test_level_thresholds_on_both_sides(self):
        expected = [(0, 0), (1, 1), (14, 1), (15, 2), (29, 2), (30, 3), (44, 3), (45, 4), (59, 4), (60, 5), (61, 5)]
        self.assertEqual([(count, review_activity.level_for(count)) for count, _ in expected], expected)

    def test_days_across_thresholds_keep_exact_counts(self):
        for offset, count in ((0, 61), (1, 60), (2, 45), (3, 30), (4, 15), (5, 1)):
            day = TODAY - timedelta(days=offset)
            for _ in range(count):
                self.review(timezone.make_aware(datetime.combine(day, time(8, 0))))
        activity = self.activity()
        counts = {cell["date"]: (cell["count"], cell["level"]) for cell in self.cells(activity)}
        self.assertEqual(counts[TODAY], (61, 5))
        self.assertEqual(counts[TODAY - timedelta(days=1)], (60, 5))
        self.assertEqual(counts[TODAY - timedelta(days=2)], (45, 4))
        self.assertEqual(counts[TODAY - timedelta(days=3)], (30, 3))
        self.assertEqual(counts[TODAY - timedelta(days=4)], (15, 2))
        self.assertEqual(counts[TODAY - timedelta(days=5)], (1, 1))
        self.assertEqual(activity["total"], 212)

    def test_legend_is_derived_from_the_thresholds(self):
        self.assertEqual(review_activity.LEGEND,
            [("0", 0), ("1–14", 1), ("15–29", 2), ("30–44", 3), ("45–59", 4), ("60+", 5)])

    def test_partial_first_week_is_padding_and_months_anchor_to_firsts(self):
        today = datetime(2026, 11, 25).date()  # a Wednesday, so both edges carry padding
        first = today - timedelta(days=364)
        self.assertEqual((first.weekday(), today.weekday()), (2, 2))
        activity = review_activity.annual_review_activity(self.user, today=today)
        self.assertEqual(activity["weeks"][0][:2], [None, None])
        self.assertEqual(activity["weeks"][0][2]["date"], first)
        self.assertEqual(activity["weeks"][-1][3:], [None, None, None, None])
        self.assertEqual(activity["weeks"][-1][2]["date"], today)
        self.assert_month_anchors(activity,
            [("Dec", 2), ("Jan", 6), ("Feb", 10), ("Mar", 14), ("Apr", 19), ("May", 23),
             ("Jun", 28), ("Jul", 32), ("Aug", 36), ("Sep", 41), ("Oct", 45), ("Nov", 49)])

    def test_reported_window_keeps_the_first_column_blank_with_one_november(self):
        activity = self.activity()  # TODAY = Nov 29, 2026; the grid opens Mon Nov 24, 2025
        self.assertEqual(activity["months"][0], {"start": 2, "span": 4, "label": "Dec"})
        self.assert_month_anchors(activity,
            [("Dec", 2), ("Jan", 6), ("Feb", 10), ("Mar", 14), ("Apr", 19), ("May", 23),
             ("Jun", 28), ("Jul", 32), ("Aug", 36), ("Sep", 41), ("Oct", 45), ("Nov", 49)])

    def test_window_opening_on_a_first_labels_the_first_column(self):
        today = datetime(2026, 12, 31).date()  # the window starts Thu Jan 1, 2026
        self.assertEqual(today - timedelta(days=364), datetime(2026, 1, 1).date())
        activity = review_activity.annual_review_activity(self.user, today=today)
        self.assertEqual(activity["months"][0], {"start": 1, "span": 4, "label": "Jan"})
        self.assertEqual(activity["months"][-1]["span"], len(activity["weeks"]) - 49 + 1)
        self.assert_month_anchors(activity,
            [("Jan", 1), ("Feb", 5), ("Mar", 9), ("Apr", 14), ("May", 18), ("Jun", 23),
             ("Jul", 27), ("Aug", 31), ("Sep", 36), ("Oct", 40), ("Nov", 44), ("Dec", 49)])

    # --- Streak ---------------------------------------------------------------------------------

    def test_streak_counts_consecutive_days_with_today_or_yesterday_anchor(self):
        self.assertEqual(self.activity()["streak"], 0)  # an empty history stays at zero
        self.review(local_midnight(TODAY))
        self.assertEqual(self.activity()["streak"], 1)  # today active
        self.review(local_midnight(TODAY))
        self.assertEqual(self.activity()["streak"], 1)  # multiple reviews on one day count once
        ScoredReview.objects.all().delete()
        for offset in (1, 2, 3):  # today still empty; yesterday and two earlier days are active
            self.review(local_midnight(TODAY - timedelta(days=offset)))
        self.assertEqual(self.activity()["streak"], 3)  # the ongoing streak ends at yesterday
        ScoredReview.objects.all().delete()
        self.review(local_midnight(TODAY - timedelta(days=2)))
        self.assertEqual(self.activity()["streak"], 0)  # one fully missed day resets the streak

    def test_streak_includes_forgot_excludes_unscored_and_respects_local_midnight(self):
        evening = timezone.make_aware(datetime.combine(TODAY - timedelta(days=1), time(23, 50)))
        self.review(evening, grade="A")  # an explicit Forgot keeps its day alive
        self.review(evening + timedelta(minutes=20))  # 00:10 lands on today: the streak reaches today
        self.assertEqual(self.activity()["streak"], 2)
        # Unscored attempts (a skip, a cancel, and a technical unassessed close) land on the empty
        # day before the run; none of them may start or extend the streak.
        for action, state in (("skip", "complete"), ("cancel", "cancelled"), ("speak", "closed_unassessed")):
            p = Presentation.objects.create(user=self.user, scope_deck=self.deck, card=self.card,
                source_version=self.card.source_version, progress_version=self.card.progress_version,
                snapshot={"explanation": "Fixture."}, budget=60)
            Attempt.objects.create(presentation=p, action=action, state=state,
                submitted_at=local_midnight(TODAY - timedelta(days=2)) + timedelta(minutes=5),
                duration=2, grade="", reason="Not scored.")
        self.assertEqual(self.activity()["streak"], 2)
        self.review(local_midnight(TODAY - timedelta(days=2)), user=self.other)
        self.assertEqual(self.activity()["streak"], 2)  # other learners' reviews are excluded
        # The learner's own scored review on that day survives archiving its card and deck and a
        # later source revision, and extends the streak to three.
        self.review(local_midnight(TODAY - timedelta(days=2)))
        self.assertEqual(self.activity()["streak"], 3)
        self.card.source_version += 1
        self.card.save()
        authoring.archive_card(self.card, True)
        self.deck.archived = True
        self.deck.save()
        self.assertEqual(self.activity()["streak"], 3)  # retained history keeps counting

    def test_streak_beyond_365_days_counts_past_heatmap_window(self):
        def fill(days):
            ScoredReview.objects.all().delete()
            for offset in range(days):
                self.review(local_midnight(TODAY - timedelta(days=offset)))
        fill(400)  # today active: the walk leaves the grid at day 365 and keeps counting exactly
        self.assertEqual(self.activity()["streak"], 400)
        ScoredReview.objects.filter(reviewed_at__gte=local_midnight(TODAY)).delete()
        self.assertEqual(self.activity()["streak"], 399)  # today empty: yesterday anchors, still exact
        # A gap inside the fallback range stops the walk at the first missing day.
        gap = local_midnight(TODAY - timedelta(days=370))
        ScoredReview.objects.filter(reviewed_at__gte=gap, reviewed_at__lt=gap + timedelta(days=1)).delete()
        self.review(gap, user=self.other)  # another learner's score must not bridge the gap
        self.assertEqual(self.activity()["streak"], 369)  # 369 exact days, not every earlier active date


class ProgressHeatmapTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("learner", password="x")
        self.deck_a = Deck.objects.create(owner=self.user, name="Deck A")
        self.deck_b = Deck.objects.create(owner=self.user, name="Deck B")
        self.card_a = ready_card(self.deck_a)
        self.card_b = ready_card(self.deck_b)
        self.today = timezone.localdate()
        self.client.force_login(self.user)

    def review(self, card, when):
        p = Presentation.objects.create(user=self.user, scope_deck=card.deck, card=card,
            source_version=card.source_version, progress_version=card.progress_version,
            snapshot={"explanation": "Fixture."}, budget=60)
        a = Attempt.objects.create(presentation=p, action="speak", state="assessed", submitted_at=when,
            duration=2, grade="D", reason="Fixture review.")
        ScoredReview.objects.create(attempt=a, card=card, user=self.user, grade="D", reviewed_at=when,
            next_due=when + timedelta(days=2), snapshot={"explanation": "Fixture."}, fsrs_log={}, duration=2, budget=60)

    def progress(self, query=""):
        return self.client.get(reverse("statistics") + query)

    def context(self, query=""):
        response = self.progress(query)
        self.assertEqual(response.status_code, 200)
        return response.context

    def test_calendar_stays_fixed_while_metrics_and_history_respond_to_filters(self):
        when = timezone.make_aware(datetime.combine(self.today, time(9, 0)))
        for _ in range(26):  # two history pages for deck A
            self.review(self.card_a, when)
        self.review(self.card_b, when - timedelta(days=1))
        self.assertEqual(self.context()["activity"]["total"], 27)
        self.assertEqual(self.context()["total"], 26)  # default window is today
        deck_only = self.context("?window=all&deck=%d" % self.deck_b.pk)
        self.assertEqual(deck_only["activity"]["total"], 27)  # heatmap ignores the deck filter
        self.assertEqual(deck_only["total"], 1)               # metrics follow it
        today_only = self.context("?window=today&deck=%d" % self.deck_a.pk)
        self.assertEqual(today_only["activity"]["total"], 27)
        self.assertEqual(today_only["total"], 26)
        second_page = self.context("?window=all&deck=%d&page=2" % self.deck_a.pk)
        self.assertEqual(second_page["activity"]["total"], 27)
        self.assertEqual(len(second_page["page"].object_list), 1)

    def test_progress_renders_streak_copy_and_ignores_filters(self):
        content = self.progress("?window=all").content.decode()
        self.assertIn("0 days streak", content)  # always visible, even without any reviews
        when = timezone.make_aware(datetime.combine(self.today, time(9, 0)))
        self.review(self.card_a, when)
        content = self.progress("?window=today&deck=%d" % self.deck_a.pk).content.decode()
        self.assertIn("1 day streak", content)
        self.review(self.card_b, when - timedelta(days=1))
        content = self.progress("?window=all&deck=%d" % self.deck_b.pk).content.decode()
        self.assertIn("2 days streak", content)  # deck and window filters leave the streak alone
        content = self.progress("?window=today&deck=%d" % self.deck_b.pk).content.decode()
        self.assertIn("2 days streak", content)  # today drops yesterday's row; deck_b drops today's

    def test_page_renders_heading_scope_and_calendar_cells(self):
        self.review(self.card_a, timezone.make_aware(datetime.combine(self.today, time(9, 0))))
        content = self.progress("?window=all").content.decode()
        self.assertIn("1 scored reviews in the last year", content)
        self.assertIn("All decks", content)
        self.assertIn('id="review-activity"', content)
        self.assertIn('data-count="1"', content)
        self.assertIn("review-activity.js", content)
