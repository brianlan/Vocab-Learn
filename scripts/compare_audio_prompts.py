"""Plan the private Production comparison offline. Only --live dispatches paid trials."""
import argparse
import fcntl
import json
import os
import random
import re
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from learning import providers
from learning.audio_prompts import assessment_payload
from scripts.audio_benchmark_report import ERRORS, REPETITIONS, VARIANTS, summarize, trial_id, validate_results
from scripts.prepare_audio_benchmark import (
    IDS, InvalidBenchmark, digest, encode, prepare, private_directory, unique_fields,
)


PROFILE = providers.Profile(
    "AUDIO_ASSESS", "https://api.stepfun.com/v1/chat/completions", "stepaudio-3-chat-preview",
    key="", timeout=15, tokens=8192, protocol="stepfun", api_mode="chat_completions",
)


def live_profile():
    actual = providers.profile(PROFILE.task)
    if (not actual.key.strip() or actual.timeout < PROFILE.timeout
            or replace(actual, key="", timeout=PROFILE.timeout) != PROFILE):
        raise InvalidBenchmark("Expected the fixed StepAudio Chat profile and at least 15 seconds.")
    return replace(actual, timeout=PROFILE.timeout)


def read_prompts(root):
    path = root / "prompts.json"
    if path.is_symlink() or not path.is_file():
        raise InvalidBenchmark("Missing private prompts.")
    prompts = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
    if not isinstance(prompts, dict) or set(prompts) != set(VARIANTS):
        raise InvalidBenchmark("Provide a baseline and a candidate prompt.")
    for prompt in prompts.values():
        if (not isinstance(prompt, dict) or set(prompt) != {"version", "text"}
                or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", prompt["version"])
                or not isinstance(prompt["text"], str) or not prompt["text"].strip()):
            raise InvalidBenchmark("Invalid prompt version or text.")
    for field in ("text", "version"):
        if len({p[field].strip() for p in prompts.values()}) != 2:
            raise InvalidBenchmark("The two prompt texts and versions must be distinct.")
    return prompts


def planned_inputs(task, wav, prompts):
    """Pin the expected StepAudio body independently of the application adapter."""
    mp3 = providers.transcode_mp3(wav, PROFILE.timeout)
    payload = {**assessment_payload(task), "expected_unit_ids": [1]}
    text = json.dumps(payload, ensure_ascii=False)
    user = {"role": "user", "content": [{"type": "text", "text": text}, providers.audio_part(PROFILE, mp3)]}
    settings = {"model": PROFILE.model, "max_tokens": PROFILE.tokens, "stream": False,
                "response_format": {"type": "json_object"}, "modalities": ["text"]}
    common = {"task_sha256": digest(text.encode()), "mp3_sha256": digest(mp3),
              "paired_sha256": digest(encode({**settings, "messages": [user]}))}
    variants = {}
    for name, prompt in prompts.items():
        system = {"role": "system", "content": prompt["text"]}
        body = {**settings, "messages": [system, user]}
        variants[name] = {**common, "prompt_version": prompt["version"],
                          "prompt_sha256": digest(prompt["text"].encode()),
                          "request_sha256": digest(encode(body))}
    return variants


def make_plan(root, manifest, prompts, seed):
    inputs = {}
    for case in IDS:
        row = manifest["responses"][case]
        task = manifest["tasks"][row["task_id"]]["task"]
        try:
            inputs[case] = planned_inputs(task, root / "frozen" / f"{case}.wav", prompts)
        except providers.StageError:
            raise InvalidBenchmark(f"{case}: cannot prepare the StepAudio input.") from None

    rng = random.Random(seed)
    baseline_first = set(rng.sample(IDS, len(IDS) // 2))
    trials = []
    for repetition in REPETITIONS:
        order = list(IDS)
        rng.shuffle(order)
        for case in order:
            first = (case in baseline_first) == (repetition % 2 == 1)
            for variant in VARIANTS if first else reversed(VARIANTS):
                trials.append({"trial_id": trial_id(case, variant, repetition),
                               "case": case, "variant": variant, "repetition": repetition,
                               "wav_sha256": manifest["responses"][case]["wav_sha256"],
                               **inputs[case][variant]})
    profile = PROFILE.metadata()
    profile.pop("prompt_version", None)  # Each trial carries the version actually selected.
    return {"seed": seed, "manifest_sha256": digest(encode(manifest)), "profile": profile, "trials": trials}


def assess(trial, task, wav, prompt, profile):
    """Run the existing adapter in this single-purpose process, checking the actual wire body."""
    send = providers.request
    sent = False

    def checked_request(p, *, json):
        nonlocal sent
        if (sent or not 0 < p.timeout <= profile.timeout or replace(p, timeout=profile.timeout) != profile
                or digest(encode(json)) != trial["request_sha256"]):
            raise InvalidBenchmark("Request deviated from the plan. Stopping before dispatch.")
        remaining = min(p.timeout, profile.timeout - (time.monotonic() - started))
        if remaining <= 0:
            raise providers.StageError(p.task, "Assessment budget exhausted.", "timeout")
        sent = True
        return send(replace(p, timeout=remaining), json=json)

    started = time.monotonic()
    outcome = feedback = error = None
    try:
        # Scope both overrides to one invocation. The normal web and worker code is unchanged.
        with patch.object(providers, "assessment_prompt", lambda _: prompt["text"]), \
                patch.object(providers, "request", checked_request):
            units, _ = providers.audio_assessment(task, wav, profile)
        if not sent:
            raise InvalidBenchmark("Assessment bypassed the checked transport.")
        reason = units[0]["reason"]
        if profile.key in reason or re.search(r"</?think(?:ing)?\b", reason, re.IGNORECASE):
            raise providers.StageError(profile.task, "Unsafe feedback.")
        # Reject unpaired surrogates as invalid output before committing the judgment to the UTF-8 record.
        reason.encode("utf-8")
        outcome, feedback = units[0]["outcome"], reason
    except providers.StageError as failure:
        error = failure.category if failure.category in ERRORS else "invalid_output"
    except (KeyError, IndexError, ValueError, TypeError, AttributeError):
        error = "invalid_output"
    elapsed = time.monotonic() - started
    if elapsed > profile.timeout:
        outcome, feedback, error = None, None, "timeout"
    return {"trial_id": trial["trial_id"], "status": "finished", "dispatched": sent,
            "seconds": round(elapsed, 4), "outcome": outcome, "feedback": feedback, "error": error}


def save(path, state, directory):
    """Persist the reservation before any request, then replace it with the final result."""
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(encode(state))
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
        os.fsync(directory)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def run(root, *, seed=65, live=False):
    root = private_directory(root)
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        profile = live_profile() if live else None
        manifest = prepare(root, "verify")
        prompts = read_prompts(root)
        plan = make_plan(root, manifest, prompts, seed)
        path = root / "comparison.json"
        if path.is_symlink():
            raise InvalidBenchmark("Invalid private comparison file.")
        if path.exists():
            state = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
            if state["plan"] != plan:
                raise InvalidBenchmark("The frozen inputs, profile, seed or prompts changed.")
        else:
            state = {"plan": plan, "results": []}
            save(path, state, directory)

        trials, results = plan["trials"], state["results"]
        validate_results(trials, results)
        if live:
            for trial in trials[len(results):]:
                case, variant = trial["case"], trial["variant"]
                wav = root / "frozen" / f"{case}.wav"
                if wav.is_symlink() or digest(wav.read_bytes()) != trial["wav_sha256"]:
                    raise InvalidBenchmark(f"{case}: recording changed before dispatch.")
                row = manifest["responses"][case]
                task = manifest["tasks"][row["task_id"]]["task"]
                results.append({"trial_id": trial["trial_id"], "status": "started"})
                save(path, state, directory)
                results[-1] = assess(trial, task, wav, prompts[variant], profile)
                save(path, state, directory)
        return summarize(trials, results, manifest["responses"])
    finally:
        os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--seed", type=int, default=65)
    parser.add_argument("--live", action="store_true", help="Pay for the remaining unstarted trials only.")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        report = run(args.directory, seed=args.seed, live=args.live)
    except InvalidBenchmark as error:
        sys.exit(str(error))
    except providers.StageError:
        sys.exit("Check the StepAudio credentials and configuration.")
    except KeyboardInterrupt:
        sys.exit("Interrupted. Run offline to inspect remaining trials.")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        sys.exit("Cannot access or validate the private comparison. Check inputs and concurrent use.")
    print(json.dumps(report, indent=2))
    if args.live and not report["improved"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
