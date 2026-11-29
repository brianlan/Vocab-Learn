"""Progress review heatmap page interactions; run explicitly, not through Django test discovery.

PLAYWRIGHT_CHROMIUM_EXECUTABLE=/path/to/chromium python -m unittest learning.tests.browser_review_activity
Requires the optional Playwright Python installation and a Chromium browser, not a running app/database.
The rendered partial and the legend/threshold source are the real production files; the activity payload
is a fixture, because the aggregation itself is covered by learning.tests.test_review_activity.
"""
import datetime as dt
import os
import unittest
from pathlib import Path

import django
from django.conf import settings
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
CSS = (ROOT / "static/app.css").read_text()
SCRIPT = (ROOT / "static/review-activity.js").read_text()
PARTIAL = (ROOT / "templates/learning/review_activity.html").read_text()

if not settings.configured:
    settings.configure(
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth", "learning"],
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        USE_TZ=True, TIME_ZONE="Asia/Shanghai", USE_I18N=False,
        TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "DIRS": [ROOT / "templates"],
                    "APP_DIRS": False, "OPTIONS": {}}])
django.setup()

from django.template import Context, Template  # noqa: E402
from learning.review_activity import LEGEND, level_for  # noqa: E402

TODAY = dt.date(2026, 11, 29)
COUNTS = {dt.date(2025, 11, 30): 3, dt.date(2026, 6, 15): 61, dt.date(2026, 11, 28): 5}


def fixture_activity():
    first = TODAY - dt.timedelta(days=364)
    day = first - dt.timedelta(days=first.weekday())
    weeks, week_months, total = [], [], 0
    while day <= TODAY:
        row = []
        for _ in range(7):
            if first <= day <= TODAY:
                count = COUNTS.get(day, 0)
                total += count
                row.append({"date": day, "count": count, "level": level_for(count)})
            else:
                row.append(None)
            day += dt.timedelta(days=1)
        weeks.append(row)
        week_months.append(next(cell["date"].strftime("%b") for cell in row if cell))
    months = []
    for column, label in enumerate(week_months):
        if months and months[-1]["label"] == label:
            months[-1]["span"] += 1
        else:
            months.append({"start": column + 1, "span": 1, "label": label})
    return {"total": total, "weeks": weeks, "months": months, "legend": LEGEND}


PAGE = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<style>{CSS}</style></head><body><div class=\"app-shell\"><main class=\"main\">"
        + Template(PARTIAL).render(Context({"activity": fixture_activity()}))
        + f"<script>{SCRIPT}</script></main></div></body></html>")


class ReviewActivityBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE") or None,
            headless=True,
            args=["--no-sandbox"],
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.context = self.browser.new_context(viewport={"width": 1200, "height": 800}, has_touch=True)
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.set_content(PAGE)

    def tearDown(self):
        self.context.close()
        self.assertEqual(self.errors, [])

    def tip(self):
        return self.page.locator(".activity-tip").inner_text()

    def test_whole_year_renders_with_distinct_zero_padding_and_levels(self):
        self.assertEqual(self.page.locator("#review-activity .activity-cell[data-date]").count(), 365)
        self.assertEqual(self.page.locator(".activity-legend .activity-cell").count(), 6)
        second_month = self.page.locator(".activity-months span").nth(1)
        self.assertEqual(second_month.get_attribute("data-start"), "2")
        self.assertEqual(second_month.evaluate("el => el.style.gridColumn"), "2 / span 5")  # CSP-safe placement
        self.assertIn("69 scored reviews in the last year", self.page.locator(".activity-heading").inner_text())
        self.assertEqual(self.page.locator('#review-activity [data-count="61"]').get_attribute("class"),
                         "activity-cell activity-level-5")
        zero = self.page.locator('[data-date="2026-11-29"]')
        self.assertIn("activity-level-0", zero.get_attribute("class"))
        self.assertEqual(zero.evaluate("el => getComputedStyle(el).boxShadow"), "rgb(224, 229, 217) 0px 0px 0px 1px inset")
        self.assertEqual(self.page.locator(".activity-off").first.evaluate("el => getComputedStyle(el).visibility"),
                         "hidden")

    def test_keyboard_inspection_moves_by_day_and_week(self):
        self.assertIn("Nov 29, 2026 — no scored reviews", self.tip())  # opens on today
        self.page.locator("#review-activity").focus()
        self.page.keyboard.press("ArrowLeft")
        self.assertIn("Nov 28, 2026 — 5 scored reviews", self.tip())
        self.page.keyboard.press("ArrowUp")
        self.assertIn("Nov 21, 2026 — no scored reviews", self.tip())
        self.page.keyboard.press("Home")
        self.assertIn("Nov 30, 2025 — 3 scored reviews", self.tip())
        self.page.keyboard.press("End")
        self.assertIn("Nov 29, 2026", self.tip())

    def test_hover_reveals_the_exact_day(self):
        self.page.locator('[data-date="2025-11-30"]').hover()
        self.assertIn("Nov 30, 2025 — 3 scored reviews", self.tip())

    def test_narrow_screen_opens_on_today_and_touch_reaches_earlier_activity(self):
        self.page.set_viewport_size({"width": 390, "height": 700})
        self.page.set_content(PAGE)  # re-run the script at phone width
        self.assertGreater(self.page.evaluate("document.getElementById('review-activity').scrollLeft"), 0)
        self.page.evaluate("document.getElementById('review-activity').scrollLeft = 0")
        oldest = self.page.locator('[data-date="2025-11-30"]')
        oldest.scroll_into_view_if_needed()
        oldest.tap()
        self.assertIn("Nov 30, 2025 — 3 scored reviews", self.tip())
        self.assertEqual(self.page.locator(".activity-cell.is-active").get_attribute("data-date"), "2025-11-30")


if __name__ == "__main__":
    unittest.main()
