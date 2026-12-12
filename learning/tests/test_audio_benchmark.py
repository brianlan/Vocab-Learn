"""Disposable benchmark shapes and generated PCM only. No real recordings or network."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import wave
from collections import Counter
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from scripts import benchmark_sources as source
from scripts import prepare_audio_benchmark as bench


def write_tone(path, number):
    with wave.open(str(path), "wb") as audio:
        audio.setparams((2, 2, 8000, 0, "NONE", ""))
        sample = (number * 500).to_bytes(2, "little")
        audio.writeframes((sample * 2 + b"\0" * 4) * 800)


class SelectionTests(TestCase):
    def test_only_selected_live_revision_and_effective_definition_are_read(self):
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "cards.sqlite3"
            with self.assertRaises(sqlite3.OperationalError):
                source.select_tasks(database, {})
            self.assertFalse(database.exists())
            db = sqlite3.connect(database)
            self.addCleanup(db.close)
            db.executescript("""
                CREATE TABLE auth_user(id, username);
                CREATE TABLE learning_deck(id, owner_id, archived);
                CREATE TABLE learning_card(id, deck_id, word, definition, explanation, source_version,
                    active_pair_id, target_language, native_language, archived, ready);
                CREATE TABLE learning_examplepair(id, card_id, source_version, native_sentence,
                    native_highlight, native_highlight_start, target_sentence);
                INSERT INTO auth_user VALUES (1,'chosen'),(2,'unrelated');
                INSERT INTO learning_deck VALUES (1,1,0),(2,2,0);
                INSERT INTO learning_card VALUES
                    (1,1,'sample','Teaching definition','raw',2,3,'English','Chinese',0,1),
                    (2,2,'sample','Other definition','raw',1,2,'English','Chinese',0,1);
                INSERT INTO learning_examplepair VALUES
                    (1,1,1,'Old','Old',0,'Old'), (2,2,1,'Other','Other',0,'Other'),
                    (3,1,2,'图和图','图',2,'Hidden sentence');
            """)
            selector = {"01": ["chosen", "sample"]}
            before = database.read_bytes()
            record = source.select_tasks(database, selector)["01"]
            self.assertEqual(database.read_bytes(), before)
            self.assertEqual(record["task"], {
                "direction": "production", "language": "English", "target_language": "English",
                "native_language": "Chinese", "word": "sample", "explanation": "Teaching definition",
                "question_text": "图和图", "native_highlight": "图", "highlight_start": 2,
            })
            db.execute("UPDATE learning_card SET definition=NULL, explanation='Legacy' WHERE id=1")
            db.commit()
            self.assertEqual(source.select_tasks(database, selector)["01"]["task"]["explanation"], "Legacy")
            for change in ("UPDATE learning_card SET active_pair_id=1 WHERE id=1",
                           "UPDATE learning_card SET active_pair_id=2 WHERE id=1",
                           "UPDATE learning_card SET active_pair_id=3, archived=1 WHERE id=1",
                           "UPDATE learning_card SET archived=0 WHERE id=1; UPDATE learning_deck SET owner_id=1"):
                db.executescript(change)
                with self.assertRaisesRegex(source.SelectionError, "01"):
                    source.select_tasks(database, selector)


class BenchmarkTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "private"
        self.root.mkdir(mode=0o700)
        self.incoming = self.root / "incoming"
        self.incoming.mkdir()
        self.key = self.root / "case-key.md"
        self.selection = self.root / "selection.json"
        self.owners = {"A": "first-owner", "B": "second-owner"}
        (self.root / "owners.json").write_text(json.dumps(self.owners))
        lines = ["| ID | Response | Delivery | Target | Expected | Source |", "|---|---|---|---|---|---|"]
        self.records = {}
        for n in range(1, 25):
            case = f"{n:02}"
            first = {"17": "06", "18": "04", "19": "09", "24": "23"}.get(case, case)
            word = f"term-{first}"
            alias = "A" if int(first) <= 10 else "B"
            answer = "X-Y-Z | spell" if n in (12, 16, 17, 18) else f"reply-{n} | speak"
            expected = ("partial" if n in (9, 10, 13, 14) else
                        "incorrect" if n in (15, 16, 18, 23) else "complete")
            lines.append(f"| {case} | {answer} | {word} | {expected} | {alias} |")
            if first == case:
                self.records[case] = {
                    "selector": source.selector_hash(self.owners[alias], word),
                    "revision": f"{n:064x}",
                    "task": {"direction": "production", "word": word, "explanation": "A private sense",
                             "native_language": "Chinese", "target_language": "English", "language": "English",
                             "question_text": "图和图", "native_highlight": "图", "highlight_start": 2,
                             "target_sentence": "Hidden", "id": 34, "transcript": "Hidden"},
                }
            write_tone((self.incoming if n < 20 else self.root.parent) / f"{case}.wav", n)
        lines.extend(f"| {n} | {n}.wav |" for n in range(20, 25))
        self.key.write_text("\n".join(lines))
        self.selection.write_text(json.dumps(self.records))

    def test_offline_review_freeze_and_verification(self):
        original = (self.incoming / "01.wav").read_bytes()
        with patch("socket.socket.connect", side_effect=AssertionError("Network")), \
                patch("learning.providers.audio_assessment") as assess:
            entries, _ = bench.read_key(self.root)
            self.assertEqual(len(bench.selectors(self.root, entries)), 20)
            manifest = bench.prepare(self.root, "review")
            checksum = bench.digest((self.root / "review/manifest.json").read_bytes())
            with self.assertRaisesRegex(bench.InvalidBenchmark, "hash"):
                bench.prepare(self.root, "freeze", "bad")
            self.assertFalse((self.root / "frozen").exists())
            self.assertEqual(bench.prepare(self.root, "freeze", checksum), manifest)
            self.assertEqual(bench.prepare(self.root, "verify"), manifest)
            assess.assert_not_called()
        self.assertEqual((self.incoming / "01.wav").read_bytes(), original)
        self.assertNotIn("Hidden", str(manifest))
        self.assertNotIn("first-owner", str(manifest))
        cases = manifest["responses"]
        self.assertEqual(len(cases), 24)
        self.assertEqual(len(manifest["tasks"]), 20)
        self.assertEqual(Counter(row["expected"] for row in cases.values()),
                         {"complete": 16, "partial": 4, "incorrect": 4})
        self.assertEqual(Counter(row["provenance"] for row in cases.values()),
                         {"new_human": 19, "historical_human": 5})
        for group, ids in (("phonetic", ("01", "02", "03", "04", "05")),
                           ("word_class", ("06", "07", "08", "17"))):
            self.assertEqual(tuple(i for i, row in cases.items() if row["group"] == group), ids)
        self.assertEqual(sum(row["group"] == "control" for row in cases.values()), 15)
        for a, b in (("04", "18"), ("06", "17"), ("09", "19"), ("23", "24")):
            self.assertEqual(cases[a]["task_id"], cases[b]["task_id"])
            self.assertNotEqual(cases[a]["wav_sha256"], cases[b]["wav_sha256"])
        wav = self.root / "frozen/01.wav"
        with wave.open(str(wav)) as normalized:
            self.assertEqual(normalized.getparams()[:3], (1, 2, 16000))
        with self.assertRaises(bench.InvalidBenchmark):
            bench.prepare(self.root, "review")
        wav.write_bytes(b"changed")
        with self.assertRaisesRegex(bench.InvalidBenchmark, "01"):
            bench.prepare(self.root, "verify")

    def test_recheck_rejects_rotation_relabelling_and_audio_changes(self):
        bench.prepare(self.root, "review")
        checksum = bench.digest((self.root / "review/manifest.json").read_bytes())
        key = self.key.read_text()
        self.key.write_text(key.replace("reply-3 ", "different "))
        with self.assertRaisesRegex(bench.InvalidBenchmark, "03"):
            bench.prepare(self.root, "freeze", checksum)
        self.key.write_text(key)
        saved = self.selection.read_bytes()
        self.records["06"]["revision"] = "f" * 64
        self.selection.write_text(json.dumps(self.records))
        with self.assertRaisesRegex(bench.InvalidBenchmark, "06"):
            bench.prepare(self.root, "freeze", checksum)
        self.selection.write_bytes(saved)
        write_tone(self.incoming / "10.wav", 55)
        with self.assertRaisesRegex(bench.InvalidBenchmark, "10"):
            bench.prepare(self.root, "freeze", checksum)
        self.assertFalse((self.root / "frozen").exists())

    def test_missing_duplicate_and_unreadable_files_do_not_publish(self):
        first = self.incoming / "01.wav"
        (self.incoming / "01.m4a").write_bytes(b"duplicate")
        with self.assertRaisesRegex(bench.InvalidBenchmark, "01"):
            bench.prepare(self.root, "review")
        (self.incoming / "01.m4a").unlink()
        for data in ((self.incoming / "02.wav").read_bytes(), b"bad audio"):
            first.write_bytes(data)
            with self.assertRaisesRegex(bench.InvalidBenchmark, "01"):
                bench.prepare(self.root, "review")
        first.unlink()
        (self.root.parent / "24.wav").unlink()
        result = subprocess.run([sys.executable, "-m", "scripts.prepare_audio_benchmark",
                                 "review", str(self.root)], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("01, 24", result.stderr)
        for private in (str(self.root), "term-", "first-owner", "private sense", "Traceback"):
            self.assertNotIn(private, result.stdout + result.stderr)
        self.assertFalse((self.root / "review").exists())

    def test_bad_labels_sources_and_spans_fail_before_decoding(self):
        original = self.key.read_text()
        for bad in (original.replace("partial", "complete", 1), original.replace("X-Y-Z", "XYZ", 1),
                    original.replace("term-04", "other", 1), original.replace(" | A |", " | B |", 1),
                    original + "\n| 24 | extra.wav |"):
            self.key.write_text(bad)
            with self.assertRaises(bench.InvalidBenchmark):
                bench.read_key(self.root)
        self.key.write_text(original)
        for field, value in (("highlight_start", 1), ("highlight_start", False), ("word", "another")):
            self.records["01"]["task"][field] = value
            self.selection.write_text(json.dumps(self.records))
            with self.assertRaisesRegex(bench.InvalidBenchmark, "01"):
                bench.prepare(self.root, "review")
        self.records["01"]["selector"] = "invalid"
        self.selection.write_text(json.dumps(self.records))
        with self.assertRaisesRegex(bench.InvalidBenchmark, "selected source"):
            bench.prepare(self.root, "review")
        (self.root / ".git").mkdir()
        with self.assertRaisesRegex(bench.InvalidBenchmark, "outside Git"):
            bench.prepare(self.root, "review")
