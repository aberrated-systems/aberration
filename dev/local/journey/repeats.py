"""Compare independent, like-for-like model trials from explicit redacted scores."""

import json
import math
import re
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path
from statistics import median
from uuid import UUID

from .metrics import STAGES, incomplete, stage_marker

MODEL = "gpt-6.2-sol"
EFFORT = "high"
REQUIRED = set(STAGES) - {"repair"}
ROLES = ("designer", "reviewer")
ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError)


def _digest(value):
    return "sha256:" + sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _prompt(path, stage, text):
    if stage == "reviewer":
        rid = str(UUID((path / "review.id").read_text().strip()))
        text = text.replace(rid, "REVIEW_ID")
    elif stage == "return-window":
        instruction, _, records = text.rpartition("\n")
        window = json.loads(records)
        for key in ("selected_run_id", "baseline_run_id", "monitor_id", "start", "end"):
            window[key] = key
        text = instruction + "\n" + json.dumps(window, sort_keys=True)
    return f"{stage_marker(stage)}\n{text}"


def record_launch(path, stage, prompt, profile, version):
    """Keep the prompt and inspected client surface as used by this successful turn."""
    record = {
        "stage": stage,
        "model": profile["model"],
        "effort": profile["reasoning"]["effort"],
        "version": version,
        "checkout": _digest(str(path.resolve())),
        "profile": _digest(
            {
                "prompt": _prompt(path, stage, prompt),
                "tools": sorted(profile["tools"]),
                "mcp": sorted(profile["mcp"]),
                "fields": profile["fields"],
            }
        ),
    }
    with (path / "launches.jsonl").open("a") as log:
        log.write(json.dumps(record) + "\n")


def _check(control):
    profiles = control["profiles"]
    if not (
        control["model"] == MODEL
        and control["effort"] == EFFORT
        and re.fullmatch(r"\d+\.\d+\.\d+", control["version"])
        and REQUIRED <= profiles.keys() <= set(STAGES)
        and control["rollouts"].keys() == set(ROLES)
        and len(set(control["rollouts"].values())) == len(ROLES)
    ):
        raise ValueError
    for value in (
        control["checkout"],
        control["evaluation_digest"],
        *profiles.values(),
        *control["rollouts"].values(),
    ):
        if not re.fullmatch("sha256:[a-f0-9]{64}", value):
            raise ValueError


def _match_turns(records, sessions):
    launches = Counter(r["stage"] for r in records)
    if any(launches[stage] != 1 for stage in REQUIRED):
        return False
    turns = Counter()
    for role in ROLES:
        if incomplete(sessions[role]):
            return False
        for stage, data in sessions[role]["by_stage"].items():
            if data["aborted_turns"]:
                return False
            if data["completed_turns"]:
                if (role == "reviewer") != (stage == "reviewer"):
                    return False
                turns[stage] += data["completed_turns"]
    return turns == launches


def control(path, sessions):
    """Allow an individual score even when a controlled repeat cannot be verified."""
    try:
        records = [
            json.loads(line)
            for line in (path / "launches.jsonl").read_text().splitlines()
        ]
        if not _match_turns(records, sessions):
            return None
        profiles = {}
        identity = {}
        for record in records:
            for key in ("model", "effort", "version", "checkout"):
                if identity.setdefault(key, record[key]) != record[key]:
                    return None
            if (
                profiles.setdefault(record["stage"], record["profile"])
                != record["profile"]
            ):
                return None
        result = identity | {
            "profiles": profiles,
            "rollouts": {role: sessions[role]["rollout_digest"] for role in ROLES},
            "evaluation_digest": _digest(
                {
                    name: Path(__file__).with_name(name + ".py").read_text()
                    for name in ("fixture", "shadow", "scoring", "metrics")
                }
            ),
        }
        _check(result)
        return result
    except ERRORS:
        return None


def _validate(scores):
    monitors, checkouts, rollouts = set(), set(), set()
    conditions, profiles = set(), {}
    for score in scores:
        trial = score["trial"]
        info = trial["control"]
        _check(info)
        monitors.add(UUID(trial["monitor_id"]))
        checkouts.add(info["checkout"])
        rollouts.update(info["rollouts"].values())
        blind = score["judgment"]["blind_recommendation"]
        if not (
            re.fullmatch("[a-f0-9]{40}", trial["runtime_revision"])
            and re.fullmatch("sha256:[a-f0-9]{64}", trial["scenario_digest"])
            and score["engineering"]["review_matched"] is True
            and score["engineering"]["same_frozen_inputs"] is True
            and score["judgment"]["distinct_reviewer"] is True
            and type(blind) is bool
        ):
            raise ValueError
        conditions.add(
            (
                trial["runtime_revision"],
                trial["scenario_digest"],
                info["evaluation_digest"],
                info["version"],
                blind,
            )
        )
        for stage, profile in info["profiles"].items():
            if profiles.setdefault(stage, profile) != profile:
                raise SystemExit("Compare runs with the same prompts and tools.")
    if len(conditions) != 1:
        raise SystemExit(
            "Match the runtime, scenario, evaluation, client and reviewer mode."
        )
    if (
        len(monitors) != len(scores)
        or len(checkouts) != len(scores)
        or len(rollouts) != 2 * len(scores)
    ):
        raise SystemExit(
            "Each repeat needs a fresh checkout, shadow and two new sessions."
        )


def _spread(values):
    values = list(values)
    observed = [v for v in values if v is not None]
    if any(
        type(v) not in (int, float) or v < 0 or not math.isfinite(v) for v in observed
    ):
        raise ValueError
    return {
        "observed": len(observed),
        "missing": len(values) - len(observed),
        "min": min(observed, default=None),
        "median": median(observed) if observed else None,
        "max": max(observed, default=None),
    }


def _actions(records, key):
    counts = Counter(record[key] for record in records)
    if counts.keys() - {"request_approval", "request_data", "propose_revision"}:
        raise ValueError
    return counts


def compare(scores):
    """Describe variation within one condition. Preserve missing observations."""
    if len(scores) < 3:
        raise SystemExit(
            "Supply score.json files from at least three independent trials."
        )
    _validate(scores)
    detections = [s["detection"] for s in scores]
    engineering = [s["engineering"] for s in scores]
    judgments = [s["judgment"] for s in scores]
    effort = [s["efficiency"] for s in scores]
    matching = sum(j["designer_action"] == j["reviewer_action"] for j in judgments)
    return {
        "trials": len(scores),
        "review": "blind" if judgments[0]["blind_recommendation"] else "classic",
        "model": MODEL,
        "effort": EFFORT,
        "version": scores[0]["trial"]["control"]["version"],
        "detection": {
            **{
                k: _spread(d[k] for d in detections)
                for k in ("recall", "deadline_recall", "coverage", "false_episodes")
            },
            "delays_seconds": _spread(
                delay for d in detections for delay in d["delays_seconds"]
            ),
            "action": _actions(detections, "action"),
        },
        "engineering": {
            "live_alerts": _spread(e["live_alerts"] for e in engineering),
            "replay_episodes": {
                k: _spread(e["replay_episodes"][k] for e in engineering)
                for k in ("selected", "baseline")
            },
        },
        "judgment": {
            "designer_action": _actions(judgments, "designer_action"),
            "reviewer_action": _actions(judgments, "reviewer_action"),
            "matching_actions": matching,
            "agreement_fraction": matching / len(scores),
        },
        "efficiency": {
            **{
                k: _spread(e[k] for e in effort)
                for k in (
                    "manual_repairs",
                    "required_authorizations",
                    "preflight_attempts",
                    "active_seconds_to_first_preflight",
                )
            },
            "by_stage": {
                stage: {
                    k: _spread((e["by_stage"][stage] or {}).get(k) for e in effort)
                    for k in (
                        "calls",
                        "failures",
                        "unknown",
                        "total_tokens",
                        "active_seconds",
                    )
                }
                for stage in STAGES
            },
        },
    }


def compare_files(files):
    try:
        scores = [json.loads(Path(file).read_text()) for file in files]
        print(json.dumps(compare(scores), indent=2, allow_nan=False))
    except ERRORS:
        raise SystemExit(
            "Use complete score.json files with matching, verified model runs."
        ) from None


if __name__ == "__main__":
    compare_files(sys.argv[1:])
