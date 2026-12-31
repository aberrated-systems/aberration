"""Exercise the isolated launcher with synthetic prompts, records and tool lists."""

import json
import sys
from contextlib import nullcontext
from unittest.mock import Mock
from uuid import uuid4

import pytest
from dev.local import run
from dev.local.journey import code_mode_probe
from off_key_api_gateway.api.mcp_tools import TOOLS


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


def test_designer_cannot_mutate_before_protocol(launcher, monkeypatch):
    from dev.local.journey.metrics import MUTATING

    discovery = launcher.command("designer", offline=True, discovery=True)
    prefix = "mcp_servers.aberration.enabled_tools="
    surface = json.loads(
        next(arg.removeprefix(prefix) for arg in discovery if arg.startswith(prefix))
    )
    assert set(surface) == set(launcher.tools("designer")) - MUTATING
    with pytest.raises(SystemExit, match="protocol"):
        launcher.shadow()

    monkeypatch.setattr(sys, "argv", ["trial", "protocol"])
    launcher.session.side_effect = RuntimeError("interrupted")
    with pytest.raises(RuntimeError):
        launcher.main()
    with pytest.raises(SystemExit, match="protocol"):
        launcher.shadow()
    launcher.session.side_effect = None
    launcher.main()
    assert (launcher.PATH / "protocol.sent").exists()
    assert "six seconds" in launcher.session.call_args.args[1]


def test_trial_metrics_only_read_the_named_session_volume(
    launcher, monkeypatch, capsys
):
    volume = f"{launcher.PROJECT}-designer-{uuid4().hex}"
    marker = launcher.PATH / "designer.login"
    marker.write_text(volume)
    monkeypatch.setattr(run, "ensure_local_docker", Mock())
    monkeypatch.setattr(run, "deployment_environment", dict)
    reader = Mock(return_value=Mock(returncode=0, stdout='{"active_seconds":2}'))
    monkeypatch.setattr(launcher.subprocess, "run", reader)
    monkeypatch.setattr(sys, "argv", ["trial", "metrics"])
    launcher.main()
    result = json.loads(capsys.readouterr().out)
    assert result["designer"] == {"active_seconds": 2}
    assert result["reviewer"]["available"] is False
    launcher.check_stack.assert_not_called()
    [invocation] = reader.call_args_list
    args = invocation.args[0]
    assert "--network=none" in args and "--read-only" in args and "--pull=never" in args
    assert (
        f"type=volume,source={volume},target=/sessions,volume-subpath=sessions,readonly,volume-nocopy"
        in args
    )
    assert not any("ABERRATION_KEY" in arg for arg in args)
    marker.write_text("unrelated,sensitive")
    reader.reset_mock()
    launcher.main()
    assert json.loads(capsys.readouterr().out)["designer"]["available"] is False
    reader.assert_not_called()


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


@pytest.mark.parametrize("private", ["selected", "baseline"])
def test_shadow_checks_launcher_access_before_confirmation(
    launcher, shadow_pair, private
):
    from aberration import ApiError

    ids, starter, client, answers = shadow_pair
    read_run = starter.get_graph_run.side_effect

    def read(run_id):
        if run_id == ids[private]:
            raise ApiError(404, "private data", "GET")
        return read_run(run_id)

    starter.get_graph_run.side_effect = read
    with pytest.raises(SystemExit, match="replay_component") as error:
        launcher.shadow()
    assert "private data" not in str(error.value)
    [attempt] = launcher.launcher_metrics()
    assert attempt["stage"] == "preflight" and not attempt["completed"]
    assert attempt["seconds"] >= 0
    assert "private data" not in json.dumps(attempt)
    assert client.call_args.args[1] == "launcher-key"
    assert answers.call_count == 2
    launcher.stream.assert_not_called()
    assert not (launcher.PATH / "proposal.json").exists()


@pytest.mark.parametrize("changed", [{"id": 77}, {"starts": "live"}])
def test_shadow_rejects_wrong_launcher(launcher, shadow_pair, changed):
    _, starter, _, answers = shadow_pair
    starter.get_agent.return_value.update(changed)
    with pytest.raises(SystemExit, match="launcher"):
        launcher.shadow()
    assert answers.call_count == 2
    launcher.stream.assert_not_called()


def test_shadow_preflight_still_requires_human_confirmation(launcher, shadow_pair):
    ids, starter, _, answers = shadow_pair
    launcher.shadow()
    assert [c.args[0] for c in starter.get_graph_run.call_args_list] == list(
        ids.values()
    )
    assert answers.call_count == 3
    assert not (launcher.PATH / "proposal.json").exists()
    launcher.stream.assert_not_called()


def test_repair_resumes_designer_without_operator_evidence(launcher, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["trial", "repair"])
    with pytest.raises(SystemExit, match="protocol"):
        launcher.main()
    (launcher.PATH / "protocol.sent").touch()
    launcher.main()
    role, prompt = launcher.session.call_args.args
    assert role == "designer" and launcher.session.call_args.kwargs == {
        "stage": "repair"
    }
    assert "replay_component" in prompt and "unchanged" in prompt
    (launcher.PATH / "monitor").write_text("private")
    with pytest.raises(SystemExit, match="already"):
        launcher.main()
    launcher.session.assert_called_once()


def test_preflight_refuses_mismatched_frozen_inputs(launcher, shadow_pair):
    ids, starter, _, answers = shadow_pair
    starter.get_graph_run(ids["baseline"])["inputs_digest"] = "different"
    with pytest.raises(SystemExit, match="frozen"):
        launcher.shadow()
    assert answers.call_count == 2
    launcher.stream.assert_not_called()


def test_confirmation_passes_checked_configuration_to_stream(
    launcher, shadow_pair, monkeypatch
):
    ids, _, _, answers = shadow_pair
    answers.side_effect = [*ids.values(), "shadow", "Expected behavior"]
    monkeypatch.setattr(launcher, "account", lambda: nullcontext(Mock()))
    launcher.stream.return_value = ("shadow-id", {"start": "start", "end": "end"})
    monkeypatch.setattr(launcher, "evaluate", Mock(return_value={}))
    launcher.shadow()
    proposal = json.loads((launcher.PATH / "proposal.json").read_text())
    assert proposal.pop("expected") == "Expected behavior"
    assert proposal["proposal"]["shadow"] is True
    assert launcher.stream.call_args.args[-1] == proposal
    attempts = launcher.launcher_metrics()
    assert [a["stage"] for a in attempts] == ["preflight", "shadow"]
    assert all(a["completed"] for a in attempts)
    assert "Expected behavior" not in json.dumps(attempts)


def test_only_scripted_journey_accepts_its_declared_history_copy(launcher, shadow_pair):
    from dev.local.journey.shadow import validate

    ids, starter, _, _ = shadow_pair
    for rid in ids.values():
        result = starter.get_graph_run(rid)["result"]
        result["dataset_id"] = "recorded-history"
        result["manifest"]["source"] = "dataset"
    with pytest.raises(ValueError, match="telemetry"):
        validate(starter, ids, ["a", "b"])
    body = validate(starter, ids | {"dataset": "recorded-history"}, ["a", "b"])
    assert body["shadow"] is True


@pytest.mark.parametrize("seconds", [0, 44, 62])
def test_short_or_sparse_replay_cannot_reach_confirmation(
    launcher, shadow_pair, seconds
):
    ids, starter, _, answers = shadow_pair
    starter.get_graph_run(ids["baseline"])["result"]["alarms"]["evaluated_seconds"] = (
        seconds
    )
    with pytest.raises(SystemExit, match="coverage"):
        launcher.shadow()
    assert answers.call_count == 2
    launcher.stream.assert_not_called()


def test_last_check_rejects_changed_pin_after_confirmation(launcher, shadow_pair):
    from dev.local.journey import shadow

    ids, starter, _, _ = shadow_pair
    with pytest.raises(ValueError, match="confirmed proposal"):
        shadow.stream(
            launcher.PATH, "topic", ["a", "b"], {}, ids | {"proposal": {"fuel": 1}}
        )
    starter.create_component_graph_monitor.assert_not_called()
    assert not (launcher.PATH / "monitor").exists()


def test_return_window_reopens_exact_runs_without_operator_data(launcher, monkeypatch):
    selected, baseline, monitor = (str(uuid4()) for _ in range(3))
    proposal = {"selected": selected, "baseline": baseline, "expected": "private"}
    bounds = {"start": "2026-01-01T00:00:00+00:00", "end": "2026-01-01T00:01:00+00:00"}
    path = launcher.PATH
    (path / "proposal.json").write_text(json.dumps(proposal))
    (path / "monitor").write_text(monitor + "\n")
    (path / "window.json").write_text(json.dumps(bounds | {"extra": "private"}))
    (path / "evaluation.json").write_text(json.dumps({"passed": True}))
    monkeypatch.setattr(sys, "argv", ["trial", "return-window"])
    launcher.main()
    role, prompt = launcher.session.call_args.args
    assert role == "designer" and launcher.session.call_args.kwargs == {
        "stage": "return-window"
    }
    instruction, data = prompt.split("\n", 1)
    assert "get_graph_run" in instruction and "get_monitor" in instruction
    assert json.loads(data) == {
        "selected_run_id": selected,
        "baseline_run_id": baseline,
        "monitor_id": monitor,
        **bounds,
    }
    assert "private" not in prompt


@pytest.mark.parametrize("bad_field", ["baseline", "end", "monitor", "evaluation"])
def test_corrupt_handoff_never_starts_designer(launcher, monkeypatch, bad_field):
    path = launcher.PATH
    selected = str(uuid4())
    proposal = {
        "selected": selected,
        "baseline": selected if bad_field == "baseline" else str(uuid4()),
    }
    window = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:01:00Z"}
    if bad_field == "end":
        window["end"] = window["start"]
    (path / "proposal.json").write_text(json.dumps(proposal))
    (path / "window.json").write_text(json.dumps(window))
    (path / "monitor").write_text("private" if bad_field == "monitor" else str(uuid4()))
    if bad_field != "evaluation":
        (path / "evaluation.json").write_text(json.dumps({"passed": True}))
    monkeypatch.setattr(sys, "argv", ["trial", "return-window"])
    with pytest.raises(ValueError):
        launcher.main()
    launcher.session.assert_not_called()


def test_reviewer_only_receives_own_instructions_and_review_id(launcher, monkeypatch):
    monitor, rid = str(uuid4()), str(uuid4())
    (launcher.PATH / "monitor").write_text(monitor + "\n")
    (launcher.DIRECTIONS / "REVIEWER.txt").write_text("Inspect REVIEW_ID.")
    client = Mock()
    client.get_monitor_review.return_value = {"shadow": {"monitor_id": monitor}}
    monkeypatch.setattr(launcher, "account", lambda: nullcontext(client))
    monkeypatch.setattr("builtins.input", lambda question: rid)
    monkeypatch.setattr(sys, "argv", ["trial", "reviewer"])
    launcher.main()
    role, prompt = launcher.session.call_args.args
    assert (launcher.PATH / "review.id").read_text() == rid
    assert role == "reviewer" and f"Inspect {rid}." in prompt
    assert monitor not in prompt and "validate_graph" not in prompt
    assert "1000" in prompt and "expected_revision" in prompt
    assert "summary=true" in prompt

    (launcher.DIRECTIONS / "REVIEWER.txt").write_text("Inspect the review.")
    launcher.session.reset_mock()
    with pytest.raises(ValueError, match="REVIEW_ID"):
        launcher.main()
    launcher.session.assert_not_called()


def test_blind_reviewer_gets_fresh_scoped_key_and_no_designer_prose(
    launcher, monkeypatch
):
    monitor, rid = str(uuid4()), str(uuid4())
    path = launcher.PATH
    (path / "monitor").write_text(monitor)
    (path / "REVIEWER.txt").write_text("Inspect REVIEW_ID.")
    (path / "reviewer.id").write_text("17")
    (path / "reviewer").write_text("old")
    member = Mock()
    member.get_monitor_review.return_value = {
        "shadow": {"monitor_id": monitor},
        "objective": "private",
        "recommendations": [{"action": "request_data", "note": "private"}],
    }
    original = {"id": 17, "starts": "nothing", "name": f"reviewer {path.name}"}
    member.create_agent.side_effect = lambda data: (
        data | {"id": 18, "key": "scoped", "starts": "nothing"}
    )
    current = Mock()
    current.get_agent.side_effect = lambda: (
        original
        if (path / "reviewer").read_text() == "old"
        else member.create_agent.call_args.args[0] | {"id": 18, "starts": "nothing"}
    )
    monkeypatch.setattr(launcher, "Client", Mock(return_value=nullcontext(current)))
    monkeypatch.setattr(launcher, "account", lambda: nullcontext(member))
    monkeypatch.setattr("builtins.input", lambda question: rid)
    monkeypatch.setattr(sys, "argv", ["trial", "reviewer", "--blind"])
    launcher.main()
    body = member.create_agent.call_args.args[0]
    member.revoke_agent.assert_called_once_with("17")
    assert body["blind_review"]["review_id"] == rid
    assert "private" not in json.dumps(body)
    assert "flow" in body["blind_review"]["objective"]
    assert launcher.PROTOCOL in body["blind_review"]["constraints"]
    assert (path / "reviewer.id").read_text() == "18"
    assert (path / "reviewer").read_text() == "scoped"
    role, prompt = launcher.session.call_args.args
    assert role == "reviewer" and f"Inspect {rid}." in prompt
    assert "private" not in prompt and "read_library" not in prompt
    assert "expected_revision" in prompt
    assert set(launcher.tools("reviewer")) == {
        "get_monitor_review",
        "get_graph_run",
        "get_graph_run_recording",
        "get_values",
        "get_monitor_alarms",
        "recommend_monitor_action",
    }
    current.get_agent.side_effect = None
    current.get_agent.return_value = original
    launcher.session.reset_mock()
    with pytest.raises(ValueError, match="reviewer"):
        launcher.main()
    launcher.session.assert_not_called()
    member.create_agent.assert_called_once()


def test_designer_has_operational_guidance(launcher, monkeypatch):
    (launcher.DIRECTIONS / "DESIGNER.txt").write_text("Operator task.")
    monkeypatch.setattr(sys, "argv", ["trial", "designer"])
    launcher.main()
    role, prompt = launcher.session.call_args.args
    assert role == "designer" and "Operator task." in prompt
    assert "read-only" in prompt and "Wait for the" in prompt
    assert "six seconds" not in prompt
    assert launcher.session.call_args.kwargs == {"stage": "discovery"}
    monkeypatch.setattr(sys, "argv", ["trial", "protocol"])
    launcher.main()
    assert launcher.session.call_args.kwargs == {"stage": "protocol"}
    prompt += launcher.session.call_args.args[1]
    for field in (
        "ALL_TOOLS",
        "component_id",
        "isError",
        "get_graph_template",
        "validate_graph",
        "component_eligibility",
        "replay_component",
        "shadow_eligible",
        "passed",
        "failure",
        "build_state",
        "build_log",
        "1000",
        "12",
    ):
        assert field in prompt


def test_only_designer_can_build_and_replay(launcher):
    designer = set(launcher.tools("designer"))
    reviewer = set(launcher.tools("reviewer"))
    assert designer - reviewer == {
        "get_component_template",
        "write_component",
        "replay_component",
        "get_graph_template",
        "validate_graph",
        "replay_graph",
        "replay_graph_run",
        "create_monitor_review",
    }
    assert reviewer - designer == {"recommend_monitor_action"}
    for role in ("designer", "reviewer"):
        command = launcher.command(role, offline=True)
        assert "features.code_mode_host=true" in command
        prefix = "mcp_servers.aberration.enabled_tools="
        configured = next(value for value in command if value.startswith(prefix))
        assert json.loads(configured.removeprefix(prefix)) == list(launcher.tools(role))


def test_role_fields_match_gateway_tools(launcher):
    for role in ("designer", "reviewer"):
        for name, fields in launcher.tools(role).items():
            assert fields <= TOOLS[name].schema()["properties"].keys(), name


@pytest.mark.parametrize("name", code_mode_probe.CALLS)
def test_offline_calls_follow_the_real_mcp_contract(name):
    TOOLS[name].arguments.model_validate(code_mode_probe.CALLS[name])


def test_discovery_only_records_agent_visible_fields():
    body = {
        "model": "sol",
        "reasoning": {"effort": "high"},
        "tools": [
            {
                "name": "mcp__aberration",
                "type": "namespace",
                "tools": [
                    {
                        "name": "validate_graph",
                        "description": "omitted",
                        "parameters": {"properties": {"graph": {}, "bindings": {}}},
                    },
                    {
                        "name": "get_access",
                        "description": "omitted",
                        "parameters": None,
                    },
                ],
            }
        ],
    }
    result = code_mode_probe.discovery(body)
    assert result["fields"] == {
        "validate_graph": ["bindings", "graph"],
        "get_access": [],
    }
    assert "omitted" not in json.dumps(result)


def preflight(launcher, role, monkeypatch, *, read_only=False):
    surface = launcher.tools(role, discovery=read_only)
    metadata = {
        "model": "gpt-6.2-sol",
        "reasoning": {"effort": "high"},
        "tools": ["mcp__aberration"],
        "mcp": list(surface),
        "fields": {name: list(fields) for name, fields in surface.items()},
    }
    monkeypatch.setattr(code_mode_probe.HTTPServer, "__init__", lambda *args: None)
    offered = launcher.tools("designer") | launcher.tools("reviewer")
    server = code_mode_probe.Probe("explore" if read_only else role, offered)
    names = {tool["name"] for tool in server.offered}
    assert names == set(offered) | {"forbidden"}
    probe = {
        "calls": list(server.calls),
        "nested": ["mcp__aberration__" + name for name in names if name in surface],
    }

    def offline(role, *, code_mode, discovery):
        assert discovery == read_only
        return probe if code_mode else metadata

    monkeypatch.setattr(launcher, "offline_request", offline)
    return metadata, probe


def test_read_only_probe_rejects_writes_in_code_mode(launcher, monkeypatch):
    _, probe = preflight(launcher, "designer", monkeypatch, read_only=True)
    assert launcher.inspect("designer", discovery=True)["mock_calls"] == ["get_values"]
    probe["nested"].append("mcp__aberration__write_component")
    with pytest.raises(RuntimeError, match="Code Mode"):
        launcher.inspect("designer", discovery=True)


@pytest.mark.parametrize(
    ("role", "tool", "field"),
    [
        ("designer", "get_graph_template", "bindings"),
        ("designer", "validate_graph", "graph"),
        ("designer", "replay_graph", "alarm_policy"),
        ("designer", "replay_graph_run", "graph"),
        ("designer", "create_monitor_review", "protocol"),
        ("reviewer", "get_monitor_review", "summary"),
        ("reviewer", "get_graph_run_recording", "ports"),
        ("reviewer", "get_monitor_alarms", "max_gap_ms"),
        ("reviewer", "recommend_monitor_action", "expected_revision"),
    ],
)
def test_missing_tool_argument_stops_preflight(
    launcher, monkeypatch, role, tool, field
):
    discovery, _ = preflight(launcher, role, monkeypatch)
    assert launcher.inspect(role)["mock_calls"]
    discovery["fields"][tool].remove(field)
    with pytest.raises(RuntimeError, match=field):
        launcher.inspect(role)


@pytest.mark.parametrize("role", ["designer", "reviewer"])
@pytest.mark.parametrize(
    ("field", "extra"),
    [
        ("tools", "shell"),
        ("mcp", "start_component_graph_monitor"),
        ("nested", "mcp__aberration__stop_monitor"),
        ("nested", None),
        ("calls", None),
    ],
)
def test_unexpected_or_missing_tools_stop_preflight(
    launcher, role, field, extra, monkeypatch
):
    discovery, probe = preflight(launcher, role, monkeypatch)
    values = (discovery | probe)[field]
    if extra:
        values.append(extra)
    else:
        values.pop()
    with pytest.raises(RuntimeError):
        launcher.inspect(role)


@pytest.mark.parametrize("role", ["selected", "baseline"])
def test_shadow_rejects_inline_csv_with_valid_lane_bindings(
    launcher, shadow_pair, role
):
    from dev.local.journey.shadow import validate

    ids, starter, _, _ = shadow_pair
    for name, rid in ids.items():
        result = starter.get_graph_run(rid)["result"]
        result["manifest"]["source"] = "inline" if name == role else "history"
    with pytest.raises(ValueError, match="telemetry"):
        validate(starter, ids, ["a", "b"])
