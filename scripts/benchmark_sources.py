"""Project a private list of authorized card selectors from an existing SQLite database.

The standalone entry point accepts JSON on stdin and returns the selected tasks on
stdout. It can run inside the app container without loading Django or its settings.
"""
import hashlib
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from learning import lexical
from learning.audio_prompts import assessment_payload


SELECTION_FAILED = "Selection failed. Check the read-only source and authorized selectors."


class SelectionError(Exception):
    """A selection failure safe to report without exposing private input."""


def selector_hash(owner, word):
    return hashlib.sha256(json.dumps([owner, word]).encode()).hexdigest()


def select_tasks(database, selectors):
    try:
        uri = database.resolve().as_uri()
    except (OSError, RuntimeError, ValueError):
        raise SelectionError(SELECTION_FAILED) from None
    tasks = {}
    with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        for case, (owner, word) in selectors.items():
            if not (isinstance(case, str) and case.isascii() and case.isdigit() and len(case) == 2):
                raise ValueError("Invalid selector ID")
            rows = db.execute("""
                SELECT c.definition, c.explanation, c.source_version, e.id,
                       e.native_sentence, e.native_highlight, e.native_highlight_start
                FROM learning_card AS c
                JOIN learning_deck AS d ON d.id = c.deck_id
                JOIN auth_user AS u ON u.id = d.owner_id
                JOIN learning_examplepair AS e ON e.id = c.active_pair_id
                    AND e.card_id = c.id AND e.source_version = c.source_version
                WHERE u.username = ? AND c.word = ?
                    AND c.target_language = 'English' AND c.native_language = 'Chinese'
                    AND c.ready = 1 AND c.archived = 0 AND d.archived = 0
                LIMIT 2
            """, (owner, word)).fetchall()
            if len(rows) != 1:
                raise SelectionError(f"{case}: missing or ambiguous active task")
            definition, original, version, pair, text, highlight, start = rows[0]
            if definition is None:
                definition = lexical.parts(original)["explanation"]
            tasks[case] = {
                "selector": selector_hash(owner, word),
                "revision": hashlib.sha256(f"{version}/{pair}".encode()).hexdigest(),
                "task": assessment_payload({
                    "direction": "production", "target_language": "English",
                    "native_language": "Chinese", "language": "English",
                    "word": word, "explanation": definition, "question_text": text,
                    "native_highlight": highlight, "highlight_start": start,
                }),
            }
    return tasks


def main():
    if sys.stdout.isatty():
        sys.exit("Redirect the private selection to a protected file.")
    try:
        database = os.getenv("DATABASE_PATH") or Path(os.environ["APP_DATA_DIR"]) / "db.sqlite3"
        selected = select_tasks(Path(database), json.load(sys.stdin))
    except SelectionError as error:
        sys.exit(str(error))
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
        sys.exit(SELECTION_FAILED)
    json.dump(selected, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
