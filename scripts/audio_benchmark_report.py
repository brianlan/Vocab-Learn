"""Score the fixed paired Production benchmark without exposing answers or feedback."""
from collections import Counter

from scripts.prepare_audio_benchmark import IDS, LABEL_COUNTS, InvalidBenchmark, group


VARIANTS = ("baseline", "candidate")
REPETITIONS = (1, 2, 3)
ERRORS = {"timeout", "provider", "configuration", "content", "transport", "invalid_output"}


def trial_id(case, variant, repetition):
    return f"{case}-{variant}-{repetition}"


def validate_results(trials, results):
    """A saved run is an ordered prefix. An interrupted attempt still consumes its slot."""
    planned = {trial_id(i, v, r) for i in IDS for v in VARIANTS for r in REPETITIONS}
    if (len(trials) != len(planned) or {t["trial_id"] for t in trials} != planned
            or not isinstance(results, list) or len(results) > len(trials)):
        raise InvalidBenchmark("Invalid trial matrix.")
    for trial, result in zip(trials, results):
        if result["trial_id"] != trial["trial_id"]:
            raise InvalidBenchmark("Unexpected or repeated trial ID.")
        if result["status"] == "started":
            continue
        outcome, error = result["outcome"], result["error"]
        if (result["status"] != "finished" or
                not ((outcome in LABEL_COUNTS and error is None) or (outcome is None and error in ERRORS))):
            raise InvalidBenchmark("Invalid saved trial result.")


def summarize(trials, results, responses):
    validate_results(trials, results)
    finished, interrupted, failures = {}, [], {}
    for result in results:
        key = result["trial_id"]
        if result["status"] == "started":
            interrupted.append(key)
        else:
            finished[key] = result["outcome"]
            if result["error"]:
                failures[key] = result["error"]
    unrun = [t["trial_id"] for t in trials[len(results):]]
    complete = not (interrupted or unrun)
    groups = {name: {"size": 0, "paired": 0, "baseline": 0, "candidate": 0}
              for name in ("phonetic", "word_class", "control", "targeted", "total")}
    cases, gains, losses, drops = {}, [], [], []
    for case in IDS:
        label = responses[case]["expected"]
        category = group(case)
        buckets = [category, "total"]
        if category != "control":
            buckets.append("targeted")
        for name in buckets:
            groups[name]["size"] += 1
        row = cases[case] = {}
        for variant in VARIANTS:
            keys = [trial_id(case, variant, r) for r in REPETITIONS]
            outcomes = [finished[k] for k in keys if k in finished]
            hits = outcomes.count(label)
            row[variant] = {"matches": hits, "finished": len(outcomes),
                            "passed": hits >= 2 if len(outcomes) == 3 else None,
                            "unstable": len(set(outcomes) - {None}) > 1}
        before, after = row["baseline"], row["candidate"]
        if before["passed"] is None or after["passed"] is None:
            row["transition"] = "incomplete"
            continue
        for name in buckets:
            groups[name]["paired"] += 1
            for variant in VARIANTS:
                groups[name][variant] += int(row[variant]["passed"])
        if before["passed"] and not after["passed"]:
            losses.append(case)
            row["transition"] = "regression"
        elif after["passed"] and not before["passed"]:
            gains.append(case)
            row["transition"] = "gain"
        else:
            row["transition"] = "kept_pass" if before["passed"] else "kept_miss"
        if before["matches"] == 3 and after["matches"] == 2:
            drops.append(case)

    for counts in groups.values():
        counts["net"] = counts["candidate"] - counts["baseline"]
    if not complete:
        verdict = "incomplete"
    elif losses or any(groups[g]["net"] < 0 for g in ("phonetic", "word_class")):
        verdict = "regression"
    elif groups["targeted"]["net"] > 0:
        verdict = "improved"
    elif groups["targeted"]["baseline"] == groups["targeted"]["size"]:
        verdict = "perfect_baseline_tie"
    else:
        verdict = "no_improvement"
    return {"verdict": verdict, "improved": verdict == "improved", "groups": groups,
            "gains": gains, "regressions": losses, "drops_3_to_2": drops, "cases": cases,
            "planned": len(trials), "started": len(results), "finished": len(finished),
            "interrupted": interrupted, "unrun": unrun, "failures": failures,
            "failure_counts": dict(Counter(failures.values()))}
