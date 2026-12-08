"""Shared Example Revision reference checks below the work, review, and media seams."""
from django.db.models import F, Q

from .models import Card, GenerationJob


def pair_referenced(pair):
    """Current references keep media: the card's active pair, a pinned cue, and any completed
    rotation candidate carrying the current source and rotation token. Archived decks count too."""
    return (Card.objects.filter(Q(active_pair=pair) | Q(cue_pair=pair)).exists() or
            GenerationJob.objects.filter(mode="rotation", state="done", result=pair,
                token=F("card__rotation_token"), source_version=F("card__source_version")).exists())


def word_referenced(word, language):
    """A word clip stays as long as any card — archived cards and archived decks included —
    still carries the exact word and language."""
    return Card.objects.filter(word=word, target_language=language).exists()
