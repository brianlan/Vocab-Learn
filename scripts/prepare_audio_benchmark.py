"""Review and freeze the private Production benchmark without dispatching model calls."""
import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import wave
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from learning.audio_prompts import assessment_payload
from scripts.benchmark_sources import selector_hash


IDS = tuple(f"{i:02}" for i in range(1, 25))
SHARES = {"17": "06", "18": "04", "19": "09", "24": "23"}
PRIMARY = tuple(i for i in IDS if i not in SHARES)
LABEL_COUNTS = {"complete": 16, "partial": 4, "incorrect": 4}
DELIVERY_COUNTS = {"speak": 20, "spell": 4}


class InvalidBenchmark(Exception):
    """Only include case IDs and fixed diagnostic text in public errors."""


def group(case):
    if case in IDS[:5]:
        return "phonetic"
    if case in ("06", "07", "08", "17"):
        return "word_class"
    return "control"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()


def private_directory(path):
    try:
        root = path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise InvalidBenchmark("Cannot resolve private directory.") from None
    if (not root.is_dir() or root.stat().st_mode & 0o077 or
            any((parent / ".git").exists() for parent in (root, *root.parents))):
        raise InvalidBenchmark("Use an owner-only directory outside Git.")
    return root


def read_key(root):
    """Parse the response and older-recording tables, ignoring prose and headings."""
    entries, older = {}, {}
    for line in (root / "case-key.md").read_text(encoding="utf-8").splitlines():
        if not line.startswith("|"):
            continue
        fields = [s.strip() for s in line.strip("|").split("|")]
        case = fields[0]
        if case == "ID" or case.startswith("---"):
            continue
        if case not in IDS:
            raise InvalidBenchmark("Invalid case key row.")
        if not all(fields):
            raise InvalidBenchmark(f"{case}: incomplete case key row.")
        if len(fields) == 6 and case not in entries:
            _, response, delivery, target, expected, source = fields
            spelled = bool(re.fullmatch(r"[A-Z](?:-[A-Z])+", response))
            if (source not in ("A", "B") or expected not in LABEL_COUNTS
                    or delivery not in DELIVERY_COUNTS or spelled != (delivery == "spell")):
                raise InvalidBenchmark(f"{case}: check source, label or delivery.")
            entries[case] = dict(response=response, delivery=delivery, word=target,
                                 expected=expected, source=source)
        elif len(fields) == 2 and case in IDS[19:] and case not in older:
            older[case] = fields[1]
        else:
            raise InvalidBenchmark(f"{case}: duplicate or malformed entry.")
    for case in IDS:
        if case not in entries or (case in IDS[19:] and case not in older):
            raise InvalidBenchmark(f"{case}: missing case key entry.")
        first = entries[SHARES.get(case, case)]
        if any(entries[case][k] != first[k] for k in ("word", "source")):
            raise InvalidBenchmark(f"{case}: mismatched shared task.")
    if Counter(row["expected"] for row in entries.values()) != LABEL_COUNTS:
        raise InvalidBenchmark("Check the expected label counts in the private key.")
    if Counter(row["delivery"] for row in entries.values()) != DELIVERY_COUNTS:
        raise InvalidBenchmark("Check the delivery counts in the private key.")
    cases_by_target = {}
    for case in PRIMARY:
        cases_by_target.setdefault(entries[case]["word"].casefold(), []).append(case)
    duplicates = [f"Duplicate primary target for cases {', '.join(cases)}."
                  for cases in cases_by_target.values() if len(cases) > 1]
    if duplicates:
        raise InvalidBenchmark(" ".join(duplicates))
    if Counter(entries[i]["source"] for i in PRIMARY) != {"A": 10, "B": 10}:
        raise InvalidBenchmark("Expected ten primary targets per source.")
    return entries, older


def selectors(root, entries):
    owners = json.loads((root / "owners.json").read_bytes())
    if (set(owners) != {"A", "B"} or owners["A"] == owners["B"]
            or not all(isinstance(v, str) and v.strip() for v in owners.values())):
        raise InvalidBenchmark("Check the two authorized sources.")
    return {i: [owners[entries[i]["source"]], entries[i]["word"]] for i in PRIMARY}


def unique_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise InvalidBenchmark("Duplicate JSON field in private selection.")
    return record


def read_tasks(root, entries):
    requested = selectors(root, entries)
    records = json.loads((root / "selection.json").read_bytes(), object_pairs_hook=unique_fields)
    if set(records) != set(PRIMARY):
        missing = ", ".join(i for i in PRIMARY if i not in records)
        raise InvalidBenchmark(f"Expected one selection per primary ID. Missing IDs [{missing}].")
    tasks = {}
    for case in PRIMARY:
        item = records[case]
        try:
            if item["selector"] != selector_hash(*requested[case]):
                raise InvalidBenchmark(f"{case}: selected source does not match the case key.")
            task = assessment_payload(item["task"])
            text, focus, start = task["question_text"], task["native_highlight"], task["highlight_start"]
            if (task["direction"] != "production" or task["native_language"] != "Chinese"
                    or task["target_language"] != "English" or task["language"] != "English"
                    or task["word"] != entries[case]["word"] or not task["explanation"].strip()
                    or type(start) is not int or start < 0 or not focus.strip()
                    or text[start:start + len(focus)] != focus
                    or not re.fullmatch("[0-9a-f]{64}", item["revision"])):
                raise InvalidBenchmark(f"{case}: task or highlight mismatch.")
        except (KeyError, TypeError, AttributeError):
            raise InvalidBenchmark(f"{case}: incomplete task.") from None
        tasks[case] = {"task": task, "revision": item["revision"], "selector": item["selector"],
                       "sha256": digest(encode(task))}
    return tasks


@contextmanager
def recording_access(case):
    try:
        yield
    except OSError:
        raise InvalidBenchmark(f"{case}: cannot access recording.") from None


def recordings(root, older):
    incoming = root / "incoming"
    if incoming.is_symlink() or not incoming.is_dir():
        raise InvalidBenchmark("Missing private incoming directory.")
    files = {}
    for path in sorted(incoming.iterdir()):
        case = path.stem
        if case not in IDS[:19]:
            raise InvalidBenchmark("Unexpected file in the incoming directory.")
        if case in files or path.suffix.lower() not in (".wav", ".m4a"):
            raise InvalidBenchmark(f"{case}: duplicate recording or unexpected format.")
        files[case] = path
    for case, relative in older.items():
        path = root.parent / relative
        try:
            valid = (not Path(relative).is_absolute() and path.suffix.lower() == ".wav"
                     and path.resolve().is_relative_to(root.parent))
        except (OSError, RuntimeError, ValueError):
            valid = False
        if not valid:
            raise InvalidBenchmark(f"{case}: invalid historical recording path.")
        files[case] = path
    missing = []
    for case in IDS:
        with recording_access(case):
            if case not in files or not files[case].is_file() or files[case].is_symlink():
                missing.append(case)
    if missing:
        raise InvalidBenchmark("Missing or invalid recordings for " + ", ".join(missing))
    return files


def normalize(case, source, output):
    """Decode the exact bytes just hashed. Use a seekable private copy for M4A."""
    with tempfile.NamedTemporaryFile(dir=output) as audio:
        audio.write(source)
        audio.flush()
        try:
            pcm = subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
                "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,wav", "-i", audio.name, "-map", "0:a:0", "-threads", "1",
                "-t", "501", "-ar", "16000", "-ac", "1", "-f", "s16le", "pipe:1",
            ], capture_output=True, check=True, timeout=20).stdout
        except (OSError, subprocess.SubprocessError):
            raise InvalidBenchmark(f"{case}: audio decoding failed.") from None
    if len(pcm) > 500 * 32000 or not pcm.strip(b"\0"):
        raise InvalidBenchmark(f"{case}: empty, silent or overlong response.")
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(pcm)
    return data.getvalue()


def build_manifest(root, output):
    entries, older = read_key(root)
    tasks = read_tasks(root, entries)
    files = recordings(root, older)
    responses, seen = {}, {}
    for case in IDS:
        path = files[case]
        with recording_access(case):
            if path.stat().st_size > 50 * 1024 * 1024:
                raise InvalidBenchmark(f"{case}: oversized recording.")
            source = path.read_bytes()
            wav = normalize(case, source, output)
            checksum = digest(wav)
            if checksum in seen:
                raise InvalidBenchmark(f"{case}: duplicates audio for {seen[checksum]}.")
            seen[checksum] = case
            (output / f"{case}.wav").write_bytes(wav)
        responses[case] = {
            **entries[case], "task_id": SHARES.get(case, case), "group": group(case),
            "provenance": "historical_human" if case in older else "new_human",
            "original_sha256": digest(source), "wav_sha256": checksum,
        }
    return {"format": 1, "tasks": tasks, "responses": responses}


def prepare(root, action, reviewed=None):
    """Publish a complete directory atomically. Never refresh an existing freeze."""
    root = private_directory(root)
    review, frozen = root / "review", root / "frozen"
    if action == "review":
        if review.exists() or frozen.exists():
            raise InvalidBenchmark("Existing review or freeze. Use a fresh private directory.")
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            stage = Path(tmp)
            manifest = build_manifest(root, stage)
            (stage / "manifest.json").write_bytes(encode(manifest))
            stage.rename(review)
        return manifest

    folder = review if action == "freeze" else frozen
    if folder.is_symlink() or not folder.is_dir():
        raise InvalidBenchmark("Missing private review or freeze.")
    if action == "verify":
        reviewed = (folder / "manifest.sha256").read_text().strip()
    if (folder / "manifest.json").is_symlink():
        raise InvalidBenchmark("Invalid manifest file.")
    raw = (folder / "manifest.json").read_bytes()
    if digest(raw) != reviewed:
        raise InvalidBenchmark("Manifest does not match the reviewed hash.")
    expected = json.loads(raw)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        current = build_manifest(root, Path(tmp))
    for case, row in current["responses"].items():
        task_id = row["task_id"]
        wav = folder / f"{case}.wav"
        with recording_access(case):
            if (row != expected["responses"].get(case)
                    or current["tasks"][task_id] != expected["tasks"].get(task_id)
                    or not wav.is_file() or wav.is_symlink() or digest(wav.read_bytes()) != row["wav_sha256"]):
                raise InvalidBenchmark(f"{case}: changed task, label or recording.")
    if encode(current) != raw:
        raise InvalidBenchmark("Reviewed manifest does not match inputs.")
    if action == "freeze":
        if frozen.exists():
            raise InvalidBenchmark("A freeze already exists.")
        with (folder / "manifest.sha256").open("x") as handle:
            handle.write(reviewed + "\n")
        folder.rename(frozen)
    return current


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("selectors", "review", "freeze", "verify"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--reviewed", help="SHA-256 of the manifest after reviewing cues and audio")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "selectors":
            root = private_directory(args.directory)
            if sys.stdout.isatty():
                raise InvalidBenchmark("Pipe selectors directly to the read-only selection command.")
            json.dump(selectors(root, read_key(root)[0]), sys.stdout)
            return
        prepare(args.directory, args.action, args.reviewed)
    except InvalidBenchmark as error:
        sys.exit(str(error))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        sys.exit("Invalid or inaccessible private benchmark inputs.")
    print(f"{args.action} OK. 20 targets (10 per source), 24 responses (5 phonetic, 4 word-class, "
          "15 controls), 16 complete, 4 partial, 4 incorrect. Four shared task pairs verified.")


if __name__ == "__main__":
    main()
