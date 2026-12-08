import csv
import hashlib
import io
import json
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from .models import Deck, Card, GenerationJob, Presentation, Attempt
from .rendering import render
from . import lexical, speech

SOURCE_FIELDS = ("word", "explanation", "native_language", "target_language")
LANGUAGE_PAIRS = {("English", "Chinese"), ("English", "Spanish"), ("Spanish", "Chinese")}


def validate_source(fields):
    data = {k: fields.get(k, "") for k in SOURCE_FIELDS}
    if data["explanation"] is None:
        data["explanation"] = ""
    if any(not isinstance(v, str) or (not v.strip() and key != "explanation")
           for key, v in data.items()):
        raise ValidationError("Required source fields must contain text.")
    try:
        for value in data.values():
            value.encode("utf-8")
    except UnicodeError:
        raise ValidationError("Source fields must contain valid Unicode text.") from None
    if (data["target_language"], data["native_language"]) not in LANGUAGE_PAIRS:
        raise ValidationError("Choose different supported target and native languages.")
    return data


def identity(data):
    # The "vocabulary" tag inside the digest keeps existing card identities stable
    # (ADR 0006); the literal is retained deliberately per ADR 0007.
    key = [data["word"], render(data["explanation"]).identity, data["target_language"], data["native_language"]]
    return hashlib.sha256(json.dumps(["vocabulary", key], ensure_ascii=False).encode()).hexdigest()


def new_generation(card, mode="initial"):
    return GenerationJob.objects.create(card=card, source_version=card.source_version, mode=mode,
        provenance=({"enrich_source": True, "input_identity": card.identity, "input_explanation": card.explanation,
                     "teaching_details": {"source": card.explanation, "details": lexical.details(card)}}
                    if mode == "initial" else {}),
        **({"token": card.rotation_token} if mode == "rotation" else {}))


@transaction.atomic
def request_example_regeneration(card, *, expected_source_version, expected_pair_id):
    """Queue one durable learner-requested pair replacement without touching automatic rotation."""
    card = Card.objects.select_related("deck").get(pk=card.pk)
    if not card.ready or card.archived or card.deck.archived:
        raise ValidationError("Only a Ready card with saved examples can prepare new ones.")
    if card.source_version != expected_source_version or card.active_pair_id != expected_pair_id:
        raise ValidationError("This page is out of date. Reload to see the current examples.", code="stale_source")
    active = card.generation_jobs.filter(mode="manual", source_version=card.source_version,
        provenance__requested_pair_id=expected_pair_id, state__in=["queued", "processing"]).first()
    if active:
        return active
    if card.generation_jobs.filter(mode="manual", source_version=card.source_version,
            provenance__requested_pair_id=expected_pair_id, state="failed").exists():
        raise ValidationError("Preparing new examples failed. Your current examples were kept; use Try again.", code="retry_directed")
    return GenerationJob.objects.create(card=card, source_version=card.source_version, mode="manual",
        provenance={"requested_pair_id": expected_pair_id})


def initial_inputs(deck):
    return GenerationJob.objects.filter(card__deck=deck, mode="initial", source_version=F("card__source_version"))


def definition_generated(card):
    return card.generation_jobs.filter(source_version=card.source_version, mode="initial",
                                       provenance__definition_generated=True).exists()


def duplicate(deck, data):
    cards = Card.objects.filter(deck=deck)
    if not data["explanation"].strip():
        return cards.filter(word=data["word"], target_language=data["target_language"],
                            native_language=data["native_language"]).order_by("pk").first()
    key = identity(data)
    existing = cards.filter(identity=key).first()
    if not existing:
        job = initial_inputs(deck).filter(provenance__input_identity=key).select_related("card").first()
        existing = job.card if job else None
    return existing


def create_prepared(deck, data):
    card = Card.objects.create(deck=deck, identity=identity(data), ready=False,
                               **data, **lexical.columns(lexical.parts(data["explanation"])))
    new_generation(card)
    speech.enqueue_word(card.word, card.target_language)
    return card


@transaction.atomic
def create_card(deck, fields):
    deck = Deck.objects.get(pk=deck.pk)
    if deck.archived:
        raise ValidationError("Restore this deck before changing its sources.")
    data = validate_source(fields)
    existing = duplicate(deck, data)
    return (existing, False) if existing else (create_prepared(deck, data), True)


def invalidate_cards(cards):
    ids = list(cards.values_list("pk", flat=True))
    Presentation.objects.filter(card_id__in=ids).update(invalidated=True)
    Attempt.objects.filter(presentation__card_id__in=ids, state__in=["submitted", "processing", "failed"]).update(
        state="closed_unassessed", error="The source was changed or archived. This attempt cannot change progress.")
    GenerationJob.objects.filter(card_id__in=ids, state__in=["queued", "processing", "failed"]).update(state="cancelled")


@transaction.atomic
def save_card(deck, fields, card=None, *, expected_identity=None):
    deck = Deck.objects.get(pk=deck.pk)
    if deck.archived:
        raise ValidationError("Restore this deck before changing its sources.")
    if card is not None:
        expected_identity = card.identity if expected_identity is None else expected_identity
        card = Card.objects.get(pk=card.pk)
        if card.archived:
            raise ValidationError("Restore this card before changing its source.")
        if card.identity != expected_identity:
            raise ValidationError("This source changed after you opened the form. Reload the page before saving.", code="stale_source")
    data = validate_source(fields)
    # Browser textareas submit CRLF even when the displayed source has not changed.
    if card is not None and data["explanation"].replace("\r\n", "\n") == card.explanation.replace("\r\n", "\n"):
        data["explanation"] = card.explanation
    key = identity(data)
    existing = duplicate(deck, data)
    if existing and card and existing.pk == card.pk:
        existing = None
    if existing:
        raise ValidationError("This source already exists in this deck, including archived cards.")
    if card is None:
        return create_prepared(deck, data)
    reset = key != card.identity
    if reset:
        invalidate_cards(Card.objects.filter(pk=card.pk))
        card.source_version += 1
        card.progress_version += 1
        card.fsrs, card.review_count = {}, 0
        card.collection, card.streak, card.due = "Normal", 0, timezone.now()
        card.deferred_until = None
        card.active_pair = card.cue_pair = None
        card.cue_direction, card.direction_block, card.direction_index = "", [], 0
        card.rotation_token, card.ready = None, False
    try:
        details = (lexical.columns(lexical.edited_details(card, data["explanation"])) if
                   (card.definition is None or card.explanation != data["explanation"]) else {})
    except ValueError as error:
        raise ValidationError(str(error)) from None
    previous = (card.word, card.target_language)
    for k, v in {**data, **details}.items():
        setattr(card, k, v)
    card.identity = key
    card.save()
    if (data["word"], data["target_language"]) != previous:
        speech.enqueue_word(data["word"], data["target_language"])
    if reset and not card.ready:
        new_generation(card)
    return card


def read_csv(content):
    if len(content) > 5 * 1024 * 1024:
        raise ValidationError("CSV imports are limited to 5 MB; split this file into smaller batches.")
    try:
        reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True)
        headers = reader.fieldnames or []
        required = set(SOURCE_FIELDS) - {"explanation"}
        if len(headers) != len(set(headers)) or not required <= set(headers) <= set(SOURCE_FIELDS):
            raise ValidationError("Use unique source headers: " + ", ".join(SOURCE_FIELDS) +
                                  ". The explanation column may be omitted.")
        rows = []
        for index, row in enumerate(reader, 2):
            if index > 10001:
                raise ValidationError("CSV imports are limited to 10,000 records.")
            try:
                if None in row or any(v is None for v in row.values()):
                    raise ValidationError("The record has the wrong number of fields.")
                rows.append(validate_source(row))
            except ValidationError as e:
                raise ValidationError(f"CSV record {index}: {' '.join(e.messages)}") from None
        if not rows:
            raise ValidationError("The CSV contains no source records.")
        return rows
    except (UnicodeDecodeError, csv.Error):
        raise ValidationError("Use a valid UTF-8 CSV with standard quoting and complete records.") from None


def import_csv(deck, content):
    prepared = [(data, identity(data)) for data in read_csv(content)]
    with transaction.atomic():
        deck = Deck.objects.get(pk=deck.pk)
        if deck.archived:
            raise ValidationError("Restore this deck before importing.")
        keys = set(Card.objects.filter(deck=deck).values_list("identity", flat=True))
        keys.update(key for key in initial_inputs(deck).values_list("provenance__input_identity", flat=True) if key)
        expressions = set(Card.objects.filter(deck=deck).values_list("word", "target_language", "native_language"))
        created, skipped = 0, 0
        for data, key in prepared:
            expression = (data["word"], data["target_language"], data["native_language"])
            if key in keys or (not data["explanation"].strip() and expression in expressions):
                skipped += 1
                continue
            create_prepared(deck, data)
            keys.add(key)
            expressions.add(expression)
            created += 1
    return created, skipped


@transaction.atomic
def archive_card(card, archived):
    if archived:
        invalidate_cards(Card.objects.filter(pk=card.pk))
    Card.objects.filter(pk=card.pk).update(archived=archived)


@transaction.atomic
def archive_deck(deck, archived):
    if archived:
        invalidate_cards(Card.objects.filter(deck=deck))
    deck.archived = archived
    deck.save(update_fields=["archived"])
