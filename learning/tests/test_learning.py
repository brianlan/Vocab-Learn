import io
import json
import os
import random
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
import wave
from itertools import count, product
from html.parser import HTMLParser  # kept: transcript/bootstrap escaping probes below still parse HTML
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from django.conf import settings
from django.core.management import call_command, CommandError
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, LiveServerTestCase, override_settings, Client, RequestFactory
from django.db import OperationalError, connection
from django.urls import reverse
from django.utils import timezone
from learning import authoring, providers, review, views, work
from learning.models import Deck, Card, Presentation, Attempt, ExamplePair, GenerationJob, ScoredReview, LearnerPreferences
from learning.providers import StageError, PROMPT_VERSIONS
from learning.rendering import render, recall_budget

VOCAB = {"word": "misunderstanding", "explanation": "/ˌmɪsʌndərˈstændɪŋ/: A problem caused by people understanding each other incorrectly. [synonyms: miscommunication]",
         "target_language": "English", "native_language": "Chinese"}
PAIR = {"target_sentence": "A small misunderstanding stopped the conversation.", "target_highlight": "misunderstanding",
        "target_highlight_start": 8, "native_sentence": "一个小小的误会打断了谈话。", "native_highlight": "误会",
        "native_highlight_start": 5}

_fixture_words = count(1)


def ready_card(deck, **overrides):
    """Synchronous Ready Vocabulary fixture; a unique word avoids duplicate rejection."""
    fields = {**VOCAB, "word": overrides.pop("word", f"fixture word {next(_fixture_words)}"), **overrides}
    card = authoring.save_card(deck, "vocabulary", fields)
    job = card.generation_jobs.get(mode="initial")
    job.state = "processing"; job.started_at = timezone.now(); job.deadline = job.started_at + timedelta(seconds=300); job.save()
    work.save_pair(job.pk, job.claim, PAIR, {"model": "test"})
    card.refresh_from_db()
    return card


def audio_bytes():
    b = io.BytesIO()
    with wave.open(b, "wb") as wav:
        wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000); wav.writeframes(b"\0\0"*4000)
    return b.getvalue()


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class LearningTests(TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.override = override_settings(AUDIO_DIR=Path(self.folder.name))
        self.override.enable(); self.addCleanup(self.override.disable)
        self.environ = patch.dict(os.environ, {"AUDIO_ASSESS_API_KEY": "test-only",
            "AUDIO_ASSESS_ENDPOINT": "https://provider.test/endpoint",
            "AUDIO_ASSESS_API_MODE": "chat_completions"})
        self.environ.start(); self.addCleanup(self.environ.stop)
        self.user = get_user_model().objects.create_user("learner", password="test-password")
        self.other = get_user_model().objects.create_user("other", password="test-password")
        self.deck = Deck.objects.create(owner=self.user, name="Everyday ideas")
        self.client.force_login(self.user)

    def ready_card(self, **overrides):
        return ready_card(self.deck, **overrides)

    def vocabulary(self, **overrides):
        return authoring.save_card(self.deck, "vocabulary", {**VOCAB, **overrides})

    def ready(self, card):
        job = card.generation_jobs.get(mode="initial")
        job.state = "processing"; job.started_at=timezone.now(); job.deadline=job.started_at+timedelta(seconds=300); job.save()
        work.save_pair(job.pk, job.claim, PAIR, {"model": "test"})
        card.refresh_from_db()
        return card

    def present(self, card=None):
        if card:
            Card.objects.filter(pk=card.pk).update(due=timezone.now()-timedelta(seconds=1),deferred_until=None)
        return review.next_question(self.user,self.deck)

    def spoken(self, p, duration=2):
        path = Path(self.folder.name)/(uuid.uuid4().hex+".audio")
        path.write_bytes(audio_bytes())
        a = review.submit(p, "speak", duration, path.name)
        a.state = "processing"; a.save(update_fields=["state"])
        return a

    def score(self, card, grade="E", duration=2):
        card.due = timezone.now()-timedelta(seconds=1); card.save(update_fields=["due"])
        p = self.present(card)
        a = self.spoken(p, duration)
        return review.commit_grade(a.pk, a.claim, grade, [], "Controlled application fixture.")

    def test_csv_duplicate_and_independent_atomic_rollback(self):
        """ENTRY-CSV-DEDUP / ENTRY-CSV-ROLLBACK: absent valid rows precede an invalid row."""
        content = Path("docs/examples/vocabulary-cards.csv").read_bytes()
        created, skipped = authoring.import_csv(self.deck, "vocabulary", b"\xef\xbb\xbf"+content)
        jobs = GenerationJob.objects.count()
        self.assertEqual((created, skipped), (3, 0))
        self.assertEqual(authoring.import_csv(self.deck, "vocabulary", content), (0, 3))
        self.assertEqual(GenerationJob.objects.count(), jobs)  # skipped rows prepare nothing
        independent = Deck.objects.create(owner=self.user, name="Atomic")
        z = ready_card(independent)
        rollback_jobs = GenerationJob.objects.count()
        bad = b"word,explanation,native_language,target_language\nnew-a,meaning,Chinese,English\nnew-b,meaning,Spanish,English\nbad,meaning,Spanish,Spanish\n"
        with self.assertRaisesMessage(ValidationError, "record 4"):
            authoring.import_csv(independent, "vocabulary", bad)
        self.assertEqual(list(independent.cards.values_list("pk", flat=True)), [z.pk])
        self.assertEqual(GenerationJob.objects.count(), rollback_jobs)

    def legacy_generic(self, **overrides):
        """A pre-migration Generic row exactly as #43 will inherit it (created outside authoring)."""
        fields = dict(deck=self.deck, kind="generic", question="Legacy question?", answer="Legacy answer.",
            word="", explanation="An older style note.", target_language="English", native_language="Chinese",
            identity=format(next(_fixture_words), "064x"), ready=True, due=timezone.now()-timedelta(hours=1),
            review_count=3, fsrs={"due": "2026-01-01T00:00:00.000+00:00", "stability": 2.5, "difficulty": 5.0})
        fields.update(overrides)
        return Card.objects.create(**fields)

    def retired_presentation(self, card, state=None):
        presentation = Presentation.objects.create(user=self.user, scope_deck=self.deck, card=card,
            source_version=card.source_version, progress_version=card.progress_version,
            snapshot={"kind": "generic", "direction": "generic", "reference": card.answer, "units": 1,
                      "question_html": "<p>Legacy question?</p>", "reading_count": 15}, budget=12)
        if state == "submitted":
            now = timezone.now()
            Attempt.objects.create(presentation=presentation, action="speak", state="submitted", submitted_at=now,
                duration=3.0, audio_name="legacy.audio", audio_expires_at=now+timedelta(hours=1),
                deadline=now+timedelta(seconds=15))
        return presentation

    def test_retired_generic_questions_never_reenter_practice(self):
        """Upgrade fence: legacy rows stay unavailable and held legacy questions close unassessed."""
        legacy = self.legacy_generic()
        others = [self.legacy_generic(word=f"extra{index}") for index in range(3)]
        baselines = {card.pk: (card.due, card.deferred_until, card.review_count, card.fsrs) for card in [legacy, *others]}
        held = self.retired_presentation(legacy, state="submitted")
        attempt = held.attempt
        self.assertEqual(list(review.available(self.user, self.deck)), [])
        self.assertIsNone(review.next_question(self.user, self.deck))
        attempt.refresh_from_db(); held.refresh_from_db(); legacy.refresh_from_db()
        self.assertEqual(attempt.state, "closed_unassessed")
        self.assertTrue(held.invalidated)
        self.assertEqual((legacy.due, legacy.deferred_until, legacy.review_count, legacy.fsrs), baselines[legacy.pk])
        self.assertEqual(ScoredReview.objects.count(), 0)
        # Submit, retry and worker-claim paths fence through the same shared check.
        stale = self.retired_presentation(others[0])
        self.assertEqual(review.submit(stale, "speak", 2.0, "more.audio").state, "closed_unassessed")
        bare = self.retired_presentation(others[1])
        self.assertIsNone(review.restart(bare))
        bare.refresh_from_db()
        self.assertTrue(bare.invalidated)
        pending = self.retired_presentation(others[2], state="submitted")
        self.assertIsNone(work.claim_work())
        pending.attempt.refresh_from_db()
        self.assertEqual(pending.attempt.state, "closed_unassessed")
        for card in [legacy, *others]:
            card.refresh_from_db()
            self.assertEqual((card.due, card.deferred_until, card.review_count, card.fsrs), baselines[card.pk])
        self.assertEqual(ScoredReview.objects.count(), 0)

    def test_retired_generic_sources_stay_read_only(self):
        """Upgrade fence: legacy edits are rejected at the authoring seam before reset or preparation."""
        legacy = self.legacy_generic()
        before = (legacy.source_version, legacy.progress_version, legacy.review_count, legacy.fsrs, legacy.identity)
        with self.assertRaisesMessage(ValidationError, "read-only"):
            authoring.save_card(self.deck, "vocabulary", {**VOCAB, "word": "legacy", "explanation": "Rewritten."}, legacy)
        legacy.refresh_from_db()
        self.assertEqual((legacy.source_version, legacy.progress_version, legacy.review_count, legacy.fsrs, legacy.identity), before)
        self.assertEqual(GenerationJob.objects.count(), 0)
        edit_url = reverse("card_edit", args=[self.deck.pk, legacy.pk])
        self.assertRedirects(self.client.get(edit_url), reverse("card", args=[legacy.pk]))
        self.client.post(edit_url, {"word": "legacy", "explanation": "Rewritten.",
            "target_language": "English", "native_language": "Chinese"})
        legacy.refresh_from_db()
        self.assertEqual((legacy.source_version, legacy.progress_version, legacy.review_count, legacy.fsrs), before[:4])
        self.assertEqual(GenerationJob.objects.count(), 0)

    def test_card_form_languages_prefill_from_preferences_then_card(self):
        """Saved preferences prefill creation; an edit prefills the card's own languages (review 4)."""
        LearnerPreferences.objects.create(user=self.user, target_language="Spanish", native_language="Chinese")
        form = self.client.get(reverse("card_create", args=[self.deck.pk])).context["form"]
        self.assertEqual((form.initial.get("target_language"), form.initial.get("native_language")), ("Spanish", "Chinese"))
        self.client.post(reverse("card_create", args=[self.deck.pk]),
            {"word": "nueva", "explanation": "", "target_language": "Spanish", "native_language": "Chinese"})
        card = self.deck.cards.get(word="nueva")
        self.assertEqual((card.target_language, card.native_language), ("Spanish", "Chinese"))
        LearnerPreferences.objects.filter(user=self.user).update(target_language="English", native_language="Spanish")
        form = self.client.get(reverse("card_edit", args=[self.deck.pk, card.pk])).context["form"]
        self.assertEqual((form.initial.get("target_language"), form.initial.get("native_language")), ("Spanish", "Chinese"))

    def test_csv_multiline_schema_and_same_language_validation(self):
        csv = b'word,explanation,native_language,target_language\n"Two plus two?","**Bold**\n<u>note</u>",Chinese,English\n'
        self.assertEqual(authoring.import_csv(self.deck, "vocabulary", csv), (1, 0))
        self.assertIn("\n", self.deck.cards.get().explanation)
        for invalid in [b"word,word,explanation\na,b,c", b"word,explanation\na,b", b"invalid\xff"]:
            with self.assertRaises(ValidationError):
                authoring.import_csv(self.deck, "vocabulary", invalid)
        with self.assertRaises(ValidationError):
            self.vocabulary(target_language="Spanish", native_language="Spanish")
        for target,native in authoring.LANGUAGE_PAIRS:
            self.vocabulary(word=target+native, target_language=target, native_language=native)
        self.assertEqual(Card.objects.filter(kind="vocabulary").count(), 4)

    def test_safe_markdown_identity_and_literal_blank_markers(self):
        text = Path("docs/specs/v1.md").read_text()
        fixture = text.split("F-MD is this exact",1)[1].split("~~~~markdown\n",1)[1].split("\n~~~~",1)[0]
        output = render(fixture)
        self.assertIn("{{blank}}", output.html)  # retired Cloze markers stay literal text
        for raw in ['<script>alert(1)</script>', '<u onclick="bad()">text</u>', '<img src=x onerror=bad()>', '[x](javascript:alert(1))']:
            html = render(raw).html
            self.assertNotIn("<script>", html); self.assertNotIn("<img", html); self.assertNotIn("<u ", html)
            self.assertNotIn('href="javascript:', html)
        # Formatting-only wrappers normalize away, so they preserve the card identity.
        self.assertEqual(render('A note.').identity, render('A **note**.').identity)
        self.assertEqual(render('A <u>note</u>.').identity, render('A note.').identity)
        self.assertNotEqual(render('`same`').identity, render('same').identity)
        self.assertEqual(recall_budget(1, 17, 'four'), 12)

    def test_first_preparation_failure_keeps_source_out_of_queue(self):
        """PREP-INITIAL / GEN-UNSTARTED."""
        card = self.vocabulary(); job = card.generation_jobs.get()
        self.assertFalse(card.ready); self.assertFalse(review.available(self.user).exists())
        self.assertIsNone(job.started_at);self.assertIsNone(job.deadline)
        later=timezone.now()+timedelta(days=1)
        with patch("learning.work.timezone.now",return_value=later):
            response=self.client.get(reverse("card",args=[card.pk]))
            job.refresh_from_db();self.assertEqual(job.state,"queued")
            self.assertContains(response,"Queued")
            claimed=work.claim_work()
        job.refresh_from_db()
        self.assertEqual(claimed,("generation",job.pk,job.claim,later+timedelta(seconds=420)))
        self.assertEqual(job.started_at,later)
        with patch("learning.work.timezone.now",return_value=job.deadline):
            self.client.get(reverse("card", args=[card.pk]))
        job.refresh_from_db(); self.assertEqual(job.state,"failed")
        self.assertNotEqual(job.claim,claimed[2])
        retried = work.retry_generation(job)
        self.assertEqual(retried.execution,2)
        self.assertIsNone(retried.started_at);self.assertIsNone(retried.deadline)
        self.assertEqual(Card.objects.count(),1)
        self.ready(card)
        self.assertEqual(review.available(self.user).count(),1)

    def test_bulk_generation_waits_for_capacity_without_spending_execution_budget(self):
        content="word,explanation,native_language,target_language\n"+"".join(
            f"word-{i},One intended meaning.,Chinese,English\n" for i in range(1201))
        self.assertEqual(authoring.import_csv(self.deck,"vocabulary",content.encode()),(1201,0))
        now=timezone.now()+timedelta(hours=2)
        with patch("learning.work.timezone.now",return_value=now):
            work.expire_generations()
            self.assertEqual(GenerationJob.objects.filter(state="queued",deadline__isnull=True).count(),1201)
            receipts=[work.claim_work(),work.claim_work()]
        self.assertEqual(GenerationJob.objects.filter(state="queued").count(),1199)
        self.assertEqual(GenerationJob.objects.filter(state="processing",started_at=now).count(),2)
        for receipt in receipts:self.assertEqual(receipt[3],now+timedelta(seconds=420))
        with patch("learning.work.timezone.now",return_value=now+timedelta(seconds=419)):
            self.assertIsNotNone(work.save_pair(receipts[0][1],receipts[0][2],PAIR,{}))
        with patch("learning.work.timezone.now",return_value=now+timedelta(seconds=421)):
            work.expire_generations()
            self.assertIsNone(work.save_pair(receipts[1][1],receipts[1][2],PAIR,{}))
            next_job=work.claim_work()
        self.assertEqual(GenerationJob.objects.filter(state="failed").count(),1)
        self.assertEqual(Card.objects.filter(ready=True).count(),1)
        self.assertEqual(next_job[3],now+timedelta(seconds=841))
        self.assertEqual(GenerationJob.objects.filter(state="queued",deadline__isnull=True).count(),1198)

    def test_assessment_keeps_submission_deadline_and_queue_priority(self):
        self.vocabulary()
        self.ready_card();a=review.submit(self.present(),"speak",1,"unused")
        deadline=a.deadline
        with patch("learning.work.timezone.now",return_value=a.submitted_at+timedelta(seconds=10)):
            receipt=work.claim_work()
        self.assertEqual(receipt,("assessment",a.pk,a.claim,deadline))
        self.assertEqual(GenerationJob.objects.exclude(state="done").get().state,"queued")
        self.assertEqual(deadline,a.submitted_at+timedelta(seconds=15))

    def test_request_anchored_deadline_and_legacy_deadlines_never_extend_the_budget(self):
        decks=[]
        for index in range(5):
            deck=Deck.objects.create(owner=self.user,name=f"Budget {index}")
            ready_card(deck, word=f"Budget fixture {index}?")
            decks.append(deck)
        # The view passes the immutable request-anchored deadline (anchor + total budget);
        # database lock waiting cannot extend the scoring window.
        first=review.submit(review.next_question(self.user,decks[0]),"speak",2,"unused",timezone.now()+timedelta(seconds=5))
        self.assertGreater(first.deadline,first.submitted_at+timedelta(seconds=4))
        self.assertLessEqual(first.deadline,first.submitted_at+timedelta(seconds=5))
        # An anchor whose transfer already consumed the whole budget sits at the request itself: no scoreable time.
        second=review.submit(review.next_question(self.user,decks[1]),"speak",2,"unused",timezone.now()-timedelta(seconds=1))
        self.assertLess(second.deadline,second.submitted_at)
        third=review.submit(review.next_question(self.user,decks[2]),"speak",2,"unused")
        self.assertEqual(third.deadline,third.submitted_at+timedelta(seconds=15))
        # A legacy execution whose deadline exceeds the current budget is obsolete: it expires
        # against its receipt anchor immediately and the old claim can never score.
        legacy=review.submit(review.next_question(self.user,decks[3]),"speak",2,"unused")
        original_claim=legacy.claim
        Attempt.objects.filter(pk=legacy.pk).update(deadline=legacy.submitted_at+timedelta(seconds=300))
        for attempt in [first,second,third]:
            review.exit_attempt(attempt)
        obsolete=review.expire_attempt(legacy)
        obsolete.refresh_from_db()
        self.assertEqual((obsolete.state,obsolete.error_stage,obsolete.retryable),("failed","timeout",True))
        self.assertNotEqual(obsolete.claim,original_claim)
        review.commit_grade(obsolete.pk,original_claim,"E",[],"late legacy result")
        obsolete.refresh_from_db()
        self.assertEqual(obsolete.state,"failed")  # the stale claim cannot store a late result
        self.assertIsNone(work.claim_work())  # the obsolete execution is invalidated, not claimed
        self.assertEqual(ScoredReview.objects.count(),0)
        # An already-past ceiling is skipped by the claim and expires through the normal fencing.
        expired=review.submit(review.next_question(self.user,decks[4]),"speak",2,"unused")
        Attempt.objects.filter(pk=expired.pk).update(deadline=timezone.now()-timedelta(seconds=1))
        self.assertIsNone(work.claim_work())
        self.assertEqual(Attempt.objects.get(pk=expired.pk).state,"submitted")

    def test_obsolete_legacy_executions_are_invalidated_on_shared_paths_without_a_worker(self):
        decks=[]
        for index in range(2):
            deck=Deck.objects.create(owner=self.user,name=f"Legacy {index}")
            ready_card(deck, word=f"Legacy fixture {index}?")
            decks.append(deck)
        processing=self.spoken(review.next_question(self.user,decks[0]))
        original_claim=processing.claim
        Attempt.objects.filter(pk=processing.pk).update(deadline=processing.submitted_at+timedelta(seconds=300))
        invalidated=review.expire_attempt(processing)  # the shared expiry/status path invalidates on first touch
        invalidated.refresh_from_db()
        self.assertEqual((invalidated.state,invalidated.error_stage,invalidated.retryable),("failed","timeout",True))
        self.assertNotEqual(invalidated.claim,original_claim)  # the old claim loses its fencing token
        review.commit_grade(invalidated.pk,original_claim,"E",[],"late processing result")
        invalidated.refresh_from_db()
        self.assertEqual((invalidated.state,invalidated.grade),("failed",""))
        submitted=self.spoken(review.next_question(self.user,decks[1]))
        submitted.state="submitted"; submitted.save(update_fields=["state"])
        Attempt.objects.filter(pk=submitted.pk).update(deadline=submitted.submitted_at+timedelta(seconds=300))
        review.expire_attempt(submitted)
        submitted.refresh_from_db()
        self.assertEqual(submitted.state,"failed")  # only explicit Retry may create the new opportunity
        self.assertEqual(ScoredReview.objects.count(),0)

    def test_persistence_paths_refuse_results_under_obsolete_deadlines_without_prior_contact(self):
        """R3c residual: the budget invariant is shared with result persistence — a processing result
        that arrives with no status/supervisor contact under a deadline beyond the budget never scores,
        and first contact near an obsolete deadline still invalidates immediately."""
        decks=[]
        for index in range(2):
            deck=Deck.objects.create(owner=self.user,name=f"Guard {index}")
            ready_card(deck, word=f"Guard fixture {index}?")
            decks.append(deck)
        late=self.spoken(review.next_question(self.user,decks[0]))
        Attempt.objects.filter(pk=late.pk).update(state="processing")
        late=Attempt.objects.get(pk=late.pk)
        near=review.submit(review.next_question(self.user,decks[1]),"speak",2,"unused")
        Attempt.objects.filter(pk=near.pk).update(deadline=timezone.now()+timedelta(seconds=10))
        with override_settings(ASSESSMENT_TIMEOUT_SECONDS=1):
            # An unobserved late result under the obsolete deadline is refused at both persistence guards.
            self.assertFalse(work.save_stage(late.pk,late.claim,transcript="late stage"))
            self.assertEqual(review.commit_grade(late.pk,late.claim,"E",[],"late unobserved result").state,"processing")
            self.assertEqual(ScoredReview.objects.count(),0)
            # First contact near the obsolete deadline invalidates instead of claiming or scoring.
            self.assertIsNone(work.claim_work())
            near.refresh_from_db()
            self.assertEqual((near.state,near.error_stage,near.retryable),("failed","timeout",True))
            review.expire_attempt(late)
            late.refresh_from_db()
            self.assertEqual((late.state,late.error_stage,late.retryable),("failed","timeout",True))
            self.assertIsNone(work.claim_work())
        self.assertEqual(ScoredReview.objects.count(),0)

    def test_retry_after_original_deadline_claims_and_commits_a_fresh_execution(self):
        """R6: an explicit retry keeps its fresh budget through the real claim path and commits exactly once."""
        card=self.ready_card(); p=self.present()
        Card.objects.filter(pk=card.pk).update(due=timezone.now()-timedelta(seconds=60))  # due well before the receipt
        a=self.spoken(p)
        original_claim=a.claim
        work.fail("assessment",a.pk,a.claim,StageError("AUDIO_ASSESS","Temporary"))
        # The original execution window fully passed before the learner pressed Retry.
        past=timezone.now()-timedelta(seconds=30)
        Attempt.objects.filter(pk=a.pk).update(submitted_at=past,deadline=past+timedelta(seconds=15))
        a=review.retry_attempt(a)
        self.assertEqual((a.state,a.execution),("submitted",2))
        self.assertNotEqual(a.claim,original_claim)
        self.assertEqual(a.submitted_at,past)  # the original scheduling receipt is preserved
        fresh_deadline=a.deadline
        receipt=work.claim_work()
        self.assertEqual(receipt[1],a.pk)
        a.refresh_from_db()
        self.assertEqual(a.deadline,fresh_deadline)  # claiming did not shrink the valid retry budget
        self.assertEqual(a.state,"processing")
        review.commit_grade(a.pk,original_claim,"E",[],"stale claim")
        a.refresh_from_db()
        self.assertEqual((a.state,a.transcript),("processing",""))  # old-claim fencing refused the stale commit
        units=[{"id":1,"outcome":"complete","reason":"The reference content was recalled."}]
        with patch("learning.providers.audio_assessment",return_value=(units,{"model":"fake-audio"})) as assessment:
            work.process_assessment(a.pk,a.claim)
            self.assertEqual(assessment.call_count,1)  # exactly one assessor call for this execution
        a.refresh_from_db()
        self.assertEqual((a.state,a.grade,a.transcript),("assessed","E",""))
        self.assertEqual(ScoredReview.objects.count(),1)

    def post_speak_with_delayed_upload(self, p, seconds):
        """Drive the speak view with the middleware anchor and a body whose parse (transfer) is artificially delayed."""
        request=self.factory.post(reverse("action",args=[p.pk]),
            {"action":"speak","duration":"2","audio":SimpleUploadedFile("r.webm",audio_bytes())})
        request.user=self.user
        request.upload_started_wall=timezone.now()  # what UploadTiming records before CSRF consumes the body
        original_read=request.read
        def slow_read(*args,**kwargs):
            time.sleep(seconds)
            return original_read(*args,**kwargs)
        request.read=slow_read
        return views.action(request,p.pk)

    def test_delayed_upload_leaves_the_request_anchored_deadline_absolute_and_exhausted_uploads_score_nothing(self):
        """R3a: the deadline is the request anchor plus the total budget — transfer/staging and lock
        waiting count against that absolute deadline exactly once; an exhausted upload cannot commit."""
        self.factory=RequestFactory()
        first_deck=Deck.objects.create(owner=self.user,name="Upload timing")
        ready_card(first_deck, word="Upload fixture 1")
        p=review.next_question(self.user,first_deck)
        t_start=timezone.now()
        response=self.post_speak_with_delayed_upload(p,0.3)
        data=json.loads(response.content)
        a=Attempt.objects.get(presentation=p)
        self.assertEqual(data["state"],"submitted")
        self.assertEqual(data["deadline"],a.deadline.isoformat())
        # A delayed upload does not move the absolute deadline (anchor + total budget); it only
        # shortens the window remaining at receipt, which stays claimable while still in budget.
        self.assertGreater(a.deadline,t_start+timedelta(seconds=14.5))
        self.assertLessEqual(a.deadline,t_start+timedelta(seconds=15.2))
        # An ambiguous replay of the same submission returns the original attempt unchanged.
        replay=json.loads(self.post_speak_with_delayed_upload(p,0.0).content)
        self.assertEqual(replay["deadline"],data["deadline"])
        self.assertEqual(Attempt.objects.filter(presentation=p).count(),1)
        review.exit_attempt(a)
        # An upload that consumes the whole budget leaves nothing scoreable: immediate expiry, fenced commits.
        second_deck=Deck.objects.create(owner=self.user,name="Upload exhaustion")
        exhausted=ready_card(second_deck, word="Upload fixture 2")
        Card.objects.filter(pk=exhausted.pk).update(due=timezone.now()-timedelta(seconds=30))
        p2=review.next_question(self.user,second_deck)
        with override_settings(ASSESSMENT_TIMEOUT_SECONDS=0.5):
            data=json.loads(self.post_speak_with_delayed_upload(p2,1.0).content)
        a2=Attempt.objects.get(presentation=p2)
        self.assertEqual((data["state"],a2.state,a2.error_stage,a2.retryable),("failed","failed","timeout",True))
        self.assertTrue((Path(self.folder.name)/a2.audio_name).exists())  # the recording stays retryable
        review.commit_grade(a2.pk,a2.claim,"E",[],"after expiry")
        a2.refresh_from_db()
        self.assertEqual(a2.state,"failed")
        self.assertEqual(ScoredReview.objects.count(),0)

    def test_payload_exposes_the_deadline_only_while_an_execution_is_live(self):
        self.factory=RequestFactory()
        self.ready_card(); p=self.present()
        a=self.spoken(p)
        status_request=self.factory.get("/"); status_request.user=self.user
        self.assertIsNotNone(views.payload(status_request,a)["deadline"])
        review.commit_grade(a.pk,a.claim,"E",[],"committed")
        self.assertIsNone(views.payload(status_request,a)["deadline"])

    def test_explicit_preparation_requeue_is_scoped_and_idempotent(self):
        def failed(card):
            job=card.generation_jobs.get()
            job.state="failed";job.error_category="timeout";job.provenance={"model":"previous-dispatch"};job.save()
            return job
        first=failed(self.vocabulary())
        duplicate=failed(self.vocabulary(word="duplicate"))
        newest=authoring.new_generation(duplicate.card);newest.state="failed";newest.save()
        busy=failed(self.vocabulary(word="already-waiting"));authoring.new_generation(busy.card)
        changed=self.vocabulary(word="revised");old=failed(changed)
        authoring.save_card(self.deck,"vocabulary",{**VOCAB,"word":"revised","explanation":"A new sense."},changed)
        archived=failed(self.vocabulary(word="archived"));Card.objects.filter(pk=archived.card_id).update(archived=True)
        foreign_deck=Deck.objects.create(owner=self.other,name="Private")
        foreign=failed(authoring.save_card(foreign_deck,"vocabulary",VOCAB))
        ready=self.ready(self.vocabulary(word="ready"));self.score(ready,"E")
        before_cards=list(Card.objects.order_by("pk").values())
        before_reviews=list(ScoredReview.objects.values())
        output=io.StringIO()
        with patch("learning.providers.generate") as provider:
            call_command("requeue_preparation",self.user.username,dry_run=True,stdout=output)
            self.assertIn("Eligible failed initial tasks: 2",output.getvalue())
            first.refresh_from_db();self.assertEqual(first.state,"failed")
            call_command("requeue_preparation",self.user.username,stdout=output)
            provider.assert_not_called()
        for job in [first,newest]:
            job.refresh_from_db();self.assertEqual(job.state,"queued")
            self.assertEqual(job.execution,2);self.assertIsNone(job.started_at);self.assertIsNone(job.deadline)
            self.assertNotIn("model",job.provenance)
            self.assertEqual(job.provenance.get("input_identity"),job.card.identity if job.pk==newest.pk else None)
        for job in [duplicate,busy,archived,foreign]:
            job.refresh_from_db();self.assertEqual(job.state,"failed")
        old.refresh_from_db();self.assertEqual(old.state,"cancelled")
        output=io.StringIO();call_command("requeue_preparation",self.user.username,stdout=output)
        self.assertIn("Requeued 0 tasks",output.getvalue())
        self.assertEqual(list(Card.objects.order_by("pk").values()),before_cards)
        self.assertEqual(list(ScoredReview.objects.values()),before_reviews)
        with self.assertRaises(CommandError):call_command("requeue_preparation","missing-user",stdout=output)

    def test_cancelled_generation_does_not_dispatch_or_commit(self):
        card=self.vocabulary();receipt=work.claim_work()
        from learning.providers import Profile
        def cancel(*args):
            authoring.archive_card(card,True)
            return Profile("GENERATOR","https://provider.test","selected","placeholder-only",120)
        with patch("learning.work.bounded_profile",side_effect=cancel),patch("learning.providers.generate") as generate:
            work.process_generation(receipt[1],receipt[2])
        generate.assert_not_called()
        self.assertIsNone(work.save_pair(receipt[1],receipt[2],PAIR,{}))
        self.assertFalse(ExamplePair.objects.exists())

    def test_generation_retry_waits_then_starts_a_fresh_execution(self):
        card=self.vocabulary();receipt=work.claim_work();job=card.generation_jobs.get()
        GenerationJob.objects.filter(pk=job.pk).update(provenance={"model":"old"})
        with patch("learning.work.timezone.now",return_value=job.deadline):
            job=work.retry_generation(job)
        self.assertEqual(job.state,"queued")
        self.assertIsNone(job.started_at);self.assertIsNone(job.deadline);self.assertEqual(job.provenance,{})
        later=timezone.now()+timedelta(days=2)
        with patch("learning.work.timezone.now",return_value=later):
            fresh=work.claim_work()
        self.assertEqual(fresh[3],later+timedelta(seconds=420))
        self.assertNotEqual(receipt[2],fresh[2])
        self.assertIsNone(work.save_pair(receipt[1],receipt[2],PAIR,{}))
        with patch("learning.work.timezone.now",return_value=later+timedelta(seconds=1)):
            self.assertIsNotNone(work.save_pair(fresh[1],fresh[2],PAIR,{}))

    def test_generation_claim_crash_replay_and_old_source(self):
        """GEN-CLAIMED / GEN-COMMITTED / GEN-STALE."""
        card = self.vocabulary(); work.claim_work();job=card.generation_jobs.get();old=job.claim
        job.deadline=timezone.now()-timedelta(seconds=1); job.save()
        job=work.retry_generation(job);work.claim_work();job.refresh_from_db()
        self.assertIsNone(work.save_pair(job.pk,old,PAIR,{}))
        pair=work.save_pair(job.pk,job.claim,PAIR,{})
        self.assertEqual(work.save_pair(job.pk,job.claim,PAIR,{}).pk,pair.pk)
        self.assertEqual(ExamplePair.objects.count(),1)
        card=authoring.save_card(self.deck,"vocabulary",{**VOCAB,"explanation":"Another intended meaning."},card)
        self.assertFalse(card.ready)
        self.assertEqual(work.save_pair(job.pk,old,PAIR,{}).pk,pair.pk)
        card.refresh_from_db(); self.assertFalse(card.ready); self.assertIsNone(card.active_pair_id)

    def test_actions_are_unique_and_voice_is_required(self):
        """FLOW-ACTIONS / UNIT-IDENTITY / EXIT-ACK."""
        card=self.ready_card(); p=self.present(card)
        self.assertEqual(p.snapshot["units"],1)
        a=review.submit(p,"skip")
        self.assertEqual(review.submit(p,"forgot").pk,a.pk)
        self.assertEqual(ScoredReview.objects.count(),0)
        card.refresh_from_db(); self.assertEqual(card.collection,"Normal")
        p=self.present(card); result=self.client.post(reverse("action",args=[p.pk]),{"action":"speak","duration":"1"})
        self.assertEqual(result.status_code,400)
        self.assertFalse(Attempt.objects.filter(presentation=p).exists())
        a=review.submit(p,"forgot")
        self.assertEqual((a.grade,a.state),("A","assessed"))
        self.assertEqual(review.exit_attempt(a).grade,"A")

    def test_front_does_not_leak_reference_or_hidden_pair(self):
        card=self.ready(self.vocabulary())
        card.direction_block=["production","recognition"]; card.save()
        p=self.present(card)
        response=self.client.get(reverse("presentation",args=[p.pk]))
        self.assertNotContains(response,"misunderstanding")
        self.assertNotContains(response,PAIR["target_sentence"])
        a=review.submit(p,"skip")
        response=self.client.get(reverse("status",args=[p.pk]))
        self.assertIn("misunderstanding",response.json()["back_html"])
        self.assertEqual(a.presentation.snapshot["language"],"English")

    def test_vocabulary_back_uses_authored_target_and_explanation_for_legacy_and_new_reviews(self):
        card=self.ready(self.vocabulary())
        card.direction_block=["recognition","production"];card.save()
        p=self.present(card)
        self.assertEqual(p.snapshot["reference"],card.word)
        self.assertNotIn("gloss",p.snapshot)
        self.assertEqual(p.budget,recall_budget(1,p.snapshot["reading_count"],PAIR["native_highlight"]))
        # Display old frozen reviews consistently without rewriting their historical input.
        p.snapshot.update(reference="A legacy generated native definition",gloss="A legacy generated native definition",
                          explanation=f"/ˌmɪsʌndərˈstændɪŋ/: {card.explanation}")
        p.snapshot.pop("pronunciations");p.snapshot.pop("synonyms")
        p.save(update_fields=["snapshot"])
        review.submit(p,"skip")
        html=self.client.get(reverse("status",args=[p.pk])).json()["back_html"]
        self.assertIn('<h2 class="answer" data-selection-region data-selection-language="English">misunderstanding</h2>',html)
        self.assertIn(card.explanation,html)
        self.assertIn("/ˌmɪsʌndərˈstændɪŋ/",html)
        self.assertNotIn("data-pronounce=",html)
        self.assertNotIn("A legacy generated native definition",html)
        p.refresh_from_db();self.assertEqual(p.snapshot["gloss"],"A legacy generated native definition")

    def test_example_correction_preserves_held_question_then_replaces_retained_cue(self):
        card=self.ready(self.vocabulary());self.score(card,"E");card.refresh_from_db()
        p=self.present(card);card.refresh_from_db()
        frozen=p.snapshot.copy()
        before={key:getattr(card,key) for key in ["fsrs","due","deferred_until","collection","streak",
            "review_count","source_version","progress_version","direction_block","direction_index","cue_direction"]}
        job=card.generation_jobs.get(mode="rotation",state="queued")
        job.state="processing";job.started_at=timezone.now();job.deadline=job.started_at+timedelta(seconds=300);job.save()
        pair=work.save_corrected_pair(card.pk,card.source_version,card.active_pair_id,
            {**PAIR,"native_sentence":"那次误会很小。","native_highlight_start":2},{"prompt_version":PROMPT_VERSIONS["GENERATOR"]})
        card.refresh_from_db()
        self.assertEqual({key:getattr(card,key) for key in before},before)
        self.assertEqual(card.active_pair_id,pair.pk)
        self.assertEqual(card.cue_pair_id,frozen["pair_id"])
        self.assertTrue(review.valid_presentation(p))
        self.assertEqual(review.next_question(self.user,self.deck).pk,p.pk)
        self.assertIsNone(work.save_pair(job.pk,job.claim,PAIR,{}))
        job.refresh_from_db();self.assertEqual(job.state,"cancelled")
        self.assertIsNone(card.rotation_token)
        self.assertEqual(ScoredReview.objects.count(),1)
        pair=work.save_corrected_pair(card.pk,card.source_version,pair.pk,
            {**PAIR,"native_sentence":"他们有个误会。","native_highlight_start":4},{"prompt_version":PROMPT_VERSIONS["GENERATOR"]})
        review.submit(p,"skip")
        p.refresh_from_db();self.assertEqual(p.snapshot,frozen)
        with patch("learning.review.timezone.now",return_value=timezone.now()+timedelta(minutes=31)):
            fresh=self.present()
        self.assertEqual(fresh.snapshot["pair_id"],pair.pk)
        self.assertEqual(fresh.snapshot["direction"],frozen["direction"])
        self.assertEqual(card.pairs.count(),3)

    def test_example_correction_is_source_fenced_and_keeps_submissions_in_other_scopes(self):
        card=self.ready(self.vocabulary());p=review.next_question(self.user)
        a=self.spoken(p);frozen=p.snapshot.copy()
        card.refresh_from_db();old_pair=card.active_pair_id
        pair=work.save_corrected_pair(card.pk,card.source_version,old_pair,PAIR,{})
        self.assertIsNotNone(pair)
        self.assertIsNone(work.save_corrected_pair(card.pk,card.source_version,old_pair,PAIR,{}))
        self.assertIsNone(work.save_corrected_pair(card.pk,card.source_version+1,pair.pk,PAIR,{}))
        card.refresh_from_db();self.assertEqual(card.cue_pair_id,old_pair)
        a.refresh_from_db();self.assertEqual(a.state,"processing")
        self.assertTrue(review.valid_presentation(p))
        result=review.commit_grade(a.pk,a.claim,"D",[],"Still assess the frozen question.")
        self.assertEqual(result.state,"assessed")
        self.assertEqual(ScoredReview.objects.get().snapshot,frozen)
        next_p=self.present(card);self.assertEqual(next_p.snapshot["pair_id"],pair.pk)

    def test_reviewed_rotation_with_frozen_question_drives_generate_and_preserves_held_state(self):
        card=self.ready(self.vocabulary());self.score(card,"E");card.refresh_from_db()
        job=card.generation_jobs.get(mode="rotation",state="queued")
        p=self.present(card);card.refresh_from_db();frozen=p.snapshot.copy()
        old_pair_id=card.active_pair_id
        before={key:getattr(card,key) for key in ["fsrs","due","deferred_until","collection","streak",
            "review_count","progress_version","source_version","explanation"]}
        job.state="processing";job.started_at=timezone.now();job.deadline=job.started_at+timedelta(seconds=300);job.save()
        candidate={"target_sentence":"Their <focus>misunderstanding</focus> delayed the meeting.",
                   "native_sentence":"他们的<focus>误会</focus>推迟了会议。"}
        envelope={"verdict":"repair","issues":[{"rule":"scope","detail":"The native focus needs a compact lexical span."}],
                  "pair":{"target_sentence":"A fresh <focus>misunderstanding</focus> surfaced at work.",
                          "native_sentence":"工作上出现了一个新的<focus>误会</focus>。"}}
        calls=[]
        def chat(profile,rules,payload):
            calls.append((profile.task,payload))
            if profile.task=="GENERATOR":
                self.assertIn("previous_pair",payload)
                return candidate
            return envelope
        with patch.dict(os.environ,{"GENERATOR_API_KEY":"env-placeholder","EXAMPLE_REVIEWER_API_KEY":"env-placeholder"}),\
                patch("learning.providers.chat",side_effect=chat):
            work.process_generation(job.pk,job.claim)
        self.assertEqual([task for task,_ in calls],["GENERATOR","EXAMPLE_REVIEWER"])
        job.refresh_from_db();card.refresh_from_db()
        self.assertEqual(job.state,"done")
        pair=job.result
        self.assertEqual(card.active_pair_id,old_pair_id)  # the reviewed candidate stays parked while frozen
        self.assertEqual(pair.provenance["reviewer"]["verdict"],"repair")
        self.assertEqual(pair.provenance["reviewer"]["prompt_version"],PROMPT_VERSIONS["EXAMPLE_REVIEWER"])
        self.assertEqual(pair.provenance["prompt_version"],PROMPT_VERSIONS["GENERATOR"])
        # The frozen question, its schedule/progress/history/definition and the held cue are untouched.
        self.assertEqual({key:getattr(card,key) for key in before},before)
        self.assertEqual(card.cue_pair_id,frozen["pair_id"])
        self.assertTrue(review.valid_presentation(p))
        self.assertEqual(review.next_question(self.user,self.deck).pk,p.pk)
        self.assertEqual(ScoredReview.objects.count(),1)
        # Answering the frozen question must not let the parked candidate jump the held cue.
        review.submit(p,"skip")
        p.refresh_from_db();self.assertEqual(p.snapshot,frozen)
        with patch("learning.review.timezone.now",return_value=timezone.now()+timedelta(minutes=31)):
            fresh=self.present()
        self.assertEqual(fresh.snapshot["pair_id"],frozen["pair_id"])
        self.assertEqual(fresh.snapshot["direction"],frozen["direction"])

    def test_reviewed_rotation_adopts_the_reviewed_pair_when_no_question_holds_the_cue(self):
        card=self.ready(self.vocabulary());self.score(card,"E");card.refresh_from_db()
        job=card.generation_jobs.get(mode="rotation",state="queued")
        self.assertIsNone(card.cue_pair_id)  # the E cycle released the cue; no presentation holds the old pair
        job.state="processing";job.started_at=timezone.now();job.deadline=job.started_at+timedelta(seconds=300);job.save()
        candidate={"target_sentence":"Their <focus>misunderstanding</focus> delayed the meeting.",
                   "native_sentence":"他们的<focus>误会</focus>推迟了会议。"}
        envelope={"verdict":"accept","issues":[],"pair":candidate}
        calls=[]
        def chat(profile,rules,payload):
            calls.append((profile.task,payload))
            return candidate if profile.task=="GENERATOR" else envelope
        with patch.dict(os.environ,{"GENERATOR_API_KEY":"env-placeholder","EXAMPLE_REVIEWER_API_KEY":"env-placeholder"}),\
                patch("learning.providers.chat",side_effect=chat):
            work.process_generation(job.pk,job.claim)
        self.assertEqual([task for task,_ in calls],["GENERATOR","EXAMPLE_REVIEWER"])
        job.refresh_from_db();self.assertEqual(job.state,"done")
        self.assertEqual(job.result.provenance["reviewer"]["verdict"],"accept")
        card.due=timezone.now()-timedelta(seconds=1);card.save(update_fields=["due"])
        before=(card.fsrs,card.progress_version,card.collection,card.streak,card.direction_index,ScoredReview.objects.count())
        fresh=self.present()
        self.assertEqual(fresh.snapshot["pair_id"],job.result_id)  # the reviewed pair is adopted as the next cue
        card.refresh_from_db();self.assertEqual(card.active_pair_id,job.result_id)
        self.assertEqual(card.rotation_token,None)
        self.assertEqual((card.fsrs,card.progress_version,card.collection,card.streak,card.direction_index,
            ScoredReview.objects.count()),before)

    def test_refresh_command_scopes_ready_cards_and_retries_only_remaining_failures(self):
        current={"prompt_version":PROMPT_VERSIONS["GENERATOR"],
                 "reviewer":{"prompt_version":PROMPT_VERSIONS["EXAMPLE_REVIEWER"],"verdict":"accept","issues":[]}}
        ready=self.ready(self.vocabulary())
        pair=ready.active_pair;pair.provenance=dict(current);pair.save()
        second=self.ready(self.vocabulary(word="another"))  # helper provenance is legacy: refresh-eligible
        legacy=self.ready(self.vocabulary(word="legacy"))
        old_reviewer=self.ready(self.vocabulary(word="old-reviewer"))
        stale=old_reviewer.active_pair;stale.provenance={**current,"reviewer":{"prompt_version":"example-review-v0"}};stale.save()
        self.vocabulary(word="not-ready")
        foreign_deck=Deck.objects.create(owner=self.other,name="Private")
        foreign=self.ready(authoring.save_card(foreign_deck,"vocabulary",VOCAB))
        output=io.StringIO()
        with patch("learning.providers.generate") as generate:
            call_command("refresh_examples",self.user.username,dry_run=True,stdout=output)
        generate.assert_not_called()
        self.assertIn("Examples needing correction: 3",output.getvalue())

        def generate(source,profile):
            if source["word"]=="another":raise StageError("GENERATOR","Temporary provider failure")
            return PAIR,{**current,"model":"refreshed"}
        with patch("learning.providers.profile"),patch("learning.providers.generate",side_effect=generate):
            with self.assertRaises(CommandError):
                call_command("refresh_examples",self.user.username,stdout=output,stderr=io.StringIO())
        for card in [ready,second,legacy,old_reviewer,foreign]:
            card.refresh_from_db()
        self.assertEqual(ready.pairs.count(),1)
        self.assertEqual(second.pairs.count(),1)
        self.assertEqual(legacy.pairs.count(),2)
        self.assertEqual(old_reviewer.pairs.count(),2)
        self.assertEqual(foreign.pairs.count(),1)
        with patch("learning.providers.profile"),patch("learning.providers.generate",
                return_value=(PAIR,{**current,"model":"refreshed"})) as generate:
            call_command("refresh_examples",self.user.username,stdout=output)
        self.assertEqual(generate.call_count,1)
        second.refresh_from_db();self.assertEqual(second.pairs.count(),2)
        with patch("learning.providers.profile") as profile:
            call_command("refresh_examples",self.user.username,stdout=output)
        profile.assert_not_called()

    def test_judgment_precedence_and_time_boundary(self):
        """VOCAB-GRADING / UNIT-IDENTITY / CLOCK-BOUNDARY."""
        for duration, expected in [(11.99,"E"),(12,"E"),(12.01,"D")]:
            self.assertEqual(review.grade_units([{"outcome":"complete"}],duration,12),expected)
        for duration in [2,60]:
            self.assertEqual(review.grade_units([{"outcome":"partial"},{"outcome":"complete"}],duration,12),"C")
            self.assertEqual(review.grade_units([{"outcome":"partial"},{"outcome":"incorrect"}],duration,12),"B")
        self.ready_card()
        p=self.present(); self.assertEqual(p.snapshot["units"],1)
        a=self.spoken(p); before=Card.objects.get(pk=p.card_id).fsrs
        with patch("learning.providers.audio_assessment",side_effect=StageError("AUDIO_ASSESS","Missing unit")):
            try: work.process_assessment(a.pk,a.claim)
            except StageError as e: work.fail("assessment",a.pk,a.claim,e)
        a.refresh_from_db(); self.assertEqual(a.state,"failed"); self.assertEqual(a.transcript,"")
        self.assertEqual(Card.objects.get(pk=p.card_id).fsrs,before)

    def test_responses_refusal_envelope_never_scores_or_changes_progress(self):
        """R1 through the real worker flow: a completed envelope mixing a refusal part with valid
        grading JSON stays unassessed — one dispatched request, no score, no schedule change."""
        import httpx
        envelope={"status":"completed","output":[{"type":"message","role":"assistant","status":"completed",
            "content":[{"type":"output_text","text":json.dumps({"units":[
                {"id":1,"outcome":"complete","reason":"Complete fixture"}]})},
                {"type":"refusal","refusal":"I cannot grade this recording."}]}]}
        seen=[]
        original=httpx.AsyncClient
        card=self.ready_card(); p=self.present(card); before=Card.objects.get(pk=card.pk).fsrs
        a=self.spoken(p)
        with patch.dict(os.environ,{"AUDIO_ASSESS_API_MODE":"responses"}), \
                patch("learning.providers.httpx.AsyncClient",
                      side_effect=lambda **kw: original(transport=httpx.MockTransport(
                          lambda request: seen.append(request) or httpx.Response(200,json=envelope)),**kw)):
            with self.assertRaises(StageError) as error:
                work.process_assessment(a.pk,a.claim)
        self.assertEqual(len(seen),1)  # exactly one Responses request, no family fallback
        self.assertIn("valid JSON answer",str(error.exception))
        work.fail("assessment",a.pk,a.claim,error.exception)
        a.refresh_from_db()
        self.assertEqual((a.state,a.transcript),("failed",""))
        self.assertEqual(Card.objects.get(pk=card.pk).fsrs,before)
        self.assertEqual(ScoredReview.objects.count(),0)

    def test_pipeline_normalizes_assesses_and_cleans_on_commit(self):
        """AUDIO-NORMALIZE / AUDIO-COMMIT / RESTORE-AUDIO-REQUIRED."""
        self.ready_card(); a=self.spoken(self.present())
        with patch("learning.providers.audio_assessment",side_effect=StageError("AUDIO_ASSESS","Temporary failure")) as assessment:
            with self.assertRaises(StageError): work.process_assessment(a.pk,a.claim)
        self.assertEqual(assessment.call_count,1)
        a.refresh_from_db(); self.assertEqual(a.transcript,"")
        self.assertTrue((Path(self.folder.name)/a.audio_name).exists())
        with wave.open(str(Path(self.folder.name)/(a.audio_name+".wav")),"rb") as normalized:
            self.assertEqual((normalized.getnchannels(),normalized.getframerate(),normalized.getsampwidth()),(1,16000,2))
        work.fail("assessment",a.pk,a.claim,StageError("AUDIO_ASSESS","Temporary"))
        a=review.retry_attempt(a); a.state="processing"; a.save()
        units=[{"id":1,"outcome":"complete","reason":"The reference content was recalled."}]
        with patch("learning.providers.audio_assessment",return_value=(units,{"model":"fake-audio"})) as assessment:
            work.process_assessment(a.pk,a.claim)
            self.assertEqual(assessment.call_count,1)  # exactly one model request for this execution
        a.refresh_from_db(); self.assertEqual((a.state,a.grade,a.transcript,a.judge_provenance["model"]),("assessed","E","","fake-audio"))
        self.assertFalse((Path(self.folder.name)/a.audio_name).exists())
        self.assertEqual(ScoredReview.objects.count(),1)

        # New judgments display feedback without an empty transcript panel; replay makes no model call.
        with patch("learning.providers.audio_assessment") as assessment:
            result=self.client.get(reverse("status",args=[a.presentation_id])).json()
            assessment.assert_not_called()
        self.assertEqual((result["grade"],result["transcript"]),("E",""))
        self.assertIn("The reference content was recalled.",result["back_html"])
        self.assertNotIn('class="response-box"',result["back_html"])
        self.assertEqual(ScoredReview.objects.count(),1)

        # Previously saved transcripts remain visible, escaped and unchanged by result replay.
        a.transcript="four <script>legacy</script>"; a.save(update_fields=["transcript"])
        result=self.client.get(reverse("status",args=[a.presentation_id])).json()
        self.assertIn('class="transcript"',result["back_html"])
        self.assertIn("four &lt;script&gt;legacy&lt;/script&gt;",result["back_html"])
        a.refresh_from_db(); self.assertEqual(a.transcript,"four <script>legacy</script>")

    def test_exit_first_and_grade_first_are_atomic_terminal_winners(self):
        """EXIT-FIRST / GRADE-FIRST / RESTORE-COMMITTED."""
        card=self.ready_card(); a=self.spoken(self.present()); old=a.claim
        exited=review.exit_attempt(a)
        self.assertEqual(review.commit_grade(a.pk,old,"E",[],"late").state,"closed_unassessed")
        self.assertEqual(review.retry_attempt(exited).state,"closed_unassessed")
        self.assertFalse(ScoredReview.objects.exists())
        a=self.score(card)
        self.assertEqual(review.exit_attempt(a).grade,"E")
        self.assertEqual(review.commit_grade(a.pk,a.claim,"B",[],"duplicate").grade,"E")
        self.assertEqual(ScoredReview.objects.count(),1)

    def test_unconfirmed_upload_can_close_before_a_late_submission(self):
        self.ready_card();p=self.present()
        response=self.client.post(reverse("attempt_exit",args=[p.pk]))
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json()["state"],"closed_unassessed")
        late=review.submit(p,"speak",2,"late.audio")
        self.assertEqual(late.state,"closed_unassessed")
        self.assertFalse(ScoredReview.objects.exists())
        self.assertEqual(Attempt.objects.count(),1)

    def test_never_started_and_expired_execution_fencing(self):
        """NEVER-STARTED / EXPIRED-EXECUTION / AUDIO-TTL."""
        self.ready_card(); p=self.present(); a=review.submit(p,"speak",2,"missing.audio"); old=a.claim
        a.deadline=timezone.now()-timedelta(seconds=1); a.save()
        self.client.get(reverse("status",args=[p.pk])); a.refresh_from_db()
        self.assertEqual(a.state,"failed")
        self.assertNotEqual(a.claim,old)
        expiry=a.audio_expires_at; submitted=a.submitted_at
        (Path(self.folder.name)/a.audio_name).write_bytes(audio_bytes())
        a=review.retry_attempt(a)
        self.assertEqual((a.audio_expires_at,a.submitted_at),(expiry,submitted))
        self.assertEqual(review.commit_grade(a.pk,old,"E",[],"late").grade,"")
        a.state="failed"; a.audio_expires_at=timezone.now()-timedelta(seconds=1); a.save()
        self.assertEqual(review.retry_attempt(a).state,"failed")
        a.transcript="four"; a.save()
        # A saved transcript never re-enables a retry once the recording is gone.
        self.assertEqual(review.retry_attempt(a).state,"failed")

    def test_distinct_attempts_and_source_edit_fence(self):
        """TWO-ATTEMPTS / SOURCE-EDIT."""
        card=ready_card(self.deck); p1=self.present(); p2=review.next_question(self.user)
        a1=self.spoken(p1); a2=self.spoken(p2)
        review.commit_grade(a2.pk,a2.claim,"E",[],"winner")
        self.assertEqual(review.commit_grade(a1.pk,a1.claim,"E",[],"late").state,"closed_unassessed")
        self.assertEqual(ScoredReview.objects.count(),1)
        card.due=timezone.now()-timedelta(seconds=1); card.save(update_fields=["due"])
        p=self.present(); a=self.spoken(p)
        card=authoring.save_card(self.deck,"vocabulary",{**VOCAB,"word":"two plus three","explanation":"A different intended sense."},card)
        review.commit_grade(a.pk,a.claim,"E",[],"old source")
        card.refresh_from_db(); self.assertEqual(card.fsrs,{})
        self.assertEqual(ScoredReview.objects.count(),1)

    def test_pipeline_closes_stale_attempt_before_more_paid_work(self):
        self.ready_card(); first=self.spoken(self.present()); second=self.spoken(review.next_question(self.user))
        review.commit_grade(first.pk,first.claim,"E",[],"First committed")
        with patch("learning.providers.audio_assessment") as assessment:
            work.process_assessment(second.pk,second.claim)
        second.refresh_from_db()
        self.assertEqual(second.state,"closed_unassessed")
        assessment.assert_not_called()
        self.assertEqual(ScoredReview.objects.count(),1)

    def test_profile_dispatch_snapshot_retry_and_frozen_audio_requirement(self):
        import os
        self.ready_card();a=self.spoken(self.present());a.asr_provenance={"model":"original-asr"};a.save()
        seen=[]
        def interrupted(profile,*args,**kwargs):
            seen.append(profile.model)
            os.environ["AUDIO_ASSESS_MODEL"]="audio-next"
            raise StageError("AUDIO_ASSESS","Controlled interruption","transport")
        with patch.dict(os.environ,{"AUDIO_ASSESS_MODEL":"audio-dispatched","AUDIO_ASSESS_API_KEY":"test-only",
                "AUDIO_ASSESS_ENDPOINT":"https://provider.test/endpoint"}),patch("learning.providers.chat",side_effect=interrupted):
            with self.assertRaises(StageError):work.process_assessment(a.pk,a.claim)
        a.refresh_from_db();self.assertEqual(a.judge_provenance["model"],"audio-dispatched")
        self.assertEqual(seen,["audio-dispatched"])
        work.fail("assessment",a.pk,a.claim,StageError("AUDIO_ASSESS","Temporary","transport"))
        a=review.retry_attempt(a);a.state="processing";a.save()
        result={"units":[{"id":1,"outcome":"complete","reason":"Complete fixture"}]}
        with patch.dict(os.environ,{"AUDIO_ASSESS_MODEL":"audio-retry","AUDIO_ASSESS_API_KEY":"test-only",
                "AUDIO_ASSESS_ENDPOINT":"https://provider.test/endpoint"}),patch("learning.providers.chat",return_value=result) as chat:
            work.process_assessment(a.pk,a.claim)
            self.assertEqual(chat.call_count,1)  # one paid request per execution
        a.refresh_from_db();self.assertEqual(a.judge_provenance["model"],"audio-retry")
        self.assertEqual(a.asr_provenance,{"model":"original-asr"})

    def test_qwen_request_transports_the_whole_accepted_range_under_the_provider_inline_limit(self):
        """R7: Qwen's documented inline limit is an encoded Base64 string under 10MB, while the
        accepted 500-second recording normalizes to about 16MB of PCM. The documented one-request
        representation is MP3 (a documented input format) encoding of the same normalized audio."""
        import base64 as b64
        p=providers.profile("AUDIO_ASSESS")
        self.assertEqual(p.protocol,"qwen")
        seconds=500
        buffer=io.BytesIO()
        with wave.open(buffer,"wb") as fixture:
            fixture.setnchannels(1); fixture.setsampwidth(2); fixture.setframerate(16000)
            fixture.writeframes(b"\x00\x01"*16000*seconds)  # 500s mono 16kHz: ~16MB normalized PCM
        source=Path(self.folder.name)/(uuid.uuid4().hex+".audio.wav"); source.write_bytes(buffer.getvalue())
        self.assertGreater(source.stat().st_size,10*1000*1000)  # the WAV itself exceeds the documented limit
        mp3=providers.transcode_mp3(source,20)
        encoded=b64.b64encode(mp3).decode()
        self.assertLess(len(encoded),providers.QWEN_INLINE_LIMIT)
        self.assertFalse(Path(str(source)+".mp3").exists())  # encoding publishes no shared file
        part=providers.audio_part(p,mp3)
        self.assertEqual((part["input_audio"]["format"],part["input_audio"]["data"].startswith("data:audio/mpeg;base64,")),("mp3",True))
        with wave.open(str(source),"rb") as original:
            with tempfile.NamedTemporaryFile(suffix=".mp3") as check:
                check.write(mp3); check.flush()
                probe=subprocess.run(["ffprobe","-v","error","-show_entries","format=duration","-of","csv=p=0",check.name],
                    capture_output=True,text=True,check=True)
                self.assertAlmostEqual(float(probe.stdout.strip()),original.getnframes()/original.getframerate(),delta=1.0)
        # The guard keeps oversized payloads unscored even if encoding ever changes.
        with self.assertRaises(StageError):
            providers.audio_part(p,b"\0"*(providers.QWEN_INLINE_LIMIT+1))

    def test_unrelated_tasks_keep_base_empty_override_behavior(self):
        """P1: only AUDIO_ASSESS may replace explicit-empty endpoint/model overrides with provider defaults."""
        with patch.dict(os.environ,{"DEFINITION_ENDPOINT":"","DEFINITION_MODEL":"replacement-model",
                "DEFINITION_API_KEY":"test-only"}):
            with self.assertRaises(StageError):
                providers.profile("DEFINITION")  # base behavior: an empty endpoint fails configuration
        with patch.dict(os.environ,{"AUDIO_ASSESS_ENDPOINT":"","AUDIO_ASSESS_MODEL":"","AUDIO_ASSESS_API_KEY":"test-only",
                "AUDIO_ASSESS_PROVIDER":"doubao"}):
            audio=providers.profile("AUDIO_ASSESS")
            self.assertEqual((audio.endpoint,audio.model,audio.protocol),
                (providers.AUDIO_PROVIDERS["doubao"][audio.api_mode],providers.AUDIO_PROVIDERS["doubao"]["model"],"doubao"))

    def test_forgot_timeline_and_preserved_scheduler_memory(self):
        """SRS-TIMELINE / DELAY-ANCHOR / NEXT-REVIEW."""
        card=self.ready_card(); a=self.score(card,"B")
        card.refresh_from_db(); self.assertEqual((card.collection,card.streak),("Forgot",0))
        self.assertEqual(card.due,a.submitted_at+timedelta(minutes=1))
        with patch("learning.review.random.randint") as jitter:
            for streak,grade in [(1,"D"),(2,"E"),(3,"D")]:
                a=self.score(card,grade); card.refresh_from_db()
                self.assertEqual(card.streak,streak)
                self.assertTrue(card.fsrs["stability"]>0)
                if streak<3: self.assertEqual(card.due,a.submitted_at+timedelta(days=1))
            jitter.assert_not_called()
        self.assertEqual(card.collection,"Normal")
        self.score(card,"C"); card.refresh_from_db(); self.assertEqual(card.collection,"Normal")
        self.score(card,"B"); self.score(card,"E"); self.score(card,"C"); card.refresh_from_db()
        self.assertEqual((card.collection,card.streak),("Forgot",0))
        self.assertEqual(review.relative_due(timezone.now()-timedelta(seconds=1)),"Due now")

    def test_learning_d_uses_one_to_three_days_and_preserves_memory_and_replay(self):
        from fsrs import Card as MemoryCard,Rating,Scheduler,State
        for days in [1,2,3]:
            card=self.ready(self.vocabulary()) if days==2 else self.ready_card(word=f"First D fixture {days}?")
            with patch("learning.review.Scheduler",return_value=Scheduler(enable_fuzzing=False)),patch(
                    "learning.review.random.randint",return_value=days) as jitter:
                a=self.score(card,"D",duration=90)
                replay=review.commit_grade(a.pk,a.claim,"D",[],"Duplicate receipt")
                jitter.assert_called_once_with(1,3)
            card.refresh_from_db();event=ScoredReview.objects.get(attempt=a)
            expected,log=Scheduler(enable_fuzzing=False).review_card(
                MemoryCard(card_id=card.pk,due=a.submitted_at),Rating.Good,review_datetime=a.submitted_at)
            self.assertEqual(expected.due,a.submitted_at+timedelta(minutes=10))
            expected.due=a.submitted_at+timedelta(days=days)
            self.assertEqual(card.fsrs,json.loads(expected.to_json()))
            self.assertEqual(event.fsrs_log,json.loads(log.to_json()))
            self.assertEqual((card.due,a.next_due,event.next_due,replay.next_due),(expected.due,)*4)
            self.assertEqual((card.collection,card.review_count,card.progress_version),("Normal",1,1))
            self.assertEqual((card.fsrs["state"],card.fsrs["step"]),(State.Learning.value,1))
            self.assertEqual(ScoredReview.objects.filter(card=card).count(),1)

    def test_learning_d_after_c_changes_only_d_and_keeps_e_history_adaptive(self):
        from fsrs import Scheduler
        for grade,expected_days in [("D",2),("E",1)]:
            card=self.ready_card(word=f"Partial then {grade} fixture?")
            with patch("learning.review.Scheduler",return_value=Scheduler(enable_fuzzing=False)):
                first=self.score(card,"C")
                self.assertEqual(first.next_due,first.submitted_at+timedelta(minutes=1))
                with patch("learning.review.timezone.now",return_value=first.next_due),patch(
                        "learning.review.random.randint",return_value=2) as jitter:
                    result=self.score(card,grade,duration=90 if grade=="D" else 2)
                self.assertEqual(jitter.call_count,1 if grade=="D" else 0)
            self.assertEqual(result.next_due,result.submitted_at+timedelta(days=expected_days))
            first.refresh_from_db()
            self.assertEqual(first.next_due,first.submitted_at+timedelta(minutes=1))

    def test_mature_d_and_all_e_keep_native_fsrs_schedule(self):
        from datetime import datetime,timezone as tz
        from fsrs import Card as MemoryCard,Rating,Scheduler
        anchor=datetime(2030,1,20,12,tzinfo=tz.utc)
        for mature,grade in [(False,"E"),(True,"D"),(True,"E")]:
            card=self.ready_card(word=f"Native FSRS {mature}/{grade} fixture?")
            with patch("learning.review.Scheduler",return_value=Scheduler(enable_fuzzing=False)):
                if mature:
                    with patch("learning.review.timezone.now",return_value=anchor-timedelta(days=10)):
                        self.score(card,"E")
                    card.refresh_from_db();memory=MemoryCard.from_dict(card.fsrs)
                else:memory=MemoryCard(card_id=card.pk,due=anchor)
                expected,_=Scheduler(enable_fuzzing=False).review_card(memory,
                    Rating.Good if grade=="D" else Rating.Easy,review_datetime=anchor)
                with patch("learning.review.timezone.now",return_value=anchor),patch("learning.review.random.randint") as jitter:
                    result=self.score(card,grade,duration=90 if grade=="D" else 2)
                jitter.assert_not_called()
            card.refresh_from_db()
            self.assertEqual(result.next_due,expected.due)
            self.assertEqual(card.fsrs,json.loads(expected.to_json()))
            if mature:self.assertGreater(result.next_due-anchor,timedelta(days=3))
            else:self.assertEqual(result.next_due-anchor,timedelta(days=8))

    def test_actual_due_clock_all_eight_graduation_routes(self):
        from datetime import datetime, timezone as tz
        start=datetime(2030,1,1,12,tzinfo=tz.utc)
        for route in product("DE",repeat=3):
            card=self.ready_card(word="What is two plus two? Timeline fixture "+"".join(route))
            clock=start
            for index,grade in enumerate(["B",*route]):
                with patch("learning.review.timezone.now",return_value=clock):
                    p=self.present()
                    self.assertEqual(p.card_id,card.pk)
                    a=self.spoken(p)
                    result=review.commit_grade(a.pk,a.claim,grade,[],"Controlled timeline outcome")
                card.refresh_from_db()
                self.assertEqual(card.fsrs["last_review"],clock.isoformat())
                if index<3:
                    self.assertEqual(card.due,clock+(timedelta(minutes=1) if index==0 else timedelta(days=1)))
                else:
                    self.assertEqual(card.collection,"Normal")
                    self.assertEqual(card.streak,3)
                    self.assertEqual(card.fsrs["state"],2)
                clock=card.due

    def test_language_pairs_directions_and_actions_are_separate_dimensions(self):
        for target,native in authoring.LANGUAGE_PAIRS:
            for direction,action in product(["recognition","production"],["skip","forgot","speak"]):
                with self.subTest(target=target,native=native,direction=direction,action=action):
                    deck=Deck.objects.create(owner=self.user,name=f"{target}/{native}/{direction}/{action}")
                    card=authoring.save_card(deck,"vocabulary",{**VOCAB,"target_language":target,"native_language":native,
                        "word":"misunderstanding" if target=="English" else "malentendido"})
                    job=card.generation_jobs.get();job.state="processing";job.started_at=timezone.now();job.deadline=job.started_at+timedelta(seconds=300);job.save()
                    data={**PAIR}
                    if target=="Spanish": data.update(target_sentence="Un malentendido interrumpió la conversación.",target_highlight="malentendido",target_highlight_start=3)
                    if native=="Spanish": data.update(native_sentence="Un malentendido interrumpió la conversación.",native_highlight="malentendido",native_highlight_start=3)
                    work.save_pair(job.pk,job.claim,data,{"fixture":"controlled pair"});card.refresh_from_db()
                    card.direction_block=[direction,"production" if direction=="recognition" else "recognition"];card.save()
                    p=review.next_question(self.user,deck)
                    self.assertEqual(p.snapshot["language"],native if direction=="recognition" else target)
                    self.assertEqual(p.snapshot["direction"],direction)
                    if action=="speak":
                        a=self.spoken(p);a=review.commit_grade(a.pk,a.claim,"E",[],"Complete controlled fixture")
                    else:a=review.submit(p,action)
                    card.refresh_from_db()
                    self.assertEqual(card.direction_index,int(action=="speak"))
                    self.assertEqual(a.grade,"" if action=="skip" else "A" if action=="forgot" else "E")

    def test_short_sentence_and_invalid_audio_remain_whole_tasks(self):
        card=self.ready_card(word="Why did you postpone the meeting?")
        p=self.present();self.assertEqual(p.snapshot["units"],1)
        a=self.spoken(p)
        with patch("learning.providers.audio_assessment",return_value=([{"id":1,"outcome":"complete","reason":"Complete sentence"}],{})):
            work.process_assessment(a.pk,a.claim)
        a.refresh_from_db();self.assertEqual(a.grade,"E")
        path=Path(self.folder.name)/"invalid.audio";path.write_bytes(b"This is not an audio file")
        with self.assertRaises(StageError): work.normalize(path,timezone.now()+timedelta(seconds=10))
        for seconds in [500,501]:
            sample=Path(self.folder.name)/f"duration-{seconds}.audio"
            with wave.open(str(sample),"wb") as wav:
                wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(1000);wav.writeframes(b"\0\0"*(1000*seconds))
            if seconds==500:
                output=work.normalize(sample,timezone.now()+timedelta(seconds=20))
                with wave.open(str(output),"rb") as wav:self.assertEqual(wav.getnframes()/wav.getframerate(),500)
            else:
                with self.assertRaises(StageError):work.normalize(sample,timezone.now()+timedelta(seconds=20))
        path.write_bytes(b"")
        with path.open("wb") as output: output.truncate(50*1024*1024+1)
        with self.assertRaises(StageError): work.normalize(path,timezone.now()+timedelta(seconds=10))

    def test_skip_defers_for_thirty_minutes_without_changing_learning_progress(self):
        from datetime import datetime, timezone as tz
        start=datetime(2030,1,1,12,tzinfo=tz.utc)
        with patch("learning.review.timezone.now",return_value=start):
            card=self.ready(self.vocabulary())
            p=self.present()
            before=(card.due,card.fsrs,card.progress_version,card.collection,card.streak,card.direction_index)
            result=review.submit(p,"skip")
            card.refresh_from_db()
            self.assertEqual(card.deferred_until,start+timedelta(minutes=30))
            self.assertEqual((card.due,card.fsrs,card.progress_version,card.collection,card.streak,card.direction_index),before)
            self.assertIsNone(review.next_question(self.user,self.deck))
            self.assertIsNone(review.next_question(self.user))
            self.assertEqual(review.submit(p,"forgot").pk,result.pk)
            self.assertEqual(ScoredReview.objects.count(),0)
            self.client.force_login(self.user)
            response=self.client.get(reverse("status",args=[p.pk]))
            self.assertIn("30 minutes",response.json()["back_html"])
        with patch("learning.review.timezone.now",return_value=start+timedelta(minutes=29,seconds=59)):
            self.assertFalse(review.queue(self.user,self.deck).exists())
        with patch("learning.review.timezone.now",return_value=start+timedelta(minutes=30)):
            next_p=review.next_question(self.user,self.deck)
            self.assertNotEqual(next_p.pk,p.pk)
            self.assertEqual((next_p.card_id,next_p.snapshot["direction"],next_p.snapshot["pair_id"]),
                (p.card_id,p.snapshot["direction"],p.snapshot["pair_id"]))
            card.refresh_from_db()
            self.assertEqual(card.deferred_until,start+timedelta(minutes=30))

    def test_new_cards_are_random_and_only_displayed_question_is_fixed(self):
        state=random.getstate();self.addCleanup(random.setstate,state);random.seed(17)
        cards=[self.ready_card(word=f"Imported card {index}") for index in range(12)]
        imported=[card.pk for card in cards]
        before=list(self.deck.cards.values("pk","due","fsrs","review_count","progress_version"))
        orders=[list(review.queue(self.user,self.deck).values_list("pk",flat=True)) for _ in range(3)]
        for order in orders:self.assertCountEqual(order,imported)
        self.assertNotEqual(orders[0],orders[1])
        self.assertNotEqual(orders[0],imported)
        p=self.present()
        for _ in range(3):self.assertEqual(self.present().pk,p.pk)
        self.assertEqual(list(self.deck.cards.values("pk","due","fsrs","review_count","progress_version")),before)

    def test_queue_preserves_review_due_order_and_candidate_scope(self):
        now=timezone.now()
        forgot=[self.ready_card(word=f"Forgot {index}") for index in range(3)]
        reviewed=[self.ready_card(word=f"Reviewed {index}") for index in range(3)]
        for cards,collection in [(forgot,"Forgot"),(reviewed,"Normal")]:
            for card,minutes in zip(cards,[1,2,2]):
                Card.objects.filter(pk=card.pk).update(collection=collection,review_count=1,due=now-timedelta(minutes=minutes))
        unseen=[self.ready_card(word=f"New {index}") for index in range(5)]
        future=self.ready_card(word="Future Normal")
        future_forgot=self.ready_card(word="Future Forgot")
        paused=self.ready_card(word="Paused card")
        Card.objects.filter(pk__in=[future.pk,future_forgot.pk]).update(due=now+timedelta(days=1))
        Card.objects.filter(pk=future_forgot.pk).update(collection="Forgot",review_count=1)
        Card.objects.filter(pk=paused.pk).update(deferred_until=now+timedelta(minutes=30))
        self.vocabulary()
        archived=self.ready_card(word="Archived card");authoring.archive_card(archived,True)
        other_deck=Deck.objects.create(owner=self.user,name="Another active deck")
        other_card=ready_card(other_deck)
        private_deck=Deck.objects.create(owner=self.other,name="Private")
        private_card=ready_card(private_deck)
        archived_deck=Deck.objects.create(owner=self.user,name="Archived deck",archived=True)
        Card.objects.create(deck=archived_deck,kind="vocabulary",identity="archived-deck-fixture",ready=True,
                            word="archived fixture",explanation="",target_language="English",native_language="Chinese")
        ids=list(review.queue(self.user,self.deck).values_list("pk",flat=True))
        expected=[cards[index].pk for cards in [forgot,reviewed] for index in [1,2,0]]
        self.assertEqual(ids[:6],expected)
        self.assertCountEqual(ids[6:],[card.pk for card in unseen])
        all_ids=list(review.queue(self.user).values_list("pk",flat=True))
        self.assertCountEqual(all_ids,ids+[other_card.pk])
        self.assertNotIn(private_card.pk,all_ids)

    def test_new_ready_cards_join_without_changing_displayed_question(self):
        for index in range(6): self.ready_card(word=f"Ready card {index}")
        waiting=self.vocabulary()
        before=list(review.queue(self.user,self.deck).values_list("pk",flat=True))
        self.assertNotIn(waiting.pk,before)
        p=self.present();frozen=(p.pk,p.snapshot,p.budget,p.created_at)
        self.client.get(reverse("presentation",args=[p.pk]))
        self.ready(waiting)
        self.assertCountEqual(list(review.queue(self.user,self.deck).values_list("pk",flat=True)),before+[waiting.pk])
        resumed=self.present()
        self.assertEqual((resumed.pk,resumed.snapshot,resumed.budget,resumed.created_at),frozen)
        self.assertTrue(resumed.clock_claimed)
        self.assertEqual(Presentation.objects.count(),1)

    def test_empty_practice_rechecks_ready_cards_and_snoozed_availability(self):
        waiting=self.vocabulary()
        url=reverse("practice")+f"?deck={self.deck.pk}"
        response=self.client.get(url)
        self.assertContains(response,"Nothing to practice right now.")
        self.ready(waiting)
        response=self.client.get(url)
        p=self.present()
        self.assertRedirects(response,reverse("presentation",args=[p.pk]))
        review.submit(p,"skip")
        response=self.client.get(url)
        self.assertContains(response,"Nothing to practice right now.")
        self.assertEqual(response.context["due_count"],0)
        self.assertIn("min",response.context["next_review"])
        response=self.client.get(reverse("dashboard"))
        self.assertNotContains(response,"Start a new run")
        self.assertNotContains(response,"Finished this run")
        self.assertRedirects(self.client.get(f"/runs/{uuid.uuid4()}/"),reverse("dashboard"))
        self.assertEqual(self.client.get(reverse("practice")+"?deck=invalid").status_code,404)

    def test_unassessed_exit_is_idempotent_and_stale_work_cannot_snooze_new_progress(self):
        card=self.ready_card()
        first=self.spoken(self.present())
        other=self.spoken(review.next_question(self.user))
        reviewed=review.commit_grade(first.pk,first.claim,"B",[],"Wrong fixture")
        card.refresh_from_db();self.assertIsNone(card.deferred_until)
        review.exit_attempt(other)
        card.refresh_from_db();self.assertIsNone(card.deferred_until)
        self.assertEqual(card.due,reviewed.next_due)
        Card.objects.filter(pk=card.pk).update(due=timezone.now()-timedelta(seconds=1))
        current=self.spoken(self.present())
        self.assertEqual(review.next_question(self.user,self.deck).pk,current.presentation_id)
        review.exit_attempt(current);card.refresh_from_db();deadline=card.deferred_until
        self.assertIsNotNone(deadline)
        review.exit_attempt(current);card.refresh_from_db()
        self.assertEqual(card.deferred_until,deadline)
        self.assertEqual(ScoredReview.objects.count(),1)

    def test_marked_positions_survive_storage_and_both_review_directions(self):
        from learning.providers import validate_pair
        data=validate_pair({"target_sentence":"I use a computer to <focus>compute</focus> the total.",
            "native_sentence":"我用计算机<focus>计算</focus>总数。"},"compute","Chinese")
        for direction in ["recognition","production"]:
            card=self.vocabulary(word="compute",explanation="Calculate a result using numbers.")
            job=card.generation_jobs.get();job.state="processing";job.started_at=timezone.now()
            job.deadline=job.started_at+timedelta(seconds=300);job.save()
            pair=work.save_pair(job.pk,job.claim,data,{"model":"controlled fixture"})
            card.refresh_from_db()
            card.direction_block=[direction,"production" if direction=="recognition" else "recognition"];card.save()
            p=self.present(card)
            expected=('I use a computer to <strong class="target-word">compute</strong> the total.'
                if direction=="recognition" else '我用计算机<strong class="target-word">计算</strong>总数。')
            self.assertEqual(p.snapshot["question_html"],expected)
            self.assertEqual(p.snapshot["highlight_start"],pair.target_highlight_start if direction=="recognition" else pair.native_highlight_start)
            self.assertContains(self.client.get(reverse("presentation",args=[p.pk])),expected,html=True)
            self.assertEqual(card.review_count,0)
            card.archived=True;card.save(update_fields=["archived"])
            self.deck=Deck.objects.create(owner=self.user,name="Next direction")

    def test_normal_direction_waits_for_complete_recall(self):
        for direction,last in product(["recognition","production"],"DE"):
            with self.subTest(direction=direction,last=last):
                other="production" if direction=="recognition" else "recognition"
                card=self.ready(self.vocabulary(word=f"normal-{direction}-{last}"))
                index=0 if last=="D" else 1
                card.direction_block=[direction,other] if index==0 else [other,direction]
                card.direction_index=index;card.save()
                pair=card.active_pair_id;now=timezone.now();previous=None
                for grade in ["C","C",last]:
                    with patch("learning.review.timezone.now",return_value=now):
                        p=review.next_question(self.user,self.deck)
                        self.assertEqual((p.snapshot["direction"],p.snapshot["pair_id"]),(direction,pair))
                        if previous:self.assertNotEqual(p.pk,previous.pk)
                        a=self.spoken(p);review.commit_grade(a.pk,a.claim,grade,[],"Controlled recall")
                        card.refresh_from_db()
                        self.assertIsNone(review.next_question(self.user,self.deck))
                    self.assertEqual(card.collection,"Normal")
                    if grade=="C":
                        self.assertEqual((card.direction_index,card.cue_direction,card.cue_pair_id),(index,direction,pair))
                        self.assertEqual(card.due,a.submitted_at+timedelta(minutes=1))
                    else:
                        self.assertEqual((card.direction_index,card.cue_direction,card.cue_pair_id),(index+1,"",None))
                    now=card.due;previous=p
                self.assertEqual(card.generation_jobs.filter(mode="rotation").count(),int(last=="E"))
                due=card.due
                with patch("learning.review.timezone.now",return_value=now),patch(
                        "learning.review.random.sample",return_value=[other,direction]) as shuffle:
                    following=review.next_question(self.user,self.deck)
                self.assertEqual(following.snapshot["direction"],other)
                self.assertEqual(shuffle.call_count,int(index==1))
                card.refresh_from_db();self.assertEqual((card.due,card.review_count),(due,3))
                card.archived=True;card.save(update_fields=["archived"])

    def test_forgot_direction_stays_locked_until_graduation(self):
        for direction,entry,last in product(["recognition","production"],"AB","DE"):
            with self.subTest(direction=direction,entry=entry,last=last):
                other="production" if direction=="recognition" else "recognition"
                card=self.ready(self.vocabulary(word=f"forgot-{direction}-{entry}-{last}"))
                index=0 if entry=="A" else 1
                card.direction_block=[direction,other] if index==0 else [other,direction]
                card.direction_index=index;card.save()
                pair=card.active_pair_id;now=timezone.now();streak=0
                grades=[entry,"D","E","C","D",entry,"E","D",last]
                for position,grade in enumerate(grades):
                    with patch("learning.review.timezone.now",return_value=now):
                        p=review.next_question(self.user,self.deck)
                        self.assertEqual((p.snapshot["direction"],p.snapshot["pair_id"]),(direction,pair))
                        if grade=="A":a=review.submit(p,"forgot")
                        else:
                            a=self.spoken(p);a=review.commit_grade(a.pk,a.claim,grade,[],"Controlled reinforcement")
                        review.commit_grade(a.pk,a.claim,grade,[],"Duplicate receipt")
                        card.refresh_from_db()
                        self.assertIsNone(review.next_question(self.user,self.deck))
                    streak=streak+1 if grade in "DE" else 0
                    self.assertEqual((card.streak,card.review_count),(streak,position+1))
                    if streak<3:
                        self.assertEqual(card.collection,"Forgot")
                        self.assertEqual((card.direction_index,card.cue_direction,card.cue_pair_id),(index,direction,pair))
                        interval=timedelta(days=1) if grade in "DE" else timedelta(minutes=1)
                        self.assertEqual(card.due,a.submitted_at+interval)
                        self.assertFalse(card.generation_jobs.filter(mode="rotation").exists())
                    else:
                        self.assertEqual(card.collection,"Normal")
                        self.assertEqual((card.direction_index,card.cue_direction,card.cue_pair_id),(index+1,"",None))
                    now=card.due
                self.assertEqual(card.generation_jobs.filter(mode="rotation").count(),int(last=="E"))
                self.assertEqual(ScoredReview.objects.filter(card=card).count(),len(grades))
                with patch("learning.review.timezone.now",return_value=now),patch(
                        "learning.review.random.sample",return_value=[other,direction]):
                    following=review.next_question(self.user,self.deck)
                self.assertEqual(following.snapshot["direction"],other)
                card.archived=True;card.save(update_fields=["archived"])

    def test_incomplete_direction_survives_neutral_actions_and_stale_tabs(self):
        card=self.ready(self.vocabulary());card.direction_block=["recognition","production"];card.save()
        self.score(card,"C");card.refresh_from_db()
        p=self.present(card);other_scope=review.next_question(self.user)
        card.refresh_from_db()
        before=(card.fsrs,card.due,card.collection,card.streak,card.direction_index,card.review_count,card.progress_version)
        a=self.spoken(p)
        work.fail("assessment",a.pk,a.claim,StageError("AUDIO_ASSESS","Controlled outage","transport"))
        a=review.retry_attempt(a);review.exit_attempt(a)
        card.refresh_from_db();at=card.deferred_until
        for action in ["skip","speak"]:
            with patch("learning.review.timezone.now",return_value=at):
                p=review.next_question(self.user,self.deck)
                self.assertEqual(p.snapshot["direction"],"recognition")
                self.assertEqual(p.snapshot["pair_id"],card.active_pair_id)
                if action=="skip":review.submit(p,"skip")
                else:
                    a=self.spoken(p);review.commit_grade(a.pk,a.claim,"D",[],"Complete after interruption")
            card.refresh_from_db();at=card.deferred_until
            if action=="skip":
                self.assertEqual((card.fsrs,card.due,card.collection,card.streak,card.direction_index,
                    card.review_count,card.progress_version),before)
        stale=review.submit(other_scope,"forgot")
        self.assertEqual(stale.state,"closed_unassessed")
        card.refresh_from_db()
        self.assertEqual((card.direction_index,card.review_count),(1,2))
        self.assertIsNone(card.deferred_until)
        self.assertEqual(ScoredReview.objects.filter(card=card).count(),2)

    def test_direction_slots_and_pair_lock_race(self):
        """DIRECTION-BLOCK / PAIR-ROTATION / PAIR-LOCK-RACE."""
        card=self.ready(self.vocabulary()); original=card.active_pair_id
        self.score(card,"E"); card.refresh_from_db()
        job=card.generation_jobs.get(mode="rotation",state="queued")
        p=self.present(card); frozen=p.snapshot.copy(); version=card.progress_version
        review.submit(p,"skip")
        job.state="processing"; job.started_at=timezone.now(); job.deadline=job.started_at+timedelta(seconds=300); job.save()
        candidate=work.save_pair(job.pk,job.claim,{**PAIR,"target_sentence":"Another misunderstanding arose."},{})
        card.refresh_from_db(); self.assertEqual((card.active_pair_id,card.progress_version),(original,version))
        with patch("learning.review.timezone.now",return_value=timezone.now()+timedelta(minutes=30)):
            p=self.present(); self.assertEqual(p.snapshot["pair_id"],original); self.assertEqual(p.snapshot["direction"],frozen["direction"])
            a=self.spoken(p); result=review.commit_grade(a.pk,a.claim,"D",[],"Valid old question")
        self.assertEqual(result.grade,"D")
        card.refresh_from_db(); self.assertIsNone(card.rotation_token)
        self.assertNotEqual(candidate.pk,card.active_pair_id)
        self.assertEqual(card.direction_index,2)

    def test_pair_activation_before_question_preserves_progress(self):
        card=self.ready(self.vocabulary()); self.score(card,"E"); card.refresh_from_db()
        job=card.generation_jobs.get(mode="rotation",state="queued"); job.state="processing"; job.started_at=timezone.now(); job.deadline=job.started_at+timedelta(seconds=300); job.save()
        pair=work.save_pair(job.pk,job.claim,{**PAIR,"target_sentence":"Another misunderstanding arose."},{})
        before=(card.fsrs,card.progress_version,card.collection,card.streak,card.direction_index,ScoredReview.objects.count())
        card.due=timezone.now()-timedelta(seconds=1); card.save(update_fields=["due"])
        p=self.present(); card.refresh_from_db()
        self.assertEqual(p.snapshot["pair_id"],pair.pk)
        self.assertEqual((card.fsrs,card.progress_version,card.collection,card.streak,card.direction_index,ScoredReview.objects.count()),before)

    def test_forgot_rotation_third_d_vs_e(self):
        for last in ["D","E"]:
            card=self.ready(self.vocabulary(word="word-"+last)); self.score(card,"B")
            for grade in ["E","E",last]:
                self.score(card,grade); card.refresh_from_db()
                self.assertEqual(bool(card.rotation_token),card.collection=="Normal" and grade=="E")

    def test_independent_same_word_cards_preserve_other_progress(self):
        first=self.ready(self.vocabulary(word="bank",explanation="Land beside a river"))
        second=self.ready(self.vocabulary(word="bank",explanation="A financial institution"))
        p=self.present()
        untouched=second if p.card_id==first.pk else first
        before=(untouched.fsrs,untouched.due,untouched.active_pair_id,untouched.deferred_until)
        a=self.spoken(p);review.commit_grade(a.pk,a.claim,"E",[],"Complete fixture")
        untouched.refresh_from_db()
        self.assertEqual((untouched.fsrs,untouched.due,untouched.active_pair_id,untouched.deferred_until),before)

    def test_format_only_edits_preserve_progress(self):
        card=self.ready_card()
        self.score(card)
        card.refresh_from_db();before=(card.source_version,card.progress_version,card.fsrs)
        wrapped=f"**{card.explanation}**"
        card=authoring.save_card(self.deck,"vocabulary",{**VOCAB,"word":card.word,"explanation":wrapped},card)
        self.assertEqual((card.source_version,card.progress_version,card.fsrs),before)

    def test_archive_restore_does_not_revive_old_execution(self):
        card=self.ready_card(); a=self.spoken(self.present()); due=card.due
        authoring.archive_card(card,True); card.refresh_from_db()
        authoring.archive_card(card,False); card.refresh_from_db()
        self.assertEqual(card.due,due)
        self.assertEqual(review.commit_grade(a.pk,a.claim,"E",[],"old").state,"closed_unassessed")
        self.assertEqual(ScoredReview.objects.count(),0)

    def test_restore_without_audio_rejects_transcript_only_retry(self):
        """RESTORE-NO-AUDIO logical state; real backup drill is separate."""
        self.ready_card(); a=self.spoken(self.present()); work.cleanup_attempt_audio(a)
        with self.assertRaises(StageError): work.process_assessment(a.pk,a.claim)
        work.fail("assessment",a.pk,a.claim,StageError("audio","Missing recording"))
        self.assertEqual(review.retry_attempt(a).state,"failed")
        a.refresh_from_db(); a.transcript="four"; a.save()
        self.assertEqual(review.retry_attempt(a).state,"failed")

    def test_timing_frozen_through_retry_and_schedule_uses_receipt(self):
        self.ready_card(); a=self.spoken(self.present(),11); anchor=a.submitted_at
        work.fail("assessment",a.pk,a.claim,StageError("AUDIO_ASSESS","temporary"))
        a=review.retry_attempt(a)
        self.assertEqual((a.duration,a.submitted_at),(11,anchor))
        result=review.commit_grade(a.pk,a.claim,"B",[],"wrong")
        self.assertEqual(result.next_due,anchor+timedelta(minutes=1))

    def test_database_only_retry_reuses_judgment_and_fuzzed_candidate(self):
        original=Card.save
        from fsrs import Scheduler
        units=[{"id":1,"outcome":"complete","reason":"Complete fixture"}]
        for index,(grade,duration) in enumerate([("E",2),("D",90)],1):
            self.ready_card(word=f"Database retry {grade} fixture?");a=self.spoken(self.present(),duration)
            calls=[]
            def save(card,*args,**kwargs):
                calls.append(card.pk)
                if len(calls)==1:raise OperationalError("database is locked")
                return original(card,*args,**kwargs)
            with patch("learning.providers.audio_assessment",return_value=(units,{})) as assessment,patch.object(Card,"save",save),patch(
                    "learning.review.Scheduler",wraps=Scheduler) as schedule,patch("learning.review.random.randint",return_value=2) as jitter:
                work.process_assessment(a.pk,a.claim)
            self.assertEqual(assessment.call_count,1);self.assertEqual(schedule.call_count,1)
            self.assertEqual(jitter.call_count,1 if grade=="D" else 0)
            a.refresh_from_db();self.assertEqual((a.state,a.grade),("assessed",grade))
            self.assertEqual(a.transcript,"")
            if grade=="D":self.assertEqual(a.next_due,a.submitted_at+timedelta(days=2))
            self.assertEqual(ScoredReview.objects.count(),index)

    def test_ownership_all_surfaces_and_post_csrf(self):
        card=self.ready_card(); p=self.present(); job=self.vocabulary().generation_jobs.get()
        self.client.force_login(self.other)
        for name,args in [("deck",[self.deck.pk]),("card",[card.pk]),("presentation",[p.pk]),("status",[p.pk]),
                          ("deck_edit",[self.deck.pk]),("csv_import",[self.deck.pk])]:
            self.assertEqual(self.client.get(reverse(name,args=args)).status_code,404,name)
        for name,args in [("card_archive",[card.pk]),("deck_archive",[self.deck.pk]),("generation_retry",[job.pk]),
                          ("action",[p.pk]),("attempt_exit",[p.pk]),("attempt_retry",[p.pk]),("restart_question",[p.pk])]:
            self.assertEqual(self.client.post(reverse(name,args=args)).status_code,404,name)
        secured=Client(enforce_csrf_checks=True); secured.force_login(self.user)
        self.assertEqual(secured.post(reverse("action",args=[p.pk]),{"action":"forgot"}).status_code,403)

    def test_metrics_history_and_all_pages_render(self):
        """ACCOUNT-METRICS / MARKDOWN-UI supporting-page rendering."""
        card=self.ready_card(); self.score(card,"E"); self.score(card,"B")
        p=self.present(card); review.submit(p,"skip")
        authoring.archive_card(card,True)
        response=self.client.get(reverse("statistics")+"?window=all")
        self.assertEqual((response.context["distinct"],response.context["total"],response.context["accuracy"]),(1,2,50))
        self.assertEqual(response.context["due_count"],0)
        for name,args in [("dashboard",[]),("library",[]),("deck",[self.deck.pk]),("card",[card.pk]),
                          ("card_create",[self.deck.pk]),("csv_import",[self.deck.pk]),("statistics",[])]:
            self.assertEqual(self.client.get(reverse(name,args=args)).status_code,200,name)
        self.client.logout(); self.assertEqual(self.client.get(reverse("login")).status_code,200)

    # Manual example regeneration (learner-requested pair replacement).
    MANUAL_CANDIDATE={"target_sentence":"A fresh <focus>misunderstanding</focus> surfaced at work.",
                      "native_sentence":"工作上出现了一个新的<focus>误会</focus>。"}
    AUTO_CANDIDATE={"target_sentence":"Their <focus>misunderstanding</focus> delayed the meeting.",
                    "native_sentence":"他们的<focus>误会</focus>推迟了会议。"}

    def manual_regeneration(self, card):
        response=self.client.post(reverse("example_regenerate",args=[card.pk]),
            {"source_version":card.source_version,"pair_id":card.active_pair_id},follow=True)
        self.assertContains(response,"being prepared")
        return card.generation_jobs.filter(mode="manual").order_by("-requested_at","-pk").first()

    def claim_manual(self, job):
        job.state="processing";job.started_at=timezone.now();job.deadline=job.started_at+timedelta(seconds=300);job.save()
        return job

    def run_pipeline(self, job, candidate):
        calls=[]
        def chat(profile,rules,payload):
            calls.append((profile.task,payload))
            return candidate if profile.task=="GENERATOR" else {"verdict":"accept","issues":[],"pair":candidate}
        with patch.dict(os.environ,{"GENERATOR_API_KEY":"env-placeholder","EXAMPLE_REVIEWER_API_KEY":"env-placeholder"}),\
                patch("learning.providers.chat",side_effect=chat):
            work.process_generation(job.pk,job.claim)
        return calls

    def test_manual_regeneration_request_visibility_and_fences(self):
        card=self.ready(self.vocabulary())
        html=self.client.get(reverse("card",args=[card.pk])).content.decode()
        self.assertIn("Regenerate examples",html)
        self.assertIn(f'name="source_version" value="{card.source_version}"',html)
        self.assertIn(f'name="pair_id" value="{card.active_pair_id}"',html)
        plain=self.vocabulary(word="plain not ready")  # not Ready: no regeneration button or accepted request
        self.assertNotIn("Regenerate examples",self.client.get(reverse("card",args=[plain.pk])).content.decode())
        self.assertEqual(self.client.get(reverse("example_regenerate",args=[card.pk])).status_code,405)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("card",args=[card.pk])).status_code,404)
        self.assertEqual(self.client.post(reverse("example_regenerate",args=[card.pk]),
            {"source_version":card.source_version,"pair_id":card.active_pair_id}).status_code,404)
        self.client.force_login(self.user)
        unsafe=Client(enforce_csrf_checks=True);unsafe.force_login(self.user)
        self.assertEqual(unsafe.post(reverse("example_regenerate",args=[card.pk]),
            {"source_version":card.source_version,"pair_id":card.active_pair_id}).status_code,403)
        preparing=self.vocabulary(word="preparing")  # not ready yet and no active pair
        deckless_deck=Deck.objects.create(owner=self.user,name="Archived deck")
        in_archived_deck=self.ready(authoring.save_card(deckless_deck,"vocabulary",dict(VOCAB,word="archived-deck")))
        authoring.archive_deck(deckless_deck,True)
        archived=self.ready(self.vocabulary(word="archived"));authoring.archive_card(archived,True)
        fences=[(card.pk,{"source_version":card.source_version+1,"pair_id":card.active_pair_id}),
                (card.pk,{"source_version":card.source_version,"pair_id":card.active_pair_id+1}),
                (card.pk,{}),(plain.pk,{"source_version":1,"pair_id":1}),
                (preparing.pk,{"source_version":preparing.source_version,"pair_id":12345}),
                (archived.pk,{"source_version":archived.source_version,"pair_id":archived.active_pair_id}),
                (in_archived_deck.pk,{"source_version":in_archived_deck.source_version,"pair_id":in_archived_deck.active_pair_id})]
        for card_id,data in fences:
            self.assertEqual(self.client.post(reverse("example_regenerate",args=[card_id]),data).status_code,302)
        response=self.client.post(reverse("example_regenerate",args=[card.pk]),
            {"source_version":card.source_version+1,"pair_id":card.active_pair_id},follow=True)
        self.assertContains(response,"out of date")
        readiness=self.client.post(reverse("example_regenerate",args=[preparing.pk]),
            {"source_version":preparing.source_version,"pair_id":12345},follow=True)
        self.assertContains(readiness,"Only a Ready Vocabulary card")
        self.assertEqual(GenerationJob.objects.filter(mode="manual").count(),0)

    def test_manual_regeneration_coalesces_duplicates_and_retry_keeps_identity(self):
        card=self.ready(self.vocabulary())
        data={"source_version":card.source_version,"pair_id":card.active_pair_id}
        self.assertTrue(self.client.post(reverse("example_regenerate",args=[card.pk]),data))
        job=card.generation_jobs.get(mode="manual")
        self.client.post(reverse("example_regenerate",args=[card.pk]),data)
        self.assertEqual(card.generation_jobs.filter(mode="manual").count(),1)
        # A matching failure directs the learner to the explicit retry instead of a parallel request.
        work.fail("generation",job.pk,job.claim,StageError("GENERATOR","Temporary provider failure","transport"))
        response=self.client.post(reverse("example_regenerate",args=[card.pk]),data,follow=True)
        self.assertContains(response,"Try again")
        self.assertEqual(card.generation_jobs.filter(mode="manual").count(),1)
        self.client.post(reverse("generation_retry",args=[job.pk]))
        job.refresh_from_db()
        self.assertEqual((job.state,job.execution,job.source_version,job.provenance["requested_pair_id"]),
                         ("queued",2,card.source_version,card.active_pair_id))
        # A completed replacement permits a fresh request bound to the new pair.
        self.claim_manual(job)
        pair=work.save_pair(job.pk,job.claim,
            {"target_sentence":"An unrelated scene used the word loosely.","target_highlight":"word","target_highlight_start":27,
             "native_sentence":"他随意用了这个词。","native_highlight":"词","native_highlight_start":4},{"model":"test"})
        card.refresh_from_db()
        self.assertEqual(card.active_pair_id,pair.pk)
        self.client.post(reverse("example_regenerate",args=[card.pk]),
            {"source_version":card.source_version,"pair_id":card.active_pair_id},follow=True)
        self.assertEqual(card.generation_jobs.filter(mode="manual").count(),2)
        self.assertEqual(card.generation_jobs.filter(mode="manual",provenance__requested_pair_id=pair.pk).count(),1)

    def test_manual_regeneration_pipeline_applies_and_preserves_everything(self):
        card=self.ready(self.vocabulary())
        p=self.present(card)  # an open practice question holds the current pair
        card.refresh_from_db()
        frozen=p.snapshot.copy();old_pair_id=card.active_pair_id
        before={key:getattr(card,key) for key in ["fsrs","due","deferred_until","collection","streak","review_count",
            "source_version","progress_version","direction_block","direction_index","cue_direction","rotation_token"]}
        job=self.claim_manual(self.manual_regeneration(card))
        calls=self.run_pipeline(job,self.MANUAL_CANDIDATE)
        self.assertEqual([task for task,_ in calls],["GENERATOR","EXAMPLE_REVIEWER"])
        self.assertEqual(calls[0][1]["previous_pair"],{"target_sentence":PAIR["target_sentence"],
                                                       "native_sentence":PAIR["native_sentence"]})
        job.refresh_from_db();card.refresh_from_db()
        pair=job.result
        self.assertEqual(job.state,"done")
        self.assertEqual(job.provenance["requested_pair_id"],old_pair_id)
        self.assertEqual(card.active_pair_id,pair.pk)
        self.assertEqual(card.pairs.count(),2)  # exactly one corrected revision
        self.assertEqual(pair.provenance["corrects_pair_id"],old_pair_id)
        self.assertEqual(pair.provenance["reviewer"]["verdict"],"accept")
        self.assertEqual(pair.provenance["prompt_version"],PROMPT_VERSIONS["GENERATOR"])
        self.assertEqual(pair.provenance["reviewer"]["prompt_version"],PROMPT_VERSIONS["EXAMPLE_REVIEWER"])
        self.assertEqual({key:getattr(card,key) for key in before},before)
        self.assertTrue(card.ready)
        self.assertTrue(review.valid_presentation(p))
        self.assertEqual(review.next_question(self.user,self.deck).pk,p.pk)
        review.submit(p,"skip")
        p.refresh_from_db();self.assertEqual(p.snapshot,frozen)
        with patch("learning.review.timezone.now",return_value=timezone.now()+timedelta(minutes=31)):
            fresh=self.present()
        self.assertEqual(fresh.snapshot["pair_id"],pair.pk)
        self.assertEqual(ScoredReview.objects.count(),0)

    def test_manual_work_and_rotation_stay_independent_through_both_orders(self):
        card=self.ready(self.vocabulary())
        p1=self.present(card)
        self.score(card,"E");card.refresh_from_db()
        token=card.rotation_token
        p2=self.present(card);card.refresh_from_db()  # a held question locks the current pair
        job=self.claim_manual(self.manual_regeneration(card))
        # Qualifying Quick recall during manual work still triggers automatic rotation and spares the manual job.
        self.assertEqual(self.score(card,"E").state,"assessed")
        card.refresh_from_db()
        self.assertEqual(card.generation_jobs.filter(mode="rotation",state="queued").count(),1)
        self.assertNotEqual(card.rotation_token,token)
        job.refresh_from_db();self.assertEqual(job.state,"processing")  # scoring leaves claimed manual work alone
        # Manual completion first: it applies immediately while preserving the newer automatic intent.
        token2=card.rotation_token
        self.run_pipeline(job,self.MANUAL_CANDIDATE)
        job.refresh_from_db();card.refresh_from_db()
        self.assertEqual(job.state,"done")
        self.assertEqual(card.active_pair_id,job.result_id)
        self.assertEqual(card.rotation_token,token2)
        self.assertEqual(card.generation_jobs.filter(mode="rotation",state="queued").count(),1)
        self.assertEqual(card.pairs.count(),2)
        # The learner is presented the manual pair while the automatic candidate is still queued.
        practiced=self.present(card)
        self.assertEqual(practiced.snapshot["pair_id"],job.result_id)
        auto=card.generation_jobs.get(mode="rotation",state="queued")
        self.claim_manual(auto)
        self.run_pipeline(auto,self.AUTO_CANDIDATE)
        auto.refresh_from_db();card.refresh_from_db()
        self.assertEqual(auto.state,"done")
        self.assertEqual(card.active_pair_id,job.result_id)
        self.assertTrue(review.valid_presentation(practiced))
        # Scoring the manual pair cancels the parked candidate and triggers a fresh rotation normally.
        self.assertEqual(self.score(card,"E").state,"assessed")
        auto.refresh_from_db();card.refresh_from_db()
        self.assertEqual(auto.state,"cancelled")
        self.assertEqual(card.generation_jobs.filter(mode="rotation",state="queued").count(),1)
        token3=card.rotation_token
        # A rotation completed inside the open activation window replaces the manual pair.
        auto3=card.generation_jobs.get(mode="rotation",state="queued")
        self.claim_manual(auto3)
        self.run_pipeline(auto3,self.AUTO_CANDIDATE)
        auto3.refresh_from_db()
        self.assertEqual(auto3.state,"done")
        fresh=self.present(card)
        card.refresh_from_db()
        self.assertEqual(fresh.snapshot["pair_id"],auto3.result_id)
        self.assertEqual(card.active_pair_id,auto3.result_id)
        self.assertIsNone(card.rotation_token)
        self.assertEqual(token3,auto3.token)

    def test_activation_first_supersedes_the_late_manual_result(self):
        card=self.ready(self.vocabulary())
        p=self.present(card)
        self.score(card,"E");card.refresh_from_db()
        rotation=card.generation_jobs.get(mode="rotation",state="queued")
        job=self.claim_manual(self.manual_regeneration(card))
        # The automatic candidate completes first but stays parked; the manual request remains valid.
        self.claim_manual(rotation)
        self.run_pipeline(rotation,self.AUTO_CANDIDATE)
        rotation.refresh_from_db();self.assertEqual(rotation.state,"done")
        job.refresh_from_db();self.assertEqual(job.state,"processing")
        # Automatic activation changes the base pair before the late manual result arrives.
        review.submit(p,"skip")
        with patch("learning.review.timezone.now",return_value=timezone.now()+timedelta(minutes=31)):
            self.present(card)
        card.refresh_from_db()
        self.assertEqual(card.active_pair_id,rotation.result_id)
        self.assertIsNone(card.rotation_token)
        calls=self.run_pipeline(job,self.MANUAL_CANDIDATE)
        job.refresh_from_db();card.refresh_from_db()
        self.assertEqual(calls,[])  # the discarded result never reaches the provider save path
        self.assertEqual(job.state,"cancelled")
        self.assertEqual(card.pairs.count(),2)
        self.assertEqual(card.active_pair_id,rotation.result_id)
        # A fresh request can target the new pair.
        fresh_job=self.manual_regeneration(card)
        self.assertEqual(fresh_job.provenance["requested_pair_id"],rotation.result_id)
        self.assertEqual(card.generation_jobs.filter(mode="manual").count(),2)

    def test_manual_repeated_sentences_fail_and_retry_keeps_request_identity(self):
        card=self.ready(self.vocabulary())
        old_pair_id=card.active_pair_id
        job=self.claim_manual(self.manual_regeneration(card))
        with self.assertRaises(StageError) as failure:
            self.run_pipeline(job,{"target_sentence":"A small <focus>misunderstanding</focus> stopped the conversation.",
                                   "native_sentence":"一个小小的<focus>误会</focus>打断了谈话。"})
        work.fail("generation",job.pk,job.claim,failure.exception)
        job.refresh_from_db();card.refresh_from_db()
        self.assertEqual((job.state,job.retryable),("failed",True))
        self.assertEqual(card.active_pair_id,old_pair_id)  # the current examples were kept
        self.assertEqual(card.pairs.count(),1)
        self.assertTrue(card.ready)
        retried=work.retry_generation(job)
        self.assertEqual((retried.state,retried.execution),("queued",2))
        self.assertEqual(retried.provenance["requested_pair_id"],old_pair_id)
        self.claim_manual(retried)
        self.run_pipeline(retried,self.MANUAL_CANDIDATE)
        retried.refresh_from_db();card.refresh_from_db()
        self.assertEqual(retried.state,"done")
        self.assertEqual(card.active_pair_id,retried.result_id)
        self.assertNotEqual(card.active_pair_id,old_pair_id)

    def test_operator_correction_keeps_cancelling_rotation_but_manual_path_preserves_it(self):
        card=self.ready(self.vocabulary())
        self.score(card,"E");card.refresh_from_db()
        operator_save=work.save_corrected_pair(card.pk,card.source_version,card.active_pair_id,
            {**PAIR,"native_sentence":"那次误会很小。","native_highlight_start":2},{})
        card.refresh_from_db()
        self.assertEqual(card.active_pair_id,operator_save.pk)
        self.assertIsNone(card.rotation_token)
        self.assertEqual(card.generation_jobs.filter(mode="rotation",state="cancelled").count(),1)
        # The manual path keeps the current rotation intent and its jobs untouched.
        self.score(card,"E");card.refresh_from_db()
        token=card.rotation_token
        manual_save=work.save_corrected_pair(card.pk,card.source_version,card.active_pair_id,
            {**PAIR,"native_sentence":"他们有个误会。","native_highlight_start":4},{},preserve_rotation=True)
        card.refresh_from_db()
        self.assertEqual(card.active_pair_id,manual_save.pk)
        self.assertEqual(card.rotation_token,token)
        self.assertEqual(card.generation_jobs.filter(mode="rotation",state="queued").count(),1)

    def test_manual_save_is_atomic_replay_and_claim_fenced(self):
        card=self.ready(self.vocabulary())
        old_pair_id=card.active_pair_id
        p=self.present(card)  # a held question exercises the frozen-cue branch inside the save
        job=self.claim_manual(self.manual_regeneration(card))
        claim=job.claim
        replacement={**PAIR,"target_sentence":"A fresh scene used the word.","target_highlight":"word","target_highlight_start":23}
        # the final job write fails after the correction returns: the joining transaction rolls everything back
        with patch("learning.work.GenerationJob.save",side_effect=OperationalError("interrupted")):
            with self.assertRaises(OperationalError):
                work.save_pair(job.pk,job.claim,replacement,{})
        card.refresh_from_db();job.refresh_from_db()
        self.assertEqual(card.pairs.count(),1)  # the interrupted save rolled back: no revision, no pointer switch
        self.assertEqual(card.active_pair_id,old_pair_id)
        self.assertEqual((job.state,job.result_id,job.claim),("processing",None,claim))
        self.assertEqual(job.state,"processing")
        self.assertIsNone(work.save_pair(job.pk,uuid.uuid4(),replacement,{}))  # a replaced claim cannot commit
        self.assertEqual(card.pairs.count(),1)
        job.deadline=timezone.now()-timedelta(seconds=1);job.save(update_fields=["deadline"])
        self.assertIsNone(work.save_pair(job.pk,job.claim,replacement,{}))     # an expired deadline cannot commit
        self.assertEqual(card.pairs.count(),1)
        job.deadline=timezone.now()+timedelta(seconds=300);job.save(update_fields=["deadline"])
        pair=work.save_pair(job.pk,job.claim,replacement,{})                   # replay commits exactly once
        self.assertIsNotNone(pair)
        card.refresh_from_db()
        self.assertEqual(card.pairs.count(),2)
        self.assertEqual(card.active_pair_id,pair.pk)
        self.assertEqual(work.save_pair(job.pk,job.claim,replacement,{}),pair)  # done-replay is idempotent
        self.assertEqual(work.save_pair(job.pk,uuid.uuid4(),replacement,{}),pair)
        self.assertEqual(card.pairs.count(),2)

    def test_manual_result_is_superseded_when_the_base_pair_races_the_provider(self):
        card=self.ready(self.vocabulary())
        old_pair_id=card.active_pair_id
        p=self.present(card)
        job=self.claim_manual(self.manual_regeneration(card))
        def chat(profile,rules,payload):
            if profile.task=="GENERATOR":
                # the current pair changes while the provider call is in flight
                work.save_corrected_pair(card.pk,card.source_version,old_pair_id,
                    {**PAIR,"native_sentence":"那次误会很小。","native_highlight_start":2},{})
                return self.AUTO_CANDIDATE
            return {"verdict":"accept","issues":[],"pair":self.AUTO_CANDIDATE}
        with patch.dict(os.environ,{"GENERATOR_API_KEY":"env-placeholder","EXAMPLE_REVIEWER_API_KEY":"env-placeholder"}),\
                patch("learning.providers.chat",side_effect=chat):
            work.process_generation(job.pk,job.claim)
        job.refresh_from_db();card.refresh_from_db()
        self.assertEqual(job.state,"cancelled")  # the late save guard supersedes the result
        self.assertEqual(card.pairs.count(),2)   # only the operator correction saved
        self.assertNotEqual(card.active_pair_id,old_pair_id)
        self.assertEqual(card.generation_jobs.filter(mode="manual",state="cancelled").count(),1)
        # a stale retry request terminates instead of silently persisting as failed
        job.state,job.error="failed","legacy";job.save(update_fields=["state","error"])
        work.retry_generation(job)
        job.refresh_from_db()
        self.assertEqual(job.state,"cancelled")
        # source edits and archive invalidate outstanding requests outright
        for word in ["stale-source","archived-request"]:
            raced=self.ready(self.vocabulary(word=word))
            pending=self.claim_manual(self.manual_regeneration(raced))
            if word=="stale-source":
                authoring.save_card(raced.deck,"vocabulary",dict(VOCAB,word=word,explanation="A changed meaning for the same word."),raced)
            else:
                authoring.archive_card(raced,True)
            pending.refresh_from_db()
            self.assertEqual(pending.state,"cancelled")
            # delivering the old claim after cancellation cannot commit anything
            stale_claim,stale_pairs=pending.claim,raced.pairs.count()
            self.assertIsNone(work.save_pair(pending.pk,stale_claim,
                dict(PAIR,target_sentence="A late obsolete result.",target_highlight="word",target_highlight_start=23),{}))
            pending.refresh_from_db();raced.refresh_from_db()
            self.assertEqual((pending.state,pending.result_id),("cancelled",None))
            self.assertEqual(raced.pairs.count(),stale_pairs)

    def test_obsolete_failure_and_expiry_terminate_as_superseded(self):
        for expire in [False,True]:
            card=self.ready(self.vocabulary(word=f"obsolete-{expire}"))
            job=self.claim_manual(self.manual_regeneration(card))
            claim=job.claim
            replacement=work.save_corrected_pair(card.pk,card.source_version,card.active_pair_id,
                {**PAIR,"native_sentence":"那次误会很小。","native_highlight_start":2},{})
            if expire:
                job.deadline=timezone.now()-timedelta(seconds=1);job.save(update_fields=["deadline"])
                work.expire_generations()
            else:
                work.fail("generation",job.pk,job.claim,StageError("GENERATOR","Temporary provider failure","transport"))
            job.refresh_from_db();card.refresh_from_db()
            self.assertEqual(job.state,"cancelled")          # obsolete work is superseded, not retryable
            self.assertNotEqual(job.claim,claim)
            self.assertIsNone(job.result_id)
            self.assertEqual(card.pairs.count(),2)           # only the replacement pair exists
            self.assertEqual(card.active_pair_id,replacement.pk)
            self.assertIsNone(work.save_pair(job.pk,job.claim,PAIR,{}))       # a late commit is refused
            self.assertEqual(work.retry_generation(job).state,"cancelled")    # a late retry is refused

    def test_failed_request_before_supersession_shows_superseded_information(self):
        previous=None
        for activate in [False,True]:
            card=self.ready(self.vocabulary(word=f"failed-then-{activate}"))
            if previous is not None:                 # keep the earlier card out of the shared queue
                Card.objects.filter(pk=previous.pk).update(due=timezone.now()+timedelta(days=30),deferred_until=None)
            previous=card
            job=self.claim_manual(self.manual_regeneration(card))
            claim=job.claim
            # the request fails normally while its base pair is still current
            work.fail("generation",job.pk,job.claim,StageError("GENERATOR","Temporary provider failure","transport"))
            job.refresh_from_db()
            self.assertEqual(job.state,"failed")
            if activate:
                self.assertEqual(self.score(card,"E").state,"assessed")
                rotation=card.generation_jobs.get(mode="rotation",state="queued")
                self.claim_manual(rotation)
                self.run_pipeline(rotation,self.AUTO_CANDIDATE)   # a done candidate, not yet adopted
                self.present(card)                                # the activation point installs the candidate
                card.refresh_from_db()
            else:
                work.save_corrected_pair(card.pk,card.source_version,card.active_pair_id,
                    {**PAIR,"native_sentence":"那次误会很小。","native_highlight_start":2},{})
            html=self.client.get(reverse("card",args=[card.pk])).content.decode()
            self.assertIn("was discarded because the examples changed",html)
            self.assertNotIn("Try again",html)                   # no stale retry for superseded work
            self.assertIn("Regenerate examples",html)            # a fresh request bound to the new pair is offered
            job.refresh_from_db()
            self.assertEqual(job.state,"cancelled")              # reconciled to the terminal superseded state
            self.assertNotEqual(job.claim,claim)
            card.refresh_from_db()
            fresh=self.manual_regeneration(card)
            self.assertEqual(fresh.provenance["requested_pair_id"],card.active_pair_id)

    def test_detail_reconciliation_preserves_new_request_after_stale_card_read(self):
        card=self.ready(self.vocabulary())
        completed=self.claim_manual(self.manual_regeneration(card))
        self.run_pipeline(completed,self.MANUAL_CANDIDATE)
        card.refresh_from_db()
        self.score(card,"E");card.refresh_from_db()
        rotation=card.generation_jobs.get(mode="rotation",state="queued")
        rotation_before=GenerationJob.objects.filter(pk=rotation.pk).values().get()
        completed_before=GenerationJob.objects.filter(pk=completed.pk).values().get()
        old=self.claim_manual(self.manual_regeneration(card))
        work.fail("generation",old.pk,old.claim,StageError("GENERATOR","Temporary provider failure","transport"))
        old.refresh_from_db()
        old_claim,old_pair_id=old.claim,card.active_pair_id
        reconcile=work.supersede_requests
        replacement=current=None

        def replace_and_enqueue(stale_card):
            nonlocal replacement,current
            self.assertEqual(stale_card.active_pair_id,old_pair_id)
            replacement=work.save_corrected_pair(card.pk,card.source_version,old_pair_id,
                {**PAIR,"native_sentence":"那次误会很小。","native_highlight_start":2},{},preserve_rotation=True)
            current=authoring.request_example_regeneration(stale_card,
                expected_source_version=card.source_version,expected_pair_id=replacement.pk)
            return reconcile(stale_card)

        # Install P1 and its request after the real view reads P0, but before reconciliation begins.
        with patch("learning.views.work.supersede_requests",side_effect=replace_and_enqueue):
            response=self.client.get(reverse("card",args=[card.pk]))
        current_claim=current.claim
        old.refresh_from_db();current.refresh_from_db()
        self.assertEqual(old.state,"cancelled")
        self.assertNotEqual(old.claim,old_claim)
        cancelled_claim=old.claim
        self.assertEqual((current.state,current.claim),("queued",current_claim))
        self.assertEqual(response.context["card"].active_pair_id,replacement.pk)
        self.assertEqual(response.context["manual"].pk,current.pk)
        self.assertIsNone(response.context["superseded"])
        self.assertContains(response,"Regenerating examples")
        self.assertContains(response,replacement.native_sentence)
        self.assertNotContains(response,"was discarded")
        self.assertEqual(GenerationJob.objects.filter(pk=completed.pk).values().get(),completed_before)
        self.assertEqual(GenerationJob.objects.filter(pk=rotation.pk).values().get(),rotation_before)
        self.claim_manual(current)
        fresh=reconcile(card)  # the helper itself must also tolerate a stale caller instance
        old.refresh_from_db();current.refresh_from_db()
        self.assertEqual(fresh.active_pair_id,replacement.pk)
        self.assertEqual(fresh.rotation_token,rotation.token)
        self.assertEqual((current.state,current.claim),("processing",current_claim))
        self.assertEqual(old.claim,cancelled_claim)  # repeated refresh does not re-cancel terminal work

    def test_manual_regeneration_preserves_future_due_and_active_skip_deferral(self):
        card=self.ready(self.vocabulary())
        for protection,candidate in [("future-due",self.MANUAL_CANDIDATE),("skip",self.AUTO_CANDIDATE)]:
            with self.subTest(protection=protection):
                due=timezone.now()+(timedelta(days=2) if protection=="future-due" else -timedelta(seconds=1))
                Card.objects.filter(pk=card.pk).update(due=due,deferred_until=None)
                if protection=="skip":
                    question=review.next_question(self.user,self.deck)
                    self.assertIsNotNone(question)
                    self.assertEqual(review.submit(question,"skip").state,"skipped")
                card.refresh_from_db()
                before=(card.due,card.deferred_until)
                if protection=="future-due":
                    self.assertGreater(card.due,timezone.now())
                else:
                    self.assertLess(card.due,timezone.now())
                    self.assertGreater(card.deferred_until,timezone.now())
                job=self.claim_manual(self.manual_regeneration(card))
                self.run_pipeline(job,candidate)
                job.refresh_from_db();card.refresh_from_db()
                self.assertEqual(job.state,"done")
                self.assertEqual(card.active_pair_id,job.result_id)
                self.assertEqual((card.due,card.deferred_until),before)
                self.assertIsNone(review.next_question(self.user,self.deck))
                self.assertIsNone(review.next_question(self.user,None))
                self.assertEqual(ScoredReview.objects.count(),0)

    def test_manual_correction_preserves_scores_frozen_scopes_and_direction(self):
        card=self.ready(self.vocabulary())
        self.score(card,"B")                     # enters Forgot and retains the cue/direction
        self.score(card,"D")                     # an earned reinforcement streak in Forgot
        card.refresh_from_db()
        self.assertEqual((card.collection,card.streak),("Forgot",1))
        history=list(ScoredReview.objects.order_by("pk").values_list("grade","snapshot"))
        direction=(card.cue_direction,card.direction_index,card.cue_pair_id,card.direction_block)
        # a future due holds the card in both scopes
        Card.objects.filter(pk=card.pk).update(due=timezone.now()+timedelta(days=2),deferred_until=None)
        self.assertIsNone(review.next_question(self.user,self.deck))
        self.assertIsNone(review.next_question(self.user,None))
        # an active Skip deferral holds the card in both scopes too
        Card.objects.filter(pk=card.pk).update(due=timezone.now()-timedelta(seconds=1),deferred_until=None)
        review.submit(review.next_question(self.user,None),"skip")
        card.refresh_from_db()
        self.assertIsNotNone(card.deferred_until)
        self.assertIsNone(review.next_question(self.user,self.deck))
        self.assertIsNone(review.next_question(self.user,None))
        Card.objects.filter(pk=card.pk).update(due=timezone.now()-timedelta(seconds=1),deferred_until=None)
        deck_question=review.next_question(self.user,self.deck)   # a timing-failed attempt in the deck scope
        deck_frozen=deck_question.snapshot.copy()
        failed_attempt=review.submit(deck_question,"speak",None)
        self.assertEqual((failed_attempt.state,failed_attempt.error_stage),("failed","timing"))
        all_question=review.next_question(self.user,None)         # a real submitted attempt in the other scope
        all_frozen=all_question.snapshot.copy()
        self.assertIsNone(all_question.scope_deck_id)
        path=Path(self.folder.name)/(uuid.uuid4().hex+".audio");path.write_bytes(audio_bytes())
        submitted=review.submit(all_question,"speak",2,path.name)
        self.assertEqual(submitted.state,"submitted")
        other_deck=Deck.objects.create(owner=self.user,name="Other scope deck")
        self.ready(authoring.save_card(other_deck,"vocabulary",dict(VOCAB,word="scope-keeper")))
        other_question=review.next_question(self.user,other_deck)  # an unfinished question in another scope
        other_frozen=other_question.snapshot.copy()
        card.refresh_from_db()
        before={key:getattr(card,key) for key in ["fsrs","due","deferred_until","collection","streak",
            "review_count","source_version","progress_version"]}
        job=self.claim_manual(self.manual_regeneration(card))
        self.run_pipeline(job,self.MANUAL_CANDIDATE)
        job.refresh_from_db();card.refresh_from_db()
        self.assertEqual({key:getattr(card,key) for key in before},before)
        self.assertEqual((card.cue_direction,card.direction_index,card.cue_pair_id,card.direction_block),direction)
        self.assertEqual(list(ScoredReview.objects.order_by("pk").values_list("grade","snapshot")),history)
        # every held presentation and attempt survives the persistence unchanged
        deck_question=Presentation.objects.get(pk=deck_question.pk)
        all_question=Presentation.objects.get(pk=all_question.pk)
        other_question=Presentation.objects.get(pk=other_question.pk)
        self.assertEqual([p.invalidated for p in (deck_question,all_question,other_question)],[False]*3)
        self.assertEqual((deck_question.snapshot,all_question.snapshot,other_question.snapshot),
                         (deck_frozen,all_frozen,other_frozen))
        failed_attempt=Attempt.objects.get(pk=failed_attempt.pk)
        self.assertEqual((failed_attempt.state,failed_attempt.error_stage,failed_attempt.audio_name,failed_attempt.grade),
                         ("failed","timing","",""))
        submitted=Attempt.objects.get(pk=submitted.pk)
        self.assertEqual((submitted.state,submitted.audio_name),("submitted",path.name))
        self.assertTrue(review.valid_presentation(deck_question))
        # the submitted attempt grades normally after the persistence
        submitted.state="processing";submitted.save(update_fields=["state"])
        result=review.commit_grade(submitted.pk,submitted.claim,"D",[],"Grade the frozen all-deck question.")
        self.assertEqual(result.state,"assessed")
        self.assertEqual(ScoredReview.objects.get(attempt=submitted).snapshot,all_frozen)
        # the correction takes over at the next safe presentation with the retained direction
        review.exit_attempt(failed_attempt)
        fresh=self.present(card)
        card.refresh_from_db()
        self.assertEqual(fresh.snapshot["pair_id"],job.result_id)
        self.assertEqual(fresh.snapshot["direction"],all_frozen["direction"])
        self.assertEqual(card.direction_index,direction[1])

    def test_manual_lifecycle_preserves_done_failed_and_running_automatic_work(self):
        card=self.ready(self.vocabulary())
        self.score(card,"E");card.refresh_from_db()
        done=card.generation_jobs.get(mode="rotation",state="queued")
        self.claim_manual(done)
        self.run_pipeline(done,self.AUTO_CANDIDATE)   # done-but-unadopted before manual success
        job=self.claim_manual(self.manual_regeneration(card))
        job.refresh_from_db()
        self.run_pipeline(job,self.MANUAL_CANDIDATE)  # manual success preserves the completed candidate
        job.refresh_from_db();done.refresh_from_db();card.refresh_from_db()
        self.assertEqual(done.state,"done")
        self.assertIsNotNone(done.result_id)
        self.assertEqual(card.active_pair_id,job.result_id)
        self.assertEqual(card.rotation_token,done.token)
        fresh=self.present(card)                      # the candidate is still eligible at the activation point
        self.assertEqual(fresh.snapshot["pair_id"],done.result_id)
        # failed automatic work survives a full manual failure-and-retry cycle untouched
        self.assertEqual(self.score(card,"E").state,"assessed")
        failing=card.generation_jobs.get(mode="rotation",state="queued")
        self.claim_manual(failing)
        work.fail("generation",failing.pk,failing.claim,StageError("GENERATOR","Temporary provider failure","transport"))
        failing.refresh_from_db();self.assertEqual(failing.state,"failed")
        failing_snapshot=("failed",failing.claim,failing.execution,failing.result_id)
        failing_token=failing.token
        card.refresh_from_db()
        kept=card.active_pair_id
        retried=self.claim_manual(self.manual_regeneration(card))
        card.refresh_from_db()
        self.assertEqual(card.rotation_token,failing_token)        # the request keeps rotation intent
        work.fail("generation",retried.pk,retried.claim,StageError("GENERATOR","Temporary provider failure","transport"))
        retried.refresh_from_db();failing.refresh_from_db();card.refresh_from_db()
        self.assertEqual(retried.state,"failed")
        self.assertEqual((failing.state,failing.claim,failing.execution,failing.result_id),failing_snapshot)
        self.assertEqual(card.rotation_token,failing_token)
        self.assertEqual(card.active_pair_id,kept)                 # the current examples were kept
        work.retry_generation(retried)
        retried.refresh_from_db();failing.refresh_from_db();card.refresh_from_db()
        self.assertEqual(retried.state,"queued")
        self.assertEqual((failing.state,failing.claim,failing.execution,failing.result_id),failing_snapshot)
        self.assertEqual(card.rotation_token,failing_token)
        self.claim_manual(retried)
        self.run_pipeline(retried,self.MANUAL_CANDIDATE)
        retried.refresh_from_db();failing.refresh_from_db();card.refresh_from_db()
        self.assertEqual(failing.state,"failed")
        self.assertEqual(card.rotation_token,failing_token)        # the done candidate stays eligible
        self.assertEqual(card.active_pair_id,retried.result_id)
        # running automatic work survives a full manual failure-and-retry cycle untouched
        self.assertEqual(self.score(card,"E").state,"assessed")
        running=card.generation_jobs.get(mode="rotation",state="queued")
        self.claim_manual(running)
        running_snapshot=("processing",running.claim,running.execution,running.result_id)
        card.refresh_from_db()
        self.assertEqual(card.rotation_token,running.token)
        failed_manual=self.claim_manual(self.manual_regeneration(card))
        work.fail("generation",failed_manual.pk,failed_manual.claim,StageError("GENERATOR","Temporary provider failure","transport"))
        failed_manual.refresh_from_db();running.refresh_from_db();card.refresh_from_db()
        self.assertEqual(failed_manual.state,"failed")
        self.assertEqual((running.state,running.claim,running.execution,running.result_id),running_snapshot)
        self.assertEqual(card.rotation_token,running.token)
        self.assertEqual(card.active_pair_id,retried.result_id)
        work.retry_generation(failed_manual)
        failed_manual.refresh_from_db();running.refresh_from_db();card.refresh_from_db()
        self.assertEqual(failed_manual.state,"queued")
        self.assertEqual((running.state,running.claim,running.execution,running.result_id),running_snapshot)
        self.assertEqual(card.rotation_token,running.token)
        self.claim_manual(failed_manual)
        self.run_pipeline(failed_manual,
            {**self.MANUAL_CANDIDATE,"target_sentence":"A quiet <focus>misunderstanding</focus> settled between them.",
             "native_sentence":"他们之间沉淀了一个安静的<focus>误会</focus>。"})
        failed_manual.refresh_from_db();running.refresh_from_db();card.refresh_from_db()
        self.assertEqual((running.state,running.claim,running.execution,running.result_id),running_snapshot)
        self.assertEqual(card.rotation_token,running.token)
        self.assertEqual(card.active_pair_id,failed_manual.result_id)  # the current examples were kept

    def test_superseded_request_shows_fallback_and_manual_status_stays_visible(self):
        card=self.ready(self.vocabulary())
        job=self.claim_manual(self.manual_regeneration(card))
        # a newer automatic rotation job must not hide the active manual status
        self.score(card,"E");card.refresh_from_db()
        self.assertTrue(card.generation_jobs.filter(mode="rotation").exists())
        html=self.client.get(reverse("card",args=[card.pk])).content.decode()
        self.assertIn("Regenerating examples",html)
        # the operator correction installs a new pair; the obsolete request is superseded at claim time
        replacement=work.save_corrected_pair(card.pk,card.source_version,card.active_pair_id,
            {**PAIR,"native_sentence":"那次误会很小。","native_highlight_start":2},{})
        card.refresh_from_db()
        self.assertEqual(card.active_pair_id,replacement.pk)
        work.process_generation(job.pk,job.claim)  # entry guard: terminal cancellation, no provider call
        job.refresh_from_db()
        self.assertEqual(job.state,"cancelled")
        html=self.client.get(reverse("card",args=[card.pk])).content.decode()
        self.assertIn("was discarded because the examples changed",html)
        self.assertNotIn("Try again",html)         # no stale retry for superseded work
        self.assertIn("Regenerate examples",html)  # a fresh request bound to the new pair is offered
        fresh=self.manual_regeneration(card)
        self.assertEqual(fresh.provenance["requested_pair_id"],replacement.pk)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class UploadTransferHttpTests(LiveServerTestCase):
    """R3a full path: transfer and staging are measured from the pre-middleware anchor over real HTTP with CSRF enabled."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.override = override_settings(AUDIO_DIR=Path(self.folder.name))
        self.override.enable(); self.addCleanup(self.override.disable)
        self.environ = patch.dict(os.environ, {"AUDIO_ASSESS_API_KEY": "test-only",
            "AUDIO_ASSESS_ENDPOINT": "https://provider.test/endpoint",
            "AUDIO_ASSESS_API_MODE": "chat_completions"})
        self.environ.start(); self.addCleanup(self.environ.stop)
        self.user = get_user_model().objects.create_user("learner", password="test-password")
        self.deck = Deck.objects.create(owner=self.user, name="Transfer timing")
        self.card = ready_card(self.deck, word="Transfer fixture")
        Card.objects.filter(pk=self.card.pk).update(due=timezone.now()-timedelta(seconds=1))
        self.presentation = review.next_question(self.user, self.deck)
        self.browser = Client()
        self.browser.force_login(self.user)
        self.browser.get("/login/")  # renders a form, which sets the CSRF cookie
        self.session_cookie = self.browser.cookies[settings.SESSION_COOKIE_NAME].value
        self.csrf = self.browser.cookies[settings.CSRF_COOKIE_NAME].value

    def speak_over_http(self, card, delay, token=True):
        host, port = self.live_server_url.split("//",1)[1].rsplit(":",1)
        path = reverse("action", args=[card.presentation_set.get().pk])
        boundary = "----vocab" + uuid.uuid4().hex
        parts = [f"--{boundary}\r\nContent-Disposition: form-data; name=\"action\"\r\n\r\nspeak\r\n",
                 f"--{boundary}\r\nContent-Disposition: form-data; name=\"duration\"\r\n\r\n2\r\n",
                 f"--{boundary}\r\nContent-Disposition: form-data; name=\"audio\"; filename=\"r.webm\"\r\nContent-Type: audio/webm\r\n\r\n"]
        body = "".join(parts).encode() + audio_bytes() + f"\r\n--{boundary}--\r\n".encode()
        headers = (f"POST {path} HTTP/1.1\r\nHost: {host}:{port}\r\nContent-Type: multipart/form-data; boundary={boundary}\r\n"
            f"Content-Length: {len(body)}\r\nCookie: {settings.SESSION_COOKIE_NAME}={self.session_cookie}; {settings.CSRF_COOKIE_NAME}={self.csrf}\r\n")
        if token:
            headers += "X-CSRFToken: " + self.csrf + "\r\n"  # environ key is settings.CSRF_HEADER_NAME; the wire header is X-CSRFToken
        headers += "Connection: close\r\n\r\n"
        with socket.create_connection((host, int(port)), timeout=30) as connection:
            connection.sendall(headers.encode())
            half = len(body)//2
            connection.sendall(body[:half])
            time.sleep(delay)  # the transfer stays in flight; the pre-middleware anchor must observe it
            connection.sendall(body[half:])
            received=[]
            while True:
                chunk=connection.recv(65536)
                if not chunk: break
                received.append(chunk)
        raw=b"".join(received).decode(errors="replace")
        status=int(raw.split(" ",1)[1].split(" ",1)[0])
        return status, raw.split("\r\n\r\n",1)[1]

    def test_transfer_and_staging_reduce_the_budget_and_exhausted_uploads_score_nothing(self):
        t0 = timezone.now()
        status, body_text = self.speak_over_http(self.card, delay=2.0)
        self.assertEqual(status, 200, body_text[:400])
        data=json.loads(body_text)
        a=Attempt.objects.get()
        self.assertEqual(data["state"],"submitted")
        self.assertEqual(data["deadline"],a.deadline.isoformat())
        # The deadline is the request anchor plus the total budget: the measured transfer/staging
        # interval and any transaction wait count against that absolute deadline exactly once —
        # a delayed transfer neither extends it beyond the anchor nor shortens it below the budget.
        self.assertGreater(a.deadline,t0+timedelta(seconds=14.5))
        self.assertLessEqual(a.deadline,t0+timedelta(seconds=15.3))
        self.assertEqual(ScoredReview.objects.count(),0)
        # CSRF stays enforced: without the token the request is rejected before any timing or storage.
        status, _ = self.speak_over_http(self.card, delay=0.0, token=False)
        self.assertEqual(status, 403)
        # An upload that consumes the whole budget leaves nothing scoreable: immediate expiry, fenced commits.
        second_deck = Deck.objects.create(owner=self.user, name="Transfer exhaustion")
        exhausted = ready_card(second_deck, word="Transfer fixture 2")
        Card.objects.filter(pk=exhausted.pk).update(due=timezone.now()-timedelta(seconds=1))
        review.next_question(self.user, second_deck)
        with override_settings(ASSESSMENT_TIMEOUT_SECONDS=0.5):
            status, body_text = self.speak_over_http(exhausted, delay=1.0)
        self.assertEqual(status, 200)
        a2=Attempt.objects.get(presentation__card=exhausted)
        self.assertEqual((json.loads(body_text)["state"],a2.state,a2.error_stage,a2.retryable),("failed","failed","timeout",True))
        review.commit_grade(a2.pk,a2.claim,"E",[],"after expiry")
        a2.refresh_from_db()
        self.assertEqual(a2.state,"failed")
        self.assertEqual(ScoredReview.objects.count(),0)

    def hold_write_lock(self, seconds):
        """Hold BEGIN IMMEDIATE on the shared test database so the server's submit transaction waits."""
        hold = sqlite3.connect(connection.settings_dict["NAME"], uri=True, timeout=5, isolation_level=None, check_same_thread=False)
        def guard():
            try:
                hold.execute("BEGIN IMMEDIATE")
                time.sleep(seconds)
                hold.execute("COMMIT")
            finally:
                hold.close()
        thread = threading.Thread(target=guard, daemon=True)
        thread.start()
        thread.join(1.0)  # BEGIN IMMEDIATE on an uncontested database acquires immediately

    def test_writer_lock_waiting_cannot_extend_the_request_anchored_deadline(self):
        """R3a residual: the deadline is fixed to the request anchor; waiting on the database
        writer lock grants no extra scoring time and an exhausted execution never claims or scores."""
        self.assertEqual(Attempt.objects.count(), 0)
        with override_settings(ASSESSMENT_TIMEOUT_SECONDS=1.0):
            self.hold_write_lock(2.5)
            t1 = timezone.now()  # the request starts here; the anchor sits within ~ε after it
            status, body_text = self.speak_over_http(self.card, delay=0.2)
        self.assertEqual(status, 200, body_text[:400])
        a = Attempt.objects.get()
        self.assertEqual((json.loads(body_text)["state"],a.state,a.error_stage,a.retryable),("failed","failed","timeout",True))
        # The stored deadline sits at the request anchor + budget, not at post-lock insertion time.
        self.assertGreater(a.deadline, t1)
        self.assertLessEqual(a.deadline, t1+timedelta(seconds=1.05))
        # No claim, no assessment call and no score for the exhausted execution.
        self.assertIsNone(work.claim_work())
        self.assertEqual(ScoredReview.objects.count(),0)
        review.commit_grade(a.pk,a.claim,"E",[],"late under expired deadline")
        self.assertEqual(ScoredReview.objects.count(),0)
