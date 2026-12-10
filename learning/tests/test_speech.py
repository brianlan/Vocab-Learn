import json
import os
import shutil
import sqlite3
import tempfile
import io
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection, connections, transaction
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from learning import authoring, providers, review, revisions, speech, work
from learning.models import Attempt, Card, Deck, ExamplePair, Presentation, SpeechClip, WordSpeech
from learning.providers import StageError
from .test_learning import VOCAB, PAIR, audio_bytes, ready_card


def minimax_response(sound=b"clip-bytes"):
    return {"data": {"audio": sound.hex(), "status": 2},
            "extra_info": {"audio_format": "mp3", "audio_channel": 1, "audio_size": len(sound)},
            "base_resp": {"status_code": 0, "status_msg": "success"}}


class FakeSynthesizer:
    """In-memory SpeechSynthesizer port double for module tests."""

    def __init__(self, sound=b"word-audio"):
        self.sound = sound

    def prepare(self, language, deadline):
        class Spec:
            def metadata(inner):
                return {"voice": "fake-voice", "model": "fake-model"}
        return Spec()

    def synthesize(self, spec, text, deadline):
        return self.sound


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SpeechTests(TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        tts = self.folder/"tts"
        tts.mkdir()
        self.override = override_settings(TTS_DIR=tts)
        self.override.enable(); self.addCleanup(self.override.disable)
        self.environ = patch.dict(os.environ, {"SPEECH_API_KEY": "test-only"})
        self.environ.start(); self.addCleanup(self.environ.stop)
        self.user = get_user_model().objects.create_user("learner", password="test-password")
        self.other = get_user_model().objects.create_user("other", password="test-password")
        self.deck = Deck.objects.create(owner=self.user, name="Speech")
        self.output = io.StringIO()

    def card(self, **overrides):
        return authoring.save_card(self.deck, {**VOCAB, **overrides})

    def ready(self, card):
        job = card.generation_jobs.get(mode="initial")
        job.state = "processing"; job.started_at = timezone.now(); job.deadline = job.started_at+timedelta(seconds=300); job.save()
        work.save_pair(job.pk, job.claim, PAIR, {"model": "test"})
        card.refresh_from_db()
        return card

    def clip(self, card, side):
        return card.active_pair.speech_clips.get(side=side)

    def processing(self, side):
        """Move one not-done side into a processing execution with a fresh claim."""
        clip = SpeechClip.objects.filter(side=side, state__in=["queued", "failed"]).first()
        claim, now = uuid.uuid4(), timezone.now()
        SpeechClip.objects.filter(pk=clip.pk).update(state="processing", claim=claim,
            started_at=now, deadline=now+timedelta(seconds=settings.SPEECH_TIMEOUT_SECONDS))
        return clip.pk, claim

    def run_speech(self, side, request_side_effect):
        """Synthesize one side under a patched provider; record StageError failures as the worker does."""
        pk, claim = self.processing(side)
        with patch("learning.providers.request", side_effect=request_side_effect):
            try:
                speech.process("sentence", pk, claim)
            except StageError as failure:
                speech.fail("sentence", pk, claim, failure)
        return SpeechClip.objects.get(pk=pk)

    def rotate(self, card):
        """Run one automatic rotation to a done candidate pair for the card."""
        Presentation.objects.filter(user=self.user).update(invalidated=True)
        others = Card.objects.filter(deck__owner=self.user).exclude(pk=card.pk)
        others.update(deferred_until=timezone.now()+timedelta(days=30))  # keep random tier-2 selection on the card
        card.due = timezone.now()-timedelta(seconds=1); card.save(update_fields=["due"])
        p = review.next_question(self.user, self.deck)
        self.assertEqual(p.card_id, card.pk)
        a = review.submit(p, "speak", 2)
        review.commit_grade(a.pk, a.claim, "E", [], "Rotation fixture.")
        others.update(deferred_until=None)
        card.refresh_from_db()
        job = card.generation_jobs.filter(mode="rotation", state="queued").get()
        job.state = "processing"; job.started_at = timezone.now(); job.deadline = job.started_at+timedelta(seconds=300); job.save()
        candidate = {"target_sentence": f"The <focus>{card.word}</focus> of the plan improved the result.",
                     "native_sentence": f"计划的<focus>调整</focus>改善了结果。"}
        envelope = {"verdict": "accept", "issues": [], "pair": candidate}
        def chat(profile, rules, payload):
            return candidate if profile.task == "GENERATOR" else envelope
        with patch.dict(os.environ, {"GENERATOR_API_KEY": "test-only", "EXAMPLE_REVIEWER_API_KEY": "test-only"}), \
                patch("learning.providers.chat", side_effect=chat):
            work.process_generation(job.pk, job.claim)
        card.refresh_from_db()
        return card.generation_jobs.get(mode="rotation", state="done").result

    def absence(self, clip, **delta):
        """Backdate the reference-inactivity stamp, as if the grace had begun long ago."""
        SpeechClip.objects.filter(pk=clip.pk).update(unreferenced_at=timezone.now()-timedelta(**delta))

    # --- Pair-save enqueue coverage -----------------------------------------------------------

    def test_initial_correction_and_rotation_saves_queue_both_sides_once(self):
        card = self.ready(self.card())
        target, native = self.clip(card, "target"), self.clip(card, "native")
        self.assertEqual((target.language, native.language), ("English", "Chinese"))
        self.assertEqual(target.state, "queued")
        speech.enqueue_pair(card.active_pair)  # duplicate invocation coalesces
        self.assertEqual(card.active_pair.speech_clips.count(), 2)

        # Operator correction saves a replacement pair through the correction path.
        pair = work.save_corrected_pair(card.pk, card.source_version, card.active_pair_id, PAIR, {"model": "op"})
        self.assertEqual(pair.speech_clips.count(), 2)
        self.assertNotEqual(pair.speech_clips.get(side="target").pk, target.pk)

        # Automatic rotation saves a candidate pair with its own sides.
        self.rotate(card)
        self.assertEqual(ExamplePair.objects.count(), 3)
        self.assertEqual(SpeechClip.objects.count(), 6)

    def test_rejected_and_rolled_back_saves_leave_no_speech_tasks(self):
        card = self.card()
        job = card.generation_jobs.get(mode="initial")
        job.state = "processing"; job.started_at = timezone.now(); job.deadline = job.started_at+timedelta(seconds=300); job.save()
        # Rejected execution: a stale claim persists nothing.
        self.assertIsNone(work.save_pair(job.pk, uuid.uuid4(), PAIR, {}))
        self.assertEqual(SpeechClip.objects.count(), 0)
        # Rolled-back execution: a committed pair save is undone with its speech tasks.
        sid = transaction.savepoint()
        self.assertIsNotNone(work.save_pair(job.pk, job.claim, PAIR, {}))
        self.assertEqual(SpeechClip.objects.count(), 2)
        transaction.savepoint_rollback(sid)
        self.assertEqual(SpeechClip.objects.count(), 0)
        self.assertEqual(ExamplePair.objects.count(), 0)

    # --- Worker synthesis ---------------------------------------------------------------------

    def test_success_publishes_private_clip_with_secret_free_provenance(self):
        card = self.ready(self.card())
        target = self.run_speech("target", [minimax_response(b"target-audio")])
        self.assertEqual(target.state, "done")
        path = settings.TTS_DIR/target.file
        self.assertTrue(target.file.endswith(".mp3") and path.is_file())
        self.assertEqual(path.read_bytes(), b"target-audio")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(target.provenance["voice"], "English_CalmWoman")
        self.assertEqual(target.provenance["task"], "SPEECH")
        self.assertEqual(target.provenance["model"], "speech-2.8-turbo")
        self.assertNotIn("key", target.provenance)
        self.assertEqual(speech.available_sentence(card.active_pair.pk)["target"].pk, target.pk)
        self.assertNotIn("native", speech.available_sentence(card.active_pair.pk))

    def test_request_body_pins_voice_model_and_encoding(self):
        card = self.ready(self.card())
        bodies = []
        def record(request, **kwargs):
            bodies.append(kwargs["json"])
            return minimax_response()
        with patch.dict(os.environ, {"SPEECH_VOICE_MANDARIN": "Chinese (Mandarin)_Other"}):
            native = self.run_speech("native", record)
        body = bodies[0]
        self.assertEqual(body["model"], "speech-2.8-turbo")
        self.assertEqual(body["stream"], False)
        self.assertEqual(body["output_format"], "hex")
        self.assertEqual(body["language_boost"], "Chinese")
        self.assertEqual(body["voice_setting"], {"voice_id": "Chinese (Mandarin)_Other", "speed": 1, "vol": 1, "pitch": 0})
        self.assertEqual(body["audio_setting"], {"sample_rate": 32000, "bitrate": 64000, "format": "mp3", "channel": 1})
        self.assertEqual(body["text"], card.active_pair.native_sentence)
        self.assertEqual(native.provenance["language_boost"], "Chinese")

    def test_spanish_word_sends_target_language_to_provider(self):
        self.card(word="casa", target_language="Spanish")
        kind, row_id, claim, _ = speech.claim()
        self.assertEqual(kind, "word")
        with patch("learning.providers.request", return_value=minimax_response()) as request:
            speech.process(kind, row_id, claim)
        row = WordSpeech.objects.get(pk=row_id)
        body = request.call_args.kwargs["json"]
        self.assertEqual((body["text"], body["language_boost"]), ("casa", "Spanish"))
        self.assertEqual((row.state, row.provenance["language_boost"]), ("done", "Spanish"))

    def test_malformed_and_one_side_failures_stay_isolated(self):
        self.ready(self.card())
        # Malformed: not-completed status is rejected before any file is written.
        target = self.run_speech("target", [{"data": {"audio": b"x".hex(), "status": 1}}])
        self.assertEqual(target.state, "failed")
        self.assertFalse(target.file)
        # One-side failure keeps the successful sibling available.
        native = self.run_speech("native", [minimax_response(b"native-audio")])
        self.assertEqual(native.state, "done")
        # Provider transport failure stays retryable; configuration failures do not.
        blocked = self.run_speech("target", [StageError("SPEECH", "down", "provider")])
        self.assertEqual((blocked.error_category, blocked.retryable), ("provider", True))
        unkeyed = self.run_speech("target", [StageError("SPEECH", "no key", "configuration")])
        self.assertEqual((unkeyed.error_category, unkeyed.retryable), ("configuration", False))

    def test_expired_execution_budget_fails_before_dispatch(self):
        self.ready(self.card())
        pk, claim = self.processing("target")
        SpeechClip.objects.filter(pk=pk).update(deadline=timezone.now()-timedelta(seconds=1))
        called = []
        with patch("learning.providers.request", side_effect=lambda *a, **k: called.append(1)):
            with self.assertRaises(StageError) as ctx:
                speech.process("sentence", pk, claim)
        speech.fail("sentence", pk, claim, ctx.exception)
        clip = SpeechClip.objects.get(pk=pk)
        self.assertEqual((clip.state, clip.error_category), ("failed", "timeout"))
        self.assertFalse(called)

    def test_stale_publication_cannot_replace_a_newer_clip(self):
        self.ready(self.card())
        pk, claim = self.processing("target")
        # An explicit retry rotated the claim before the stale execution finished.
        SpeechClip.objects.filter(pk=pk).update(claim=uuid.uuid4())
        speech.publish("sentence", pk, claim, b"stale-audio")
        clip = SpeechClip.objects.get(pk=pk)
        self.assertEqual((clip.state, clip.file), ("processing", ""))
        self.assertFalse(list(settings.TTS_DIR.glob(f"{pk}.{claim.hex}.mp3")))

    def test_explicit_retry_applies_changed_profile(self):
        self.ready(self.card())
        failed = self.run_speech("target", [StageError("SPEECH", "rejected", "provider")])
        self.assertEqual(failed.execution, 1)
        call_command("queue_example_speech", self.user.username, stdout=self.output)
        self.assertIn("Queued 1 sides (missing 0, failed 1)", self.output.getvalue())
        retried = self.run_speech("target", [minimax_response(b"again")])
        self.assertEqual((retried.state, retried.execution), ("done", 2))
        self.assertEqual(retried.provenance["voice"], "English_CalmWoman")
        self.assertEqual(retried.provenance["language_boost"], "English")
        with patch.dict(os.environ, {"SPEECH_VOICE_MANDARIN": "Chinese (Mandarin)_Other"}):
            other = self.run_speech("native", [minimax_response()])
        self.assertEqual(other.provenance["voice"], "Chinese (Mandarin)_Other")

    def test_spoken_assessment_is_claimable_while_speech_is_stalled(self):
        self.ready(self.card())
        WordSpeech.objects.all().delete()  # the card queued word pronunciation too; this scenario claims a sentence
        speech.claim()  # a stalled speech execution occupies its dedicated slot
        p = review.next_question(self.user, self.deck)
        review.submit(p, "speak", 2)
        self.assertEqual(work.claim_work()[0], "assessment")
        self.assertEqual(SpeechClip.objects.filter(state="processing").count(), 1)

    # --- Stale-child and returning-save races --------------------------------------------------

    def test_publication_recheck_skips_unreferenced_word_and_drops_file(self):
        card = self.card()
        row = WordSpeech.objects.get()
        token, now = uuid.uuid4(), timezone.now()
        WordSpeech.objects.filter(pk=row.pk).update(state="processing", claim=token, started_at=now,
            deadline=now+timedelta(seconds=settings.SPEECH_TIMEOUT_SECONDS))
        Card.objects.filter(pk=card.pk).delete()
        speech.publish("word", row.pk, token, b"unreferenced")
        row = WordSpeech.objects.get(pk=row.pk)
        self.assertEqual((row.state, row.error), ("skipped", "The word is no longer referenced."))
        self.assertFalse((settings.TTS_DIR/f"word-{row.pk}.{token.hex}.mp3").exists())

    # --- Backfill command ---------------------------------------------------------------------

    def test_backfill_command_previews_queues_and_coalesces(self):
        done = self.ready(self.card())
        missing = self.ready(self.card(word="missing"))
        broken = self.ready(self.card(word="broken"))
        missing.active_pair.speech_clips.all().delete()
        SpeechClip.objects.filter(pk=self.clip(broken, "target").pk).update(
            state="failed", error="boom", error_category="provider", retryable=True)
        foreign_deck = Deck.objects.create(owner=self.other, name="Elsewhere")
        self.ready(authoring.save_card(foreign_deck, VOCAB))
        call_command("queue_example_speech", self.user.username, dry_run=True, stdout=self.output)
        self.assertIn("missing sides 2, failed sides 1", self.output.getvalue())
        self.assertEqual(SpeechClip.objects.filter(backfill=True).count(), 0)

        call_command("queue_example_speech", self.user.username, stdout=self.output)
        backfilled = SpeechClip.objects.filter(backfill=True)
        self.assertEqual(backfilled.count(), 2)  # both deleted sides of the missing pair
        self.assertEqual(backfilled.distinct().values_list("pair_id", flat=True).get(), missing.active_pair_id)
        self.assertEqual((self.clip(broken, "target").state, self.clip(broken, "target").execution), ("queued", 2))
        self.assertEqual(self.clip(done, "target").state, "queued")  # queued work untouched
        before = sorted(SpeechClip.objects.values_list("pk", flat=True))
        call_command("queue_example_speech", self.user.username, stdout=self.output)  # repeated run coalesces
        self.assertEqual(sorted(SpeechClip.objects.values_list("pk", flat=True)), before)

    # --- Retention and cleanup ----------------------------------------------------------------

    def test_cleanup_keeps_referenced_and_retires_abandoned_clips(self):
        active = self.ready(self.card())
        # An older pinned cue keeps its clips.
        p = review.next_question(self.user, self.deck)
        work.save_corrected_pair(active.pk, active.source_version, active.active_pair_id, PAIR, {"model": "op"})
        active.refresh_from_db()
        self.assertEqual(active.cue_pair_id, p.snapshot["pair_id"])
        pinned = SpeechClip.objects.get(pair_id=p.snapshot["pair_id"], side="target")
        # A superseded rotation candidate loses its reference; the grace starts, nothing retires yet.
        card = self.ready(self.card(word="rotation"))
        candidate = self.rotate(card)
        self.assertTrue(revisions.pair_referenced(candidate))
        Card.objects.filter(pk=card.pk).update(rotation_token=None)  # superseded before adoption
        self.assertFalse(revisions.pair_referenced(candidate))
        # An archived card keeps its clips; restore changes nothing.
        archived = self.ready(self.card(word="archived"))
        authoring.archive_card(archived, True)
        orphan = settings.TTS_DIR/"stray.mp3"; orphan.write_bytes(b"nobody")
        stale = orphan.stat().st_mtime-90000
        os.utime(orphan, (stale, stale))
        fresh_orphan = settings.TTS_DIR/"fresh.mp3"; fresh_orphan.write_bytes(b"soon")
        stale_partial = settings.TTS_DIR/"interrupted.mp3.part"; stale_partial.write_bytes(b"half")
        os.utime(stale_partial, (stale, stale))
        fresh_partial = settings.TTS_DIR/"active-writer.mp3.part"; fresh_partial.write_bytes(b"writing")

        speech.cleanup()  # first pass: the grace begins for the superseded candidate only

        self.assertTrue(SpeechClip.objects.filter(pair=active.active_pair, side="target").exists())
        self.assertTrue(SpeechClip.objects.filter(pk=pinned.pk).exists())
        self.assertTrue(SpeechClip.objects.filter(pair=archived.active_pair, side="native").exists())
        self.assertTrue(SpeechClip.objects.filter(pair=candidate).exists())
        self.assertEqual(SpeechClip.objects.filter(pair=candidate, unreferenced_at__isnull=False).count(), 2)
        self.assertFalse(orphan.exists())  # aged orphan files still go in the first pass
        self.assertTrue(fresh_orphan.exists())
        self.assertFalse(stale_partial.exists())  # interrupted writer partials are reclaimed too
        self.assertTrue(fresh_partial.exists())  # a live execution's partial is untouched

        SpeechClip.objects.filter(pair=candidate).update(unreferenced_at=timezone.now()-timedelta(hours=25))
        speech.cleanup()  # past the grace: the superseded candidate is retired

        self.assertFalse(SpeechClip.objects.filter(pair=candidate).exists())
        # Restore keeps archived-card clips usable.
        authoring.archive_card(archived, False)
        speech.cleanup()
        self.assertTrue(SpeechClip.objects.filter(pair=archived.active_pair, side="native").exists())

    def test_cleanup_respects_the_retention_boundary(self):
        card = self.ready(self.card())
        clip = self.run_speech("target", [minimax_response()])
        Card.objects.filter(pk=card.pk).update(active_pair=None)  # abandon the revision
        self.assertFalse(revisions.pair_referenced(card.active_pair))
        speech.cleanup()  # the grace starts now, whatever the clip's earlier history
        self.assertTrue(SpeechClip.objects.filter(pk=clip.pk).exists())
        self.assertTrue((settings.TTS_DIR/clip.file).exists())
        self.absence(clip, hours=23, minutes=59)
        speech.cleanup()  # still inside the 24-hour grace
        self.assertTrue(SpeechClip.objects.filter(pk=clip.pk).exists())
        self.assertTrue((settings.TTS_DIR/clip.file).exists())
        self.absence(clip, hours=24, seconds=1)
        speech.cleanup()  # past the grace
        self.assertFalse(SpeechClip.objects.filter(pk=clip.pk).exists())
        self.assertFalse((settings.TTS_DIR/clip.file).exists())

    def test_a_returning_reference_clears_the_inactivity_grace(self):
        card = self.ready(self.card())
        clip = self.run_speech("target", [minimax_response()])
        Card.objects.filter(pk=card.pk).update(active_pair=None)
        speech.cleanup()  # the reference is gone: the grace begins
        self.assertIsNotNone(SpeechClip.objects.get(pk=clip.pk).unreferenced_at)
        Card.objects.filter(pk=card.pk).update(active_pair=card.active_pair)  # the reference returns
        speech.cleanup()
        self.assertIsNone(SpeechClip.objects.get(pk=clip.pk).unreferenced_at)
        self.assertTrue((settings.TTS_DIR/clip.file).exists())

    # --- Publication eligibility guards -------------------------------------------------------

    def test_publication_rejects_sides_that_lost_eligibility_during_dispatch(self):
        card = self.ready(self.card())
        pk, claim = self.processing("target")
        SpeechClip.objects.filter(pk=pk).update(deadline=timezone.now()-timedelta(seconds=1))
        speech.publish("sentence", pk, claim, b"late-audio")  # the budget expired during synthesis
        clip = SpeechClip.objects.get(pk=pk)
        self.assertNotEqual(clip.state, "done")
        self.assertNotIn("target", speech.available_sentence(card.active_pair.pk))
        self.assertFalse((settings.TTS_DIR/f"{pk}.{claim.hex}.mp3").exists())

        lost = self.ready(self.card(word="lost"))
        pk, claim = self.processing("target")
        Card.objects.filter(pk=lost.pk).update(active_pair=None)  # the last reference disappears mid-call
        speech.publish("sentence", pk, claim, b"orphan-audio")
        clip = SpeechClip.objects.get(pk=pk)
        self.assertNotEqual(clip.state, "done")
        self.assertFalse(speech.available_sentence(lost.active_pair.pk))
        self.assertFalse((settings.TTS_DIR/f"{pk}.{claim.hex}.mp3").exists())

    def test_a_directory_sync_failure_fails_the_side_without_publishing(self):
        card = self.ready(self.card())
        original = os.fsync
        calls = []
        def flaky(fd):
            calls.append(fd)
            if len(calls) == 2:  # the file's own sync succeeds; the renamed directory entry fails
                raise OSError
            return original(fd)
        with patch("os.fsync", side_effect=flaky):
            target = self.run_speech("target", [minimax_response()])
        self.assertEqual(target.state, "failed")
        self.assertEqual(target.error_category, "worker")
        self.assertNotIn("target", speech.available_sentence(card.active_pair.pk))
        self.assertEqual(len(calls), 2)

    # --- Configuration defaults ---------------------------------------------------------------

    def test_empty_model_configuration_resolves_the_documented_default(self):
        self.ready(self.card())
        with patch.dict(os.environ, {"SPEECH_MODEL": ""}):
            self.assertEqual(providers.profile("SPEECH").model, "speech-2.8-turbo")
        with patch.dict(os.environ, {"SPEECH_MODEL": "speech-alt"}):
            self.assertEqual(providers.profile("SPEECH").model, "speech-alt")
        # A failed side retried under a changed model records the changed provenance.
        failed = self.run_speech("target", [StageError("SPEECH", "rejected", "provider")])
        self.assertEqual(failed.state, "failed")
        call_command("queue_example_speech", self.user.username, stdout=self.output)
        with patch.dict(os.environ, {"SPEECH_MODEL": "speech-alt"}):
            retried = self.run_speech("target", [minimax_response()])
        self.assertEqual(retried.state, "done")
        self.assertEqual(retried.provenance["model"], "speech-alt")


    # --- Word speech enqueue and backfill ------------------------------------------------------

    def test_word_speech_enqueued_atomically_on_create_import_and_word_edit(self):
        card = self.card()
        row = WordSpeech.objects.get()
        self.assertEqual((row.word, row.language, row.state), (VOCAB["word"], "English", "queued"))
        # A second card in another deck sharing the exact word and language coalesces onto one clip.
        other_deck = Deck.objects.create(owner=self.user, name="Second")
        authoring.create_card(other_deck, VOCAB)
        self.assertEqual(WordSpeech.objects.count(), 1)
        # Pin the clip as a retryable failure: native-language and explanation-only edits touch no
        # word clip, so an unintended enqueue would flip this row and fail the untouched assertion.
        WordSpeech.objects.update(state="failed", error_category="provider", retryable=True)
        authoring.save_card(self.deck, {**VOCAB, "native_language": "Spanish"}, card=Card.objects.get(pk=card.pk))
        authoring.save_card(self.deck, {**VOCAB, "native_language": "Spanish",
                                        "explanation": "/ˌmɪsʌndərˈstændɪŋ/: An edited intended meaning."},
                            card=Card.objects.get(pk=card.pk))
        row = WordSpeech.objects.get()
        self.assertEqual((row.state, row.execution), ("failed", 1))
        # Changing the word or the target language queues each changed clip as a distinct row.
        authoring.save_card(self.deck, {**VOCAB, "word": "renamed"}, card=Card.objects.get(pk=card.pk))
        authoring.save_card(self.deck, {**VOCAB, "word": "renamed", "target_language": "Spanish"},
                            card=Card.objects.get(pk=card.pk))
        self.assertEqual(sorted(WordSpeech.objects.values_list("word", "language")),
                         [("misunderstanding", "English"), ("renamed", "English"), ("renamed", "Spanish")])
        # CSV import queues one task per distinct word.
        authoring.import_csv(self.deck, ("word,explanation,target_language,native_language\n"
            "imported,/ɪmˈpɔːrtɪd/: Brought in from abroad.,English,Chinese\n"
            "imported,/ɪmˈpɔːrtɪd/: Brought in from abroad.,English,Chinese\n").encode())
        self.assertEqual(WordSpeech.objects.filter(word="imported").count(), 1)
        # A rejected or rolled-back save leaves no task behind.
        sid = transaction.savepoint()
        authoring.create_card(self.deck, {**VOCAB, "word": "rollback"})
        self.assertEqual(WordSpeech.objects.filter(word="rollback").count(), 1)
        transaction.savepoint_rollback(sid)
        self.assertEqual(WordSpeech.objects.filter(word="rollback").count(), 0)

    def test_word_speech_priority_promotion_and_skipped_revival(self):
        speech.enqueue_word(VOCAB["word"], "English", backfill=True)
        self.assertTrue(WordSpeech.objects.get().backfill)
        speech.enqueue_word(VOCAB["word"], "English")  # a live card request promotes the queued backfill
        self.assertFalse(WordSpeech.objects.get().backfill)
        # A skipped row revives with a rotated claim, a bumped execution and a fresh request time.
        WordSpeech.objects.update(state="skipped", claim=uuid.uuid4(), execution=3,
            error="The word is no longer referenced.", requested_at=timezone.now()-timedelta(days=2))
        claim = WordSpeech.objects.get().claim
        self.assertTrue(speech.enqueue_word(VOCAB["word"], "English"))  # an actual transition
        row = WordSpeech.objects.get()
        self.assertEqual((row.state, row.execution), ("queued", 4))
        self.assertNotEqual(row.claim, claim)
        self.assertGreater(row.requested_at, timezone.now()-timedelta(minutes=1))  # no stale queue jump
        # A retryable failure revives on a card save; a configuration failure does not.
        WordSpeech.objects.update(state="failed", error_category="provider", retryable=True)
        speech.enqueue_word(VOCAB["word"], "English")
        self.assertEqual(WordSpeech.objects.get().state, "queued")
        WordSpeech.objects.update(state="failed", error_category="configuration", retryable=False)
        speech.enqueue_word(VOCAB["word"], "English")
        self.assertEqual(WordSpeech.objects.get().state, "failed")
        # The explicit operator backfill requeues even the configuration failure, as backfill.
        # If that retried execution then expires, the timeout is retryable and a new card save
        # revives it as foreground (while ordinary saves still never revive the original config failure).
        self.assertTrue(speech.enqueue_word(VOCAB["word"], "English", backfill=True))
        row = WordSpeech.objects.get()
        self.assertEqual((row.state, row.backfill, row.retryable), ("queued", True, True))
        kind, pk, _, _ = speech.claim()
        self.assertEqual((kind, pk), ("word", row.pk))
        WordSpeech.objects.filter(pk=row.pk).update(deadline=timezone.now()-timedelta(seconds=1))
        speech.expire()
        row = WordSpeech.objects.get()
        self.assertEqual((row.state, row.error_category, row.retryable), ("failed", "timeout", True))
        self.assertTrue(speech.enqueue_word(VOCAB["word"], "English"))
        row = WordSpeech.objects.get()
        self.assertEqual((row.state, row.backfill), ("queued", False))
        # Finished and in-flight work coalesces without reporting a transition.
        WordSpeech.objects.update(state="done")
        self.assertFalse(speech.enqueue_word(VOCAB["word"], "English", backfill=True))
        self.assertEqual(WordSpeech.objects.get().state, "done")

    def test_queue_word_speech_command_dry_run_and_idempotency(self):
        done = self.ready(self.card())
        missing = self.ready(self.card(word="missing word"))
        broken = self.ready(self.card(word="broken word"))
        skipped = self.ready(self.card(word="skipped word"))
        blocked = self.ready(self.card(word="blocked word"))
        WordSpeech.objects.exclude(word__in=["misunderstanding", "broken word", "skipped word", "blocked word"]).delete()
        WordSpeech.objects.filter(word="misunderstanding").update(state="done", file="done.mp3")
        WordSpeech.objects.filter(word="broken word").update(
            state="failed", error="boom", error_category="provider", retryable=True)
        WordSpeech.objects.filter(word="skipped word").update(
            state="skipped", error="The word is no longer referenced.")
        WordSpeech.objects.filter(word="blocked word").update(
            state="failed", error="no key", error_category="configuration", retryable=False)
        # A second card sharing the missing word deduplicates onto one queued clip.
        authoring.create_card(self.deck, {**VOCAB, "word": "missing word",
            "explanation": "/ˈmɪsɪŋ/: Unable to be found. [synonyms: lost]"})
        WordSpeech.objects.filter(word="missing word").delete()
        foreign_deck = Deck.objects.create(owner=self.other, name="Elsewhere")
        self.ready(authoring.save_card(foreign_deck, VOCAB))
        self.assertEqual(WordSpeech.objects.filter(word="misunderstanding").count(), 1)  # cross-deck dedup
        call_command("queue_word_speech", self.user.username, dry_run=True, stdout=self.output)
        self.assertIn("missing words 1", self.output.getvalue())
        self.assertIn("failed words 3", self.output.getvalue())
        self.assertIn("already completed 1", self.output.getvalue())
        self.assertEqual(WordSpeech.objects.filter(backfill=True).count(), 0)  # the preview wrote nothing

        call_command("queue_word_speech", self.user.username, stdout=self.output)
        self.assertIn("Queued 4 words (missing 1, failed 3)", self.output.getvalue())
        self.assertEqual(WordSpeech.objects.get(word="missing word").backfill, True)
        for word in ("broken word", "skipped word", "blocked word"):
            row = WordSpeech.objects.get(word=word)
            self.assertEqual((row.state, row.execution, row.backfill), ("queued", 2, True))
        self.assertEqual(WordSpeech.objects.get(word="misunderstanding").state, "done")  # finished work untouched
        before = sorted(WordSpeech.objects.values_list("pk", "execution"))
        call_command("queue_word_speech", self.user.username, stdout=self.output)  # repeated run coalesces
        self.assertIn("Queued 0 words", self.output.getvalue())
        self.assertEqual(sorted(WordSpeech.objects.values_list("pk", "execution")), before)

        # An operator retry requeues as backfill: newer live work claims first despite the older save.
        authoring.create_card(self.deck, {**VOCAB, "word": "fresh word",
            "explanation": "/freʃ/: Recently made. [synonyms: new]"})
        SpeechClip.objects.all().delete()  # the fixture pairs queued sentence sides; this check claims words
        first, second = speech.claim(), speech.claim()
        self.assertEqual(WordSpeech.objects.get(pk=first[1]).word, "fresh word")
        self.assertFalse(WordSpeech.objects.get(pk=first[1]).backfill)
        self.assertTrue(WordSpeech.objects.get(pk=second[1]).backfill)  # the retried failure queues behind it

    def test_shared_speech_slot_and_union_cleanup(self):
        card = self.ready(self.card())
        backfill_card, _ = authoring.create_card(self.deck, {**VOCAB, "word": "backfill word",
            "explanation": "/ˈbækfɪl/: Filling a gap later. [synonyms: backlog]"})
        speech.enqueue_word("backlog word", "English", backfill=True)  # queued backfill, referenced by no card yet
        # One dedicated slot serves both tables: foreground work first in requested order, backfill last.
        receipts = [speech.claim() for _ in range(4)]
        self.assertEqual([kind for kind, *_ in receipts], ["word", "sentence", "sentence", "word"])
        backlog = speech.claim()
        self.assertEqual(backlog[0], "word")
        self.assertTrue(WordSpeech.objects.filter(state="processing", backfill=True).exists())
        self.assertIsNone(speech.claim())

        # The word clip publishes under the word file namespace through the injected port.
        kind, row_id, token, _ = receipts[3]
        row = WordSpeech.objects.get(pk=row_id)
        self.assertEqual(row.word, "backfill word")
        speech.process(kind, row_id, token, synthesizer=FakeSynthesizer())
        row = WordSpeech.objects.get(pk=row_id)
        self.assertEqual(row.state, "done")
        self.assertEqual(row.provenance["voice"], "fake-voice")
        published = settings.TTS_DIR/row.file
        self.assertEqual(published.read_bytes(), b"word-audio")
        self.assertEqual(published.stat().st_mode & 0o777, 0o600)
        self.assertEqual(speech.available_word("backfill word", "English").pk, row.pk)

        # Archived cards keep their word clip.
        authoring.archive_card(card, True)
        speech.cleanup()
        self.assertIsNone(WordSpeech.objects.get(word=VOCAB["word"]).unreferenced_at)

        # Age a live sentence file and a live word file together: the word's only reference sits in
        # an archived deck, the sentence stays referenced, and the union sweep keeps both live
        # files while dropping the stray that no row names.
        archived_deck = Deck.objects.create(owner=self.user, name="Archived")
        authoring.create_card(archived_deck, {**VOCAB, "word": "backfill word",
            "explanation": "/ˈbækfɪl/: Filling a gap later. [synonyms: backlog]"})
        Deck.objects.filter(pk=archived_deck.pk).update(archived=True)
        Card.objects.filter(pk=backfill_card.pk).delete()  # sole remaining reference sits in archived_deck
        kind, side_id, side_token, _ = receipts[1]
        speech.process(kind, side_id, side_token, synthesizer=FakeSynthesizer(sound=b"side-audio"))
        sentence = SpeechClip.objects.get(pk=side_id)
        sentence_file = settings.TTS_DIR/sentence.file
        word_file = settings.TTS_DIR/WordSpeech.objects.get(word="backfill word").file
        os.utime(sentence_file, (time.time()-90000,)*2)
        os.utime(word_file, (time.time()-90000,)*2)
        stray = settings.TTS_DIR/"stray.mp3"; stray.write_bytes(b"nobody")
        os.utime(stray, (time.time()-90000,)*2)
        speech.cleanup()
        self.assertIsNone(WordSpeech.objects.get(word="backfill word").unreferenced_at)
        self.assertEqual(sentence_file.read_bytes(), b"side-audio")
        self.assertTrue(word_file.exists())
        self.assertFalse(stray.exists())

        # Deleting every matching card starts the grace; a returning reference resets it.
        Card.objects.all().delete()
        speech.cleanup()  # the grace begins, nothing retires yet; the cascaded clip's file ages as an orphan
        self.assertIsNotNone(WordSpeech.objects.get(word="backfill word").unreferenced_at)
        authoring.create_card(self.deck, {**VOCAB, "word": "backfill word"})
        speech.cleanup()
        self.assertIsNone(WordSpeech.objects.get(word="backfill word").unreferenced_at)
        # Past the grace, the row and its file are retired and the orphaned sentence file is swept.
        Card.objects.all().delete()
        WordSpeech.objects.exclude(word="backfill word").delete()
        WordSpeech.objects.filter(word="backfill word").update(
            unreferenced_at=timezone.now()-timedelta(hours=25))
        speech.cleanup()
        self.assertFalse(WordSpeech.objects.exists())
        self.assertFalse(word_file.exists())
        self.assertFalse(sentence_file.exists())

    def test_word_cleanup_reads_references_once(self):
        for index in range(25):
            speech.enqueue_word(f"bulk word {index}", "English")
        with CaptureQueriesContext(connection) as context:
            speech.cleanup()
        selects = [q for q in context.captured_queries if q["sql"].startswith("SELECT")]
        self.assertEqual(len(selects), 3)  # both clip loads plus one referenced-tuple read
        card_reads = [q for q in selects if "learning_card" in q["sql"]]
        self.assertEqual(len(card_reads), 1)  # the word sweep issues no per-clip Card scan
        self.assertEqual(WordSpeech.objects.filter(unreferenced_at__isnull=False).count(), 25)  # grace begins


from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from django.test import TransactionTestCase
from learning.models import ExamplePair
from learning.worker import run_worker


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SpeechWorkerTests(TransactionTestCase):
    """The supervisor owns the speech spawn path: one dedicated slot, both sides through a fake MiniMax."""

    def test_worker_synthesizes_both_sides_through_a_fake_provider(self):
        stop = threading.Event()
        requests = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(inner):
                requests.append(json.loads(inner.rfile.read(int(inner.headers["Content-Length"]))))
                inner.send_response(200); inner.send_header("Content-Type", "application/json"); inner.end_headers()
                time.sleep(0.3)
                inner.wfile.write(json.dumps(minimax_response(b"worker-clip")).encode())
            def log_message(inner, *args): pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler); server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        self.addCleanup(stop.set)
        self.addCleanup(server.shutdown)
        user = get_user_model().objects.create_user("speech-worker")
        deck = Deck.objects.create(owner=user, name="Spoken")
        card = authoring.save_card(deck, VOCAB)
        job = card.generation_jobs.get(mode="initial")
        job.state = "processing"; job.started_at = timezone.now(); job.deadline = job.started_at+timedelta(seconds=300); job.save()
        work.save_pair(job.pk, job.claim, PAIR, {"model": "test"})
        card.refresh_from_db()
        try:
            with patch.dict(os.environ, {"SPEECH_ENDPOINT": f"http://127.0.0.1:{server.server_port}/t2a_v2",
                                         "SPEECH_API_KEY": "test-only", "ALLOW_INSECURE_PROVIDER_HTTP": "1"}), \
                    override_settings(TTS_DIR=Path(folder)):
                run_worker(once=True, concurrency=1)
        finally:
            connections.close_all()
        clips = list(card.active_pair.speech_clips.order_by("side"))
        self.assertEqual([c.state for c in clips], ["done", "done"])
        for clip in clips:
            self.assertEqual((Path(folder)/clip.file).read_bytes(), b"worker-clip")
            self.assertEqual(clip.provenance["task"], "SPEECH")
            self.assertEqual(clip.provenance["language_boost"], clip.language)
        # The card's own word pronunciation runs through the same dedicated slot and fake provider.
        word = WordSpeech.objects.get(word=VOCAB["word"])
        self.assertEqual(word.state, "done")
        self.assertEqual((Path(folder)/word.file).read_bytes(), b"worker-clip")
        self.assertEqual(word.provenance["task"], "SPEECH")
        self.assertEqual(word.provenance["language_boost"], "English")
        self.assertEqual(len(requests), 3)
        self.assertEqual([body["text"] for body in requests if body["text"] == VOCAB["word"]], [VOCAB["word"]])
        self.assertEqual({body["text"]: body["language_boost"] for body in requests}, {
            VOCAB["word"]: "English",
            card.active_pair.target_sentence: "English",
            card.active_pair.native_sentence: "Chinese",
        })
        self.assertEqual({body["voice_setting"]["voice_id"] for body in requests},
                         {"English_CalmWoman", "Chinese (Mandarin)_Warm_Bestie"})

    def prepared_card(self, username):
        user = get_user_model().objects.create_user(username)
        deck = Deck.objects.create(owner=user, name="Prepared")
        card = authoring.save_card(deck, VOCAB)
        job = card.generation_jobs.get(mode="initial")
        job.state = "processing"; job.started_at = timezone.now(); job.deadline = job.started_at+timedelta(seconds=300); job.save()
        work.save_pair(job.pk, job.claim, PAIR, {"model": "test"})
        card.refresh_from_db()
        WordSpeech.objects.all().delete()  # the fixture card queued word pronunciation too; these scenarios race sentence sides
        return user, deck, card

    def test_competing_connections_produce_one_owner_per_queued_side(self):
        # One queued side: both connections can select it, exactly one conditional claim wins.
        _, _, card = self.prepared_card("racer")
        card.active_pair.speech_clips.exclude(side="target").delete()
        barrier = threading.Barrier(2)
        def claim(_):
            try:
                barrier.wait()
                return speech.claim()
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            receipts = list(pool.map(claim, range(2)))
        winners = [receipt for receipt in receipts if receipt]
        self.assertEqual(len(winners), 1)
        row = SpeechClip.objects.get(side="target")
        self.assertEqual((row.state, row.claim), ("processing", winners[0][2]))
        # With several queued sides, concurrent claims never share a row or a token.
        _, _, second_card = self.prepared_card("racer-two")
        with ThreadPoolExecutor(max_workers=2) as pool:
            receipts = list(pool.map(claim, range(2)))
        winners = [receipt for receipt in receipts if receipt]
        self.assertEqual(len({receipt[1] for receipt in winners}), len(winners))
        self.assertEqual(second_card.active_pair.speech_clips.filter(state="processing").count(), len(winners))
        for _, _, claim, _ in winners:
            self.assertTrue(SpeechClip.objects.filter(claim=claim, state="processing").exists())

    def test_a_writer_lock_wait_across_the_deadline_never_records_done(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        _, _, card = self.prepared_card("locker")
        row = card.active_pair.speech_clips.get(side="target")
        claim, started = uuid.uuid4(), timezone.now()
        SpeechClip.objects.filter(pk=row.pk).update(state="processing", claim=claim,
            started_at=started, deadline=started+timedelta(seconds=2))
        holder = sqlite3.connect(str(connections["default"].settings_dict["NAME"]), timeout=10)
        holder.execute("BEGIN IMMEDIATE")  # the main thread holds the writer lock
        outcome = []
        def publish():
            try:
                connections.close_all()  # this thread gets its own connection
                with override_settings(TTS_DIR=folder):
                    speech.publish("sentence", row.pk, claim, b"waited-too-long")
                outcome.append("finalized")
            finally:
                connections.close_all()
        publisher = threading.Thread(target=publish)
        publisher.start()
        time.sleep(2.5)  # released only after the budget expired while finalization waits
        holder.commit(); holder.close()
        publisher.join(timeout=10)
        connections.close_all()
        self.assertEqual(outcome, ["finalized"])
        row = SpeechClip.objects.get(pk=row.pk)
        self.assertNotEqual(row.state, "done")
        self.assertFalse(row.file)
        self.assertIsNone(row.completed_at)
        self.assertFalse(speech.available_sentence(card.active_pair.pk))
        self.assertFalse((folder/f"{row.pk}.{claim.hex}.mp3").exists())

    def test_word_speech_synthesizer_port_and_lock_wait_deadline_guard(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        user = get_user_model().objects.create_user("word-port")
        deck = Deck.objects.create(owner=user, name="Words")
        card = authoring.save_card(deck, VOCAB)
        row = WordSpeech.objects.get()
        class FakeSpec:
            def metadata(self):
                return {"voice": "fake-voice", "model": "fake-model"}
        class Fake:
            def __init__(self, failure=None):
                self.failure = failure
                self.dispatched = 0
                self.committed = None
            def prepare(self, language, deadline):
                return FakeSpec()
            def synthesize(self, spec, text, deadline):
                self.dispatched += 1
                # The dispatch provenance must already be committed before any synthesis I/O.
                self.committed = WordSpeech.objects.get(pk=row.pk).provenance["voice"]
                if self.failure:
                    raise self.failure
                return b"word-audio"
        def claimed_word(seconds=settings.SPEECH_TIMEOUT_SECONDS):
            token, now = uuid.uuid4(), timezone.now()
            WordSpeech.objects.filter(pk=row.pk).update(state="processing", claim=token, started_at=now,
                deadline=now+timedelta(seconds=seconds), file="", completed_at=None)
            return token
        with override_settings(TTS_DIR=folder):
            # An unreferenced word skips before any dispatch.
            token = claimed_word()
            Card.objects.filter(pk=card.pk).delete()
            synthesizer = Fake()
            speech.process("word", row.pk, token, synthesizer=synthesizer)
            self.assertEqual((WordSpeech.objects.get(pk=row.pk).state, synthesizer.dispatched), ("skipped", 0))
            # A returning card revives the skipped row; provenance is committed before the dispatch.
            authoring.create_card(deck, VOCAB)
            row = WordSpeech.objects.get()
            self.assertEqual(row.state, "queued")
            token = claimed_word()
            synthesizer = Fake()
            speech.process("word", row.pk, token, synthesizer=synthesizer)
            row = WordSpeech.objects.get(pk=row.pk)
            self.assertEqual((row.state, row.provenance["voice"], synthesizer.committed, synthesizer.dispatched),
                             ("done", "fake-voice", "fake-voice", 1))
            published = folder/f"word-{row.pk}.{token.hex}.mp3"
            self.assertEqual(published.read_bytes(), b"word-audio")
            self.assertEqual(published.stat().st_mode & 0o777, 0o600)
            self.assertEqual(speech.available_word(VOCAB["word"], "English").pk, row.pk)
            # StageError categorization through the port: transport failures retry, configuration does not.
            token = claimed_word()
            with self.assertRaises(StageError):
                speech.process("word", row.pk, token, synthesizer=Fake(failure=StageError("SPEECH", "down", "provider")))
            speech.fail("word", row.pk, token, StageError("SPEECH", "down", "provider"))
            self.assertEqual((WordSpeech.objects.get(pk=row.pk).error_category,
                              WordSpeech.objects.get(pk=row.pk).retryable), ("provider", True))
            token = claimed_word()
            speech.fail("word", row.pk, token, StageError("SPEECH", "no voice", "configuration"))
            self.assertEqual((WordSpeech.objects.get(pk=row.pk).error_category,
                              WordSpeech.objects.get(pk=row.pk).retryable), ("configuration", False))
        # A writer-lock wait across the deadline never records Done and leaves no artifact.
        token = claimed_word(seconds=2)
        holder = sqlite3.connect(str(connections["default"].settings_dict["NAME"]), timeout=10)
        holder.execute("BEGIN IMMEDIATE")  # the main thread holds the writer lock
        outcome = []
        def publish():
            try:
                connections.close_all()  # this thread gets its own connection
                with override_settings(TTS_DIR=folder):
                    speech.publish("word", row.pk, token, b"waited-too-long")
                outcome.append("finalized")
            finally:
                connections.close_all()
        publisher = threading.Thread(target=publish)
        publisher.start()
        time.sleep(2.5)  # released only after the budget expired while finalization waits
        holder.commit(); holder.close()
        publisher.join(timeout=10)
        connections.close_all()
        self.assertEqual(outcome, ["finalized"])
        row = WordSpeech.objects.get(pk=row.pk)
        self.assertNotEqual(row.state, "done")
        self.assertFalse(row.file)
        self.assertIsNone(row.completed_at)
        self.assertFalse((folder/f"word-{row.pk}.{token.hex}.mp3").exists())

    def test_speech_storage_faults_never_stop_the_supervisor(self):
        folder = Path(tempfile.mkdtemp())
        tts = folder/"tts"; tts.mkdir()
        stray = tts/"stray.mp3"; stray.write_bytes(b"orphan")
        old = time.time()-90000
        os.utime(stray, (old, old))
        tts.chmod(0o500)  # cleanup cannot reclaim inside this directory
        self.addCleanup(shutil.rmtree, folder, True)
        self.addCleanup(tts.chmod, 0o700)
        _, _, card = self.prepared_card("fault-user")
        # No configured key: the child fails fast at configuration; the supervisor must survive
        # the maintenance PermissionError, record the failure, and finish its loop.
        with patch.dict(os.environ, {"SPEECH_API_KEY": "", "MINIMAX_API_KEY": ""}), \
                override_settings(TTS_DIR=tts):
            run_worker(once=True, concurrency=1)
        connections.close_all()
        clip = card.active_pair.speech_clips.get(side="target")
        self.assertEqual((clip.state, clip.error_category), ("failed", "configuration"))
        self.assertTrue(stray.exists())  # the sweep could not run, but the supervisor is alive

    def test_a_stalled_speech_child_leaves_assessment_capacity_healthy(self):
        stop = threading.Event(); stalled = threading.Event(); requests = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(inner):
                body = json.loads(inner.rfile.read(int(inner.headers["Content-Length"])))
                spoken = "voice_setting" in body
                requests.append("speech" if spoken else "assessment")
                inner.send_response(200); inner.send_header("Content-Type", "application/json"); inner.end_headers()
                if spoken:
                    stalled.set()  # the speech request is now genuinely held open mid-child
                    try:
                        while not stop.wait(0.04):  # hold the synthesis request open mid-child
                            inner.wfile.write(b" "); inner.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    inner.wfile.write(json.dumps(minimax_response(b"released-clip")).encode())
                else:
                    inner.wfile.write(json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(
                        {"units": [{"id": 1, "outcome": "complete", "reason": "Complete fixture"}]})}}]}).encode())
            def log_message(inner, *args): pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler); server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        folder = Path(tempfile.mkdtemp())
        audio = folder/"audio"; audio.mkdir()
        self.addCleanup(shutil.rmtree, folder, True)
        self.addCleanup(stop.set)
        self.addCleanup(server.shutdown)
        _, _, card = self.prepared_card("stall-user")
        spoken_deck = Deck.objects.create(owner=card.deck.owner, name="Healthy")
        ready_card(spoken_deck)
        WordSpeech.objects.all().delete()  # keep this scenario about the sentence child; the fixtures queued words too
        env = patch.dict(os.environ, {"SPEECH_ENDPOINT": f"http://127.0.0.1:{server.server_port}/t2a_v2",
            "SPEECH_API_KEY": "test-only", "ALLOW_INSECURE_PROVIDER_HTTP": "1",
            "AUDIO_ASSESS_ENDPOINT": f"http://127.0.0.1:{server.server_port}/judge",
            "AUDIO_ASSESS_API_KEY": "test-only", "AUDIO_ASSESS_API_MODE": "chat_completions"})
        # The supervisor must stay in the main thread (signal handlers), so a watcher queues the
        # healthy assessment only after the speech child is provably stalled, then releases it.
        observed = []
        def watch():
            try:
                if not stalled.wait(30):
                    return
                connections.close_all()
                # Submit the assessment while the speech child already occupies its slot: if
                # speech were counted against the normal slots, this submission could never run.
                p = review.next_question(card.deck.owner, spoken_deck)
                a = review.submit(p, "speak", 1, "missing")
                a.audio_name = "stall.audio"
                (audio/a.audio_name).write_bytes(audio_bytes())
                a.save()
                limit = time.monotonic()+40
                while time.monotonic() < limit:
                    connections.close_all()
                    attempt = Attempt.objects.get(pk=a.pk)
                    clip = SpeechClip.objects.get(pair=card.active_pair, side="target")
                    if attempt.state == "assessed" and clip.state == "processing":
                        observed.append((attempt.state, clip.state))
                        return
                    time.sleep(0.1)
            finally:
                stop.set()
                connections.close_all()
        watcher = threading.Thread(target=watch, daemon=True)
        with env, override_settings(TTS_DIR=folder, AUDIO_DIR=audio):
            watcher.start()
            run_worker(once=True, concurrency=1)
        watcher.join(timeout=5)
        connections.close_all()
        self.assertEqual(observed, [("assessed", "processing")])  # assessment completed around the stalled child
        self.assertIn("assessment", requests)
        clip = SpeechClip.objects.get(pair=card.active_pair, side="target")
        self.assertEqual(clip.state, "done")  # the released side then published normally
        self.assertEqual((folder/clip.file).read_bytes(), b"released-clip")
        self.assertIn("speech", requests)

    def test_stale_failure_cannot_replace_requeued_execution_across_writer_lock(self):
        user = get_user_model().objects.create_user("fail-racer")
        deck = Deck.objects.create(owner=user, name="Race")
        authoring.save_card(deck, VOCAB)
        row = WordSpeech.objects.get()
        stale_claim = uuid.uuid4()
        now = timezone.now()
        WordSpeech.objects.filter(pk=row.pk).update(state="processing", claim=stale_claim,
            started_at=now-timedelta(seconds=30), deadline=now-timedelta(seconds=1))
        requeued = threading.Event()
        errors = []
        def stale_fail():
            try:
                connections.close_all()
                requeued.wait(timeout=5)
                speech.fail("word", row.pk, stale_claim, StageError("SPEECH", "stale", "content"))
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()
        worker = threading.Thread(target=stale_fail)
        worker.start()
        with transaction.atomic():
            speech.expire()
            speech.enqueue_word(VOCAB["word"], "English", backfill=True)
            requeued.set()
            time.sleep(0.2)  # let the stale child read the prior snapshot and block on the writer lock
        worker.join(timeout=10)
        connections.close_all()
        self.assertEqual(errors, [])
        refreshed = WordSpeech.objects.get(pk=row.pk)
        self.assertEqual((refreshed.state, refreshed.execution), ("queued", 2))
        self.assertNotEqual(refreshed.claim, stale_claim)

    def test_returning_save_leaves_queued_execution_across_word_skip_check(self):
        user = get_user_model().objects.create_user("skip-racer")
        deck = Deck.objects.create(owner=user, name="Race")
        card = authoring.save_card(deck, VOCAB)
        row = WordSpeech.objects.get()
        token, now = uuid.uuid4(), timezone.now()
        WordSpeech.objects.filter(pk=row.pk).update(state="processing", claim=token, started_at=now,
            deadline=now+timedelta(seconds=settings.SPEECH_TIMEOUT_SECONDS))
        Card.objects.filter(pk=card.pk).delete()

        read_done = threading.Event()
        proceed = threading.Event()
        saver_started = threading.Event()
        orig_referenced = speech.referenced
        def paused_referenced(kind, candidate):
            result = orig_referenced(kind, candidate)
            if kind == "word" and not result:
                read_done.set()
                proceed.wait(timeout=5)
            return result

        errors = []
        def run_process():
            try:
                connections.close_all()
                speech.process("word", row.pk, token, synthesizer=FakeSynthesizer())
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        def run_returning_save():
            try:
                connections.close_all()
                saver_started.set()
                authoring.create_card(deck, VOCAB)
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        with patch.object(speech, "referenced", side_effect=paused_referenced):
            child = threading.Thread(target=run_process)
            child.start()
            self.assertTrue(read_done.wait(timeout=5))
            saver = threading.Thread(target=run_returning_save)
            saver.start()
            self.assertTrue(saver_started.wait(timeout=5))
            time.sleep(0.2)  # let the returning save either enter (R1) or block on the writer lock (HEAD)
            proceed.set()
            child.join(timeout=10)
            saver.join(timeout=10)
        connections.close_all()
        self.assertEqual(errors, [])
        refreshed = WordSpeech.objects.get(pk=row.pk)
        self.assertEqual(refreshed.state, "queued")
        self.assertEqual(Card.objects.filter(deck=deck, word=VOCAB["word"]).count(), 1)
