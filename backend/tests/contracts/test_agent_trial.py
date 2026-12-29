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
    from dev.local.journey import trial

    monkeypatch.setattr(trial, "PROJECT", "test-trial")
    monkeypatch.setattr(trial, "PATH", tmp_path)
    monkeypatch.setattr(trial, "DIRECTIONS", tmp_path)
    monkeypatch.setattr(trial, "check_stack", Mock())
    monkeypatch.setattr(trial, "session", Mock())
    return trial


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
    assert role == "designer" and launcher.session.call_args.kwargs == {"resume": True}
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
    (launcher.DIRECTIONS / "REVIEWER.md").write_text("Inspect REVIEW_ID.")
    client = Mock()
    client.get_monitor_review.return_value = {"shadow": {"monitor_id": monitor}}
    monkeypatch.setattr(launcher, "account", lambda: nullcontext(client))
    monkeypatch.setattr("builtins.input", lambda question: rid)
    monkeypatch.setattr(sys, "argv", ["trial", "reviewer"])
    launcher.main()
    role, prompt = launcher.session.call_args.args
    assert role == "reviewer" and f"Inspect {rid}." in prompt
    assert monitor not in prompt and "validate_graph" not in prompt
    assert "1000" in prompt and "expected_revision" in prompt
    assert "summary=true" in prompt

    (launcher.DIRECTIONS / "REVIEWER.md").write_text("Inspect the review.")
    launcher.session.reset_mock()
    with pytest.raises(ValueError, match="REVIEW_ID"):
        launcher.main()
    launcher.session.assert_not_called()


def test_designer_has_operational_guidance(launcher, monkeypatch):
    (launcher.DIRECTIONS / "DESIGNER.md").write_text("Operator task.")
    monkeypatch.setattr(sys, "argv", ["trial", "designer"])
    launcher.main()
    role, prompt = launcher.session.call_args.args
    assert role == "designer" and "Operator task." in prompt
    for field in (
        "ALL_TOOLS",
        "component_id",
        "isError",
        "get_graph_template",
        "validate_graph",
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


def preflight(launcher, role, monkeypatch):
    surface = launcher.tools(role)
    discovery = {
        "model": "gpt-6.2-sol",
        "reasoning": {"effort": "high"},
        "tools": ["mcp__aberration"],
        "mcp": list(surface),
        "fields": {name: list(fields) for name, fields in surface.items()},
    }
    monkeypatch.setattr(code_mode_probe.HTTPServer, "__init__", lambda *args: None)
    offered = launcher.tools("designer") | launcher.tools("reviewer")
    server = code_mode_probe.Probe(role, offered)
    names = {tool["name"] for tool in server.offered}
    assert names == set(offered) | {"forbidden"}
    probe = {
        "calls": list(server.calls),
        "nested": ["mcp__aberration__" + name for name in names if name in surface],
    }
    monkeypatch.setattr(
        launcher,
        "offline_request",
        lambda role, *, code_mode: probe if code_mode else discovery,
    )
    return discovery, probe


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
