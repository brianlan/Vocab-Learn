# Running and maintaining Vocab-Learn

The [development specification](specs/v1.md) owns product rules. This guide describes the delivered application, account administration, model settings and cold-backup procedure. See the [acceptance record](implementation/v1-acceptance.md) for executed checks and remaining device-specific verification.

## Development and production

Production runs on `rlan@101.35.98.66` in `/home/rlan/projects/Vocab-Learn`, serving
`https://vocab.1334986.xyz` with public HTTPS. The [2026-11-06 migration record](implementation/production-move-20261106.md)
describes the earlier private-host deployment.

This machine is development. Its private `.env` selects `COMPOSE_FILE=compose.yaml:compose.development.yaml`.
The development override uses project `vocab-learn-dev`, image `vocab-learn:dev`, independent named volumes,
and loopback HTTP at `http://127.0.0.1:8766`. Caddy is inactive in the default development profile.
The same account passwords work in the copied development data; sessions are separate.

```sh
docker compose build web
docker compose up -d
docker compose ps
```

Make and verify application/schema changes in development. A production release is a separate, explicitly requested operation:
back up production, deploy the reviewed commit/image, and migrate the live production database. Development data is never
copied back over live production data. The retired local `vocab-learn` containers and volumes are retained stopped for rollback,
with automatic restart disabled. [Migration evidence](implementation/production-move-20261106.md) records the initial move.

## Local development

Use Python 3.11 and FFmpeg/FFprobe on PATH. The requested environment is `/home/rlan/anaconda3/envs/mykik_py311`.

```sh
conda activate /home/rlan/anaconda3/envs/mykik_py311
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py createlearner your_username
python manage.py runserver 127.0.0.1:8766
```

In another terminal with the same Python environment and exported provider settings:

```sh
python manage.py runworker
```

Open `http://127.0.0.1:8766`. Only localhost HTTP is a supported development recording origin. Use private HTTPS for LAN clients. The local server intentionally binds loopback. Port 8000 may already belong to another service.

Local commands read the process environment; they do not automatically source `.env`. The default database and private audio directory are under ignored `var/`. Set `APP_DATA_DIR` and `AUDIO_DIR` for another location. `.env` is used by Compose.

Migration `0007_retain_incomplete_directions` restores cleared direction locks for existing incomplete Vocabulary reviews and Forgot reinforcement. Stop web/worker during upgrade. It restores the latest current-source scored direction against the current active example pair; already held questions remain fixed. It changes only direction index/cue fields, preserving due, memory, collection/streak, counts and history. Reversing this migration retains the restored locks; use a matching cold backup/image for an exact rollback.

The worker is required for spoken assessment and card preparation. Sources and submissions persist if it stops. Generation waits durably in Queued without an execution deadline; claiming starts its 300-second execution budget. The web exposes expired Generating work for explicit retry. Spoken assessments retain a 15-second budget measured from browser Stop & check: the server anchors its timer before any body-consuming middleware and stores the execution deadline as that anchor plus the total budget, so transfer, parsing, staging and any database lock wait each count against the absolute deadline exactly once; the browser keeps timeout/recovery visible once overdue even if an upload or response stalls, and obsolete legacy nonterminal attempts are invalidated (explicit Retry re-enters) on the shared expiry/status/claim/startup paths. Opening Practice does not silently retry uncertain paid calls.

Migration `0008_example_highlight_positions` adds and backfills the selected positions for saved example pairs. Stop web/worker for the upgrade. Original sentence/highlight strings, progress, schedules, direction locks and frozen history are preserved. Existing failed tasks require explicit Retry; migration does not call a model or retry them. Use a matching cold backup/image for an exact rollback.

Migration `0010_structured_vocabulary_details` adds three Vocabulary teaching properties. It does not rewrite sources
or backfill content automatically. Apply the reviewed [field extraction](#card-field-extraction) separately.

Migration 0011 adds learner preferences only. Existing accounts use enabled/English→Chinese defaults without a backfill;
their own Settings save creates the row. Cards, schedules, examples, jobs and frozen history are untouched. This is a
development change until an explicit production release; use the ordinary live-database upgrade procedure, never a
development database replacement.

Migration `0016_delete_generic_cards` permanently deletes every remaining legacy Generic card with its cascaded
presentations, attempts, scored reviews, generation jobs and staged recordings (uploads plus normalized companions),
then removes the retired `kind`/`question`/`answer` columns and tightens the `ready` default. Vocabulary cards, example
pairs, media, identities, schedules and scored history are preserved byte-identically. Take a cold backup and retain its
exact image before upgrading; the deletion is irreversible — Django rejects `migrate learning 0015` with
`IrreversibleError` — so roll back only with the matching pre-upgrade backup and image.

## Docker Compose and private LAN HTTPS

```sh
cp .env.example .env
```

Configure these deployment values in `.env`:

- `DJANGO_SECRET_KEY`: a new random secret; retain it across restarts/migration. Generate one with Python's `secrets.token_urlsafe(48)`.
- `MINIMAX_API_KEY`: the server-side provider credential, unless each task has its own override. An exported host variable takes precedence over `.env`.
- `LAN_BIND_IP`: this server's private LAN IPv4 address. The example defaults to loopback until you deliberately select the LAN interface.
- `APP_HOSTNAME`: initially `vocab.home.arpa`; every client must resolve it to `LAN_BIND_IP` using local DNS or a hosts entry.
- `APP_ORIGIN`: initially `https://vocab.home.arpa`. Include the port if you change `HTTPS_PORT` from 443.

Keep `.env` private and out of Git. Neither database/audio volumes nor web/worker ports are published. Only the configured IP and HTTPS port are published by Caddy.

```sh
docker compose build
docker compose up -d
docker compose ps
docker compose exec web python manage.py createlearner your_username
```

One `migrate` service completes before web/worker start. The same application image runs web and worker. Caddy uses an internal CA, retained in its named volumes.

To also bind a second private IPv4 address, add both lines to `.env`:

```dotenv
COMPOSE_FILE=compose.yaml:compose.secondary-ip.yaml
SECONDARY_LAN_BIND_IP=10.243.80.19
```

Compose merges the second Caddy port mapping with `LAN_BIND_IP`, keeping both addresses on `HTTPS_PORT`. Both addresses must be configured on the host. Apply with `docker compose config --quiet` and `docker compose up -d --no-deps caddy`. Future Compose commands automatically use both files through `.env`; remove the two lines to return to a single listener. Clients on either network resolve the same `APP_HOSTNAME` to the address they can reach and use the same HTTPS origin and trusted root. The web/worker processes and named data volumes do not need recreation for this change.

For a public host serving automatic Let's Encrypt HTTPS across one or more domains and displaying an ICP filing link in the footer, select `compose.public.yaml` in `.env`:

```dotenv
COMPOSE_FILE=compose.yaml:compose.public.yaml
LAN_BIND_IP=0.0.0.0
PUBLIC_BIND_IP=0.0.0.0
PUBLIC_HOSTNAMES=www.example.com, example.com
DJANGO_ALLOWED_HOSTS=www.example.com,example.com,localhost,127.0.0.1
DJANGO_CSRF_TRUSTED_ORIGINS=https://www.example.com,https://example.com
ICP_RECORD_NUMBER=
```

This override mounts `ops/Caddyfile.public` (automatic public ACME certificates without `tls internal`), exposes ports `80` and `443`, and keeps `caddy_data` / `caddy_config` persistent across restarts while leaving the internal `vocab.home.arpa` setup untouched. Setting `ICP_RECORD_NUMBER` renders a footer link to `https://beian.miit.gov.cn/` on both `/login/` and authenticated pages.

Export only Caddy's public root certificate:

```sh
mkdir -p var
docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt var/vocab-root.crt
```

On each supported desktop Chrome/Edge client, import that public root into the trust store used by the browser. Configure local name resolution, open the matching hostname, confirm there is no certificate warning, then allow microphone access. Do not export the CA private key or use certificate-warning bypasses. Client trust is a platform-specific setup step, not something the web application can install.

For a server-side TLS/hostname check, replace the example IP with the configured LAN address:

```sh
curl --cacert var/vocab-root.crt --resolve vocab.home.arpa:443:192.168.1.10 https://vocab.home.arpa/health/
```

This verifies the actual CA/hostname chain; it does not establish another client's browser trust or physical microphone behavior. HSTS is limited to one hour on the app hostname. Public preload and unrelated subdomain coverage are deliberately disabled for the private hostname; only those two inapplicable Django deployment warnings are silenced.

### Network configuration

If package downloads need a proxy, pass pip's `--proxy http://127.0.0.1:18080` on the host. A mirror can be selected for the image build using `--build-arg PIP_INDEX_URL=...`.

Inside a container, `127.0.0.1` refers to that container, not the host. Configure reachable server-side `HTTP_PROXY`/`HTTPS_PROXY` values in `.env` if outbound provider calls require them. Keep `NO_PROXY` for localhost and internal services. Caddy deliberately ignores inherited outbound proxy settings for its internal reverse-proxy route; this avoids sending Docker-only `web:8000` through a host proxy.

### Accounts and passwords

Accounts have private decks and progress. There is no public registration or email recovery. The deployer can create or reset learners from the CLI:

```sh
docker compose exec web python manage.py createlearner alice
docker compose exec web python manage.py changepassword alice
docker compose exec web python manage.py createsuperuser
```

The trusted administrator can use `/admin/` for Django user administration. Deck/Card admin views are read-only; learner-facing mutations apply source, history and scheduling rules. Password changes use Django's hashing and session invalidation. For noninteractive account creation, `createlearner NAME --password-env VARIABLE_NAME` reads a password from a named process environment variable without putting its value in command arguments.

Learners use **Settings** in their account area to enable/disable [selection add](specs/selection-add.md) and save a default
language pair. These are personal learning preferences, not provider/key controls. They apply across devices on page load;
disabling is also enforced by every selection-create request from an older page. The last successful destination Deck
stays browser-local and account-scoped. Blocked storage uses page-local memory; clearing browser storage forgets only the
destination, not cards or account preferences. Reload to refresh active Deck choices after changes in another tab.

### Independent model tasks

`AUDIO_ASSESS_*`, `GENERATOR_*`, `EXAMPLE_REVIEWER_*` and `DEFINITION_*` settings are independent. Generation defaults to Zhipu
`glm-5.3-flash` (`GENERATOR_PROTOCOL=zhipu`, budget sent as `max_tokens`, thinking `{"type":"enabled"}`) and requires an
explicit `GENERATOR_API_KEY`; review defaults to MiniMax `MiniMax-M3.1-Flash` (`EXAMPLE_REVIEWER_PROTOCOL=minimax`,
budget as `max_completion_tokens`, thinking `{"type":"adaptive"}`). Both chat roles send `GENERATOR_REASONING_EFFORT=max`
and `EXAMPLE_REVIEWER_REASONING_EFFORT=max`. The shared MiniMax key is offered only to tasks whose endpoint is the native
MiniMax origin and never to audio assessment origins. `DEFINITION_*` controls new card teaching-detail completion,
separately from example generation. The full settings/defaults are in `.env.example` and the
[creation increment](specs/vocabulary-creation.md). These new creation capabilities are development-only until a
production release.

Spoken assessment is one audio-capable model request per execution. `AUDIO_ASSESS_PROVIDER` selects the request dialect
and `AUDIO_ASSESS_API_MODE` selects the request/response family, with these supported combinations:

| Provider | `responses` | `chat_completions` (default) |
| --- | --- | --- |
| `qwen` (default; `qwen3.8-omni-flash`) | `/compatible-mode/v1/responses` | `/compatible-mode/v1/chat/completions` |
| `doubao` (`doubao-seed-2-1-lite-260915`) | `/api/v3/responses` | `/api/v3/chat/completions` |
| `stepfun` (`stepaudio-3-chat-preview`) | Unsupported; configuration error | `https://api.stepfun.com/v1/chat/completions` |

An unset or empty mode selects `chat_completions`. Responses remains available with
`AUDIO_ASSESS_API_MODE=responses`. Invalid values fail startup/profile validation without a paid request.
An empty `AUDIO_ASSESS_ENDPOINT` resolves to the matching full default above. An explicit endpoint override is
never rewritten and the mode is never inferred from its path. To adopt the new default on an existing deployment,
set `AUDIO_ASSESS_API_MODE=chat_completions` and clear `AUDIO_ASSESS_ENDPOINT` or change it to the matching
`.../chat/completions` URL; an existing explicit `responses` setting keeps using Responses. Keep the model and key.

All supported combinations request JSON output, send the normalized mono 16-kHz audio inline, use no tools and no
response-history chaining (Responses requests set `store=false`) and make exactly one model request per execution;
the returned units and English feedback are validated locally, without requesting or saving a new transcript. Thinking is not configurable: Qwen sends `reasoning={"effort":"none"}`
(Responses) or `reasoning_effort="none"` (Chat), and Doubao sends `thinking={"type":"disabled"}` with regular
`service_tier="default"` in both modes. StepAudio sends `modalities=["text"]` and uses provider-default reasoning;
no thinking override is sent because a documented off switch was not established for this model. Its reasoning
fields are discarded, never scored or persisted as learner feedback. Qwen transports that audio as MP3 (a provider-documented format) because its
documented inline limit is an encoded Base64 string under 10 MB and the accepted 500-second range is about 16 MB as
PCM; StepAudio uses the same MP3 conversion and conservative inline-size budget. The staged normalized WAV
artifact is unchanged and an oversized encoding fails unscored. Doubao receives the
normalized WAV as raw base64 in Chat and as a WAV data URI in Responses. A Responses result is scoreable only when
the provider reports a completed assistant message; failed, incomplete, refused or non-JSON answers stay unassessed
and reasoning text is never scored. `AUDIO_ASSESS_API_KEY` is always required for the selected origin. The selected
mode is frozen into each execution's judge provenance (no secrets), and explicit retries use current configuration
over the unchanged fixed recording.

The current Generator prompt is tracked as `lexical-pair-v7-a`: the original scope-workflow D plus the
learner-task context required by the example quality review (Recognition shows only the target sentence;
Production shows only the native sentence, with the explanation and target counterpart hidden). It is distinct from the
earlier unpromoted experimental `lexical-pair-v6` and from D2. Audio assessment selects
`spoken-audio-v7-candidate-1` in `learning/audio_prompts.py`. Each execution records that bundle version
and uses one direction-specific system prompt. Recognition keeps the v5 wording byte-for-byte.
Production accepts intact spoken English matches across spelling, word boundaries and differences limited
to final-consonant voicing. A Chinese cue that leaves the English word class open also permits a
conventional same-family form in the intended sense. Oral spelling still requires the exact letters of
an eligible form. The application continues to control A–E mapping, timing and progress.

The [paired Production comparison](implementation/production-grading-v7.md) records the v6 and v7
prompt hashes, StepAudio results and limitations. New executions pick up the bundle when released.
Completed assessments retain their saved judgments and provenance.

The earlier [v5 StepAudio comparison](implementation/stepaudio3-prompt-experiment.md) recorded 25/25 expected primary
judgments and 15/16 expected control results, with one timeout. Reasoning was present and some feedback described
`dissect` as `dissected`; this is selected-sample evidence, not guaranteed accuracy. Qwen/Doubao remain selectable;
their unchanged transport options do not establish grading parity with StepAudio under the new prompts.
The earlier [prompt investigation](implementation/production-target-authority.md) records superseded candidates.

All audio modes request only `{"units":[{"id":1,"outcome":"complete|partial|incorrect","reason":"short English reason"}]}`
or an explicit unassessable result. Extra top-level fields and invalid units stay unassessed. Existing transcripts
remain in history; new results display feedback without an empty transcript panel. There is no added pronunciation
score, second model call or automatic retry. See the [integration and release checklist](implementation/stepaudio3-integration.md)
for the explicit StepAudio environment switch after PR review and merge.
Definition requests continue to omit `reasoning_effort` and `thinking`. The Example reviewer prompt
is `example-review-v1`. New preparation and ordinary future rotations use D plus one review call. Deploying a prompt
does not refresh saved pairs, invalidate held questions or reset learning progress; the explicit refresh command below
remains a separate operation.

For another compatible provider, explicitly configure that task's full endpoint URL, model, protocol and API key.
Supported chat protocols are `minimax`, `zhipu` and `openai`; audio assessment providers are `qwen`, `doubao` and `stepfun`. Each
protocol fixes its token-budget key and accepted thinking values, and the configured protocol — never the model name —
selects the dialect. The default MiniMax credential is never sent to another origin.

Worker profiles are validated at startup, and production WSGI startup checks all four profiles without making paid
requests. After changing Compose settings, recreate web/worker so their process environments reflect the changes:

```sh
docker compose up -d --force-recreate web worker
```

Queued/new executions use settings at dispatch; already dispatched calls retain their profile. Frozen questions, recordings, timing, accepted examples and completed grades remain fixed. Retry is explicit; there is no automatic fallback or hidden provider retry. A configuration/account error requires deployer correction and can be closed unassessed.

### Import and daily learning

Create a private deck, then add a card or use Import CSV. [Samples and authoring syntax](examples/README.md) describe the exact schemas. Import is limited to 5 MB/10,000 source records and is all-or-nothing on validation failure; duplicates are skipped without overwriting/restoring them. Explanations may be omitted; missing definitions, pronunciation and close synonyms prepare before examples. Sources become study-ready only after valid paired examples are saved. Refresh their detail page for preparation status; failures expose Retry. A completed definition survives an example-stage retry. After a card is Ready, its detail page offers **Regenerate examples** to request another pair without editing the source; see [Correcting older Ready examples](#correcting-older-ready-examples).

### Card field extraction

The [field specification](specs/vocabulary-fields.md) owns the structured representation and preservation guarantees.
These commands target the development project. A production release remains separately authorized and must use its
live database and a current matching cold backup. Do not copy a development database or manifest onto production.

After migration 0010, export a plan, copy it to an ignored private directory for review, then apply that same plan:

```sh
docker compose exec web python manage.py card_fields export /data/migrations/vocabulary-fields.json
mkdir -m 700 -p var/exports/vocabulary-fields
docker compose cp web:/data/migrations/vocabulary-fields.json var/exports/vocabulary-fields/reviewed.json
# Review the private JSON before running the following command.
docker compose exec -T web python manage.py card_fields apply /dev/stdin < var/exports/vocabulary-fields/reviewed.json
```

The plan copies available definition, pronunciation and synonym information without model calls. Unknown synonyms stay
`null`; an explicitly empty list stays `[]`. No existing Ready card becomes unprepared because legacy metadata was absent.
Apply is atomic and source-fenced; repeat application skips matching rows, and a changed source requires a freshly
exported/reviewed plan. Standard input lets the command apply the actual reviewed file, including review edits.

Old `Card.explanation` text remains for source editing, input identity and old re-imports. Runtime teaching uses
`definition`, `pronunciations` and `synonyms`; new HTTP responses expose those properties alongside compatible `explanation`.
Each new initial preparation retains its complete structured input/result, including provided metadata omitted from
compatibility text. Export can reuse that record only for the current source revision and matching source boundaries;
retry preserves it. Fresh export after reversing/reapplying 0010 can recover those recorded values. Keep reviewed plans
and matching backups for older revisions whose source and provenance never recorded the missing metadata.
Frozen historical reviews keep their original content. See the [acceptance record](implementation/vocabulary-fields-acceptance.md)
for the executed development and production-copy rehearsal.

### Card HTTP creation

Create a user-bound application key from the deployer's terminal. Its secret appears once; keep it private.
These commands run in the local development project until this increment is released to production.
Password changes do not rotate application keys; revoke keys explicitly when replacing automation access.

```sh
docker compose exec web python manage.py api_key create torran --name "My script"
docker compose exec web python manage.py api_key list torran
docker compose exec web python manage.py api_key revoke torran --id KEY_ID
```

Put the secret in `CARD_API_KEY` in the caller's environment and use an existing owned deck ID.
For local development:

```sh
curl --fail-with-body http://127.0.0.1:8766/api/v1/decks/6/cards/ \
  -H "Authorization: Bearer $CARD_API_KEY" \
  -H 'Content-Type: application/json' \
  --data '{"word":"absorb","target_language":"English","native_language":"Chinese"}'
```

The response returns `id`, `created`, `ready` and `status_url` immediately. GET that status URL with the same header
to query preparation. A repeated explanation-less submission reuses an existing same-expression/language card in that
deck, including an archived card; it does not restore or overwrite it. Supply an explanation to teach a specific other sense.

Python callers can use the already-installed HTTP client:

```python
import os
import httpx

headers = {"Authorization": "Bearer " + os.environ["CARD_API_KEY"]}
response = httpx.post("http://127.0.0.1:8766/api/v1/decks/6/cards/", headers=headers,
                      json={"word": "absorb", "target_language": "English", "native_language": "Chinese"})
response.raise_for_status()
card = response.json()
print(httpx.get("http://127.0.0.1:8766" + card["status_url"], headers=headers).json())
```

After an approved production release, callers use `https://vocab.1334986.xyz` with normal public HTTPS certificate
verification. A browser login is unnecessary.
An API key authenticates only its owner and never substitutes for another user's ownership checks.

Use **Practice** on the dashboard or **Study this deck** in a private deck. Practice is continuous: the same selected scope restores its current unfinished question, while future questions are selected as needed. There are no study runs to start, finish or resume. The dashboard remembers the latest displayed scope as its default selection.

Due Forgot cards come first, followed by due reviewed Normal cards, then a random eligible unseen card. Reviewed cards retain earliest-due/card-ID order. New examples can become Ready during practice; checking an empty practice page again reevaluates current availability. Current questions and fixed submissions stay unchanged.

Skip and a confirmed unassessed exit set the card aside for 30 minutes across visits and scopes. Its stored FSRS due, memory, collection, streak and review direction remain unchanged. Due now excludes temporarily deferred cards; **Available again** shows when practice can resume. At expiry the card becomes eligible if its scheduler due permits. Repeating the same action does not extend the timer, and stale work cannot postpone newer progress. Already accepted work may still finish, subject to the existing terminal/progress guards.

Speak records the whole answer. Cancel is available before submission, including pending microphone permission. Stop & check fixes the complete recording before reference reveal and starts the 15-second budget; the server anchors the execution deadline to the request before the body-consuming middleware as the anchor plus the total budget — transfer, parsing, staging and any database lock wait count against that absolute deadline exactly once, so lock waiting cannot extend it. Read the back while processing; once the execution is overdue, recovery (Check submission, same-input Retry, unassessed exit) stays visible even when an upload or response stalls (the browser aborts stalled requests at ten seconds and keeps the outcome unconfirmed), and a service error permits the same paths earlier. Typed transcript changes and replacement recordings after reveal cannot affect the score. Upgrading deploys a migration that conservatively invalidates pending spoken attempts from before the request-anchored budget; receipt, audio and history are preserved and only explicit Retry re-enters.

Card backs show the authored target and original explanation. Recognition accepts concise equivalent meanings such as 吸收 for absorb; a correct word does not have to expand every property in its definition. Production still requires the target expression for complete recall. Generated example pairs contain sentences and minimal highlights only, with no separate translated definition.

### Initial D review intervals

For a Normal card, a D whose FSRS result remains in Learning is scheduled a uniformly selected 1, 2 or 3 elapsed days after the original submission. This replaces its minute-scale learning step while preserving FSRS memory/state and the learning step itself. Once D completes Learning and enters Review, its native adaptive interval applies. E remains fully history-adaptive, and Forgot retains its one-minute failure/partial and 24-hour first/second-success rules. The effective due is saved once and reused on processing/result replay. Deploying this policy does not reschedule existing cards or rewrite past reviews.

### Recovering failed initial preparation

Background generation starts its execution clock only when a worker claims it. Queued tasks may wait longer than seven minutes or survive a worker restart without failing; each claim receives its full `GENERATION_TIMEOUT_SECONDS` budget (default 420 seconds), shared by optional vocabulary completion, generation and the one Example Quality Review call — no stage gets a fresh window. The existing two-slot worker prioritizes queued spoken assessments when a slot becomes available. Running calls are not preempted. Changing concurrency or raising a timeout is not needed to correct queue ageing.

To explicitly recover a learner's failed initial preparation, preview and then requeue:

```sh
docker compose exec web python manage.py requeue_preparation alice --dry-run
docker compose exec web python manage.py requeue_preparation alice
```

This retries only the latest failed initial request for each active, current-version, not-ready source belonging to that learner. It reuses saved sources/jobs, preserves Ready pairs and learning/history, and skips active work, archives, other owners and older revisions. Rerunning does not enqueue duplicates. The command makes no provider calls; the worker processes committed requests independently. Its preview reports requests with prior dispatch metadata. This is an explicit retry, and old records without dispatch metadata do not prove that no remote request was ever issued.

A new model/transport/validation failure remains Failed and exposes Retry; no automatic paid retry is added. Queued and Generating are distinct on card details. Long queues still take time to process; the execution budget limits active work, not total preparation latency.

### Correcting older Ready examples

After upgrading to the lexical-pair prompt, preview and explicitly refresh a learner's existing examples:

```sh
docker compose exec web python manage.py refresh_examples alice --dry-run
docker compose exec web python manage.py refresh_examples alice
```

The second command makes paid generation-plus-review calls with at most two concurrent requests, using the independently
configured Generator and Example reviewer profiles. It saves new pair revisions and skips cards whose active pair already
uses both the current generator and reviewer prompt versions, so legacy pairs without reviewer provenance and pairs from
an older reviewer prompt are also refreshed. Failed calls (including reviewer rejection) leave the old pair available;
rerun explicitly to retry the remaining cards. Newer source/active-pair changes win over a stale correction result.
Not-ready cards, archived sources and other users are excluded; this command does not retry bulk-import preparation failures.

FSRS memory/due, collection, streak, review counts, direction position and historical grades stay intact. An unfinished question or fixed/failed submission in any scope keeps its original pair; the correction takes effect at a later safe presentation boundary. Obsolete rotation work is cancelled. Run this command separately from the cold-backup maintenance window.

Learners can request their own replacement pair from a Ready card's detail page with **Regenerate examples**.
It uses the same generation-plus-review pipeline and the same preservation guarantees, applies the new pair automatically
on success, and offers an explicit retry on failure. Unlike this deployer command, a learner request leaves automatic
rotation intent and pending jobs untouched, so a later qualifying Quick recall can still replace the manual pair normally.

### Sentence speech

Every saved Example Pair revision (initial preparation, a source edit re-run, automatic rotation, a learner regeneration
and an operator correction) durably queues one synthesis task per sentence side. Text becomes Ready immediately; each
side becomes playable as soon as its own clip finishes. `SPEECH_*` settings are independent and default to a synchronous
MiniMax request (`SPEECH_ENDPOINT=https://api.minimax.cn/v1/t2a_v2`, model `speech-2.8-turbo`, mono MP3 at 64 kb/s).
Word and sentence requests set `language_boost` to the clip's language and record the value in synthesis provenance.
`SPEECH_API_KEY` falls back to the shared `MINIMAX_API_KEY` at the MiniMax origin only. Per-language voices
(`SPEECH_VOICE_ENGLISH`, `SPEECH_VOICE_SPANISH`, `SPEECH_VOICE_MANDARIN`) default to `English_CalmWoman`,
`Spanish_DeterminedManager` and `Chinese (Mandarin)_Warm_Bestie`; a profile change applies to later dispatches,
including explicit retries, while each successful file keeps its original synthesis provenance. The Spain Spanish voice
remains a candidate until a listening check on representative sentences passes; record the audition outcome in the
release handoff. These clips are development-only until that evidence exists.

### Word speech

Creating a card (web form, CSV import, selection-add or the card HTTP API) and editing a card's word or target language
durably queue one MiniMax synthesis of the word itself, keyed by the exact `(language, word)` pair: every card and deck
that shares the pair — across learners — coalesces onto the same clip. Word clips and sentence clips share the one
dedicated speech worker slot and the same `SPEECH_*` profile; foreground work (newly saved cards and pairs) is claimed
before queued backfill in `(backfill, requested_at)` order. A word clip stays as long as any card carries the exact
word and language, archived cards and archived decks included; once the last matching card is edited away or deleted,
the clip is removed after 24 hours of inactivity under the same grace rules as sentence clips, and an orphan sweep that
unions both tables reclaims stray MP3 files from `TTS_DIR`.

To preview and then queue missing, failed or skipped word clips for a learner's active Ready cards:

```sh
docker compose exec web python manage.py queue_word_speech alice --dry-run
docker compose exec web python manage.py queue_word_speech alice
```

The preview writes nothing and calls nothing. Queueing deduplicates by `(language, word)`, skips in-flight and
completed work, and coalesces repeated runs; failed and skipped words are requeued and retried with the current
profile.

The worker gives speech one dedicated execution slot and prefers newly saved revisions over queued backfill, so a slow
or failed synthesis never takes an assessment or preparation slot and fails only its own clip. Finished MP3 files are
private (`0600`) under `TTS_DIR` (default `/data/tts` in the `app_data` volume, inside the cold backup). Sentence clips
whose example revision keeps a reference — the card's active pair, a pinned cue, or an eligible completed rotation
candidate, including archived cards and decks — are kept; a revision that loses every reference has its clips removed
after 24 hours of inactivity, leaving example text and frozen review history untouched.

To preview and then queue missing or failed sides for a learner's active Ready pairs:

```sh
docker compose exec web python manage.py queue_example_speech alice --dry-run
docker compose exec web python manage.py queue_example_speech alice
```

The preview writes nothing and calls nothing. Queueing affects only missing or failed sides, skips in-flight and
completed work, and coalesces repeated runs. A failed side stays failed with its recorded category; rerun the command
to retry it with the current profile.

### Example illustrations

When `ILLUSTRATION_ENDPOINT` is set, each saved Example Pair revision durably queues one illustration. That includes
initial preparation, a source edit re-run, automatic rotation, learner regeneration and operator correction. Both
sentences share the same ready image. Pair saving, assessment and sentence speech run independently of illustration
availability. The caption writer receives the target expression and both saved sentences
in language-named fields. It writes an English scene caption focused on visible evidence of the expression. The
worker appends the fixed wordless gouache style and sends the result to the private FLUX.3 Image Klein renderer with
the configured model and a stable per-revision seed. Both provider calls, image validation and publication share the
illustration deadline (`ILLUSTRATION_TIMEOUT_SECONDS`, default 300 seconds). A failed caption ends the illustration
execution. The backfill command can retry it with the current configuration.

Generated images are validated WebPs capped at 128 KiB and stored as private (`0600`) files under `ILLUSTRATIONS_DIR`
(default `/data/illustrations` in the `app_data` volume, inside the cold backup). The authenticated route serves each
file only to the owning learner. New renders record the caption model, `illustration-v2` prompt version, renderer
model, endpoint, timeout, seed and checkpoint revision. Ready files are reused with their saved provenance.

The caption writer defaults to `ILLUSTRATION_CAPTION_ENDPOINT=https://api.minimax.cn/v1/chat/completions` and
`ILLUSTRATION_CAPTION_MODEL=MiniMax-M3.1-Flash`. It uses MiniMax-compatible Chat Completions with max reasoning,
separate reasoning output and a 4,096-token completion limit. `ILLUSTRATION_CAPTION_API_KEY` takes precedence over
the shared `MINIMAX_API_KEY`. The shared key is available only to the built-in MiniMax HTTPS origin. A different
origin requires its own `ILLUSTRATION_CAPTION_API_KEY`.

The renderer is a thin authenticated adapter in front of the pinned INT8 ComfyUI runtime. The runtime is ComfyUI
v0.46.0 with Triton serving `http://127.0.0.1:8188` on the GPU host, supervised by the `vocab-illustration-int8` user
service in the `vocab-image-flux3-int8` Conda environment of the operator's SSD Miniforge installation. The service
must start ComfyUI with `--force-output-rerun`: the adapter removes each render's temporary output after the round
trip, and without that flag ComfyUI's node-output cache would re-emit the removed filename for a repeated
prompt+seed pair instead of rendering again, so an identical-input retry (the worker's revision path reuses both)
would keep failing with a missing-file error while the runtime was healthy. The flag re-runs the output node and
re-materializes the file while upstream nodes stay cached. The adapter
submits the repository-owned pinned graph `ops/illustration-workflow.json` — the tested INT8 pilot graph,
SHA-256 `0eadfe4e129f769641ea4eb6b4e94948f03d4fb8638ca08a9d96faf36d65f27a` — to loopback ComfyUI with only the
request's prompt text and noise seed substituted. The graph pins the INT8 loaders, the 768 × 576 latent, the 16-step
Euler schedule and every other inference input. Each accepted graph carries a caller-supplied prompt id, so the
adapter owns its inference work end to end: it admits one render at a time within the request budget, bounds the
whole round trip — every HTTP exchange including status and header reads — by one deadline, and on every exit path (success, failure,
timeout, lost acknowledgement) cancels its queued or running job, waits out the terminal state, removes the
render's temporary files from ComfyUI's temp directory (they are not auto-cleaned and a history delete only forgets
the in-memory entry), and only then erases the history entry, which stays behind as the ownership record while any
file remains. A cleanup that cannot complete, a failed upstream exchange, or a submission whose
outcome is unknown — a timeout, a dropped connection after the graph was sent, or an unreadable
acknowledgement — keeps the ownership record and gates admission: until recovery finishes the
renderer answers a bounded 503 and submits no new inference. Unsuccessful HTTP statuses are
rejected centrally, so a failed exchange is never decoded as successful state or image data.
An uncertain submission is never dropped for age or absence — current absence does not prove a
not-yet-enqueued submission can no longer appear — so it keeps gating admission until it is
observed in the runtime, cancelled and cleaned like any owned job; only a connection the runtime
refused before the graph could be sent, or a synchronous 4xx rejection, prove that nothing was
issued. Restarting the renderer is the explicit operator recovery for a submission that never
arrives. Every exchange is interrupted by the absolute deadline via a watchdog that
shuts the socket down — trickling header or body senders cannot hold a render slot past the budget — and TLS
handshakes run per connection with a finite
timeout, so an idle connection cannot stall the listener for other clients. It returns a 512 × 384 WebP
at quality 76 together with the INT8 checkpoint identity. The renderer refuses to start without `--api-key` and
`--temp-dir`, rejects a non-positive or non-finite `--timeout`, and authenticates every request. For private HTTPS
it can terminate TLS itself:

```sh
# once, on the GPU host: a private CA and a leaf certificate valid for the private LAN address
cd <renderer root>
openssl req -x509 -newkey rsa:2048 -nodes -keyout renderer-ca.key -out renderer-ca.crt -days 825 \
    -subj "/CN=Vocab Renderer Dev CA"
openssl req -newkey rsa:2048 -nodes -keyout renderer.key -out renderer.csr -subj "/CN=<gpu-host private IP>"
printf "subjectAltName=IP:<gpu-host private IP>\nextendedKeyUsage=serverAuth\n" > san.ext
openssl x509 -req -in renderer.csr -CA renderer-ca.crt -CAkey renderer-ca.key -CAcreateserial \
    -out renderer.crt -days 825 -extfile san.ext && rm san.ext renderer.csr
chmod 600 renderer-ca.key renderer.key

# on the GPU host, under a supervisor (here a transient systemd user unit)
~/miniforge/envs/vocab-image-flux3-int8/bin/python ops/illustration-renderer.py \
    --model black-forest-labs/flux-3-image-klein \
    --comfyui http://127.0.0.1:8188 \
    --temp-dir <ComfyUI base-directory>/temp \
    --revision int8-convrot@3b767ff9b5261d71645e2ec49d87d298d955238d \
    --api-key <worker credential> --host <gpu-host private IP> --port 8443 \
    --tls-certfile renderer.crt --tls-keyfile renderer.key
```

Checkpoint provenance: base `black-forest-labs/flux-3-image-klein` revision
`3b767ff9b5261d71645e2ec49d87d298d955238d` as a local INT8 ConvRot conversion of authorized BF16 weights — denoiser
`flux3-klein-3b767ff-local-int8-convrot.safetensors` under `models/diffusion_models/`, text encoder
`qwen3vl-4b-3b767ff-local-int8-convrot.safetensors` under `models/text_encoders/`, and pilot VAE
`flux2-vae-3b767ff.safetensors` under `models/vae/` on the GPU host.

Set `ILLUSTRATION_ENDPOINT` (for example `https://<gpu-host-private-IP>:8443/render` for the adapter's own TLS
endpoint; `http://…:8790/render` with `ALLOW_INSECURE_PROVIDER_HTTP=1` remains a development-only opt-in for plain
HTTP and does not satisfy the private-HTTPS requirement), `ILLUSTRATION_MODEL` (default
`black-forest-labs/flux-3-image-klein`) and `ILLUSTRATION_API_KEY` in the application environment; an empty endpoint
disables queueing and dispatch. The worker verifies the renderer certificate with normal TLS trust: copy
`renderer-ca.crt` to the application host (a private, ignored directory is fine), point `RENDERER_CA_FILE` at it,
and the worker builds its trust bundle from the system store plus that CA at startup — no application code change,
and external provider verification keeps working. `ALLOW_INSECURE_PROVIDER_HTTP` stays `0` in production. When a
proxy is injected into the containers (for example by the Docker client), add the renderer address to
`NO_PROXY_DESTINATIONS` so private renderer traffic bypasses it. A model mismatch returns a clear configuration
error. The worker gives illustrations one dedicated execution slot (separate
from speech), prefers newly saved revisions over backfill, and reclaims images whose revision loses its last
reference after 24 hours of inactivity under the same rules as speech; a returning reference resets the grace, and
example text and frozen history are never touched.

To preview and then queue missing or failed illustrations for a learner's active Ready pairs (bounded by `--limit`):

```sh
docker compose exec web python manage.py queue_example_illustrations alice --dry-run --limit 12
docker compose exec web python manage.py queue_example_illustrations alice --limit 12
```

The preview records missing, failed, queued, processing and ready counts with zero writes. Queueing affects only
missing or failed illustrations and coalesces repeated runs.

**Required development GPU sample before broad backfill.** Completed 2026-11-27 in development against the pinned
INT8 runtime: ComfyUI v0.46.0 + Triton (`vocab-illustration-int8` user service, loopback `127.0.0.1:8188`,
started with `--force-output-rerun` so removed temp outputs render again on identical inputs) on the
GPU host, with the adapter from this repository run beside it as the transient `vocab-illustration-adapter-dev`
user unit (copy kept in the pilot root; `systemctl --user stop vocab-illustration-adapter-dev` ends it) bound to the
private LAN address and terminating private HTTPS itself (private CA, leaf certificate with the address as SAN).
The recorded dispatch below ran through the verified HTTPS endpoint with normal certificate and hostname
verification (`ALLOW_INSECURE_PROVIDER_HTTP=0`, the CA trusted via `RENDERER_CA_FILE`), the renderer address added
to `NO_PROXY_DESTINATIONS` to bypass the injected container proxy:

- Renderer host, bind address, checkpoint path and revision: GPU host `10.133.109.47`, adapter `https://0.0.0.0:8443`
  (private CA + IP-SAN leaf in the pilot root; CA copy trusted by the worker), loopback ComfyUI `127.0.0.1:8188`,
  temp directory `<ComfyUI base-directory>/temp`; pinned graph `ops/illustration-workflow.json`
  (SHA-256 `0eadfe4e129f769641ea4eb6b4e94948f03d4fb8638ca08a9d96faf36d65f27a`, verified against the pilot copy);
  the INT8 ConvRot denoiser, text encoder and pilot VAE per the checkpoint identities above; revision
  `int8-convrot@3b767ff9b5261d71645e2ec49d87d298d955238d`.
- Worker dispatch evidence and file sizes: one development learner with twelve ready pairs (four per language pair)
  was previewed (`--dry-run --limit 12`: missing 12, failed 0) and then queued (`--limit 12`); all 12 reached
  `done` with per-revision seeds, the checkpoint revision and the verified HTTPS endpoint recorded in provenance.
  Stored WebPs measured 25–44 KiB (432 KiB total). Owner retrieval returned 200 `image/webp`, another learner 404
  and an anonymous request 302. Warm worker-to-renderer re-renders of six saved pairs (two per language pair, same
  prompts and seeds) measured a 2.36 s median (2.34–2.44 s) over the verified HTTPS endpoint, consistent with the
  pilot's 2.39 s loopback median. After the run ComfyUI's temp directory held no leftovers — the adapter had
  cancelled and cleaned up every owned job and file.
- Scene-fidelity/lettering review across the three language pairs: six stored images reviewed (two per pair). The
  pond daybreak glimmer, pan washing at the sink, blue-umbrella hand-off, cat stretching on the sunny windowsill
  and blowing out the birthday candles all read clearly in the pilot gouache style with no lettering or captions;
  the baila kitchen scene conveyed the kitchen and a mid-motion standing figure but not a lone dancer — recorded
  for future prompt tuning, no change in this repository.

**Grounded caption development sample (2026-11-28).** An isolated development database held six validated synthetic
Ready pairs, two per supported language combination. The `queue_example_illustrations qa-learner --dry-run --limit 6`
preview reported six missing. The queue command and development worker processed all six with MiniMax-M3.1-Flash
and the pinned INT8 renderer over verified HTTPS. The repeat preview reported six ready. Each 512 × 384 WebP was
16–37 KiB, with 140 KiB stored in total. Captioning took a median 4.27 seconds in this sample. The files carried
`illustration-v2`, the caption model and INT8 checkpoint, and the owner could retrieve them through the application.

The captions described the physical cues in all six pairs. The flour falling through the sieve, the cashier
handing the umbrella to the customer, the cobwebbed loom beside the active sewing machine and the red bow being
loosened read clearly in the images. The former floodwater level and the cyclist's evasive turn were hard to make
out. The flour-sifting scene looked photographic, and the bakery jars had faint label-like marks without legible
lettering.

## Persistence, audio expiry, and upgrade

Named volumes are `app_data`, `audio_tmp`, `caddy_data` and `caddy_config`. SQLite starts in rollback-journal mode. Do not enable WAL without verifying the runtime/topology. Do not delete volumes during an ordinary restart.

Assessed audio is deleted after the result commits. Failed/interrupted audio expires at original submission +24 hours, including after retries/restarts/restores. Durable results, history and previously saved transcripts remain; new assessments do not generate transcripts. Access checks enforce expiry; the worker performs physical cleanup at startup and every minute. A powered-off server cleans up after restart. Manual cleanup is available:

```sh
docker compose exec worker python manage.py cleanaudio
```

For an application upgrade, take a cold backup first, stop writers, build/select the intended image, run migrations once, then restart:

```sh
docker compose stop web worker
docker compose build
docker compose run --rm migrate
docker compose up -d web worker caddy
```

Migration `0004_continuous_practice` removes historical run metadata while preserving card progress, presentations, attempts, scored reviews, frozen inputs and deadlines. It also copies presentation scope and the remaining time of recent valid neutral deferrals. Legacy unassessed exits have no separate closure timestamp, so their remaining deferral is reconstructed from the saved submission time. Take a cold backup and retain its exact image before upgrading; this migration is not reversible with `migrate` alone. Roll back using the pre-upgrade backup and matching image. Existing question URLs remain valid; old run bookmarks redirect to the dashboard and old start forms redirect to Practice.

Migration `0005_remove_examplepair_gloss` intentionally removes the generated definition column from example pairs. All other fields and historical presentation/review JSON remain unchanged; old grades are not recalculated. Retain the pre-upgrade cold backup and image to recover that removed column on rollback. Existing Ready sentences need the explicit correction command above to benefit from the new generation prompt.

Migration `0006_generation_execution_budget` adds nullable start times/deadlines and a queue-order index, and clears only legacy queued deadlines. Done, failed and processing records retain their old deadlines and metadata; unknown historical start times stay empty. It does not retry old failures automatically. Take a cold backup and preserve its matching image; rollback uses that artifact rather than reversing the changed queue semantics. Run the explicit recovery command after upgrading, separately from the backup window.

## Delivered cold backup and restore

Run the provided host-side Python command from the production checkout on `101.35.98.66`. It uses the deployed
application image and Docker CLI; no extra Python packages are required. The loopback development profile has no active
Caddy instance and is not the target of this production backup workflow.

```sh
python ops/backup.py create backups/v1-snapshot
```

The procedure stops web/worker/Caddy, archives durable application and Caddy volumes consistently, and restarts only their existing containers that were previously running. Do not run migrations, management-command writers or other instances sharing these volumes during the maintenance window; the script rejects an active migration service. Artifacts have private permissions. The manifest records the actual image ID, applied migration names, renderer/FSRS versions, procedure-source hash and artifact SHA-256 digests. Temporary audio and deployer secrets/environment are excluded. Preserve required secrets separately under operator control. A failed backup does not silently overwrite another snapshot.

Transfer the backup directory and the matching application image/configuration to the new server. Export the built image with `docker image save vocab-learn:v1 -o backups/v1-image.tar` and import it there with `docker image load -i backups/v1-image.tar`; rebuilding from a rolling base can produce a different image ID. Use a fresh Compose project/volumes for restore. No running target or existing volume data is overwritten:

```sh
python ops/backup.py restore backups/v1-snapshot --project vocab-restored
docker compose -p vocab-restored run --rm migrate
docker compose -p vocab-restored up -d web worker caddy
```

Use the exact backup image first; the script rejects an image mismatch. Configure a nonconflicting LAN IP/port if testing a second project on the same server. Restore validates digests and SQLite integrity, retains CA identity, and leaves processes stopped until the operator starts them. Existing empty directory scaffolding is allowed; existing files are not. Required Django/provider secrets are supplied separately, not recovered from the snapshot.

Missing or expired recording audio always becomes an explicit technical/unassessed path — including for legacy attempts that already hold a saved transcript; there is no transcript-only Retry. A committed grade replays without another scored review, schedule update, direction slot or rotation. Startup/retry never extends the original audio expiry.

Keep the original hostname/CA relationship and update local DNS/hosts for a new server address. Verify account isolation, card/history/progress continuity, actual TLS, browser microphone access and representative review before calling a migration successful.

## Tests and evidence

```sh
python -m pip install -r requirements-dev.txt
python manage.py test learning.tests --noinput
python manage.py check
python manage.py makemigrations --check --dry-run
docker compose config --quiet
docker compose exec web python manage.py check --deploy
```

Tests use a separate file-backed SQLite test database. They include real competing database connections, whole-stage timeout behavior, and supervisor recovery after a stalled provider or conversion child. Fake outputs test application rules, not linguistic accuracy.

`tests/browser_smoke.py` exercises a dedicated account against a running server using a supplied synthetic WAV and Chromium executable. It creates/archives its own QA decks and can make paid calls to configured audio-assessment/Generator providers while waiting for card preparation. The supported verification is the **isolated loopback run**: point every provider task endpoint (`GENERATOR_ENDPOINT`, `DEFINITION_ENDPOINT`, `EXAMPLE_REVIEWER_ENDPOINT`, `SPEECH_ENDPOINT`, `AUDIO_ASSESS_ENDPOINT`) at local stubs with throwaway task keys and run the documented command against that local server; a single synthetic WAV cannot be assumed to match a randomized live cue, so live previews must not be assumed to score the recording correctly. Use isolated loopback providers for synthetic verification; this is not live-provider evidence. Supply a private JSON access file with `username`, `password` and `url`, and keep results private. HTTPS runs require OpenSSL on PATH to create an ephemeral certificate trusted only for the loopback fixture; the application certificate is still verified.

```sh
python tests/browser_smoke.py --access-file /private/access.json --audio /private/fixture.wav --chromium /path/to/chrome --output /private/browser-results
```

`scripts/probe_providers.py --live --output /private/results.json` explicitly opts into paid public-fixture model probes; its generation checks run the full reviewed pipeline (generation plus one Example Quality Review call). `--task audio|generator` limits the task; `--audio-dir` supplies case-named spoken recordings, one `<CASE>.wav` per audio case (for example `RECOGNITION-CHINESE.wav`); missing case files are reported as `missing-audio` without a paid call. The audio report records outcomes, feedback and the expected utterance for human review; judgment-only responses have no transcript. The probe inherits the process environment, so each provider/API-mode combination is probed by exporting `AUDIO_ASSESS_PROVIDER` and `AUDIO_ASSESS_API_MODE` (with an explicit `AUDIO_ASSESS_ENDPOINT` updated to the matching path when one is configured) before an audio run; each result's recorded profile includes the selected `api_mode`, so live evidence stays attributable to the exact combination and is never claimed for an unprobed one. `scripts/probe_generation.py --live --output /private/raw.json` collects raw Generator outputs for explicit human review, and `scripts/probe_generation.py --live --review` runs the clearly identified full reviewed pipeline over the regression corpus. The raw and reviewed modes are separate evaluations; never compare raw results against reviewer verdicts. Human microphone/Edge/client-trust checks remain separate from synthetic/headless evidence.

### Private Production audio benchmark

Run from the project root with Python 3.11, the application dependencies and FFmpeg. Preparation works offline.
The [single-call audio probe](../scripts/probe_providers.py) uses a separate public case set. Keep the private
benchmark on the development machine outside Git. Never include its inputs, manifests, hashes, recordings,
per-response outputs or local paths in CI artifacts, issues or PRs.

#### Private inputs

Set `BENCHMARK_DIR` to an existing owner-only directory (mode 0700) outside all checkouts. Use a fresh directory
for each new benchmark. Set `umask 077` before writing any private file.

| Input | Contents |
| --- | --- |
| `case-key.md` | The approved Markdown table with columns `ID`, `Response`, `Delivery`, `Target`, `Expected`, `Source` in order. Use outer pipes, two-digit IDs 01–24, `speak` or `spell` (uppercase letters separated by hyphens), `complete` / `partial` / `incorrect`, and source A or B. |
| `owners.json` | A private JSON object mapping A and B to the two authorized usernames. |
| `incoming/` | One original human recording for each ID 01–19, with the ID as filename stem and `.m4a` or `.wav` extension. |
| Second table in `case-key.md` | Columns `ID` and `File` for 20–24. The WAV paths are relative to the private parent directory containing the benchmark and earlier human evaluation folders. |

The ten distinct targets per source include four paired tasks. IDs 04/18, 06/17, 09/19 and 23/24 share the
same source and target within each pair. The five phonetic cases are 01–05. The four word-class cases are
06–08 and 17. The other 15 are controls. Only the approved private key assigns labels and delivery
modes to individual responses. Preparation checks the totals of 16 complete, 4 partial and 4 incorrect
responses, with 20 spoken and 4 spelled answers.

#### Read-only task selection

Use only the authorized cards. The selector reads the active pair at the current source revision in one
read-only SQLite transaction. Set `DATABASE_PATH` to the existing authorized database in the source environment.
For a local source, run the following in Bash with tracing disabled.

```bash
set -euo pipefail
umask 077
: "${BENCHMARK_DIR:?}" "${DATABASE_PATH:?}"
selection=$(mktemp "$BENCHMARK_DIR/selected.XXXXXXXX")
python -m scripts.prepare_audio_benchmark selectors "$BENCHMARK_DIR" |
  python -m scripts.benchmark_sources > "$selection"
mv -- "$selection" "$BENCHMARK_DIR/selection.json"
```

For a remote source, run only the second Python process inside the authorized application container, using
its existing database path. Stream the selector JSON into that process over SSH and redirect its output
locally. The helper can run from reviewed source via `python -B -c` in the container's application directory.
Keep audio, labels and earlier results on the development machine. Never copy the live database.
The two pipe endpoints carry private data. Keep both out of logs. Missing and ambiguous active pairs
stop selection. Resolve them against the approved cue before continuing.

#### Review, freeze and verify

```bash
python -m scripts.prepare_audio_benchmark review "$BENCHMARK_DIR"
```

Inspect `review/manifest.json` privately. Compare each definition, cue, selected position and sense with
the approved task. Listen to all 24 normalized WAVs, including the historical clips. Check their human
provenance against the source records, including deliberate errors and spelled answers. Confirm each
delivery mode and expected label by listening before freezing. Neither aggregate counts nor automatic
transcription can establish that a recording matches its label.
Keep the SHA-256 of the reviewed manifest in the private environment as `REVIEWED_SHA256`.

Repeat the read-only selection before freezing to detect rotation or source edits. The offline commands
compare the local selection, key, original bytes and normalized files with the reviewed inputs.
They never query the live application. A mismatch requires a fresh review.

```bash
python -m scripts.prepare_audio_benchmark freeze "$BENCHMARK_DIR" --reviewed "$REVIEWED_SHA256"
python -m scripts.prepare_audio_benchmark verify "$BENCHMARK_DIR"
```

A successful freeze promotes the complete review directory to `frozen/` without overwriting a previous freeze.
It contains 24 mono 16 kHz PCM WAVs, `manifest.json` and `manifest.sha256`. Retain the original inputs and
the FFmpeg version for repeat verification. The manifest stores each task once, keyed by its first response ID.
Each task entry also retains a digest of the authorized owner and target. A change to that binding
invalidates the review even if the revision and visible fields still match. Only the projected `task`
object and corresponding WAV are grading inputs. The digest, revision, labels, delivery modes and
provenance remain private evaluation metadata. Public evidence may report aggregate counts and readiness.

Run the offline checks with
`python manage.py test learning.tests.test_audio_benchmark learning.tests.test_audio_probe learning.tests.test_providers --noinput`.

#### Paired Production prompt comparison

Run `scripts.compare_audio_prompts` from the development checkout as a standalone process. It uses the
verified benchmark directory above. Retain the approved original inputs, the freeze and the FFmpeg
version used for preparation. Keep the entire comparison on the development machine outside Git and
CI. The runner does not start Django, create learner attempts or change the application prompt bundle.

Create `prompts.json` in `BENCHMARK_DIR` with exactly two objects named `baseline` and `candidate`.
Each must have a distinct `version` and the exact Production system prompt string in `text`.
Use the version and text from the corresponding source revision, including whitespace. Version names
accept letters, digits, dots, hyphens and underscores. This example shows the file shape with artificial
text for offline testing.

```json
{
  "baseline": {"version": "example-v1", "text": "First disposable prompt."},
  "candidate": {"version": "example-v2", "text": "Second disposable prompt."}
}
```

Plan offline first. No credentials or network access are needed. Repeat the same command to inspect
progress or recover the current report without dispatching requests.

```sh
umask 077
python -m scripts.compare_audio_prompts "$BENCHMARK_DIR" --seed 65
```

The runner rechecks the complete freeze, encodes each WAV as MP3 and pins the expected StepAudio
request before any paid work. It stores the seed, profile, reviewed manifest digest, versioned prompt
digests, trial order and input hashes in the private `comparison.json`. The plan has 144 distinct
trials, 72 per variant. Each of three shuffled blocks contains all 24 adjacent pairs. Each prompt
goes first in 12 pairs per block, reversing that order for each response in the next block.
The two variants share a `paired_sha256` digest over the user message and model settings. Their
`request_sha256` digests include the different system messages. The runner checks the actual request
against the plan before sending it through the application's transport. Only the selected system
prompt, grading fields, expected unit IDs and MP3 enter the model request.

**Reserve paid execution for the approved 144-trial comparison.** Use the audio task key from
the private development environment. Never put a key in a command, a prompt file or Git. The
runner requires StepFun Chat Completions at `https://api.stepfun.com/v1/chat/completions`, model
`stepaudio-3-chat-preview`, 8192 output tokens and provider-default reasoning. Blank endpoint and
model overrides select those defaults. The configured task timeout must allow at least 15 seconds.
Each trial has a 15-second budget including encoding. Run the following only for the approved live
comparison with the reviewed prompts.

```sh
umask 077
export AUDIO_ASSESS_PROVIDER=stepfun AUDIO_ASSESS_API_MODE=chat_completions
export AUDIO_ASSESS_ENDPOINT= AUDIO_ASSESS_MODEL= AUDIO_ASSESS_MAX_COMPLETION_TOKENS=8192
export AUDIO_ASSESS_TIMEOUT_SECONDS=15
python -m scripts.compare_audio_prompts "$BENCHMARK_DIR" --seed 65 --live
```

The private file also holds results keyed by trial ID, including elapsed time, the validated outcome,
final feedback and safe error category. One process locks the directory and saves each reservation
before dispatch. An interruption leaves any unresolved reservation marked `started`. Inspect the
offline report first. An explicit subsequent `--live` with the identical plan will run only the
previously unstarted trials. It skips every reserved trial, including failures and uncertain requests.
Never remove, reset or copy the record to run spent trials again. There are no automatic retries,
fallback models or replacement trials.

The JSON printed to stdout contains anonymous IDs and aggregate evidence. It lists gains, regressions,
drops from three hits to two, per-response instability, technical failures, interrupted trials and
unrun IDs. Each fully observed response needs two exact label matches out of three. Timeouts, transport
failures and invalid judgments count as misses. Only disagreement between valid judgments marks a
response unstable. Unassessable audio and feedback that cannot be encoded as UTF-8 count as
`invalid_output`. The runner discards invalid feedback and continues with the next trial.
Group counts include only pairs with both variants finished. Any unfinished trial makes the verdict
`incomplete`. An `improved` verdict requires a net gain among the nine targeted responses, no decline
in either target group and zero lost passes across all 24. A `perfect_baseline_tie` shows no observed
regression with improvement unproven. Offline success means the plan or report was generated.
Live mode exits successfully only for `improved`.

Run the disposable tests with
`python manage.py test learning.tests.test_audio_comparison learning.tests.test_audio_benchmark learning.tests.test_audio_probe learning.tests.test_providers --noinput`.
