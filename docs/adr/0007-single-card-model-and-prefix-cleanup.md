# ADR 0007: Single card model and prefix cleanup

Date: 2026-12-07
Status: Accepted
Supersedes: the Generic/Vocabulary card-type split from ADR-0002-era planning; follows ADR 0006.

## Context

V1 originally carried two authored card sources: Generic cards (question/answer/explanation with optional cloze blanks) and Vocabulary cards (word/explanation/languages with AI-generated Recognition/Production examples). Increments #42 and #43 retired the Generic/Cloze source entirely: authoring, runtime branches, frozen-snapshot compatibility paths and finally the database schema (`0016_delete_generic_cards`) were removed, leaving one Card model everywhere.

That retirement left misleading `vocabulary` qualifiers across external HTTP routes, management-command names, prompt keys, CSS classes, UI copy, test module names and documentation, even though only one card type remains. Migration `0016` deliberately deletes every remaining Generic card with its cascaded presentations, attempts, scored reviews, generation jobs and staged recordings, irreversibly: the [operations guide](../operations.md#local-development) records the required pre-upgrade cold backup and matching application image.

Two constraints shape the cleanup:

- Existing `Card.identity` SHA-256 digests embed the literal tag `"vocabulary"` in the hashed input, and Cloze-era `rendering.fingerprint` inputs embed `"cloze-v1"`. Renaming those literals would change every stored identity and effectively orphan learning progress. [ADR 0006](0006-structured-vocabulary-details.md) already relies on `Card.explanation` staying the stable compatibility source; identity stability follows the same principle.
- The `card_fields` operator command must keep reading and writing manifests in the exact `"vocabulary-fields-v1"` format, including the constant `"kind": "vocabulary"` tag inside `source_digest`, so manifests exported before the cleanup remain applicable.

## Decision

1. **External surface renames without aliases.** The HTTP routes become `POST /api/v1/decks/<id>/cards/` and `GET /api/v1/cards/<id>/` (`api_card_create`, `api_card`); the management commands become `api_key` and `card_fields`; the documented caller-side environment variable becomes `CARD_API_KEY`. Old `/vocabulary-cards/` routes and old command names are removed, not aliased. This is a private, single-deployment product with one authorized API consumer generation; per user decision, the breaking rename is preferable to carrying legacy qualifiers indefinitely.
2. **Internal prefix cleanup.** `PROMPTS` keys become `'production'`/`'recognition'` (prompt bodies and the `spoken-audio-v6-candidate-1` version stay byte-identical, so live grading semantics are unchanged); CSS classes become `.card-pronunciations`/`.card-synonyms`; UI copy and test module/helper names drop the redundant prefix.
3. **Hash literals stay.** `authoring.identity` keeps hashing `["vocabulary", ...]` and `rendering.fingerprint` keeps `"cloze-v1"` inside its input. The literals are encapsulated in those functions, documented with inline comments, and pinned by an explicit digest-stability regression test. No identity backfill runs.
4. **Manifest compatibility stays.** `card_fields` keeps the `"vocabulary-fields-v1"` format identifier and the constant kind tag in `source_digest` so pre-cleanup manifests validate and re-apply unchanged.
5. **Generic acceptance scope retires with the feature.** V1-spec fixtures and cases that only exercise Generic/Cloze behavior are removed from the living specification; this ADR records that retirement. Historical archives (`docs/planning/`, `docs/implementation/`, earlier ADRs) stay unedited as the record of what was decided and when.

## Consequences

- Stored identities, frozen snapshots, scored history and progress are untouched; the pre/post-upgrade manifest digest remains identical.
- Callers must adopt the new routes, command names and `CARD_API_KEY` in the same release that deploys the cleanup; there is no transition window.
- Future renames of the hash literals would require a deliberate, separately authorized identity migration, exactly like renderer-identity changes.
