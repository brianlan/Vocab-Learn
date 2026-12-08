import json
import math
import random
import uuid
from datetime import timedelta
from django.conf import settings
from django.db import transaction
from django.db.models import Case, When, Value, IntegerField, Q
from django.db.models.functions import Coalesce, Greatest, Random
from django.utils import timezone
from fsrs import Card as MemoryCard, Rating, Scheduler, State
from .authoring import new_generation, definition_generated
from .models import Card, Presentation, Attempt, ScoredReview, GenerationJob
from .rendering import recall_budget, highlight
from . import lexical

LABELS = {"A": "Needs a refresh", "B": "Needs practice", "C": "Partial recall", "D": "Correct recall", "E": "Quick recall"}
TERMINAL = {"assessed", "skipped", "closed_unassessed"}


def available(user, deck=None):
    cards = Card.objects.filter(deck__owner=user, archived=False, deck__archived=False, ready=True)
    cards = cards.filter(deck=deck) if deck else cards
    return cards.annotate(_available_at=Greatest("due", Coalesce("deferred_until", "due")))


def queue(user, deck=None):
    """Prioritize eligible reviews and randomly select among unseen Ready cards."""
    return available(user, deck).filter(_available_at__lte=timezone.now()).annotate(tier=Case(
            When(collection="Forgot", then=Value(0)), When(review_count__gt=0, then=Value(1)),
            default=Value(2), output_field=IntegerField())).order_by(
                "tier", Case(When(tier__lt=2, then="due")),
                Case(When(tier=2, then=Random())), "pk")


def snapshot(card):
    base = {"explanation": card.explanation, "source_version": card.source_version}
    pair = card.cue_pair
    recognition = card.cue_direction == "recognition"
    sentence, expression = ((pair.target_sentence, pair.target_highlight) if recognition else (pair.native_sentence, pair.native_highlight))
    start = pair.target_highlight_start if recognition else pair.native_highlight_start
    return {**base, **lexical.details(card), "question_html": highlight(sentence, expression, start), "question_text": sentence,
            "definition_generated": definition_generated(card),
            "highlight_start": start,
            "reference": card.word, "word": card.word,
            "units": 1, "reading_count": sum(not c.isspace() for c in sentence), "direction": card.cue_direction,
            "language": card.native_language if recognition else card.target_language,
            "goal": "Give a concise equivalent lexical meaning" if recognition else "Recall the authored target expression",
            "pair_id": pair.pk, "target_sentence": pair.target_sentence, "target_highlight": pair.target_highlight,
            "native_sentence": pair.native_sentence, "native_highlight": pair.native_highlight,
            "target_language": card.target_language, "native_language": card.native_language}


def adopt_corrected_cue(card):
    if not card.cue_pair_id or card.active_pair_id == card.cue_pair_id:
        return
    if not card.active_pair.provenance.get("corrects_pair_id"):
        return
    # Keep every unfinished presentation frozen, including one opened in another scope.
    held = Presentation.objects.filter(card=card, source_version=card.source_version,
        progress_version=card.progress_version, invalidated=False, snapshot__pair_id=card.cue_pair_id).filter(
            Q(attempt__isnull=True) | Q(attempt__state__in=["submitted", "processing", "failed"]))
    if not held.exists():
        card.cue_pair = card.active_pair
        card.save(update_fields=["cue_pair"])


def front_context(p):
    """Front-safe cue fields: nothing hidden reaches the template or client before a committed action."""
    cue_key = "target_language" if p.snapshot["direction"] == "recognition" else "native_language"
    return {"question_html": p.snapshot["question_html"], "direction": p.snapshot["direction"],
            "language": p.snapshot["language"], "cue_language": p.snapshot.get(cue_key, "")}


def back_context(p):
    """Frozen back fields the back template may show; grading and scheduling fields stay behind."""
    s = p.snapshot
    return {key: s[key] for key in ("word", "target_language", "native_language", "target_sentence",
        "native_sentence", "definition_generated", "pronunciations", "synonyms") if key in s}


def frozen_pair_id(p):
    """The example pair frozen into the question; clip and illustration lookups key off it."""
    return p.snapshot.get("pair_id")


def frozen_word(p: Presentation) -> tuple[str, str] | None:
    """The word pronunciation key frozen into the question, absent on legacy snapshots."""
    snapshot = p.snapshot
    word, language = snapshot.get("word"), snapshot.get("target_language")
    return (word, language) if snapshot.get("pronunciations") and word and language else None


def word_visible(p: Presentation, attempt: Attempt | None = None) -> bool:
    return attempt is not None and frozen_word(p) is not None


def visible_sides(p, attempt=None):
    """Clip sides the current reveal state may expose. Before a committed action only the
    front-visible sentence is offered, so a guessed URL or a stale render can never surface
    the hidden counterpart."""
    if not frozen_pair_id(p):
        return set()
    if attempt is None:
        return {"target" if p.snapshot["direction"] == "recognition" else "native"}
    return {"target", "native"}


@transaction.atomic
def next_question(user, deck=None):
    current = Presentation.objects.filter(user=user, scope_deck=deck, invalidated=False).filter(
        Q(attempt__isnull=True) | Q(attempt__state__in=["submitted", "processing", "failed"])
    ).select_related("card__deck", "attempt").order_by("-created_at", "-pk")
    for old in current:
        attempt = getattr(old, "attempt", None)
        if valid_presentation(old) and (attempt or old.card.available_at <= timezone.now()):
            return old
        if attempt:
            exit_attempt(attempt)
        old.invalidated = True
        old.save(update_fields=["invalidated"])
    card = queue(user, deck).first()
    if not card:
        return None
    adopt_corrected_cue(card)
    if card.cue_pair_id is None:
        candidate = card.generation_jobs.filter(mode="rotation", token=card.rotation_token, source_version=card.source_version,
                                                 state="done", result__isnull=False).first() if card.rotation_token else None
        if candidate:
            card.active_pair, card.rotation_token = candidate.result, None
        if not card.direction_block or card.direction_index >= 2:
            card.direction_block = random.sample(["recognition", "production"], 2)
            card.direction_index = 0
        card.cue_direction = card.direction_block[card.direction_index]
        card.cue_pair = card.active_pair
        card.save(update_fields=["active_pair", "rotation_token", "direction_block", "direction_index", "cue_direction", "cue_pair"])
    frozen = snapshot(card)
    return Presentation.objects.create(user=user, scope_deck=deck, card=card, source_version=card.source_version,
        progress_version=card.progress_version, snapshot=frozen,
        budget=recall_budget(frozen["reading_count"],
            frozen["native_highlight"] if frozen["direction"] == "recognition" else frozen["reference"]))


def valid_presentation(p, anchor=None):
    card = Card.objects.select_related("deck").get(pk=p.card_id)
    return (not p.invalidated and not card.archived and not card.deck.archived and card.ready and
            card.deck.owner_id == p.user_id and card.source_version == p.source_version and
            card.progress_version == p.progress_version and card.due <= (anchor or timezone.now()) and
            (card.cue_pair_id == p.snapshot.get("pair_id") and card.cue_direction == p.snapshot["direction"]))


def defer(p):
    if not p.invalidated:
        # A stale tab must not postpone a newer review or a revised source.
        Card.objects.filter(pk=p.card_id, source_version=p.source_version, progress_version=p.progress_version,
            deck__owner_id=p.user_id, archived=False, deck__archived=False).update(
                deferred_until=timezone.now()+timedelta(minutes=30))


@transaction.atomic
def restart(p):
    p = Presentation.objects.get(pk=p.pk)
    if Attempt.objects.filter(presentation=p).exists():
        return p
    if not valid_presentation(p):
        return None
    p.invalidated = True
    p.save(update_fields=["invalidated"])
    return Presentation.objects.create(user=p.user, scope_deck=p.scope_deck, card=p.card, source_version=p.source_version,
        progress_version=p.progress_version, snapshot=p.snapshot, budget=p.budget)


@transaction.atomic
def submit(p, action, duration=None, audio_name="", deadline=None):
    p = Presentation.objects.get(pk=p.pk)
    existing = Attempt.objects.filter(presentation=p).first()
    if existing:
        return existing
    now = timezone.now()
    # The view's request-anchored deadline makes transfer, staging and transaction waits consume
    # the same budget. Without one, the full budget starts now.
    if action == "speak" and deadline is None:
        deadline = now+timedelta(seconds=settings.ASSESSMENT_TIMEOUT_SECONDS)
    a = Attempt.objects.create(presentation=p, action=action, state="submitted", submitted_at=now,
        duration=duration, audio_name=audio_name, audio_expires_at=now+timedelta(hours=24) if action == "speak" else None,
        deadline=deadline if action == "speak" else None)
    if not valid_presentation(p, now):
        a.state, a.error = "closed_unassessed", "This presentation is stale or no longer eligible. Your progress was preserved."
        defer(p)
    elif action == "skip":
        a.state = "skipped"
        defer(p)
    elif action == "forgot":
        return commit_grade(a.pk, a.claim, "A", [], "You chose Forgot.")
    elif duration is None or not math.isfinite(duration) or duration < 0:
        a.state, a.error_stage, a.error = "failed", "timing", "Timing was interrupted. Continue unassessed and return when this card is available again."
    a.save()
    return a


@transaction.atomic
def commit_grade(attempt_id, claim, grade, outcomes, reason, candidate=None):
    a = Attempt.objects.select_related("presentation").get(pk=attempt_id)
    now = timezone.now()
    if a.state in TERMINAL or a.claim != claim or a.deadline and (a.deadline <= now
            or a.deadline > now+timedelta(seconds=settings.ASSESSMENT_TIMEOUT_SECONDS)):
        return a
    p = a.presentation
    if not valid_presentation(p, a.submitted_at):
        a.state, a.error = "closed_unassessed", "A newer review or source change made this attempt stale. No score was added."
        a.save(update_fields=["state", "error"])
        defer(p)
        return a
    card = Card.objects.get(pk=p.card_id)
    candidate = {} if candidate is None else candidate
    if not candidate:
        memory = MemoryCard.from_dict(card.fsrs) if card.fsrs else MemoryCard(card_id=card.pk, due=card.due)
        updated, log = Scheduler().review_card(memory, {"A": Rating.Again, "B": Rating.Again, "C": Rating.Again,
                                                        "D": Rating.Good, "E": Rating.Easy}[grade], review_datetime=a.submitted_at)
        if grade in "AB" or card.collection == "Forgot":
            card.collection = "Forgot"
            card.streak = card.streak + 1 if grade in "DE" else 0
            if card.streak >= 3:
                card.collection = "Normal"
            else:
                updated.due = a.submitted_at + (timedelta(days=1) if grade in "DE" else timedelta(minutes=1))
        elif grade == "D" and updated.state == State.Learning:
            updated.due = a.submitted_at + timedelta(days=random.randint(1, 3))
        candidate.update(due=updated.due, fsrs=json.loads(updated.to_json()), log=json.loads(log.to_json()),
                         collection=card.collection, streak=card.streak)
    card.due, card.fsrs = candidate["due"], candidate["fsrs"]
    card.deferred_until = None
    card.collection, card.streak = candidate["collection"], candidate["streak"]
    card.progress_version += 1
    card.review_count += 1
    if grade in "DE" and card.collection == "Normal":
        card.direction_index += 1
        card.cue_pair, card.cue_direction = None, ""
    card.generation_jobs.filter(mode="rotation", state__in=["queued", "processing", "failed", "done"]).update(state="cancelled")
    card.rotation_token = uuid.uuid4() if grade == "E" and card.collection == "Normal" else None
    card.save()
    if card.rotation_token:
        new_generation(card, "rotation")
    a.grade, a.reason, a.outcomes, a.next_due, a.state = grade, reason, outcomes, card.due, "assessed"
    a.save(update_fields=["grade", "reason", "outcomes", "next_due", "state"])
    ScoredReview.objects.create(attempt=a, card=card, user=p.user, grade=grade, reviewed_at=a.submitted_at,
        next_due=card.due, snapshot=p.snapshot, fsrs_log=candidate["log"], duration=a.duration, budget=p.budget)
    return a


def grade_units(units, duration, budget):
    outcomes = {u["outcome"] for u in units}
    return "B" if "incorrect" in outcomes else "C" if "partial" in outcomes else "E" if duration <= budget else "D"


@transaction.atomic
def expire_attempt(a):
    a = Attempt.objects.select_related("presentation").get(pk=a.pk)
    now = timezone.now()
    if a.state in ("submitted", "processing") and a.deadline:
        # An execution whose deadline exceeds the current budget predates it (legacy or config-shrunk);
        # its Stop-anchored window is unrecoverable, so it expires now instead of granting the old claim
        # new scoring time. Fresh submissions and valid retries never exceed the budget (R3c/R6).
        if a.deadline > now+timedelta(seconds=settings.ASSESSMENT_TIMEOUT_SECONDS):
            a.deadline = now
            a.save(update_fields=["deadline"])
    if a.state in ("submitted", "processing") and a.deadline <= now:
        a.state, a.claim, a.error_stage, a.error = "failed", uuid.uuid4(), "timeout", "Processing expired. Retry this fixed input or continue unassessed."
        a.error_category, a.retryable = "timeout", True
        a.save(update_fields=["state", "claim", "error_stage", "error", "error_category", "retryable"])
    return a


@transaction.atomic
def exit_attempt(a):
    a = Attempt.objects.select_related("presentation").get(pk=a.pk)
    if a.state in TERMINAL:
        return a
    a.state, a.claim = "closed_unassessed", uuid.uuid4()
    a.save(update_fields=["state", "claim"])
    defer(a.presentation)
    return a


@transaction.atomic
def exit_presentation(p):
    a = Attempt.objects.filter(presentation=p).first()
    if a:
        return exit_attempt(a)
    # Close the front action even when an interrupted upload has not committed yet.
    a = Attempt.objects.create(presentation=p, action="speak", state="closed_unassessed",
        error="The interrupted submission was closed without a score.")
    defer(p)
    return a


@transaction.atomic
def retry_attempt(a):
    a = expire_attempt(a)
    if a.state in TERMINAL or a.state not in ["failed"]:
        return a
    if not valid_presentation(a.presentation, a.submitted_at):
        return exit_attempt(a)
    if a.duration is None or a.error_stage == "timing":
        return a
    # Audio-only assessment: even legacy transcript-only attempts cannot retry without their recording.
    if not a.audio_name or a.audio_expires_at <= timezone.now() or not (settings.AUDIO_DIR/a.audio_name).is_file():
        a.error = "This recording is missing or expired. Continue unassessed; a later review accepts a new recording."
        a.save(update_fields=["error"])
        return a
    a.state, a.claim = "submitted", uuid.uuid4()
    a.execution += 1
    a.error, a.error_stage = "", ""
    a.error_category, a.retryable = "", True
    a.deadline = timezone.now()+timedelta(seconds=settings.ASSESSMENT_TIMEOUT_SECONDS)
    a.save(update_fields=["state", "claim", "execution", "error", "error_stage", "error_category", "retryable", "deadline"])
    return a


def relative_due(due):
    seconds = (due-timezone.now()).total_seconds()
    if seconds <= 0:
        return "Due now"
    for unit, length in [("month", 30*86400), ("day", 86400), ("hour", 3600), ("min", 60)]:
        if seconds >= length:
            count = max(1, round(seconds/length))
            return f"~{count} {unit}" + ("s" if count != 1 and unit != "min" else "")
    return "~1 min"
