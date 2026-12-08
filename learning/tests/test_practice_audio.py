"""Issue #21: Practice audio delivery, autoplay preference and reveal-gated controls."""
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from learning import authoring, review, speech, work
from learning.models import Attempt, Card, Deck, ExamplePair, LearnerPreferences, SpeechClip, WordSpeech
from learning.tests.test_learning import PAIR, VOCAB


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class PracticeAudioTests(TestCase):
    def setUp(self):
        self.tts = tempfile.TemporaryDirectory()
        self.addCleanup(self.tts.cleanup)
        override = override_settings(TTS_DIR=Path(self.tts.name))
        override.enable()
        self.addCleanup(override.disable)
        self.user = get_user_model().objects.create_user("audio-learner", password="test-password")
        self.other = get_user_model().objects.create_user("audio-other", password="test-password")
        self.deck = Deck.objects.create(owner=self.user, name="Spoken")
        self.client.force_login(self.user)

    def prepared_card(self):
        card = authoring.save_card(self.deck, VOCAB)
        job = card.generation_jobs.get(mode="initial")
        job.state = "processing"; job.started_at = timezone.now(); job.deadline = job.started_at+timedelta(seconds=300); job.save()
        work.save_pair(job.pk, job.claim, PAIR, {"model": "test"})
        card.refresh_from_db()
        return card

    def publish(self, pair, sound=b"clip-bytes"):
        """Force both sides done with a stored artifact, bypassing the worker."""
        for side in ("target", "native"):
            clip, _ = SpeechClip.objects.get_or_create(pair=pair, side=side, defaults={"language": ""})
            SpeechClip.objects.filter(pk=clip.pk).update(state="done", file=f"{pair.pk}.{side}.mp3")
            (Path(settings.TTS_DIR)/f"{pair.pk}.{side}.mp3").write_bytes(sound)

    def publish_word(self, word=VOCAB["word"], language=VOCAB["target_language"], sound=b"word-bytes"):
        row, _ = WordSpeech.objects.get_or_create(key=speech.word_key(language, word),
            defaults={"word": word, "language": language})
        name = f"{row.key}.mp3"
        WordSpeech.objects.filter(pk=row.pk).update(state="done", file=name)
        (Path(settings.TTS_DIR)/name).write_bytes(sound)
        return row

    def present(self, card, direction):
        Card.objects.filter(pk=card.pk).update(due=timezone.now()-timedelta(seconds=1), deferred_until=None,
            direction_block=[direction, "production" if direction == "recognition" else "recognition"],
            direction_index=0, cue_pair=card.active_pair_id, cue_direction=direction)
        return review.next_question(self.user, self.deck)

    def clip_url(self, p, side):
        return reverse("clip_audio", args=[p.pk, side])

    def word_url(self, card):
        return reverse("card_word_audio", args=[card.pk])

    def practice_word_url(self, p):
        return reverse("presentation_word_audio", args=[p.pk])

    def test_word_pronunciation_requires_owner_and_committed_reveal(self):
        card = self.prepared_card()
        self.publish(card.active_pair)
        self.publish_word()
        p = self.present(card, "recognition")
        url = self.practice_word_url(p)
        page = self.client.get(reverse("presentation", args=[p.pk])).content.decode()
        self.assertNotIn('data-play="word"', page)
        self.assertEqual(self.client.get(url).status_code, 404)

        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.word_url(card)).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.user)

        review.submit(p, "skip")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "audio/mpeg")
        self.assertEqual(set(response.headers["Cache-Control"].split(", ")), {"private", "no-store"})
        self.assertEqual(b"".join(response.streaming_content), b"word-bytes")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.user)
        page = self.client.get(reverse("presentation", args=[p.pk])).content.decode()
        self.assertNotIn("data-play", page)  # fresh terminal history omits sentence and word controls

    def test_word_pronunciation_resolves_frozen_snapshot_across_card_edit(self):
        card = self.prepared_card()
        self.publish_word(sound=b"frozen-word")
        p = self.present(card, "recognition")
        review.submit(p, "skip")

        changed_word, changed_language = "changed expression", "Spanish"
        Card.objects.filter(pk=card.pk).update(word=changed_word, target_language=changed_language)
        self.publish_word(changed_word, changed_language, sound=b"current-word")

        frozen = self.client.get(self.practice_word_url(p))
        current = self.client.get(self.word_url(card))
        self.assertEqual(b"".join(frozen.streaming_content), b"frozen-word")
        self.assertEqual(b"".join(current.streaming_content), b"current-word")
        detail = self.client.get(reverse("card", args=[card.pk])).content.decode()
        self.assertIn(f'data-play="word" data-src="{self.word_url(card)}"', detail)
        back = self.client.get(reverse("status", args=[p.pk])).json()["back_html"]
        self.assertIn(f'data-play="word" data-src="{self.practice_word_url(p)}"', back)

    def test_unready_and_missing_word_audio_omits_speaker_button(self):
        card = self.prepared_card()
        row = WordSpeech.objects.get(key=speech.word_key(VOCAB["target_language"], VOCAB["word"]))
        p = self.present(card, "recognition")
        url = self.practice_word_url(p)

        for state in ("queued", "processing", "failed"):
            WordSpeech.objects.filter(pk=row.pk).update(state=state, file="")
            detail = self.client.get(reverse("card", args=[card.pk])).content.decode()
            front = self.client.get(reverse("presentation", args=[p.pk])).content.decode()
            self.assertIn("/ˌmɪsʌndərˈstændɪŋ/", detail)
            self.assertNotIn('data-play="word"', detail)
            self.assertNotIn('data-play="word"', front)
            self.assertEqual(self.client.get(self.word_url(card)).status_code, 404)

            review.submit(p, "skip")
            back = self.client.get(reverse("status", args=[p.pk])).json()["back_html"]
            self.assertNotIn('data-play="word"', back)
            self.assertEqual(self.client.get(url).status_code, 404)

        WordSpeech.objects.filter(pk=row.pk).update(state="done", file="missing.mp3")
        (Path(settings.TTS_DIR)/"missing.mp3").unlink(missing_ok=True)
        detail = self.client.get(reverse("card", args=[card.pk])).content.decode()
        back = self.client.get(reverse("status", args=[p.pk])).json()["back_html"]
        self.assertNotIn('data-play="word"', detail)
        self.assertNotIn('data-play="word"', back)
        self.assertEqual(self.client.get(self.word_url(card)).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_front_serves_only_the_visible_side_for_both_directions(self):
        card = self.prepared_card()
        self.publish(card.active_pair)
        recognition = self.present(card, "recognition")
        response = self.client.get(self.clip_url(recognition, "target"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "audio/mpeg")
        self.assertEqual(set(response.headers["Cache-Control"].split(", ")), {"private", "no-store"})
        self.assertEqual(b"".join(response.streaming_content), b"clip-bytes")
        hidden = self.client.get(self.clip_url(recognition, "native"))
        self.assertEqual(hidden.status_code, 404)
        page = self.client.get(reverse("presentation", args=[recognition.pk])).content.decode()
        self.assertIn('data-play="target"', page)
        self.assertNotIn('data-play="native"', page)
        self.assertNotIn(self.clip_url(recognition, "native"), page)
        production = self.present(card, "production")
        self.assertEqual(self.client.get(self.clip_url(production, "native")).status_code, 200)
        self.assertEqual(self.client.get(self.clip_url(production, "target")).status_code, 404)
        page = self.client.get(reverse("presentation", args=[production.pk])).content.decode()
        self.assertIn('data-play="native"', page)
        self.assertNotIn('data-play="target"', page)

    def test_another_learner_is_denied_every_clip_route(self):
        card = self.prepared_card()
        self.publish(card.active_pair)
        p = self.present(card, "recognition")
        self.client.force_login(self.other)
        for side in ("target", "native"):
            self.assertEqual(self.client.get(self.clip_url(p, side)).status_code, 404)

    def test_speakers_follow_selectable_sentences_outside_the_action_grid(self):
        card = self.prepared_card()
        self.publish(card.active_pair)
        for direction, side, language in (("recognition", "target", "English"), ("production", "native", "Chinese")):
            p = self.present(card, direction)
            page = self.client.get(reverse("presentation", args=[p.pk])).content.decode()
            self.assertInHTML(f'<div class="sentence-audio"><span data-selection-region data-selection-language="{language}">'
                f'{p.snapshot["question_html"]}</span><button type="button" class="button pronunciation-button" '
                f'aria-label="Play question sentence" data-play="{side}" data-src="{self.clip_url(p, side)}">'
                '<span aria-hidden="true">🔊︎</span></button></div>', page)
            self.assertInHTML('<div class="front-actions"><button class="button" data-action="skip">▷ &nbsp; Skip</button>'
                '<button class="button primary" id="speak" data-action="speak">♩ &nbsp; Speak</button>'
                '<button class="button" data-action="forgot">? &nbsp; Forgot</button></div>', page)
        review.submit(p, "skip")
        back = self.client.get(reverse("status", args=[p.pk])).json()["back_html"]
        for side, language in (("target", "English"), ("native", "Chinese")):
            self.assertInHTML(f'<p class="sentence-audio"><span data-selection-region data-selection-language="{language}">'
                f'{p.snapshot[side+"_sentence"]}</span><button type="button" class="button pronunciation-button" '
                f'aria-label="Play {side} example sentence ({language})" data-play="{side}" data-src="{self.clip_url(p, side)}">'
                '<span aria-hidden="true">🔊︎</span></button></p>', back)

    def test_a_committed_reveal_opens_both_sides_and_keeps_them_through_polling(self):
        card = self.prepared_card()
        self.publish(card.active_pair)
        p = self.present(card, "recognition")
        review.submit(p, "skip")
        for side in ("target", "native"):
            self.assertEqual(self.client.get(self.clip_url(p, side)).status_code, 200)
        back_html = self.client.get(reverse("status", args=[p.pk])).json()["back_html"]
        self.assertIn('data-play="target"', back_html)
        self.assertIn('data-play="native"', back_html)
        # A fresh load of a completed review is history: no playback controls anywhere.
        page = self.client.get(reverse("presentation", args=[p.pk])).content.decode()
        self.assertNotIn("data-play", page)
        self.assertNotIn(self.clip_url(p, "target"), page)
        self.assertNotIn(self.clip_url(p, "native"), page)

    def test_audio_resolves_the_frozen_pair_across_a_rotation(self):
        card = self.prepared_card()
        frozen = card.active_pair
        self.publish(frozen, sound=b"frozen-clip")
        p = self.present(card, "recognition")
        rotated = ExamplePair.objects.create(card=card, source_version=card.source_version,
            target_sentence=PAIR["target_sentence"]+" Again.", target_highlight=PAIR["target_highlight"],
            target_highlight_start=PAIR["target_highlight_start"], native_sentence=PAIR["native_sentence"],
            native_highlight=PAIR["native_highlight"], native_highlight_start=PAIR["native_highlight_start"])
        card.active_pair = rotated
        card.save(update_fields=["active_pair"])
        self.publish(rotated, sound=b"rotated-clip")
        response = self.client.get(self.clip_url(p, "target"))
        self.assertEqual(b"".join(response.streaming_content), b"frozen-clip")

    def test_missing_and_partial_clips_leave_practice_usable(self):
        card = self.prepared_card()
        p = self.present(card, "recognition")  # both sides still queued
        page = self.client.get(reverse("presentation", args=[p.pk])).content.decode()
        self.assertNotIn("data-play", page)
        for side in ("target", "native"):
            self.assertEqual(self.client.get(self.clip_url(p, side)).status_code, 404)
        SpeechClip.objects.filter(pair=card.active_pair, side="native").update(state="done", file="late.mp3")
        (Path(settings.TTS_DIR)/"late.mp3").write_bytes(b"late")
        page = self.client.get(reverse("presentation", args=[p.pk])).content.decode()
        self.assertNotIn('data-play="native"', page)  # the front never shows the hidden side
        review.submit(p, "skip")
        back_html = self.client.get(reverse("status", args=[p.pk])).json()["back_html"]
        self.assertIn('data-play="native"', back_html)
        self.assertNotIn('data-play="target"', back_html)

    def test_missing_artifact_is_not_advertised_or_served(self):
        card = self.prepared_card()
        self.publish(card.active_pair)
        p = self.present(card, "recognition")
        (settings.TTS_DIR/f"{card.active_pair_id}.target.mp3").unlink()
        self.assertEqual(self.client.get(self.clip_url(p, "target")).status_code, 404)
        page = self.client.get(reverse("presentation", args=[p.pk])).content.decode()
        self.assertNotIn("data-play", page)
        review.submit(p, "skip")
        back = self.client.get(reverse("status", args=[p.pk])).json()["back_html"]
        self.assertNotIn('data-play="target"', back)
        self.assertIn('data-play="native"', back)
        # An artifact can also disappear after the controls were rendered.
        with patch.object(Path, "open", side_effect=FileNotFoundError):
            self.assertEqual(self.client.get(self.clip_url(p, "native")).status_code, 404)

    def test_completion_between_page_read_and_payload_renders_text_only_history(self):
        card = self.prepared_card()
        self.publish(card.active_pair)
        p = self.present(card, "recognition")
        a = Attempt.objects.create(presentation=p, action="speak", state="processing",
            deadline=timezone.now()+timedelta(seconds=30))
        expire = review.expire_attempt

        def complete_before_refresh(stale):
            self.assertEqual(stale.state, "processing")
            # Model the worker completing after presentation_view's first read.
            Attempt.objects.filter(pk=stale.pk).update(state="assessed", grade="D")
            return expire(stale)

        with patch("learning.views.review.expire_attempt", side_effect=complete_before_refresh):
            page = self.client.get(reverse("presentation", args=[p.pk])).content.decode()
        self.assertIn('data-state="assessed"', page)
        self.assertNotIn("data-play", page)
        a.refresh_from_db()
        self.assertEqual(a.state, "assessed")
        back = self.client.get(reverse("status", args=[p.pk])).json()["back_html"]
        self.assertIn('data-play="target"', back)
        self.assertIn('data-play="native"', back)

    def test_settings_default_and_saved_autoplay_preference(self):
        settings_page = self.client.get(reverse("settings")).content.decode()
        self.assertIn('id="id_autoplay_enabled" checked', settings_page)
        self.assertFalse(LearnerPreferences.objects.exists())
        response = self.client.post(reverse("settings"), {"language_pair": "English:Chinese"})  # unchecked box saves False
        self.assertEqual(response.status_code, 302)
        self.assertEqual(LearnerPreferences.objects.get(user=self.user).autoplay_enabled, False)
        self.assertNotIn('id="id_autoplay_enabled" checked', self.client.get(reverse("settings")).content.decode())
        card = self.prepared_card()
        self.publish(card.active_pair)
        p = self.present(card, "recognition")
        self.assertIn('data-autoplay="0"', self.client.get(reverse("presentation", args=[p.pk])).content.decode())
        LearnerPreferences.objects.get(user=self.user).delete()  # an account without a saved row defaults to on
        self.client.post(reverse("settings"), {"language_pair": "English:Chinese"})  # unchecked box saves False
        self.assertEqual(LearnerPreferences.objects.get(user=self.user).autoplay_enabled, False)
        LearnerPreferences.objects.all().delete()
        self.assertIn('data-autoplay="1"', self.client.get(reverse("presentation", args=[p.pk])).content.decode())
        self.client.post(reverse("settings"), {"autoplay_enabled": "on", "language_pair": "English:Chinese"})
        self.assertEqual(LearnerPreferences.objects.get(user=self.user).autoplay_enabled, True)
