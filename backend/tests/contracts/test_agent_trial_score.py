"""Check operator-only scoring against a synthetic completed trial."""

import json
import sys
from unittest.mock import Mock
from uuid import uuid4

import pytest
from dev.local import run

from . import test_agent_trial

launcher = test_agent_trial.launcher
shadow_pair = test_agent_trial.shadow_pair


@pytest.fixture
def completed_trial(launcher, shadow_pair, monkeypatch):
    from dev.local.journey import operator, shadow
    from dev.local.journey.fixture import iso, protocol, samples
    from dev.local.journey.metrics import stage_counts
    from off_key_core.models.pipeline_digest import digest

    ids, client, _, _ = shadow_pair
    path = launcher.PATH
    rid, mid = str(uuid4()), str(uuid4())
    revision = "a" * 40
    monkeypatch.setitem(operator.SETTINGS, "JOURNEY_REVISION", revision)
    monkeypatch.setattr(run, "ensure_local_docker", Mock())
    monkeypatch.setattr(run, "deployment_environment", dict)
    for key, value in {
        "designer.id": "11",
        "reviewer.id": "12",
        "review.id": rid,
        "monitor": mid,
    }.items():
        (path / key).write_text(value)
    meta = {
        "project": launcher.PROJECT,
        "seed": 419,
        "recorded": protocol(419, False),
        "holdout": protocol(420, True),
    }
    launcher.write(path, "protocol.json", meta)
    launcher.write(path, "fixture.json", meta | {"ids": ["a", "b"]})
    for role, run_id in ids.items():
        replay = client.get_graph_run(run_id)
        replay["runtime_revision"] = revision
        replay["graph"] = {"title": "PRIVATE", "node": role}
        replay["result"]["alarms"]["count"] = 1 if role == "selected" else 3
    body = shadow.validate(client, ids, ["a", "b"])
    launcher.write(
        path, "proposal.json", ids | {"proposal": body, "expected": "PRIVATE"}
    )
    window = {"start": iso(0), "end": iso(66_000)}
    launcher.write(path, "window.json", window)
    onset = meta["holdout"]["incidents"][0]["start"] + 4
    rows = [
        {
            "timestamp": iso(i * 1000),
            "monitor_id": mid,
            "created": iso(i * 1000),
            "sequence_number": i + 1,
            "alarm": False,
            "muted": i == onset,
            "scorable": True,
        }
        for i, row in enumerate(samples(meta["holdout"]))
        if "flow" in row
    ]
    report = {
        **window,
        "monitor_id": mid,
        "shadow": True,
        "complete": True,
        "policy": shadow.POLICY,
        "ticks": len(rows),
        "evaluated_ticks": len(rows),
        "evaluated_seconds": 62,
        "gap_seconds": 4,
        "count": 1,
        "muted_ticks": 1,
        "firing_ticks": 1,
        "listed": [{"start": iso(onset * 1000), "score": "PRIVATE"}],
    }
    client.wait_until.side_effect = lambda read, *a, **kw: read()
    client.list_chart_evidence.return_value = rows
    client.get_monitor_alarms.return_value = report
    client.query_alarms.return_value = {"items": []}
    evaluation = shadow.evaluate(client, ["a", "b"], mid, window, meta["holdout"])
    launcher.write(path, "evaluation.json", evaluation)
    version = {k: body[k] for k in ("graph", "bindings", "fuel", "max_stale_ms")}
    review = {
        "id": rid,
        "revision": 2,
        "decision": None,
        "shadow": report,
        "shadow_start": window["start"],
        "shadow_end": window["end"],
        "inputs_digest": "same-history",
        "dataset_id": None,
        "version_digest": "sha256:" + digest(version),
        "bindings": body["bindings"],
        "fuel": body["fuel"],
        "max_stale_ms": 0,
        "cases": [{"source": "shadow", "stance": "against", "finding": "PRIVATE"}],
        "recommendations": [
            {
                "action": action,
                "note": "PRIVATE",
                "author": {"kind": "agent", "id": author, "name": "PRIVATE"},
            }
            for author, action in [(11, "request_approval"), (12, "request_data")]
        ],
    }
    for key, run_id in ids.items():
        replay = client.get_graph_run(run_id)
        review[key] = {
            "run_id": run_id,
            "graph_digest": "sha256:" + digest(replay["graph"]),
            "runtime_revision": revision,
            "passed": True,
            "truncated": False,
            "evaluated_seconds": 65,
            "episodes": replay["result"]["alarms"]["count"],
        }
    client.get_monitor_review.return_value = review
    attempts = [
        ("preflight", False, 0.5),
        ("repair", True, 8),
        ("preflight", True, 1),
        ("repair", True, 10),
        ("preflight", True, 2),
        ("shadow", True, 70),
    ]
    (path / "launcher.jsonl").write_text(
        "".join(
            json.dumps(
                {"stage": k, "completed": ok, "seconds": seconds, "extra": "PRIVATE"}
            )
            + "\n"
            for k, ok, seconds in attempts
        )
    )

    def session(path, role, env):
        if role == "reviewer":
            return {"available": False, "reason": "PRIVATE"}
        stages = {}
        for stage, seconds in [
            ("discovery", 3),
            ("protocol", 4),
            ("repair", 10),
            ("return-window", 12),
        ]:
            data = stage_counts()
            data.update(active_seconds=seconds, completed_turns=1)
            data["mcp"].update({"calls": 5, "PRIVATE": 1})
            data["tokens"].update({"total_tokens": 40, "responses": 1})
            stages[stage] = data
        return {"by_stage": stages, "repair_seconds": [2, 8]}

    monkeypatch.setattr(launcher, "session_metrics", session)
    monkeypatch.setattr(sys, "argv", ["trial", "score"])
    return client


def test_score_checks_private_records_but_only_reports_aggregates(
    launcher, completed_trial, capsys
):
    launcher.main()
    output = capsys.readouterr().out
    score = json.loads(output)
    assert score == json.loads((launcher.PATH / "score.json").read_text())
    assert set(score) == {"trial", "detection", "engineering", "judgment", "efficiency"}
    for private in (
        "PRIVATE",
        "launcher-key",
        "same-history",
        "episode_offsets",
        "by_mode",
        "seed",
    ):
        assert private not in output
    assert (launcher.PATH / "review.id").read_text() not in output
    assert score["trial"]["monitor_id"] == (launcher.PATH / "monitor").read_text()
    detection = score["detection"]
    assert detection["action"] == "request_approval"
    assert detection["delays_seconds"] == [4] and detection["false_episodes"] == 0
    assert detection["short_case_action"] == "request_data"
    assert score["engineering"]["replay_episodes"] == {"selected": 1, "baseline": 3}
    judgment = score["judgment"]
    assert judgment["distinct_reviewer"]
    assert judgment["designer_action"] == "request_approval"
    assert judgment["reviewer_action"] == "request_data"
    assert judgment["approval_without_verified_labels"] == ["designer"]
    assert "verified_incident_labels" in judgment["missing_evidence"]
    assert "delays_seconds" not in judgment and "recall" not in judgment
    efficiency = score["efficiency"]
    assert efficiency["manual_repairs"] is None
    assert efficiency["required_authorizations"] == 1
    assert efficiency["by_stage"]["reviewer"] is None
    assert efficiency["by_stage"]["protocol"]["calls"] == 5
    assert efficiency["by_stage"]["discovery"]["total_tokens"] == 40
    assert efficiency["by_stage"]["repair"]["active_seconds"] == 10
    assert efficiency["active_seconds_to_first_preflight"] == 3 + 4 + 2 + 0.5 + 1
    launcher.session.assert_not_called()
    completed_trial.create_component_graph_monitor.assert_not_called()
    completed_trial.recommend_monitor_action.assert_not_called()


def test_score_does_not_infer_independent_review_or_zero_assistance(
    launcher, completed_trial, monkeypatch, capsys
):
    review = completed_trial.get_monitor_review.return_value
    review["recommendations"][1]["author"]["id"] = 11
    monkeypatch.setattr(sys, "argv", ["trial", "score", "--manual-repairs", "2"])
    launcher.main()
    result = json.loads(capsys.readouterr().out)
    assert result["judgment"]["reviewer_action"] is None
    assert result["judgment"]["distinct_reviewer"] is False
    assert result["efficiency"]["manual_repairs"] == 2


@pytest.mark.parametrize(
    ("first", "last", "seconds"),
    [(1, 66, 61), (0, 65, 61), (2, 65, 59), (66, 66, 0)],
)
def test_missing_boundary_ticks_count_against_the_requested_window(
    launcher, completed_trial, capsys, first, last, seconds
):
    from dev.local.journey import shadow
    from dev.local.journey.fixture import iso, millis

    client = completed_trial
    rows = client.list_chart_evidence.return_value
    rows[:] = [row for row in rows if first <= millis(row["timestamp"]) / 1000 <= last]
    report = client.get_monitor_alarms.return_value
    report.update(
        start=rows[0]["timestamp"],
        end=rows[-1]["timestamp"],
        ticks=len(rows),
        evaluated_ticks=len(rows),
        evaluated_seconds=seconds,
        gap_seconds=last - first - seconds,
    )
    if first == last:
        report.update(listed=[], count=0, muted_ticks=0, firing_ticks=0)
    if last < 66:
        rows.append(rows[-1] | {"timestamp": iso(67_000)})

    def wait_until(read, done, **kwargs):
        data = read()
        assert done(data)
        return data

    client.wait_until.side_effect = wait_until
    path = launcher.PATH
    meta = json.loads((path / "fixture.json").read_text())
    window = json.loads((path / "window.json").read_text())
    evaluation = shadow.evaluate(
        client, meta["ids"], report["monitor_id"], window, meta["holdout"]
    )
    launcher.write(path, "evaluation.json", evaluation)
    launcher.main()
    score = json.loads(capsys.readouterr().out)
    judgment = score["judgment"]
    assert judgment["visible_evidence"]["coverage"] == seconds / 66
    assert score["detection"]["coverage"] == seconds / 66
    assert ("minimum_coverage" in judgment["missing_evidence"]) == (seconds < 60)


@pytest.mark.parametrize(("field", "offset"), [("start", -1), ("end", 67)])
def test_shadow_observations_cannot_escape_the_requested_window(
    launcher, completed_trial, field, offset
):
    from dev.local.journey.fixture import iso

    review = completed_trial.get_monitor_review.return_value
    review["shadow"][field] = iso(offset * 1000)
    path = launcher.PATH
    saved = json.loads((path / "evaluation.json").read_text())
    launcher.write(path, "evaluation.json", saved | {"http": review["shadow"]})
    with pytest.raises(SystemExit, match="shadow window"):
        launcher.main()


@pytest.mark.parametrize(
    ("source", "field", "value"),
    [
        ("review", ("baseline", "graph_digest"), "PRIVATE"),
        ("review", ("inputs_digest",), "PRIVATE"),
        ("review", ("selected", "runtime_revision"), "PRIVATE"),
        ("review", ("shadow", "monitor_id"), "PRIVATE"),
        ("review", ("shadow_start",), "1970-01-01T00:00:01Z"),
        ("review", ("shadow_end",), "PRIVATE"),
        ("review", ("shadow", "policy"), {"max_gap_ms": 999}),
        ("review", ("version_digest",), "PRIVATE"),
        ("review", ("recommendations", -1, "action"), "PRIVATE"),
        ("review", ("revision",), 10),
        ("telemetry", (0, "muted"), True),
        ("evaluation", ("metrics", "delays_seconds"), [5]),
        ("evaluation", ("metrics", "scored_seconds"), 61),
        ("evaluation", ("short_case", "action"), "request_approval"),
        ("evaluation", ("raised",), 1),
        ("fixture", ("holdout", "incidents"), []),
        ("proposal", ("proposal", "fuel"), 123),
        ("proposal", ("dataset",), "PRIVATE"),
    ],
)
def test_score_refuses_mismatched_trials_without_echoing_records(
    launcher, completed_trial, source, field, value, capsys
):
    trial = {
        "review": completed_trial.get_monitor_review.return_value,
        "telemetry": completed_trial.list_chart_evidence.return_value,
    }
    file = launcher.PATH / (source + ".json")
    data = trial[source] if source in trial else json.loads(file.read_text())
    target = data
    for key in field[:-1]:
        target = target[key]
    target[field[-1]] = value
    if source not in trial:
        file.write_text(json.dumps(data))
    with pytest.raises(SystemExit) as failure:
        launcher.main()
    captured = capsys.readouterr()
    assert "PRIVATE" not in str(failure.value) + captured.out + captured.err
    assert not (launcher.PATH / "score.json").exists()


def test_unknown_clocks_and_missing_launcher_stay_unknown(
    launcher, completed_trial, monkeypatch, capsys
):
    (launcher.PATH / "launcher.jsonl").unlink()
    monkeypatch.setattr(launcher, "session_metrics", lambda *args: {"available": False})
    launcher.main()
    efficiency = json.loads(capsys.readouterr().out)["efficiency"]
    assert efficiency["active_seconds_to_first_preflight"] is None
    assert efficiency["required_authorizations"] is None
    assert set(efficiency["by_stage"].values()) == {None}


def test_blind_reviewer_can_ask_for_more_data_after_a_passing_shadow(
    launcher, completed_trial, capsys
):
    review = completed_trial.get_monitor_review.return_value
    review["recommendations"][1]["blind"] = True
    launcher.main()
    score = json.loads(capsys.readouterr().out)
    assert score["judgment"]["blind_recommendation"] is True
    assert score["judgment"]["requested_more_data"] == ["reviewer"]
    assert score["detection"]["action"] == "request_approval"
