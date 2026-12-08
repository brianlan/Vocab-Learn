"""Controlled Practice playback regression for review.js; run explicitly, not through Django discovery.

PLAYWRIGHT_CHROMIUM_EXECUTABLE=/path/to/chromium python -m unittest learning.tests.browser_practice_audio
Requires the optional Playwright Python installation and a Chromium browser, not a running app/database.
"""

import base64
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from urllib.parse import urlsplit
import wave

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = (ROOT / "static/review.js").read_text()
PRONUNCIATION_SCRIPT = (ROOT / "static/pronunciation.js").read_text()
ORIGIN = "https://practice.test"  # getUserMedia needs a secure context
# A known-valid 1x1 lossless WebP; the browser only needs decodable bytes, not the real scene.
SCENE_WEBP = base64.b64decode("UklGRhoAAABXRUJQVlA4TA0AAAAvAAAAEAcQERGIiP4HAA==")
ILLUSTRATION = ('<div class="illustration" data-illustration data-illustration-src="/illustrations/1/">'
    '<button type="button" class="button illustration-toggle" data-illustration-toggle aria-expanded="false"'
    ' aria-controls="synthetic-illustration-figure">Show illustration</button>'
    '<figure class="illustration-figure" data-illustration-figure id="synthetic-illustration-figure" hidden>'
    '<img data-illustration-image alt="Illustration of the example scene"></figure></div>')


def clip_bytes(seconds=6):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
        wav.writeframes(b"\0\0"*16000*seconds)
    return buffer.getvalue()


def mp3_bytes():
    return subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "anullsrc=r=16000:cl=mono", "-t", "6", "-c:a", "libmp3lame", "-b:a", "64k", "-f", "mp3", "pipe:1"],
        check=True, capture_output=True).stdout


CLIP = clip_bytes()
MP3 = mp3_bytes()


def back_html(marker="", panel_open=True):
    return ('<section class="recall-result"><span class="eyebrow">YOUR RECALL THIS TIME</span>' + marker + "</section>"
        '<p><button type="button" class="button pronunciation-button" aria-label="Play pronunciation"'
        ' data-play="word" data-src="/review/p-1/pronunciation/"><span aria-hidden="true">🔊︎</span></button>'
        '<span class="quiet" role="status" data-pronunciation-status></span></p>'
        '<details class="paired-examples"' + (" open" if panel_open else "") + '><summary>Paired examples</summary>'
        '<div class="illustration-inline with-illustration"><div class="illustration-sentences">'
        '<p class="sentence-audio"><span data-selection-region>The sentence.</span>'
        '<button type="button" class="button pronunciation-button" aria-label="Play target example sentence (English)"'
        ' data-play="target" data-src="/review/p-1/audio/target/"><span aria-hidden="true">🔊︎</span></button></p>'
        '<p class="sentence-audio"><span data-selection-region>句子。</span>'
        '<button type="button" class="button pronunciation-button" aria-label="Play native example sentence (Chinese)"'
        ' data-play="native" data-src="/review/p-1/audio/native/"><span aria-hidden="true">🔊︎</span></button></p></div>'
        + ILLUSTRATION + '</div></details>'
        '<div class="back-actions"><a id="next-card" class="button primary" href="/next">Next card</a></div>')


def payload_json(state, html):
    return json.dumps({"state": state, "transcript": "", "grade": None, "next_due": None, "deadline": None,
        "metrics": {}, "collection": "Normal", "back_html": html})


PROCESSING_A = payload_json("processing", back_html())
PROCESSING_B = payload_json("processing", back_html("<p>updated</p>"))
ASSESSED = payload_json("assessed", back_html())
SUBMITTED = payload_json("submitted", "<p>checking</p>")
BLOCKED_PLAY = ("(() => { let blocked = true; const original = HTMLMediaElement.prototype.play; "
    "HTMLMediaElement.prototype.play = function (...args) { "
    "if (blocked) { blocked = false; return Promise.reject(new DOMException('blocked', 'NotAllowedError')); } "
    "return original.apply(this, args); }; })();")
COUNT_PLAYS = ("window.playCalls = 0; const originalPlay = HTMLMediaElement.prototype.play; "
    "HTMLMediaElement.prototype.play = function (...args) { window.playCalls++; "
    "return originalPlay.apply(this, args); };")


class PracticeAudioBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE") or None,
            headless=True,
            # The synthetic page has no user gesture for the autoplay attempt; the
            # blocked-autoplay path is exercised separately through an injected rejection.
            args=["--no-sandbox", "--autoplay-policy=no-user-gesture-required",
                  "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"])

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.context = self.browser.new_context(viewport={"width": 1000, "height": 900}, ignore_https_errors=True)
        self.page = self.context.new_page()
        self.errors = []
        self.unexpected = []
        self.audio_requests = []
        self.image_requests = []
        self.statuses = [ASSESSED]
        self.hold_audio = False
        self.held_audio = []
        self.held_next = []
        self.held_restart = []
        self.hold_action = False
        self.held_actions = []
        self.word_audio_status = 200
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.route("**/*", self.route)

    def tearDown(self):
        self.context.close()
        self.assertEqual(self.errors, [])
        self.assertEqual(self.unexpected, [])

    def route(self, route):
        path = urlsplit(route.request.url).path
        if path == "/fixture":
            route.fulfill(content_type="text/html", body=self.fixture)
        elif path == "/card-fixture":
            route.fulfill(content_type="text/html", body=self.card_fixture)
        elif path.startswith(("/review/p-1/audio/", "/review/p-2/audio/")):
            self.audio_requests.append(path.rstrip("/").rsplit("/", 1)[-1])
            if self.hold_audio:
                self.held_audio.append(route)
            else:
                route.fulfill(content_type="audio/wav", body=CLIP)
        elif path.endswith("/pronunciation/") and path.startswith(("/review/", "/cards/")):
            self.audio_requests.append("word")
            if self.word_audio_status == 200:
                route.fulfill(content_type="audio/mpeg", body=MP3)
            else:
                route.fulfill(status=self.word_audio_status, content_type="text/plain", body=b"missing")
        elif path.startswith("/illustrations/"):
            self.image_requests.append(path)
            route.fulfill(content_type="image/webp", body=SCENE_WEBP)
        elif path == "/next":
            self.held_next.append(route)
        elif path == "/review/p-1/restart/":
            self.held_restart.append(route)
        elif path == "/status/":
            body = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            route.fulfill(content_type="application/json", body=body)
        elif path in ("/action/", "/retry/", "/exit/"):
            if path == "/action/" and self.hold_action:
                self.held_actions.append(route)
            else:
                route.fulfill(content_type="application/json", body=SUBMITTED if path == "/action/" else ASSESSED)
        else:
            self.unexpected.append(path)
            route.abort()

    def fixture_html(self, *, first_display="1", autoplay="1", state="question", presentation="p-1"):
        article = (f'<input type="hidden" name="csrfmiddlewaretoken" value="synthetic-csrf">'
            f'<article id="review-card" data-presentation="p-1" data-state="{state}" data-deadline=""'
            f' data-first-display="{first_display}" data-autoplay="{autoplay}"'
            f' data-action-url="/action/" data-status-url="/status/" data-retry-url="/retry/" data-exit-url="/exit/">'
            '<audio id="clip-player" preload="none"></audio>'
            '<div id="front"><div class="prompt prose"><div class="illustration-inline with-illustration">'
            '<div class="sentence-audio">'
            '<span data-selection-region>The sentence.</span>'
            '<button type="button" class="button pronunciation-button" aria-label="Play question sentence"'
            ' data-play="target" data-src="/review/p-1/audio/target/"><span aria-hidden="true">🔊︎</span></button>'
            '</div>' + ILLUSTRATION + '</div></div>'
            '<div id="recording-indicator" class="recording-status" aria-live="polite"></div>'
            '<div class="front-actions"><button class="button" data-action="skip">Skip</button>'
            '<button class="button primary" id="speak" data-action="speak">Speak</button>'
            '<button class="button" data-action="forgot">Forgot</button></div>'
            '<div id="record-controls" class="row" hidden><button class="button" data-action="cancel">Cancel</button>'
            '<button class="button primary" data-action="stop" id="stop">Stop</button></div></div>'
            '<div id="back" hidden></div><div id="technical-message" class="notice" role="status" hidden></div>'
            '<div id="reconnect-controls" class="row" hidden><button class="button" data-action="check">Check</button>'
            '<button class="button" data-action="resend">Resend</button>'
            '<button class="button" data-action="exit">Exit</button></div></article>'
            '<div id="clock-recovery" class="notice" hidden><p>Timing was interrupted. Restart this question with a new clock, '
            'or choose Skip/Forgot. Your learning progress is unchanged.</p>'
            '<form method="post" action="/review/p-1/restart/">'
            '<input type="hidden" name="csrfmiddlewaretoken" value="synthetic-csrf">'
            '<button class="button">Restart question</button></form></div>')
        article = article.replace("p-1", presentation)
        return (f'<!doctype html><html><head><link rel="icon" href="data:,"></head><body>{article}'
            f'<script>{SCRIPT}</script></body></html>')

    @property
    def card_fixture_html(self):
        return ('<!doctype html><html><body><audio id="clip-player" preload="none"></audio>'
            '<p><button type="button" data-play="word" data-src="/cards/1/pronunciation/">'
            '<span aria-hidden="true">🔊︎</span></button>'
            '<span role="status" data-pronunciation-status></span></p>'
            f'<script>{PRONUNCIATION_SCRIPT}</script></body></html>')

    def load(self, *, init=None, **kwargs):
        self.fixture = self.fixture_html(**kwargs)
        if init:
            self.page.add_init_script(init)
        self.page.goto(ORIGIN + "/fixture")

    def load_card(self, *, init=None):
        self.card_fixture = self.card_fixture_html
        if init:
            self.page.add_init_script(init)
        self.page.goto(ORIGIN + "/card-fixture")

    def wait_for_audio(self, side, limit=30, count=1):
        for _ in range(limit):
            if self.audio_requests.count(side) >= count:
                return
            self.page.wait_for_timeout(100)
        self.fail(f"fewer than {count} {side} audio requests; got {self.audio_requests}")

    def clock_elapsed(self):
        return self.page.evaluate("JSON.parse(localStorage.getItem('vocab-clock:p-1')).elapsed")

    def until(self, expression, limit=30):
        for _ in range(limit):
            if self.page.evaluate(expression):
                return
            self.page.wait_for_timeout(100)
        self.fail(f"condition never held: {expression}")

    def test_first_display_autoplays_once_and_the_recall_clock_keeps_running(self):
        self.load()
        self.wait_for_audio("target")
        self.assertFalse(self.page.evaluate("document.querySelector('#clip-player').paused"))
        before = self.clock_elapsed()
        self.page.wait_for_timeout(1200)
        self.assertGreater(self.page.evaluate("document.querySelector('#clip-player').currentTime"), 0)
        # Listening consumes ordinary recall time: the clock keeps counting while the clip plays.
        self.assertGreater(self.clock_elapsed(), before)
        self.page.wait_for_timeout(400)
        self.assertEqual(self.audio_requests, ["target"])  # exactly one autoplay attempt, no repeats

    def test_disabled_autoplay_and_a_reload_use_manual_playback(self):
        self.load(autoplay="0")
        self.page.wait_for_timeout(800)
        self.assertEqual(self.audio_requests, [])
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))
        self.page.click("[data-play]")
        self.wait_for_audio("target")
        self.assertFalse(self.page.evaluate("document.querySelector('#clip-player').paused"))
        self.load(first_display="0")  # a resumed question never autoplays again
        self.page.wait_for_timeout(800)
        self.assertEqual(self.audio_requests, ["target"])
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))

    def test_a_blocked_autoplay_keeps_play_available(self):
        self.load(init=BLOCKED_PLAY)
        self.page.wait_for_timeout(600)  # the injected rejection refuses the autoplay attempt
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))
        self.assertFalse(self.page.evaluate("document.querySelector('[data-play]').disabled"))
        self.page.click("[data-play]")
        self.wait_for_audio("target")
        self.until("!document.querySelector('#clip-player').paused")

    def test_speak_pauses_first_and_other_controls_cancel_playback(self):
        self.load()
        self.page.click("[data-play]")
        self.wait_for_audio("target")
        self.page.click("#speak")
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))
        self.until("document.querySelector('[data-play]').disabled")  # Play disabled while requesting/recording
        self.page.click("[data-action=cancel]")
        self.assertFalse(self.page.evaluate("document.querySelector('[data-play]').disabled"))
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))
        self.page.click("[data-play]")
        self.page.click("[data-action=skip]")  # any Practice control cancels playback
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))

    def test_inline_speaker_is_visible_disabled_through_permission_recording_and_upload(self):
        self.hold_action = True
        self.load(init="""const acquire = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
            window.capturePaused = [];
            navigator.mediaDevices.getUserMedia = constraints => {
                window.capturePaused.push(document.querySelector('#clip-player').paused);
                return new Promise(resolve => { window.allowMicrophone = () => resolve(acquire(constraints)); });
            };""")
        self.wait_for_audio("target")
        speaker = self.page.locator("#front [data-play]")
        position = speaker.bounding_box()
        self.page.click("#speak")
        self.until("Boolean(window.allowMicrophone)")
        self.assertEqual(self.page.evaluate("window.capturePaused"), [True])
        self.assertTrue(speaker.is_visible())
        self.assertTrue(speaker.is_disabled())
        self.assertEqual(speaker.bounding_box(), position)
        self.page.click("[data-action=cancel]")
        self.assertTrue(speaker.is_enabled())
        speaker.focus()
        speaker.press("Enter")
        self.until("!document.querySelector('#clip-player').paused")
        self.page.evaluate("window.allowMicrophone()")  # cancelled permission cannot start recording
        self.page.wait_for_timeout(200)
        self.assertTrue(self.page.is_visible("#speak"))
        self.page.click("#speak")
        self.page.evaluate("window.allowMicrophone()")
        self.until("document.querySelector('#stop').hidden === false")
        self.assertTrue(speaker.is_visible())
        self.assertTrue(speaker.is_disabled())
        self.assertEqual(speaker.bounding_box(), position)
        self.page.click("[data-action=cancel]")
        self.assertTrue(speaker.is_enabled())
        speaker.click()
        self.until("!document.querySelector('#clip-player').paused")
        self.page.click("#speak")
        self.page.evaluate("window.allowMicrophone()")
        self.until("document.querySelector('#stop').hidden === false")
        self.page.wait_for_timeout(200)
        self.page.click("#stop")
        self.until("document.querySelector('#recording-indicator').textContent.includes('Saving')")
        self.assertTrue(speaker.is_visible())
        self.assertTrue(speaker.is_disabled())
        self.assertEqual(speaker.bounding_box(), position)
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))
        for _ in range(30):
            if self.held_actions:
                break
            self.page.wait_for_timeout(100)
        self.assertEqual(len(self.held_actions), 1)
        self.assertIn('name="audio"', self.held_actions[0].request.post_data_buffer.decode(errors="replace"))
        self.held_actions[0].fulfill(content_type="application/json", body=ASSESSED)
        self.page.wait_for_selector("#next-card")

    def test_repeated_pending_play_does_not_pause_the_latest_play(self):
        self.check_latest_pending_play()

    def test_pending_play_cancel_then_play_permits_the_latest_play(self):
        self.check_latest_pending_play(cancel_between=True)

    def check_latest_pending_play(self, cancel_between=False):
        self.hold_audio = True
        self.load(autoplay="0", init=COUNT_PLAYS)
        self.page.click("[data-play]")
        self.until("window.playCalls === 1")
        self.wait_for_audio("target")
        if cancel_between:
            self.page.click("#speak")
            self.page.click("[data-action=cancel]")
        self.page.click("[data-play]")
        self.assertEqual(self.page.evaluate("window.playCalls"), 2)
        self.assertEqual(self.page.evaluate("document.querySelector('#clip-player').readyState"), 0)
        self.hold_audio = False
        for route in self.held_audio:
            route.fulfill(content_type="audio/wav", body=CLIP)
        self.until("document.querySelector('#clip-player').currentTime > 0.1")
        self.page.wait_for_timeout(300)
        self.assertFalse(self.page.evaluate("document.querySelector('#clip-player').paused"))

    def test_pending_play_stays_cancelled_during_speak_and_after_cancel(self):
        self.check_cancelled_pending_play()

    def test_pending_play_cancel_stays_paused_after_media_response(self):
        self.check_cancelled_pending_play(cancel_before_release=True)

    def check_cancelled_pending_play(self, cancel_before_release=False):
        self.hold_audio = True
        self.load(autoplay="0")
        self.page.click("[data-play]")
        self.wait_for_audio("target")
        self.assertEqual(self.page.evaluate("document.querySelector('#clip-player').readyState"), 0)
        self.page.click("#speak")
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))
        self.until("document.querySelector('#recording-indicator').textContent.includes('Recording')")
        self.assertTrue(self.page.is_disabled("[data-play]"))
        if cancel_before_release:
            self.page.click("[data-action=cancel]")
        self.hold_audio = False
        for route in self.held_audio:
            route.fulfill(content_type="audio/wav", body=CLIP)
        self.until("document.querySelector('#clip-player').readyState >= 2")
        self.page.wait_for_timeout(300)
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))
        if not cancel_before_release:
            self.page.click("[data-action=cancel]")
        self.page.wait_for_timeout(300)
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))
        self.assertFalse(self.page.is_disabled("[data-play]"))

    def test_next_click_cancels_playing_and_pending_audio_before_navigation(self):
        events = []
        self.page.on("console", lambda message: events.append(message.text))
        for pending in (False, True):
            with self.subTest(pending=pending):
                self.hold_audio = pending
                self.held_audio = []
                self.held_next = []
                self.load(state="submitted", init=COUNT_PLAYS if not pending else None)
                self.page.wait_for_selector("#next-card")
                self.page.click("#back [data-play=target]")
                self.wait_for_audio("target")
                if pending:
                    self.until("document.querySelector('#clip-player').readyState === 0")
                else:
                    self.until("document.querySelector('#clip-player').currentTime > 0.1")
                self.page.evaluate("""() => {
                    const player = document.querySelector('#clip-player');
                    document.addEventListener('click', event => {
                        if (event.target.closest('#next-card')) console.log('next-paused:' + player.paused);
                    });
                    player.addEventListener('playing', () => console.log('old-clip-playing'));
                }""")
                events.clear()
                self.page.click("#next-card", no_wait_after=True)
                for _ in range(30):
                    if self.held_next:
                        break
                    self.page.wait_for_timeout(100)
                self.assertEqual(len(self.held_next), 1)  # navigation was not prevented
                self.assertEqual(self.page.url, ORIGIN + "/fixture")
                self.assertIn("next-paused:true", events)
                self.hold_audio = False
                for route in self.held_audio:
                    route.fulfill(content_type="audio/wav", body=CLIP)
                self.page.wait_for_timeout(300)
                self.assertNotIn("old-clip-playing", events)
                self.held_next[0].fulfill(content_type="text/html", body=self.fixture_html(presentation="p-2"))
                self.page.wait_for_url(ORIGIN + "/next")
                self.until("document.querySelector('#clip-player').currentTime > 0.1")
                self.assertEqual(self.page.get_attribute("#review-card", "data-presentation"), "p-2")
                self.assertEqual(self.page.evaluate("window.playCalls"), 1)
                self.page.wait_for_timeout(300)
                self.assertEqual(self.page.evaluate("window.playCalls"), 1)

    def test_restart_submit_cancels_playing_and_pending_audio_before_navigation(self):
        events = []
        self.page.on("console", lambda message: events.append(message.text))
        self.page.add_init_script("localStorage.removeItem('vocab-clock:p-1')")
        for pending in (False, True):
            for keyboard in (False, True):
                with self.subTest(pending=pending, keyboard=keyboard):
                    self.audio_requests = []
                    self.hold_audio = pending
                    self.held_audio = []
                    self.held_restart = []
                    self.load(first_display="0", autoplay="0")
                    self.page.wait_for_selector("#clock-recovery form", state="visible")
                    self.page.click("[data-play]")
                    self.wait_for_audio("target")
                    if pending:
                        self.assertEqual(self.page.evaluate("document.querySelector('#clip-player').readyState"), 0)
                    else:
                        self.until("document.querySelector('#clip-player').currentTime > 0.1")
                    self.page.evaluate("""() => {
                        const player = document.querySelector('#clip-player');
                        document.addEventListener('submit', event => {
                            if (event.target.closest('#clock-recovery')) console.log('restart-paused:' + player.paused);
                        });
                        player.addEventListener('playing', () => console.log('old-clip-playing'));
                    }""")
                    events.clear()
                    button = self.page.locator("#clock-recovery button")
                    if keyboard:
                        button.focus()
                        button.press("Enter", no_wait_after=True)
                    else:
                        button.click(no_wait_after=True)
                    for _ in range(30):
                        if self.held_restart:
                            break
                        self.page.wait_for_timeout(100)
                    self.assertEqual(len(self.held_restart), 1)
                    request = self.held_restart[0].request
                    self.assertEqual(request.method, "POST")
                    self.assertEqual(request.post_data, "csrfmiddlewaretoken=synthetic-csrf")
                    self.assertEqual(self.page.url, ORIGIN + "/fixture")
                    self.assertIn("restart-paused:true", events)
                    self.hold_audio = False
                    for route in self.held_audio:
                        route.fulfill(content_type="audio/wav", body=CLIP)
                    self.page.wait_for_timeout(400)
                    self.assertNotIn("old-clip-playing", events)
                    self.held_restart[0].fulfill(content_type="text/html", body=self.fixture_html(
                        presentation="p-2", autoplay="0"))
                    self.page.wait_for_url(ORIGIN + "/review/p-1/restart/")

    def test_word_pronunciation_cancels_playing_and_pending_sentence_and_plays_word_mp3(self):
        self.page.add_init_script("""window.speechSynthesisReads = 0;
            Object.defineProperty(window, 'speechSynthesis', {get() {
                window.speechSynthesisReads++; return undefined;
            }});""")
        for pending in (False, True):
            with self.subTest(pending=pending):
                self.audio_requests = []
                self.hold_audio = pending
                self.held_audio = []
                self.load(autoplay="0")
                self.page.click('[data-action=skip]')
                self.page.wait_for_selector('#back [data-play="word"]', state="visible")
                self.assertEqual(self.page.locator('#front [data-play="word"]').count(), 0)
                self.page.click('#back [data-play="target"]')
                self.wait_for_audio("target")
                if pending:
                    self.assertEqual(self.page.evaluate("document.querySelector('#clip-player').readyState"), 0)
                else:
                    self.until("document.querySelector('#clip-player').currentTime > 0.1")
                self.page.click('#back [data-play="word"] span')  # delegated playback handles the nested icon
                self.wait_for_audio("word")
                self.until("document.querySelector('#clip-player').currentSrc.endsWith('/review/p-1/pronunciation/')"
                           " && !document.querySelector('#clip-player').paused")
                self.assertEqual(self.audio_requests, ["target", "word"])
                self.assertEqual(self.page.evaluate("window.speechSynthesisReads"), 0)
                self.hold_audio = False
                for route in self.held_audio:
                    try:
                        route.fulfill(content_type="audio/wav", body=CLIP)
                    except Exception:  # the source switch may already have cancelled this request
                        pass
                self.page.wait_for_timeout(200)
                self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').currentSrc.endsWith('/review/p-1/pronunciation/')"
                                                   " && !document.querySelector('#clip-player').paused"))
                self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
                self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))

    def test_failed_word_source_can_be_retried_on_practice_and_card_detail(self):
        self.word_audio_status = 404
        self.load(autoplay="0")
        self.page.click('[data-action=skip]')
        self.page.wait_for_selector('#back [data-play="word"]', state="visible")
        self.page.click('#back [data-play="word"]')
        self.until("document.querySelector('[data-pronunciation-status]').textContent.includes('failed')")
        self.assertEqual(self.status_text(), "Pronunciation failed to play.")
        self.assertEqual(self.audio_requests, ["word"])
        self.word_audio_status = 200
        self.page.click('#back [data-play="word"]')
        self.wait_for_audio("word", count=2)
        self.until("!document.querySelector('#clip-player').paused && document.querySelector('#clip-player').currentTime > 0")
        self.assertEqual(self.audio_requests, ["word", "word"])
        self.assertEqual(self.status_text(), "")
        self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))

        self.audio_requests = []
        self.word_audio_status = 404
        self.load_card(init="""window.speechSynthesisReads = 0;
            Object.defineProperty(window, 'speechSynthesis', {get() {
                window.speechSynthesisReads++; return undefined;
            }});""")
        self.page.click('[data-play="word"] span')
        self.until("document.querySelector('[data-pronunciation-status]').textContent.includes('failed')")
        self.assertEqual(self.audio_requests, ["word"])

        self.word_audio_status = 200
        self.assertTrue(self.page.locator("#clip-player").count())
        self.page.click('[data-play="word"] span')
        self.wait_for_audio("word", count=2)
        self.until("!document.querySelector('#clip-player').paused && document.querySelector('#clip-player').currentTime > 0")
        self.assertEqual(self.audio_requests, ["word", "word"])
        self.assertEqual(self.page.evaluate("window.speechSynthesisReads"), 0)
        self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))

    def test_word_playback_survives_back_polling_and_interrupts_sentence(self):
        self.statuses = [PROCESSING_A, PROCESSING_B, ASSESSED]
        self.load(state="submitted")
        self.page.wait_for_selector('#back [data-play="word"]', state="visible")
        self.page.click('#back [data-play="word"]')
        self.wait_for_audio("word")
        self.until("!document.querySelector('#clip-player').paused")
        self.page.evaluate("window.__player = document.querySelector('#clip-player')")
        self.page.wait_for_timeout(1500)
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player') === window.__player"))
        self.assertTrue(self.page.evaluate("!document.querySelector('#clip-player').paused"))
        self.assertEqual(self.audio_requests, ["word"])

        self.page.click('#back [data-play="target"]')
        self.wait_for_audio("target")
        self.until("document.querySelector('#clip-player').currentSrc.endsWith('/audio/target/')"
                   " && !document.querySelector('#clip-player').paused")
        self.page.click('#back [data-play="word"]')
        self.wait_for_audio("word")
        self.until("document.querySelector('#clip-player').currentSrc.endsWith('/pronunciation/')"
                   " && !document.querySelector('#clip-player').paused")
        self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player').paused"))

    def status_text(self):
        return self.page.locator("[data-pronunciation-status]").text_content()

    def test_polling_preserves_one_player_and_back_controls_without_implicit_replay(self):
        self.statuses = [PROCESSING_A, PROCESSING_B, ASSESSED]
        self.load(state="submitted")
        self.page.wait_for_selector("[data-play=native]", state="visible")
        self.assertEqual(self.audio_requests, [])  # polling never starts a clip
        self.page.click("[data-play=native]")
        self.wait_for_audio("native")
        self.assertFalse(self.page.evaluate("document.querySelector('#clip-player').paused"))
        self.page.evaluate("window.__player = document.querySelector('#clip-player')")
        self.page.wait_for_timeout(1500)  # a status update replaces the back while the clip plays
        self.assertTrue(self.page.evaluate("document.querySelector('#clip-player') === window.__player"))
        self.assertFalse(self.page.evaluate("document.querySelector('#clip-player').paused"))
        self.assertEqual(self.audio_requests, ["native"])

    def test_illustration_loads_on_first_reveal_and_show_and_hide_leave_playback_and_clock_alone(self):
        self.load()
        self.wait_for_audio("target")
        self.assertEqual(self.image_requests, [])  # collapsed by default: no image request
        self.assertEqual(self.page.evaluate(
            "document.querySelector('#front [data-illustration-toggle]').getAttribute('aria-expanded')"), "false")
        before = self.clock_elapsed()
        self.page.click("#front [data-illustration-toggle]")
        self.until("document.querySelector('#front [data-illustration-figure]').hidden === false")
        self.assertEqual(self.page.evaluate(
            "document.querySelector('#front [data-illustration-toggle]').getAttribute('aria-expanded')"), "true")
        self.assertEqual(len(self.image_requests), 1)  # fetched on first reveal
        self.assertTrue(self.page.evaluate(
            "document.querySelector('#front [data-illustration-figure] img').src.endsWith('/illustrations/1/')"))
        self.assertEqual(self.page.evaluate(
            "document.querySelector('#front [data-illustration-toggle]').textContent"), "Hide illustration")
        self.assertFalse(self.page.evaluate("document.querySelector('#clip-player').paused"))  # playback untouched
        self.page.wait_for_timeout(700)
        self.assertGreater(self.clock_elapsed(), before)  # the recall clock keeps running
        self.page.locator("#front [data-illustration-toggle]").focus()
        self.page.keyboard.press("Enter")  # keyboard opens and closes the same control
        self.assertTrue(self.page.evaluate("document.querySelector('#front [data-illustration-figure]').hidden"))
        self.assertEqual(self.page.evaluate(
            "document.querySelector('#front [data-illustration-toggle]').textContent"), "Show illustration")
        self.assertEqual(self.page.evaluate(
            "document.querySelector('#front [data-illustration-toggle]').getAttribute('aria-expanded')"), "false")
        self.assertEqual(len(self.image_requests), 1)  # hiding never refetches
        self.page.keyboard.press("Enter")
        self.assertFalse(self.page.evaluate("document.querySelector('#front [data-illustration-figure]').hidden"))
        self.assertFalse(self.page.evaluate("document.querySelector('#clip-player').paused"))

    def test_show_and_hide_leave_a_pending_play_promise_alone(self):
        self.hold_audio = True
        self.load(autoplay="0")
        self.page.click("[data-play]")
        self.wait_for_audio("target")
        self.assertEqual(self.page.evaluate("document.querySelector('#clip-player').readyState"), 0)
        self.page.click("#front [data-illustration-toggle]")  # open during a pending start
        self.page.click("#front [data-illustration-toggle]")  # and closed again
        self.hold_audio = False
        for route in self.held_audio:
            route.fulfill(content_type="audio/wav", body=CLIP)
        self.until("document.querySelector('#clip-player').currentTime > 0.1")
        self.page.wait_for_timeout(300)
        self.assertFalse(self.page.evaluate("document.querySelector('#clip-player').paused"))

    def test_the_first_answer_starts_collapsed_even_when_the_question_image_was_open(self):
        self.load()
        self.page.click("#front [data-illustration-toggle]")
        self.until("document.querySelector('#front [data-illustration-figure]').hidden === false")
        self.assertEqual(len(self.image_requests), 1)
        self.page.click("[data-action=skip]")
        self.page.wait_for_selector("#back [data-illustration-toggle]", state="visible")
        self.assertTrue(self.page.evaluate("document.querySelector('#back [data-illustration-figure]').hidden"))
        self.assertEqual(len(self.image_requests), 1)  # the answer scene loads only on its own Show
        self.page.click("#back [data-illustration-toggle]")
        self.until("document.querySelector('#back [data-illustration-figure]').hidden === false")
        self.assertTrue(self.page.evaluate(
            "Boolean(document.querySelector('#back [data-illustration-figure] img').getAttribute('src'))"))

    def test_polling_restores_a_deliberately_closed_parent_as_closed(self):
        # Reveal, close the panel, then let polling replace the fragment: the parent must stay
        # closed while the loaded image is retained inside it for when the learner reopens.
        self.statuses = [payload_json("processing", back_html("<p>one</p>", panel_open=False)),
                         payload_json("processing", back_html("<p>two</p>", panel_open=False)),
                         payload_json("assessed", back_html("<p>done</p>", panel_open=False))]
        self.load(state="submitted")
        self.page.wait_for_selector("#back [data-illustration-toggle]", state="attached")
        self.page.click("#back .paired-examples > summary")
        self.page.click("#back [data-illustration-toggle]")
        self.until("document.querySelector('#back [data-illustration-figure]').hidden === false")
        self.assertEqual(len(self.image_requests), 1)
        self.page.evaluate("window.__img = document.querySelector('#back [data-illustration-figure] img')")
        self.page.click("#back .paired-examples > summary")  # the learner deliberately closes it
        self.until("document.querySelector('#back .paired-examples').open === false")
        self.until("document.querySelector('#back').textContent.includes('two')")  # intermediate update
        self.assertFalse(self.page.evaluate("document.querySelector('#back .paired-examples').open"))
        self.until("document.querySelector('#back').textContent.includes('done')")  # terminal completion
        self.assertFalse(self.page.evaluate("document.querySelector('#back .paired-examples').open"))
        self.assertTrue(self.page.evaluate(
            "document.querySelector('#back [data-illustration-figure] img') === window.__img"))
        self.assertEqual(len(self.image_requests), 1)  # nothing refetched while hidden
        self.page.click("#back .paired-examples > summary")  # reopening retains the loaded image
        self.assertFalse(self.page.evaluate("document.querySelector('#back [data-illustration-figure]').hidden"))
        self.assertTrue(self.page.evaluate(
            "document.querySelector('#back [data-illustration-figure] img') === window.__img"))
        self.assertEqual(len(self.image_requests), 1)

    def test_polling_update_preserves_open_state_loaded_image_and_focus(self):
        # The real panel starts closed; the learner opens it, reveals the scene, and polling must
        # keep panel, scene, image node and focus through updates and the terminal completion.
        self.statuses = [payload_json("processing", back_html("<p>one</p>", panel_open=False)),
                         payload_json("processing", back_html("<p>two</p>", panel_open=False)),
                         payload_json("assessed", back_html("<p>done</p>", panel_open=False))]
        self.load(state="submitted")
        toggle_attached = self.page.wait_for_selector("#back [data-illustration-toggle]", state="attached")
        self.assertEqual(self.image_requests, [])
        self.assertEqual(toggle_attached.get_attribute("aria-expanded"), "false")
        self.assertFalse(self.page.evaluate("document.querySelector('#back .paired-examples').open"))
        self.page.click("#back .paired-examples > summary")  # open the actual enclosing panel
        self.page.click("#back [data-illustration-toggle]")
        self.until("document.querySelector('#back [data-illustration-figure]').hidden === false")
        self.assertEqual(self.page.evaluate(
            "document.querySelector('#back [data-illustration-toggle]').getAttribute('aria-expanded')"), "true")
        self.assertEqual(len(self.image_requests), 1)
        self.page.evaluate("window.__img = document.querySelector('#back [data-illustration-figure] img')")
        self.page.evaluate("document.querySelector('#back [data-illustration-toggle]').focus()")
        self.until("document.querySelector('#back').textContent.includes('two')")  # intermediate update
        self.assertTrue(self.page.evaluate("document.querySelector('#back .paired-examples').open"))
        self.assertFalse(self.page.evaluate("document.querySelector('#back [data-illustration-figure]').hidden"))
        self.assertTrue(self.page.evaluate(
            "document.querySelector('#back [data-illustration-figure] img') === window.__img"))
        self.assertEqual(len(self.image_requests), 1)  # the loaded image is never refetched
        self.assertTrue(self.page.evaluate(
            "document.activeElement === document.querySelector('#back [data-illustration-toggle]')"))
        self.assertEqual(self.page.evaluate(
            "document.querySelector('#back [data-illustration-toggle]').getAttribute('aria-expanded')"), "true")
        self.until("document.querySelector('#back').textContent.includes('done')")  # terminal completion
        self.assertTrue(self.page.evaluate("document.querySelector('#back .paired-examples').open"))
        self.assertFalse(self.page.evaluate("document.querySelector('#back [data-illustration-figure]').hidden"))
        self.assertTrue(self.page.evaluate(
            "document.querySelector('#back [data-illustration-figure] img') === window.__img"))
        self.assertEqual(len(self.image_requests), 1)
        self.assertTrue(self.page.evaluate(
            "document.activeElement === document.querySelector('#back [data-illustration-toggle]')"))
        self.assertNotEqual(self.page.evaluate("document.activeElement && document.activeElement.id"), "next-card")
