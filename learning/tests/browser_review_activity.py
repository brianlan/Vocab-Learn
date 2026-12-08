"""Progress review heatmap page interactions; run explicitly, not through Django test discovery.

PLAYWRIGHT_CHROMIUM_EXECUTABLE=/path/to/chromium python -m unittest learning.tests.browser_review_activity
Requires the optional Playwright Python installation and a Chromium browser, not a running app/database.
The calendar payload comes from the real `annual_review_activity` module with its aggregation query
stubbed at the queryset seam, so the page under test uses the production layout and thresholds; the
SQL-side contract lives in learning.tests.test_review_activity.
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
LONG_WORD = "pneumonoultramicroscopicsilicovolcanoconiosis"
LONG_DECK = "Comprehensive Workplace Expressions & 商务英语高频表达核心词汇合集"
LOWER_PROGRESS = f'''<div id="progress-lower" class="two-columns below">
<section><h2 class="section-title">Review history</h2><div class="panel card-list">
<div class="card-row"><div><span class="eyebrow">Recognition · Dec 8, 2026 · 10:00</span>
<h3>A prompt in review history</h3><p class="quiet small">Reference: {LONG_WORD}</p></div><span class="pill">E</span></div>
</div></section><section><h2 class="section-title">Most familiar words</h2><div class="panel card-list">
<a class="card-row familiar-row" href="#card"><div><span class="familiar-deck">1 · {LONG_DECK}</span>
<h3>Familiar word</h3><p class="quiet small familiar-stats">DE 2 · C 1 · AB 1 · 50% accuracy</p></div>
<span class="pill">Due 2d</span></a></div></section></div>'''

if not settings.configured:
    settings.configure(
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth", "learning"],
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        USE_TZ=True, TIME_ZONE="Asia/Shanghai", USE_I18N=False,
        TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "DIRS": [ROOT / "templates"],
                    "APP_DIRS": False, "OPTIONS": {}}])
django.setup()

from django.template import Context, Template  # noqa: E402
from learning import review_activity  # noqa: E402

TODAY = dt.date(2026, 11, 29)
COUNTS = {dt.date(2025, 11, 30): 3, dt.date(2026, 6, 15): 61, dt.date(2026, 11, 28): 5}


class _FixedRows:
    """Stub of the ScoredReview queryset seam, ending in (date, count) aggregate rows."""

    def __init__(self, rows):
        self.rows = rows

    def filter(self, **_):
        return self

    def values_list(self, *_, **__):
        return self

    def annotate(self, *_, **__):
        return iter(self.rows)


def fixture_activity():
    seam = review_activity.ScoredReview
    review_activity.ScoredReview = type("ScoredReview", (), {"objects": _FixedRows(list(COUNTS.items()))})
    try:
        return review_activity.annual_review_activity(user=None, today=TODAY)
    finally:
        review_activity.ScoredReview = seam


PAGE = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<style>{CSS}</style></head><body><div class=\"app-shell\"><aside class=\"sidebar\"></aside><main class=\"main\">"
        + Template(PARTIAL).render(Context({"activity": fixture_activity()}))
        + LOWER_PROGRESS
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
        labels = self.page.locator(".activity-months span")
        self.assertEqual(labels.count(), 12)
        self.assertEqual(labels.nth(0).inner_text(), "Dec")  # Nov 30, 2025 stays unlabeled under column 1
        self.assertEqual(labels.nth(0).get_attribute("data-start"), "2")
        self.assertEqual(labels.nth(0).evaluate("el => el.style.gridColumn"), "2 / span 4")  # CSP-safe placement
        self.assertEqual(self.page.locator('.activity-months span[data-start="1"]').count(), 0)
        november = self.page.locator(".activity-months span").filter(has_text="Nov")
        self.assertEqual(november.count(), 1)
        self.assertEqual(november.get_attribute("data-start"), "49")
        self.assertEqual(november.evaluate("el => el.style.gridColumn"), "49 / span 5")
        self.assertIn("69 scored reviews in the last year", self.page.locator(".activity-heading").inner_text())
        self.assertIn("1 day streak", self.page.locator(".activity-heading").inner_text())  # Nov 28 active, Nov 29 empty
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
        self.assertIn("1 day streak", self.page.locator(".activity-heading").inner_text())  # header stays readable
        clipping = self.page.evaluate(
            "(() => { const r = document.querySelector('.activity-heading').getBoundingClientRect();"
            " return r.left < 0 || r.right > document.documentElement.clientWidth; })()")
        self.assertFalse(clipping)
        self.assertGreater(self.page.evaluate("document.getElementById('review-activity').scrollLeft"), 0)
        self.page.evaluate("document.getElementById('review-activity').scrollLeft = 0")
        oldest = self.page.locator('[data-date="2025-11-30"]')
        oldest.scroll_into_view_if_needed()
        oldest.tap()
        self.assertIn("Nov 30, 2025 — 3 scored reviews", self.tip())
        self.assertEqual(self.page.locator(".activity-cell.is-active").get_attribute("data-date"), "2025-11-30")

    def test_long_history_reference_and_familiar_deck_fit_at_901_and_390_pixels(self):
        for width in (901, 390):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 900})
                self.page.set_content(PAGE)
                layout = self.page.evaluate("""() => {
                    const history = document.querySelector('#progress-lower section:first-child');
                    const familiar = document.querySelector('#progress-lower section:last-child');
                    const historyPanel = history.querySelector('.panel');
                    const reference = history.querySelector('.card-row p');
                    const deck = familiar.querySelector('.familiar-deck');
                    const pill = familiar.querySelector('.pill');
                    return {
                        pageWidth: document.documentElement.scrollWidth,
                        viewport: innerWidth,
                        history: history.getBoundingClientRect().toJSON(),
                        familiar: familiar.getBoundingClientRect().toJSON(),
                        panel: historyPanel.getBoundingClientRect().toJSON(),
                        reference: reference.getBoundingClientRect().toJSON(),
                        referenceScroll: reference.scrollWidth,
                        referenceClient: reference.clientWidth,
                        deckScroll: deck.scrollWidth,
                        deckClient: deck.clientWidth,
                        pill: pill.getBoundingClientRect().toJSON(),
                        familiarPanel: familiar.querySelector('.panel').getBoundingClientRect().toJSON()
                    };
                }""")
                self.assertEqual(layout["pageWidth"], layout["viewport"])
                self.assertLessEqual(layout["referenceScroll"], layout["referenceClient"])
                self.assertLessEqual(layout["deckScroll"], layout["deckClient"])
                self.assertLessEqual(layout["reference"]["right"], layout["panel"]["right"])
                self.assertLessEqual(layout["pill"]["right"], layout["familiarPanel"]["right"])
                if width > 900:
                    self.assertGreater(layout["familiar"]["left"], layout["history"]["left"])
                    self.assertEqual(layout["familiar"]["top"], layout["history"]["top"])
                else:
                    self.assertEqual(layout["familiar"]["left"], layout["history"]["left"])
                    self.assertGreater(layout["familiar"]["top"], layout["history"]["bottom"])


if __name__ == "__main__":
    unittest.main()
