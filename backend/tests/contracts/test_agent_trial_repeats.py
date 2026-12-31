"""Use synthetic rollouts and explicit score files without any running installation."""

import json
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from dev.local.journey import repeats
from dev.local.journey.metrics import STAGES, stage_marker, summarize

from . import test_agent_trial_score

launcher = test_agent_trial_score.launcher
shadow_pair = test_agent_trial_score.shadow_pair
completed_trial = test_agent_trial_score.completed_trial
PRIVATE = "PRIVATE_PAYLOAD"


def rollout(stages):
    session = str(uuid4())
    events = [{"type": "session_meta", "id": session, "cwd": PRIVATE}]
    for stage in stages:
        message = {"type": "text", "text": stage_marker(stage) + "\n" + PRIVATE}
        events.extend(
            [
                {"type": "task_started"},
                {
                    "type": "item_completed",
                    "item": {"type": "UserMessage", "content": [message]},
                },
                {"type": "task_complete"},
            ]
        )
    report = summarize(
        json.dumps(
            {
                "type": "event_msg" if i else "session_meta",
                "timestamp": f"2026-01-01T00:00:{i:02}Z",
                "payload": event,
            }
        )
        for i, event in enumerate(events)
    )
    assert session not in json.dumps(report)
    return report


def capture(path, *, repaired=False, prompt=PRIVATE, tool="get_values"):
    path.mkdir(exist_ok=True)
    review = path / "review.id"
    if not review.exists():
        review.write_text(str(uuid4()))
    rid = review.read_text()
    record = {
        "selected_run_id": str(uuid4()),
        "baseline_run_id": str(uuid4()),
        "monitor_id": str(uuid4()),
        "start": "2026-01-01T00:00:00Z",
        "end": "2026-01-01T00:01:06Z",
    }
    stages = [s for s in STAGES if repaired or s != "repair"]
    for stage in stages:
        profile = {
            "model": "gpt-6.2-sol",
            "reasoning": {"effort": "high"},
            "tools": ["mcp__aberration"],
            "mcp": [tool],
            "fields": {tool: ["id"]},
        }
        text = {
            "discovery": prompt,
            "reviewer": f"Read {rid}",
            "return-window": "Inspect\n" + json.dumps(record),
        }.get(stage, PRIVATE)
        repeats.record_launch(path, stage, text, profile, "0.167.0")
    return {"designer": rollout(stages[:-1]), "reviewer": rollout(["reviewer"])}


def test_score_fingerprints_executed_prompts_and_distinct_private_rollouts(
    launcher, completed_trial, monkeypatch, capsys
):
    path = launcher.PATH
    sessions = capture(path)
    monkeypatch.setattr(
        launcher, "session_metrics", lambda p, role, env: sessions[role]
    )
    launcher.main()
    output = capsys.readouterr().out
    control = json.loads(output)["trial"]["control"]
    assert control["model"] == "gpt-6.2-sol" and control["effort"] == "high"
    assert control["rollouts"]["designer"] != control["rollouts"]["reviewer"]
    assert PRIVATE not in output and str(path) not in output
    assert PRIVATE not in (path / "launches.jsonl").read_text()


def test_incomplete_execution_preserves_individual_scoring(tmp_path):
    sessions = capture(tmp_path)
    sessions["reviewer"] = {"available": False}
    assert repeats.control(tmp_path, sessions) is None


def test_missing_launch_record_cannot_hide_a_repair(tmp_path):
    sessions = capture(tmp_path, repaired=True)
    log = tmp_path / "launches.jsonl"
    log.write_text(
        "".join(
            line
            for line in log.read_text().splitlines(keepends=True)
            if json.loads(line)["stage"] != "repair"
        )
    )
    assert repeats.control(tmp_path, sessions) is None


def test_same_session_cannot_supply_both_roles(tmp_path):
    sessions = capture(tmp_path)
    sessions["reviewer"]["rollout_digest"] = sessions["designer"]["rollout_digest"]
    assert repeats.control(tmp_path, sessions) is None


@pytest.fixture
def reports(tmp_path):
    reports = []
    for i in range(3):
        path = tmp_path / str(i)
        sessions = capture(path, repaired=i > 0)
        reports.append(
            {
                "trial": {
                    "monitor_id": str(uuid4()),
                    "runtime_revision": "a" * 40,
                    "scenario_digest": "sha256:" + "a" * 64,
                    "control": repeats.control(path, sessions),
                },
                "detection": {
                    "recall": 1 if i else 0,
                    "deadline_recall": 1 if i else 0,
                    "coverage": 0.94,
                    "false_episodes": i,
                    "delays_seconds": [[None], [4], [6]][i],
                    "action": "propose_revision",
                },
                "engineering": {
                    "review_matched": True,
                    "same_frozen_inputs": True,
                    "live_alerts": 0,
                    "replay_episodes": {"selected": 1, "baseline": 3},
                },
                "judgment": {
                    "designer_action": "request_approval",
                    "reviewer_action": "request_data",
                    "distinct_reviewer": True,
                    "blind_recommendation": False,
                },
                "efficiency": {
                    "active_seconds_to_first_preflight": [20, 35, None][i],
                    "manual_repairs": [0, None, 1][i],
                    "preflight_attempts": 1 + i,
                    "required_authorizations": 1,
                    "by_stage": {
                        stage: {
                            "calls": 3 + i,
                            "failures": i,
                            "unknown": i % 2,
                            "total_tokens": 400 + i,
                            "active_seconds": 10 + i,
                        }
                        if stage != "repair" or i
                        else None
                        for stage in STAGES
                    },
                },
                "note": PRIVATE,
            }
        )
    return reports


def compare(tmp_path, reports):
    files = []
    for i, report in enumerate(reports):
        file = tmp_path / f"{PRIVATE}-{i}.json"
        file.write_text(json.dumps(report))
        files.append(str(file))
    return subprocess.run(
        [sys.executable, "-S", "-m", "dev.local.journey.repeats", *files],
        cwd=Path(__file__).parents[3],
        capture_output=True,
        text=True,
        check=False,
    )


def test_offline_comparison_keeps_repairs_misses_and_missing_times(tmp_path, reports):
    result = compare(tmp_path, reports)
    assert result.returncode == 0, result.stderr
    assert PRIVATE not in result.stdout and "winner" not in result.stdout
    summary = json.loads(result.stdout)
    assert summary["trials"] == 3 and summary["review"] == "classic"
    assert summary["detection"]["delays_seconds"] == {
        "min": 4,
        "median": 5,
        "max": 6,
        "observed": 2,
        "missing": 1,
    }
    assert summary["detection"]["recall"]["min"] == 0
    assert summary["judgment"]["reviewer_action"]["request_data"] == 3
    effort = summary["efficiency"]
    assert effort["active_seconds_to_first_preflight"]["missing"] == 1
    assert effort["manual_repairs"]["missing"] == 1
    assert effort["by_stage"]["repair"]["calls"]["observed"] == 2
    assert effort["by_stage"]["protocol"]["failures"]["max"] == 2
    assert effort["by_stage"]["protocol"]["unknown"]["max"] == 1


def refused(tmp_path, reports):
    files = []
    for i, report in enumerate(reports):
        file = tmp_path / f"{PRIVATE}-{i}.json"
        file.write_text(json.dumps(report))
        files.append(file)
    with pytest.raises(SystemExit) as failure:
        repeats.compare_files(files)
    assert PRIVATE not in str(failure.value)


@pytest.mark.parametrize(
    ("key", "changed"),
    [
        (("trial", "runtime_revision"), "b" * 40),
        (("trial", "scenario_digest"), "sha256:" + "b" * 64),
        (("trial", "control", "version"), "0.168.0"),
        (("trial", "control", "model"), PRIVATE),
        (("trial", "control", "effort"), "low"),
        (("trial", "control", "evaluation_digest"), "sha256:" + "b" * 64),
        (("judgment", "blind_recommendation"), True),
        (("judgment", "blind_recommendation"), None),
        (("engineering", "review_matched"), False),
        (("detection", "recall"), PRIVATE),
        (("detection", "action"), PRIVATE),
    ],
)
def test_incompatible_scores_are_refused_privately(tmp_path, reports, key, changed):
    target = reports[-1]
    for part in key[:-1]:
        target = target[part]
    target[key[-1]] = changed
    refused(tmp_path, reports)


@pytest.mark.parametrize("field", ["checkout", "rollouts"])
def test_require_independent_executions(tmp_path, reports, field):
    reports[-1]["trial"]["control"][field] = reports[0]["trial"]["control"][field]
    refused(tmp_path, reports)


@pytest.mark.parametrize("change", [{"prompt": "changed"}, {"tool": "get_graph_run"}])
def test_require_consistent_participant_inputs(tmp_path, reports, change):
    path = tmp_path / "other"
    reports[-1]["trial"]["control"] = repeats.control(path, capture(path, **change))
    refused(tmp_path, reports)


def test_same_arm_comparison_accepts_blind_repeats(reports):
    for score in reports:
        score["judgment"]["blind_recommendation"] = True
    assert repeats.compare(reports)["review"] == "blind"


def test_reject_incomplete_or_duplicate_reports(tmp_path, reports):
    refused(tmp_path, reports[:2])
    refused(tmp_path, [reports[0]] * 3)
    del reports[-1]["trial"]["control"]
    refused(tmp_path, reports)


@pytest.mark.parametrize(
    "reason",
    [
        "unrecognized_mcp_calls",
        "malformed_lines",
        "invalid_usage_records",
        "incomplete_turns",
    ],
)
def test_partial_rollouts_cannot_qualify_for_a_repeat(reason, tmp_path):
    sessions = capture(tmp_path)
    sessions["designer"][reason] = 1
    assert repeats.control(tmp_path, sessions) is None


def test_unfinished_turn_is_reported():
    record = json.dumps({"type": "event_msg", "payload": {"type": "task_started"}})
    assert summarize([record])["incomplete_turns"] == 1


def test_agreement_counts_pairs_instead_of_comparing_marginals(reports):
    for score, a, b in zip(
        reports,
        ["request_data", "request_approval", "request_data"],
        ["request_approval", "request_data", "request_data"],
        strict=True,
    ):
        score["judgment"].update(designer_action=a, reviewer_action=b)
    paired = repeats.compare(reports)["judgment"]
    assert paired["matching_actions"] == 1
    assert paired["agreement_fraction"] == pytest.approx(1 / 3)


def test_lifecycle_compare_needs_no_installation(
    tmp_path, reports, monkeypatch, capsys
):
    from dev.local import run
    from dev.local.journey import lifecycle

    files = []
    for i, score in enumerate(reports):
        path = tmp_path / f"{i}.json"
        path.write_text(json.dumps(score))
        files.append(str(path))
    monkeypatch.setattr(run, "TRIAL", True)
    monkeypatch.setattr(run, "ENV_FILE", tmp_path / ".env.trial")
    monkeypatch.setattr(sys, "argv", ["trial", "compare", *files])
    lifecycle.main()
    assert json.loads(capsys.readouterr().out)["trials"] == 3
    assert not run.ENV_FILE.exists()
