"""Rolling 365-day scored-review activity calendar for the Progress page (read-only)."""
from datetime import datetime, time, timedelta

from django.db.models import Count
from django.utils import timezone

from .models import ScoredReview

DAYS = 365
# (threshold, level): a local day with at least `threshold` scored reviews gets `level`.
LEVELS = ((1, 1), (15, 2), (30, 3), (45, 4), (60, 5))
LEGEND = [("0", 0)] + [(f"{threshold}–{LEVELS[i + 1][0] - 1}" if i + 1 < len(LEVELS) else f"{threshold}+", level)
                       for i, (threshold, level) in enumerate(LEVELS)]


def level_for(count):
    level = 0
    for threshold, candidate in LEVELS:
        if count >= threshold:
            level = candidate
    return level


def annual_review_activity(user, *, today):
    """This learner's scored-review counts on each of the last 365 local dates, plus the learner's
    current consecutive-day streak (`streak`) of scored reviews.

    `today` is a date in the display timezone. One aggregation query groups
    ScoredReview.reviewed_at by local date; retained events count regardless of
    the card's current deck, archive state or source version. The streak anchors at
    `today`, or at yesterday while today is still waiting for its first review, and
    only queries past the heatmap window once the walk runs off the grid's first day.
    """
    start = timezone.make_aware(datetime.combine(today - timedelta(days=DAYS - 1), time.min))
    end = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min))
    daily = dict(ScoredReview.objects.filter(user=user, reviewed_at__gte=start, reviewed_at__lt=end)
        .values_list("reviewed_at__date").annotate(count=Count("pk")))
    first = today - timedelta(days=DAYS - 1)
    streak = 0
    cursor = today if daily.get(today, 0) else today - timedelta(days=1)
    while cursor >= first and daily.get(cursor, 0):
        streak += 1
        cursor -= timedelta(days=1)
    if cursor < first:  # an unbroken streak runs past the grid: count the exact earlier local days
        earlier = (ScoredReview.objects.filter(user=user, reviewed_at__lt=start)
            .values_list("reviewed_at__date").annotate(count=Count("pk")).order_by("-reviewed_at__date"))
        for day, _count in earlier:
            if day != cursor:
                break
            streak += 1
            cursor -= timedelta(days=1)
    day = first - timedelta(days=first.weekday())  # grid opens on the Monday at or before the first day
    weeks, total = [], 0
    while day <= today:
        cells = []
        for _ in range(7):
            if not first <= day <= today:
                cells.append(None)  # out-of-range padding stays blank and non-interactive
            else:
                count = daily.get(day, 0)
                total += count
                cells.append({"date": day, "count": count, "level": level_for(count)})
            day += timedelta(days=1)
        weeks.append(cells)
    months = []
    for column, week in enumerate(weeks, 1):  # each label anchors to a visible first-of-month
        for cell in week:
            if cell and cell["date"].day == 1:
                months.append({"start": column, "label": cell["date"].strftime("%b")})
                break
    for index, month in enumerate(months):  # spans reach the next label or the end of the grid
        following = months[index + 1]["start"] if index + 1 < len(months) else len(weeks) + 1
        month["span"] = following - month["start"]
    return {"total": total, "weeks": weeks, "months": months, "legend": LEGEND, "streak": streak}
