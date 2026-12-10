"""Durable MiniMax speech for sentence sides and Vocabulary words behind one worker slot."""
import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, replace
from datetime import timedelta
from django.conf import settings
from django.db import transaction
from django.db.models.functions import Now
from django.utils import timezone

from . import providers
from .models import Card, SpeechClip, WordSpeech
from .revisions import pair_referenced, word_referenced

KINDS = {"sentence": SpeechClip, "word": WordSpeech}
SKIP_MESSAGES = {"sentence": "The example is no longer referenced.",
                 "word": "The word is no longer referenced."}


def word_key(language, word):
    """One clip per exact (language, word) pair across every deck and learner."""
    return hashlib.sha256(json.dumps([language, word], ensure_ascii=False).encode()).hexdigest()


def remaining(deadline):
    seconds = (deadline-timezone.now()).total_seconds()
    if seconds <= 0:
        raise providers.StageError("SPEECH", "This execution expired. Retry explicitly.", "timeout")
    return seconds


@dataclass(frozen=True)
class DispatchSpec:
    profile: providers.Profile
    voice: str
    language: str

    def metadata(self):
        return {**self.profile.metadata(), "voice": self.voice, "language_boost": self.language}


class SpeechSynthesizer:
    """The external port speech synthesis is reached through: prepare one dispatch
    (bounded profile and voice) for a language, then synthesize text within the deadline."""

    def prepare(self, language, deadline):
        raise NotImplementedError

    def synthesize(self, spec, text, deadline):
        raise NotImplementedError


class MiniMaxSpeechSynthesizer(SpeechSynthesizer):
    def prepare(self, language, deadline):
        profile = providers.profile("SPEECH")
        bounded = replace(profile, timeout=min(profile.timeout, remaining(deadline)))
        return DispatchSpec(profile=bounded, voice=providers.speech_voice(language), language=language)

    def synthesize(self, spec, text, deadline):
        profile = replace(spec.profile, timeout=min(spec.profile.timeout, remaining(deadline)))
        return providers.speech(profile, text, spec.voice, language=spec.language)


DEFAULT_SYNTHESIZER = MiniMaxSpeechSynthesizer()


@transaction.atomic
def enqueue_word(word, language, *, backfill=False):
    """Queue word pronunciation inside the caller's card-save transaction; a rejected or rolled-back
    save therefore produces no task, and the function reports whether a clip was created or requeued.
    Every card sharing the exact word and language coalesces onto one clip, a returning reference
    clears the retention grace, and a live foreground request promotes queued backfill. An ordinary
    card save revives only skipped and retryable failed rows; the explicit backfill requeues any
    failed or skipped row as backfill with a fresh request time, so an operator retry can neither
    strand an unrepairable failure nor jump ahead of newer live work. Returns True on transition."""
    row = WordSpeech.objects.filter(key=word_key(language, word)).first()
    if row is None:
        WordSpeech.objects.create(key=word_key(language, word), word=word, language=language, backfill=backfill)
        return True
    requeued = row.state == "skipped" or (row.state == "failed" and (row.retryable or backfill))
    updates = {}
    if row.unreferenced_at is not None:
        updates["unreferenced_at"] = None
    if not backfill and row.state == "queued" and row.backfill:
        updates["backfill"] = False
    if requeued:
        updates.update(state="queued", backfill=backfill, claim=uuid.uuid4(), execution=row.execution+1,
            requested_at=timezone.now(), error="", error_category="", retryable=True)
    if updates:
        WordSpeech.objects.filter(pk=row.pk).update(**updates)
    return requeued


@transaction.atomic
def enqueue_pair(pair, *, backfill=False):
    """Queue both sentence sides inside the caller's pair-save transaction; a rejected or rolled-back
    save therefore produces no speech tasks."""
    card = pair.card
    for side, language in [("target", card.target_language), ("native", card.native_language)]:
        SpeechClip.objects.get_or_create(pair=pair, side=side, defaults={"language": language, "backfill": backfill})


def available_word(word, language):
    """The ready word clip when its file still exists on disk."""
    row = WordSpeech.objects.filter(key=word_key(language, word), state="done").exclude(file="").first()
    return row if row and (settings.TTS_DIR/row.file).is_file() else None


def available_sentence(pair_id):
    """Ready speech clips of one frozen pair whose files still exist on disk."""
    return {clip.side: clip for clip in SpeechClip.objects.filter(pair_id=pair_id, state="done").exclude(file="")
            if (settings.TTS_DIR/clip.file).is_file()}


def expire():
    SpeechClip.objects.filter(state="processing", deadline__lte=timezone.now()).update(
        state="failed", claim=uuid.uuid4(), error="Speech execution expired. Retry the side explicitly.",
        error_category="timeout")
    WordSpeech.objects.filter(state="processing", deadline__lte=timezone.now()).update(
        state="failed", claim=uuid.uuid4(), error="Speech execution expired. Retry the word explicitly.",
        error_category="timeout", retryable=True)


@transaction.atomic
def claim():
    """Atomic claim across both speech tables, mirroring claim_work: the head candidates compete on
    (backfill, requested_at, pk) and a competing connection that already selected the same queued row
    loses the conditional claim and gets nothing instead of a duplicate."""
    expire()
    heads = []
    clip = SpeechClip.objects.filter(state="queued").order_by("backfill", "requested_at", "pk").first()
    if clip:
        heads.append(("sentence", clip))
    word = WordSpeech.objects.filter(state="queued").order_by("backfill", "requested_at", "pk").first()
    if word:
        heads.append(("word", word))
    if not heads:
        return None
    kind, row = min(heads, key=lambda head: (head[1].backfill, head[1].requested_at, head[1].pk))
    now = timezone.now()
    deadline = now+timedelta(seconds=settings.SPEECH_TIMEOUT_SECONDS)
    claim = uuid.uuid4()
    claimed = KINDS[kind].objects.filter(pk=row.pk, claim=row.claim, state="queued").update(
        state="processing", claim=claim, started_at=now, deadline=deadline)
    return (kind, row.pk, claim, deadline) if claimed else None


def referenced(kind, row):
    return pair_referenced(row.pair) if kind == "sentence" else word_referenced(row.word, row.language)


def process(kind, row_id, claim, *, synthesizer=DEFAULT_SYNTHESIZER):
    model = KINDS[kind]
    row = (model.objects.select_related("pair__card").get(pk=row_id) if kind == "sentence"
           else model.objects.get(pk=row_id))
    if row.state != "processing" or row.claim != claim:
        return
    # The no-reference check and its claim-guarded skip commit atomically, so a card saved between
    # the check and the write shares a clip that is never skipped out from under it.
    with transaction.atomic():
        if not referenced(kind, row):
            if model.objects.filter(pk=row_id, claim=claim, state="processing").update(
                    state="skipped", claim=uuid.uuid4(), error=SKIP_MESSAGES[kind]):
                return
    if kind == "sentence":
        text = getattr(row.pair, {"target": "target_sentence", "native": "native_sentence"}[row.side]).strip()
    else:
        text = row.word.strip()
    spec = synthesizer.prepare(row.language, row.deadline)
    # Record model and voice at dispatch; each successful file keeps its synthesis provenance.
    if not model.objects.filter(pk=row_id, claim=claim, state="processing").update(
            provenance={**row.provenance, "language": row.language, **spec.metadata()}):
        return
    sound = synthesizer.synthesize(spec, text, row.deadline)
    publish(kind, row_id, claim, sound)


def publish(kind, row_id, claim, sound):
    """Claim-specific file names: a stale execution can never replace a newer clip's file.
    Finalization rechecks the claim, remaining budget, and current references in one short
    transaction; any failed guard reclaims the unpublished artifact instead of publishing it."""
    name = f"{row_id}.{claim.hex}.mp3" if kind == "sentence" else f"word-{row_id}.{claim.hex}.mp3"
    path = settings.TTS_DIR/name
    temporary = path.with_name(path.name+".part")
    try:
        with open(temporary, "wb") as handle:
            handle.write(sound)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        # The renamed directory entry must be durable before the database records Done.
        directory = os.open(settings.TTS_DIR, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError:
        raise providers.StageError("SPEECH", "The clip could not be stored. Retry explicitly.", "worker") from None
    finally:
        temporary.unlink(missing_ok=True)
    model = KINDS[kind]
    with transaction.atomic():
        row = model.objects.filter(pk=row_id, claim=claim, state="processing").first()
        if row and referenced(kind, row):
            # The deadline and completion clock are evaluated inside the UPDATE statement, after
            # SQLite grants the writer lock: a lock wait that crosses the deadline can neither
            # record Done nor backdate completed_at (the save_stage/save_pair clock discipline).
            published = model.objects.filter(pk=row_id, claim=claim, state="processing",
                deadline__gt=Now()).update(
                state="done", file=name, completed_at=Now(), error="", error_category="")
        elif row:
            # The reference disappeared during synthesis: finalize as a claim-guarded skip so a
            # returning card's save requeues the clip instead of stranding a processing row.
            model.objects.filter(pk=row_id, claim=claim, state="processing").update(
                state="skipped", claim=uuid.uuid4(), error=SKIP_MESSAGES[kind])
            published = False
        else:
            published = False
    if not published:
        path.unlink(missing_ok=True)  # stale, expired, or unreferenced: never publish the artifact


def fail(kind, row_id, claim, error):
    """One claim-fenced update: a stale child can never overwrite a newer execution's claim."""
    category = getattr(error, "category", "worker")
    KINDS[kind].objects.filter(pk=row_id, claim=claim, state__in=["processing", "queued"]).update(
        state="failed", error=str(error)[:300], error_category=category,
        retryable=category not in {"configuration", "content"}, claim=uuid.uuid4())


@transaction.atomic
def cleanup():
    """Reclaim clips whose references have been gone for a full day, under the same rules for
    sentence pairs and words. The grace starts when the last reference disappears and restarts if
    a reference returns; the clip's own age never retires it. Example text, word text and frozen
    review history stay untouched; references are rechecked immediately before each retirement."""
    now = timezone.now()
    cutoff = now-timedelta(hours=24)
    known = set()
    for clip in SpeechClip.objects.select_related("pair").all():
        if clip.file:
            known.add(clip.file)
        if pair_referenced(clip.pair):
            if clip.unreferenced_at is not None:
                SpeechClip.objects.filter(pk=clip.pk).update(unreferenced_at=None)
            continue
        if clip.unreferenced_at is None:
            SpeechClip.objects.filter(pk=clip.pk).update(unreferenced_at=now)  # grace begins
            continue
        if clip.unreferenced_at <= cutoff:  # still unreferenced a full day later
            if clip.file:
                (settings.TTS_DIR/clip.file).unlink(missing_ok=True)
            clip.delete()
    # Word references are read once as the exact referenced (word, language) tuples: sweeping one
    # query keeps maintenance short even for decks accumulated through supported CSV imports,
    # instead of one Card scan per clip inside SQLite's single writer.
    referenced_words = set(Card.objects.values_list("word", "target_language").distinct())
    for row in WordSpeech.objects.all():
        if row.file:
            known.add(row.file)
        if (row.word, row.language) in referenced_words:
            if row.unreferenced_at is not None:
                WordSpeech.objects.filter(pk=row.pk).update(unreferenced_at=None)
            continue
        if row.unreferenced_at is None:
            WordSpeech.objects.filter(pk=row.pk).update(unreferenced_at=now)  # grace begins
            continue
        if row.unreferenced_at <= cutoff:
            if row.file:
                (settings.TTS_DIR/row.file).unlink(missing_ok=True)
            row.delete()
    # Interrupted or stale executions may leave final files and writer partials that no row of
    # either table references; the sweep unions both tables so neither kind's files are lost.
    for path in settings.TTS_DIR.glob("*.mp3*"):
        if path.is_file() and path.name not in known and path.stat().st_mtime < time.time()-86400:
            path.unlink(missing_ok=True)


def backfill_words(user, *, dry_run=False):
    """Count and queue missing, failed or skipped word clips for a learner's active Ready cards,
    deduplicated by (language, word); queued, in-flight and finished words coalesce, so repeated
    runs enqueue nothing. Only actual transitions count as enqueued."""
    counts = dict.fromkeys(("missing", "failed", "queued", "processing", "completed", "enqueued"), 0)
    cards = Card.objects.filter(deck__owner=user, ready=True, archived=False, deck__archived=False)
    for word, language in cards.order_by("word", "target_language").values_list("word", "target_language").distinct():
        if not word.strip():
            continue
        row = WordSpeech.objects.filter(key=word_key(language, word)).first()
        if row is None:
            counts["missing"] += 1
        elif row.state in ("failed", "skipped"):
            counts["failed"] += 1
        elif row.state == "queued":
            counts["queued"] += 1
        elif row.state == "processing":
            counts["processing"] += 1
        elif row.state == "done":
            counts["completed"] += 1
        if dry_run:
            continue
        if (row is None or row.state in ("failed", "skipped")) and enqueue_word(word, language, backfill=True):
            counts["enqueued"] += 1
    return counts
