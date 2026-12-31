"""Synthetic local trial, shadow handoff and completed review fixtures."""

import json
import sys
from contextlib import nullcontext
from unittest.mock import Mock
from uuid import uuid4

import pytest
from dev.local import run


@pytest.fixture
def launcher(monkeypatch, tmp_path):
    settings = {"COMPOSE_PROJECT_NAME": "test-trial", **run.PORTS}
    monkeypatch.setattr(run, "read_environment", lambda path: settings)
    monkeypatch.setattr(run, "TRIAL", True)
    from dev.local.journey import operator, trial

    monkeypatch.setattr(operator, "PROJECT", "test-trial")
    monkeypatch.setattr(trial, "PROJECT", "test-trial")
    monkeypatch.setattr(trial, "PATH", tmp_path)
    monkeypatch.setattr(trial, "DIRECTIONS", tmp_path)
    monkeypatch.setattr(trial, "check_stack", Mock())
    monkeypatch.setattr(trial, "session", Mock())
    return trial


@pytest.fixture
def shadow_pair(launcher, monkeypatch):
    from dev.local.journey import shadow

    ids = {key: str(uuid4()) for key in ("selected", "baseline")}
    runs = {
        run_id: {
            "id": run_id,
            "source_run_id": ids["baseline"] if run_id == ids["selected"] else None,
            "inputs_digest": "same-history",
            "runtime_revision": "trial",
            "host_version": "1.0",
            "graph": {},
            "bindings": {"flow": ["a"], "speed": ["b"]},
            "fuel": 10000000,
            "component_eligibility": {"shadow_eligible": True, "pins": []},
            "result": {
                "passed": True,
                "manifest": {"input_digest": "same-history", "source": "history"},
                "dataset_id": None,
                "start": "2026-01-01T00:00:00Z",
                "end": "2026-01-01T00:01:09Z",
                "coverage": {
                    "inputs": {},
                    "truncated": False,
                    "max_stale_ms": 0,
                    "scored_ticks": 67,
                    "loaded_ticks": 70,
                    "scored": {
                        "start": "2026-01-01T00:00:00Z",
                        "end": "2026-01-01T00:01:09Z",
                    },
                },
                "alarms": {"policy": shadow.POLICY, "evaluated_seconds": 65},
            },
        }
        for run_id in ids.values()
    }
    starter = Mock()
    starter.get_agent.return_value = {"id": 40, "starts": "shadow"}
    starter.get_graph_run.side_effect = runs.__getitem__
    path = launcher.PATH
    (path / "protocol.sent").touch()
    (path / "fixture.json").write_text(
        json.dumps({"ids": ["a", "b"], "topic": "test", "holdout": {}})
    )
    (path / "launcher").write_text("launcher-key")
    (path / "launcher.id").write_text("40")
    monkeypatch.setattr(launcher, "account", Mock(side_effect=AssertionError))
    client = Mock(return_value=nullcontext(starter))
    monkeypatch.setattr(shadow, "Client", client)
    monkeypatch.setattr(launcher, "stream", Mock())
    answers = Mock(side_effect=[*ids.values(), ""])
    monkeypatch.setattr("builtins.input", answers)
    return ids, starter, client, answers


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
