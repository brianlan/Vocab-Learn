"""Exercise the paired runner with disposable recordings and a local fake transport."""
import base64
import io
import json
import os
import sys
from collections import Counter
from contextlib import redirect_stdout
from unittest import TestCase
from unittest.mock import patch

from learning import providers
from learning.tests.test_audio_benchmark import BenchmarkFixture
from scripts import compare_audio_prompts as runner
from scripts import prepare_audio_benchmark as bench
from scripts.audio_benchmark_report import summarize, trial_id


def answer(outcome, reason="Private final feedback."):
    units = [{"id": 1, "outcome": outcome, "reason": reason, "extra": "ignored extra"}]
    return {"choices": [{"finish_reason": "stop", "message": {
        "content": json.dumps({"units": units}), "reasoning_content": "hidden reasoning"}}]}


class ComparisonTests(BenchmarkFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("Network access")))
        self.enterContext(patch.dict(os.environ, {"PATH": os.environ["PATH"]}, clear=True))
        self.prompts = {
            "baseline": {"version": "example-v1", "text": "First disposable prompt."},
            "candidate": {"version": "example-v2", "text": "Second disposable prompt."},
        }
        self.prompt_file = self.root / "prompts.json"
        self.prompt_file.write_text(json.dumps(self.prompts))
        self.path = self.root / "comparison.json"
        self.manifest = bench.prepare(self.root, "review")
        self.checksum = bench.digest((self.root / "review/manifest.json").read_bytes())
        bench.prepare(self.root, "freeze", self.checksum)
        self.settings = {"AUDIO_ASSESS_PROVIDER": "stepfun", "AUDIO_ASSESS_API_KEY": "dummy-private-key"}

    def test_offline_cli_is_repeatable_and_balances_adjacent_pairs(self):
        argv = ["compare_audio_prompts", str(self.root), "--seed", "19"]
        with patch.object(providers, "request") as send, patch.object(providers, "profile") as profile, \
                patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()) as output:
            runner.main()
            saved = self.path.read_bytes()
            self.path.unlink()  # Only discard an empty plan in this temporary fixture.
            runner.main()
            self.assertEqual(self.path.read_bytes(), saved)
            send.assert_not_called()
            profile.assert_not_called()
        self.assertNotIn(str(self.root), output.getvalue())
        self.assertNotIn("term-", output.getvalue())
        self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        state = json.loads(saved)
        self.assertEqual(state["results"], [])
        plan = state["plan"]
        self.assertEqual(plan["seed"], 19)
        self.assertEqual(plan["manifest_sha256"], self.checksum)
        trials = plan["trials"]
        self.assertEqual(len(trials), 144)
        self.assertEqual(len({t["trial_id"] for t in trials}), 144)
        self.assertEqual(Counter(t["variant"] for t in trials), {"baseline": 72, "candidate": 72})
        for r in range(1, 4):
            block = [t for t in trials if t["repetition"] == r]
            self.assertEqual(Counter(t["variant"] for t in block[::2]), {"baseline": 12, "candidate": 12})
            self.assertEqual({t["case"] for t in block[::2]}, set(bench.IDS))
            for left, right in zip(block[::2], block[1::2]):
                self.assertNotEqual(left["variant"], right["variant"])
                for name in ("case", "task_sha256", "mp3_sha256", "paired_sha256", "wav_sha256"):
                    self.assertEqual(left[name], right[name])
                self.assertNotEqual(left["request_sha256"], right["request_sha256"])

    def test_preflight_rejects_profile_prompt_and_fixture_changes_before_dispatch(self):
        with patch.object(providers, "request", side_effect=AssertionError("Unexpected request")), \
                patch.dict(os.environ, self.settings):
            for name, value in (("PROVIDER", "qwen"), ("MODEL", "other"), ("API_MODE", "responses"),
                                ("ENDPOINT", "https://example.test/other"), ("TIMEOUT_SECONDS", "5"),
                                ("API_KEY", ""), ("MAX_COMPLETION_TOKENS", "40")):
                with self.subTest(name=name), patch.dict(os.environ, {"AUDIO_ASSESS_" + name: value}):
                    with self.assertRaises((bench.InvalidBenchmark, providers.StageError)):
                        runner.run(self.root, live=True)
            for field in ("version", "text"):
                changed = {**self.prompts["candidate"], field: self.prompts["baseline"][field]}
                self.prompt_file.write_text(json.dumps({**self.prompts, "candidate": changed}))
                with self.assertRaisesRegex(bench.InvalidBenchmark, "distinct"):
                    runner.run(self.root, live=True)
            self.prompt_file.write_text(json.dumps(self.prompts))
            runner.run(self.root)
            with self.assertRaisesRegex(bench.InvalidBenchmark, "changed"):
                runner.run(self.root, seed=99, live=True)
            self.prompt_file.write_text(json.dumps(self.prompts).replace("Second", "Changed"))
            with self.assertRaisesRegex(bench.InvalidBenchmark, "changed"):
                runner.run(self.root, live=True)
            self.prompt_file.write_text(json.dumps(self.prompts))
            wav = self.root / "frozen/24.wav"
            original = wav.read_bytes()
            wav.write_bytes(b"modified")
            with self.assertRaisesRegex(bench.InvalidBenchmark, "24"):
                runner.run(self.root, live=True)
            wav.unlink()
            with self.assertRaisesRegex(bench.InvalidBenchmark, "24"):
                runner.run(self.root, live=True)
            wav.write_bytes(original)
            self.key.write_text(self.key.read_text().replace("partial", "complete", 1))
            with self.assertRaises(bench.InvalidBenchmark):
                runner.run(self.root, live=True)

    def test_exact_wire_pairing_final_content_only_and_no_replacement_calls(self):
        runner.run(self.root)
        trials = json.loads(self.path.read_bytes())["plan"]["trials"]
        captured, paired = [], {}

        def transport(profile, **kwargs):
            trial = trials[len(captured)]
            case = trial["case"]
            body = kwargs["json"]
            self.assertEqual(bench.digest(bench.encode(body)), trial["request_sha256"])
            self.assertGreater(profile.timeout, 0)
            self.assertLessEqual(profile.timeout, 15)
            self.assertEqual(profile.protocol, "stepfun")
            self.assertEqual(profile.api_mode, "chat_completions")
            self.assertEqual(body["model"], "stepaudio-3-chat-preview")
            prompt = self.prompts[trial["variant"]]
            self.assertEqual(body["messages"][0], {"role": "system", "content": prompt["text"]})
            self.assertEqual(trial["prompt_version"], prompt["version"])
            self.assertEqual(trial["prompt_sha256"], bench.digest(prompt["text"].encode()))
            rest = {**body, "messages": body["messages"][1:]}
            self.assertEqual(bench.digest(bench.encode(rest)), trial["paired_sha256"])
            self.assertEqual(paired.setdefault(case, rest), rest)
            text, audio = rest["messages"][0]["content"]
            row = self.manifest["responses"][case]
            task = self.manifest["tasks"][row["task_id"]]["task"]
            self.assertEqual(json.loads(text["text"]), {**task, "expected_unit_ids": [1]})
            self.assertEqual(bench.digest(text["text"].encode()), trial["task_sha256"])
            mp3 = base64.b64decode(audio["input_audio"]["data"].split(",")[1])
            self.assertEqual(bench.digest(mp3), trial["mp3_sha256"])
            captured.append(trial["trial_id"])
            if len(captured) == 1:
                raise providers.StageError("AUDIO_ASSESS", "sensitive exception", "timeout")
            if len(captured) == 2:
                return {"choices": [{"finish_reason": "stop", "message": {"content": '{"unassessable":true}'}}]}
            if len(captured) == 3:
                return answer("unsupported")
            if len(captured) == 4:
                return answer("complete", "<think>hidden reasoning</think>")
            if len(captured) == 5:
                return answer("complete", profile.key)
            if len(captured) == 6:
                return answer(row["expected"], "Malformed feedback: \ud800")
            return answer(row["expected"])

        original_prompt = providers.assessment_prompt
        with patch.dict(os.environ, self.settings), patch.object(providers, "request", transport):
            report = runner.run(self.root, live=True)
            self.assertEqual(runner.run(self.root, live=True), report)
        self.assertIs(providers.assessment_prompt, original_prompt)
        self.assertEqual(captured, [t["trial_id"] for t in trials])
        self.assertEqual(len(captured), 144)
        self.assertEqual(report["failure_counts"], {"timeout": 1, "invalid_output": 5})
        self.assertEqual(report["finished"], 144)
        self.assertEqual(report["interrupted"], [])
        self.assertEqual(report["unrun"], [])
        self.assertEqual(report["groups"]["total"]["candidate"], 24)
        self.assertEqual(report["verdict"], "perfect_baseline_tie")
        private = self.path.read_text()
        malformed = json.loads(private)["results"][5]
        self.assertEqual(malformed["trial_id"], trials[5]["trial_id"])
        self.assertEqual((malformed["status"], malformed["dispatched"], malformed["error"]),
                         ("finished", True, "invalid_output"))
        self.assertIsNone(malformed["outcome"])
        self.assertIsNone(malformed["feedback"])
        self.assertIn("Private final feedback.", private)
        for secret in ("hidden reasoning", "dummy-private-key", "sensitive exception", "ignored extra"):
            self.assertNotIn(secret, private)
        public = json.dumps(report)
        for secret in ("Private final feedback.", "example-v1", "sha256", "term-", "reply-", "first-owner"):
            self.assertNotIn(secret, public)

    def test_adapter_drift_stops_before_transport_and_keeps_the_reservation(self):
        chat = providers.chat

        def changed(profile, system, payload, audio):
            return chat(profile, system, {**payload, "unexpected": True}, audio)

        with patch.dict(os.environ, self.settings), patch.object(providers, "request") as send, \
                patch.object(providers, "chat", changed):
            with self.assertRaisesRegex(bench.InvalidBenchmark, "deviated"):
                runner.run(self.root, live=True)
            send.assert_not_called()
        report = runner.run(self.root)
        self.assertEqual(len(report["interrupted"]), 1)
        self.assertEqual(len(report["unrun"]), 143)
        self.assertFalse(report["improved"])

    def test_interruption_is_incomplete_and_resume_skips_every_started_trial(self):
        with patch.dict(os.environ, self.settings), patch.object(providers, "request") as send:
            send.side_effect = [answer("complete"), KeyboardInterrupt()]
            with self.assertRaises(KeyboardInterrupt):
                runner.run(self.root, live=True)
            state = json.loads(self.path.read_bytes())
            report = runner.run(self.root)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(report["verdict"], "incomplete")
            self.assertEqual(report["interrupted"], [state["plan"]["trials"][1]["trial_id"]])
            self.assertEqual(len(report["unrun"]), 142)
            send.side_effect = None
            send.return_value = answer("complete")
            resumed = runner.run(self.root, live=True)
            self.assertEqual(send.call_count, 144)
            self.assertEqual(resumed["unrun"], [])
            self.assertEqual(resumed["finished"], 143)
            self.assertEqual(resumed["interrupted"], report["interrupted"])
            self.assertFalse(resumed["improved"])
            self.assertEqual(resumed["verdict"], "incomplete")


class ReportTests(TestCase):
    def setUp(self):
        self.responses = {i: {"expected": "complete"} for i in bench.IDS}
        self.trials = [{"trial_id": trial_id(i, variant, r)}
                       for i in bench.IDS for variant in ("baseline", "candidate") for r in range(1, 4)]
        self.results = {t["trial_id"]: {**t, "status": "finished", "outcome": "complete", "error": None}
                        for t in self.trials}

    def outcomes(self, case, variant, *outcomes):
        for repetition, outcome in enumerate(outcomes, 1):
            self.results[trial_id(case, variant, repetition)]["outcome"] = outcome

    def report(self):
        return summarize(self.trials, list(self.results.values()), self.responses)

    def test_exact_matches_gain_instability_and_drops(self):
        self.outcomes("01", "baseline", "incorrect", "partial", "complete")
        self.outcomes("01", "candidate", "partial", "complete", "complete")
        self.outcomes("17", "candidate", "incorrect", "complete", "complete")
        report = self.report()
        self.assertEqual(report["verdict"], "improved")
        self.assertEqual(report["gains"], ["01"])
        self.assertEqual(report["groups"]["targeted"]["net"], 1)
        self.assertEqual(report["groups"]["phonetic"]["size"], 5)
        self.assertEqual(report["groups"]["word_class"]["size"], 4)
        self.assertEqual(report["groups"]["control"]["size"], 15)
        self.assertEqual(report["drops_3_to_2"], ["17"])
        before = report["cases"]["01"]["baseline"]
        self.assertEqual(before, {"passed": False, "matches": 1, "finished": 3, "unstable": True})
        self.assertTrue(report["cases"]["01"]["candidate"]["passed"])

    def test_a_higher_total_cannot_mask_a_regression(self):
        for case in ("01", "02"):
            self.outcomes(case, "baseline", "incorrect", "incorrect")
        for lost in ("06", "21"):
            with self.subTest(lost=lost):
                self.outcomes(lost, "candidate", "partial", "partial")
                report = self.report()
                self.assertEqual(report["groups"]["total"]["net"], 1)
                self.assertEqual(report["regressions"], [lost])
                self.assertEqual(report["verdict"], "regression")
                self.assertFalse(report["improved"])
                self.outcomes(lost, "candidate", "complete", "complete")

    def test_timeout_is_a_finished_miss_but_only_conflicting_judgments_are_unstable(self):
        key = trial_id("08", "candidate", 2)
        self.results[key].update(outcome=None, error="timeout")
        report = self.report()
        self.assertEqual(report["cases"]["08"]["candidate"],
                         {"finished": 3, "matches": 2, "passed": True, "unstable": False})
        self.assertEqual(report["failure_counts"], {"timeout": 1})
        self.assertEqual(report["failures"], {key: "timeout"})
        self.assertEqual(report["drops_3_to_2"], ["08"])
        self.outcomes("08", "candidate", "partial")
        conflicting = self.report()["cases"]["08"]["candidate"]
        self.assertTrue(conflicting["unstable"])
        self.assertFalse(conflicting["passed"])

    def test_perfect_and_imperfect_ties_and_partial_matrix(self):
        self.assertEqual(self.report()["verdict"], "perfect_baseline_tie")
        for variant in ("baseline", "candidate"):
            self.outcomes("07", variant, "incorrect", "incorrect")
        self.assertEqual(self.report()["verdict"], "no_improvement")
        self.outcomes("07", "candidate", "complete", "complete")
        self.results.popitem()
        report = self.report()
        self.assertEqual(report["verdict"], "incomplete")
        self.assertFalse(report["improved"])
        self.assertEqual(report["groups"]["total"]["paired"], 23)
        self.assertEqual(report["cases"]["24"]["transition"], "incomplete")

    def test_repeated_or_unknown_results_cannot_replace_missing_trials(self):
        for key in ("01-candidate-1", "unknown"):
            rows = list(self.results.values())
            rows[-1] = {**rows[-1], "trial_id": key}
            with self.assertRaises(bench.InvalidBenchmark):
                summarize(self.trials, rows, self.responses)
