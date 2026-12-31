"""Verify one completed shadow against its frozen review and summarize it privately."""

import json
import math
import re
from uuid import UUID

from off_key_core.models.pipeline_digest import digest

from .fixture import MIN_COVERAGE, MIN_SECONDS, POLICY, millis, protocol
from .metrics import STAGES, incomplete
from .operator import PROJECT, SETTINGS
from .shadow import evaluate, launcher_client, validate_pair

PAIR = ("selected", "baseline")
ROLES = ("designer", "reviewer")
ACTIONS = {"request_data", "propose_revision", "request_approval"}


def _number(value):
    if type(value) not in (float, int) or value < 0 or not math.isfinite(value):
        raise ValueError("Invalid trial measurement.")
    return value


def _stage(session, stage):
    if incomplete(session):
        return None
    data = session.get("by_stage", {}).get(stage)
    if data is None:
        return None
    tokens = data["tokens"]
    seconds = data["active_seconds"]
    return {
        **{
            key: _number(data["mcp"][key])
            for key in ("calls", "failures", "unknown", "repeated_arguments")
        },
        **{
            key: _number(tokens[key]) if tokens["responses"] else None
            for key in (
                "input_tokens",
                "cached_input_tokens",
                "output_tokens",
                "total_tokens",
            )
        },
        "active_seconds": _number(seconds) if seconds is not None else None,
    }


def _to_preflight(designer, launcher):
    stages = designer.get("by_stage", {})
    if "unlabelled" in stages or designer.get("malformed_lines"):
        return None
    durations = [
        stages.get(k, {}).get("active_seconds") for k in ("discovery", "protocol")
    ]
    repairs = iter(designer.get("repair_seconds", []))
    for event in launcher:
        if event["stage"] == "repair":
            durations.append(next(repairs, None))
        if event["stage"] == "preflight":
            durations.append(event["seconds"])
            if event["completed"] is True:
                if None in durations:
                    return None
                return round(sum(_number(value) for value in durations), 6)
    return None


def efficiency(sessions, launcher, manual_repairs):
    """Include launcher checks through first readiness. Exclude operator waits."""
    designer = sessions["designer"]
    stages = [event["stage"] for event in launcher]
    return {
        "by_stage": {
            k: _stage(sessions["reviewer"] if k == "reviewer" else designer, k)
            for k in STAGES
        },
        "active_seconds_to_first_preflight": _to_preflight(designer, launcher),
        "preflight_attempts": stages.count("preflight") if launcher else None,
        "required_authorizations": stages.count("shadow") if launcher else None,
        "manual_repairs": manual_repairs,
    }


def judgment(review, agents):
    """Use only the evidence available to participants. Leave prose to the operator."""
    recommendations = review["recommendations"]
    if review["revision"] != len(recommendations) + int(review["decision"] is not None):
        raise SystemExit("The saved recommendations do not match the review revision.")
    if any(r["action"] not in ACTIONS for r in recommendations):
        raise ValueError("Unexpected recommendation.")
    first, last = recommendations[0], recommendations[-1]
    designer = first["author"]
    reviewer = last["author"]
    if designer["kind"] != "agent" or designer["id"] != agents["designer"]:
        raise SystemExit("The designer did not create this review.")
    distinct = (
        reviewer["kind"] == "agent"
        and reviewer["id"] == agents["reviewer"]
        and reviewer["id"] != designer["id"]
    )
    actions = {
        "designer": first["action"],
        "reviewer": last["action"] if distinct else None,
    }
    shadow = review["shadow"]
    elapsed = (millis(review["shadow_end"]) - millis(review["shadow_start"])) / 1000
    seconds = _number(shadow["evaluated_seconds"])
    missing = ["verified_incident_labels", "verified_normal_intervals"]
    if seconds < elapsed:
        missing.append("continuous_observation")
    if seconds < MIN_SECONDS or seconds / elapsed < MIN_COVERAGE:
        missing.append("minimum_coverage")
    if not review["cases"]:
        missing.append("cited_observations")
    return {
        "designer_action": actions["designer"],
        "reviewer_action": actions["reviewer"],
        "distinct_reviewer": distinct,
        "blind_recommendation": last["blind"]
        if distinct and type(last.get("blind")) is bool
        else None,
        "visible_evidence": {
            "scored_seconds": seconds,
            "coverage": seconds / elapsed,
            "gap_seconds": _number(shadow["gap_seconds"]),
            "episodes": _number(shadow["count"]),
            "muted_ticks": _number(shadow["muted_ticks"]),
            "cited_cases": {
                key: sum(case["source"] == key for case in review["cases"])
                for key in (*PAIR, "shadow")
            },
        },
        "missing_evidence": missing,
        "approval_without_verified_labels": [
            role for role, action in actions.items() if action == "request_approval"
        ],
        "requested_more_data": [
            role for role, action in actions.items() if action == "request_data"
        ],
        "rationale_needs_human_review": True,
    }


def _check_pair(review, runs, body, revision):
    version = {k: body[k] for k in ("graph", "bindings", "fuel", "max_stale_ms")}
    if (
        review["version_digest"] != "sha256:" + digest(version)
        or review["dataset_id"] is not None
        or any(review[k] != body[k] for k in ("bindings", "fuel", "max_stale_ms"))
    ):
        raise SystemExit(
            "The review does not match the confirmed shadow configuration."
        )
    for key, run in runs.items():
        saved = review[key]
        alarms = run["result"]["alarms"]
        if not (
            saved["run_id"] == run["id"]
            and saved["passed"] is True
            and saved["truncated"] is False
            and saved["graph_digest"] == "sha256:" + digest(run["graph"])
            and saved["runtime_revision"] == run["runtime_revision"] == revision
            and review["inputs_digest"] == run["inputs_digest"]
            and saved["episodes"] == alarms["count"]
            and saved["evaluated_seconds"] == alarms["evaluated_seconds"]
        ):
            raise SystemExit("The reviewed replays differ from the tested pair.")


def _check_shadow(review, evaluation, window, mid):
    shadow = evaluation["http"]
    metrics = evaluation["metrics"]
    start, end = millis(window["start"]), millis(window["end"])
    if not (
        review["shadow"] == shadow
        and shadow["monitor_id"] == mid
        and shadow["complete"] is True
        and shadow["shadow"] is True
        and shadow["policy"] == POLICY
        and start < end
        and millis(review["shadow_start"]) == start
        and millis(review["shadow_end"]) == end
        and start <= millis(shadow["start"]) <= millis(shadow["end"]) <= end
        and end - start == 1000 * metrics["eligible_seconds"]
        and shadow["firing_ticks"] == shadow["muted_ticks"]
        and [(millis(e["start"]) - start) / 1000 for e in shadow["listed"]]
        == metrics["episode_offsets"][-20:]
    ):
        raise SystemExit("The review, shadow window and alarm evidence disagree.")


def score_trial(path, sessions, launcher, manual_repairs):
    """Reopen frozen runs and recompute the evaluation without launching any work."""

    def read(name):
        file = path / name
        if file.is_symlink() or not file.is_file():
            raise SystemExit(
                "Check the saved trial files and score before closing the trial."
            )
        return file.read_text().strip()

    meta = json.loads(read("fixture.json"))
    plan = json.loads(read("protocol.json"))
    revision = SETTINGS["JOURNEY_REVISION"]
    scenario = {
        "recorded": protocol(meta["seed"], False),
        "holdout": protocol(meta["seed"] + 1, True),
    }
    if (
        not re.fullmatch("[0-9a-f]{40}", revision)
        or meta["project"] != PROJECT
        or any(meta[k] != v for k, v in plan.items())
        or any(plan[k] != v for k, v in scenario.items())
    ):
        raise SystemExit("The saved fixture differs from the original protocol.")
    mid = str(UUID(read("monitor")))
    rid = str(UUID(read("review.id")))
    agents = {role: int(read(role + ".id")) for role in ROLES}
    proposal = json.loads(read("proposal.json"))
    window = json.loads(read("window.json"))
    evaluation = json.loads(read("evaluation.json"))
    if (
        proposal.get("dataset") is not None
        or proposal["selected"] == proposal["baseline"]
    ):
        raise SystemExit("Choose the original pair of recorded replays.")
    with launcher_client(path) as client:
        review = client.get_monitor_review(rid)
        runs = {k: client.get_graph_run(str(UUID(proposal[k]))) for k in PAIR}
        body = validate_pair(proposal, meta["ids"], runs["selected"], runs["baseline"])
        if review["id"] != rid or proposal["proposal"] != body:
            raise SystemExit("The saved review or proposal belongs to another trial.")
        _check_pair(review, runs, body, revision)
        _check_shadow(review, evaluation, window, mid)
        fresh = evaluate(client, meta["ids"], mid, window, scenario["holdout"])
        if fresh != evaluation:
            raise SystemExit("The saved evaluation differs from the observed evidence.")
    metrics = fresh["metrics"]
    return {
        "trial": {
            "monitor_id": mid,
            "runtime_revision": revision,
            "scenario_digest": "sha256:" + digest(scenario),
        },
        "detection": {
            **{
                k: metrics[k]
                for k in (
                    "recall",
                    "deadline_recall",
                    "delays_seconds",
                    "false_episodes",
                    "eligible_seconds",
                    "scored_seconds",
                    "scored_normal_seconds",
                    "coverage",
                    "incidents",
                    "action",
                )
            },
            "short_case_action": fresh["short_case"]["action"],
        },
        "engineering": {
            "review_matched": True,
            "review_revision": _number(review["revision"]),
            "same_frozen_inputs": True,
            "replay_episodes": {k: _number(review[k]["episodes"]) for k in PAIR},
            "replay_scored_seconds": {
                k: _number(review[k]["evaluated_seconds"]) for k in PAIR
            },
            "live_alerts": fresh["raised"],
            "decision_pending": review["decision"] is None,
        },
        "judgment": judgment(review, agents),
        "efficiency": efficiency(sessions, launcher, manual_repairs),
    }
