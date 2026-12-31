"""Private trial records stay on stdin. All sessions below are invented."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from dev.local.journey.metrics import main, summarize

MODULE = "dev.local.journey.metrics"
PRIVATE = "PRIVATE_PAYLOAD"


def event(kind, **payload):
    return json.dumps({"type": kind, "payload": payload}) + "\n"


def call(
    tool, *results, arguments=None, status="completed", error=False, server="aberration"
):
    return event(
        "event_msg",
        type="item_completed",
        item={
            "type": "McpToolCall",
            "server": server,
            "tool": tool,
            "status": status,
            "id": PRIVATE,
            "arguments": arguments,
            "readOnlyHint": tool.startswith("get_"),
            "result": {
                "isError": error,
                "content": [
                    {"type": "text", "text": json.dumps(value)} for value in results
                ],
            },
        },
    )


def timed(line, second):
    return json.dumps(
        json.loads(line) | {"timestamp": f"2026-01-01T00:00:{second:02d}Z"}
    )


def prompt(stage):
    return event(
        "event_msg",
        type="item_completed",
        item={
            "type": "UserMessage",
            "content": [
                {"type": "text", "text": f"[Aberration trial {stage}]\n{PRIVATE}"}
            ],
        },
    )


def test_stages_count_active_time_usage_and_repeated_calls_across_resumes():
    usage = {"input_tokens": 40, "cached_input_tokens": 25, "output_tokens": 10}
    first = event("token_usage_record", response_id="first", usage=usage)
    repeat = call("get_values", arguments={"id": PRIVATE})

    def start(at, stage):
        return [
            timed(event("event_msg", type="task_started"), at),
            prompt(stage),
        ]

    report = summarize(
        [
            *start(1, "discovery"),
            repeat,
            first,
            timed(event("event_msg", type="task_complete"), 6),
            *start(31, "protocol"),
            first,
            repeat,
            repeat,
            timed(call("replay_graph", {"passed": True}), 38),
            event("token_usage_record", response_id="second", usage=usage),
            timed(event("event_msg", type="task_complete"), 40),
            *start(45, "repair"),
            timed(event("event_msg", type="turn_aborted"), 48),
        ]
    )
    discovery, protocol, repair = (
        report["by_stage"][k] for k in ("discovery", "protocol", "repair")
    )
    assert report["active_seconds"] == 17
    assert report["active_seconds_to_first_graph_pass"] == 12
    assert report["repair_seconds"] == [3]
    assert discovery["active_seconds"] == 5 and protocol["active_seconds"] == 9
    assert repair["active_seconds"] == 3 and repair["aborted_turns"] == 1
    assert discovery["tokens"] == protocol["tokens"]
    assert protocol["tokens"]["uncached_input_tokens"] == 15
    assert protocol["tokens"]["responses"] == 1
    assert protocol["mcp"]["calls"] == 3
    assert protocol["by_tool"]["get_values"]["repeated_arguments"] == 2
    assert protocol["mcp"]["repeated_arguments"] == 2
    assert protocol["repeats_from_prior_stages"] == 1
    assert PRIVATE not in json.dumps(report)


def test_stages_keep_unlabelled_and_interrupted_work_without_inventing_time():
    report = summarize(
        [
            timed(event("event_msg", type="task_started"), 1),
            prompt(PRIVATE),
            call("get_values"),
            event("event_msg", type="task_complete"),
            timed(event("event_msg", type="task_started"), 8),
            prompt("reviewer"),
            call("get_monitor_review"),
        ]
    )
    assert report["active_seconds"] is None
    assert report["by_stage"]["unlabelled"]["mcp"]["calls"] == 1
    assert report["by_stage"]["reviewer"]["active_seconds"] is None
    assert PRIVATE not in json.dumps(report)


def test_failures_and_first_pass_are_counted_per_completed_call():
    failed = {"passed": False, "failure": {"reason": PRIVATE}}
    report = summarize(
        [
            event("event_msg", type="item_started", item={"type": "McpToolCall"}),
            call("write_component", {"build_state": "failed", "build_log": PRIVATE}),
            call("replay_graph", {"passed": True}, status="failed", error=True),
            call("replay_graph", failed, failed),
            call("replay_graph", {"error": PRIVATE}, error=True),
            call("get_graph_run", {"result": {"passed": True}}),
            call("replay_component", {"passed": True}),
            call("replay_graph_run", {"passed": True}),
            call("replay_graph", {"passed": True}),
            call("get_values", status="failed"),
        ]
    )
    assert report["mcp"] == {
        "calls": 9,
        "successes": 4,
        "failures": 5,
        "unknown": 0,
        "errors": 3,
        "failed_replays": 1,
        "failed_builds": 1,
        "repeated_arguments": 0,
    }
    assert report["by_tool"]["replay_graph"]["errors"] == 2
    assert report["by_tool"]["replay_graph"]["failed_replays"] == 1
    assert report["first_passing_replay_call"] == 6
    assert report["first_passing_graph_replay_call"] == 7
    assert PRIVATE not in json.dumps(report)


def test_overlapping_failures_count_once_and_missing_results_are_unknown():
    report = summarize(
        [
            call("replay_graph", {"passed": False}, status="failed", error=True),
            call("replay_graph", {"passed": False}),
            call("replay_graph", {"passed": True}),
            call("replay_graph", {}),
            call("write_component", {"build_state": "built"}),
            call("get_values", status="cancelled"),
        ]
    )
    graph = report["by_tool"]["replay_graph"]
    assert graph["errors"] == 1 and graph["failed_replays"] == 2
    assert graph["failures"] == 2 and graph["successes"] == graph["unknown"] == 1
    assert report["mcp"]["successes"] == 2
    assert report["mcp"]["unknown"] == 2
    for counts in [report["mcp"], *report["by_tool"].values()]:
        assert counts["calls"] == sum(
            counts[key] for key in ("successes", "failures", "unknown")
        )


def test_same_arguments_ignore_key_order_but_keep_tool_and_value():
    original = {"a": {"b": 1, "c": PRIVATE}, "d": [1, 2]}
    reordered = {"d": [1, 2], "a": {"c": PRIVATE, "b": 1}}
    report = summarize(
        [
            call("replay_graph", arguments=original),
            call("replay_graph", arguments=reordered),
            call("validate_graph", arguments=original),
            call("replay_graph", arguments=original | {"d": [2, 1]}),
            call("replay_graph", arguments=original),
        ]
    )
    assert report["mcp"]["repeated_arguments"] == 2
    assert report["by_tool"]["replay_graph"]["repeated_arguments"] == 2
    assert report["first_passing_replay_call"] is None
    assert PRIVATE not in json.dumps(report)


def test_token_usage_counts_each_response_once_and_ignores_mirrors():
    usage = {
        "input_tokens": 30,
        "cached_input_tokens": 12,
        "output_tokens": 5,
        "total_tokens": 35,
    }
    first = event(
        "token_usage_record", response_id=PRIVATE, usage=usage, thread_token_usage=usage
    )
    report = summarize(
        [
            first,
            event("event_msg", type="token_count", usage=usage),
            first,
            event("token_usage_record", response_id="other", usage=usage),
        ]
    )
    assert report["tokens"] == {
        "responses": 2,
        "input_tokens": 60,
        "cached_input_tokens": 24,
        "uncached_input_tokens": 36,
        "output_tokens": 10,
        "total_tokens": 70,
    }
    assert PRIVATE not in json.dumps(report)


def test_code_mode_counts_failures_and_multiple_mutations_in_one_exec():
    def start(identifier):
        return event(
            "response_item",
            type="custom_tool_call",
            name="exec",
            call_id=identifier,
            input=PRIVATE,
        )

    def end(identifier, output):
        return event(
            "response_item",
            type="custom_tool_call_output",
            call_id=identifier,
            output=output,
        )

    report = summarize(
        [
            start("a"),
            end("a", "code-mode host is disabled"),
            start("b"),
            call("replay_graph"),
            call("get_values"),
            call("replay_graph_run"),
            end("b", [{"type": "input_text", "text": "Script failed\n" + PRIVATE}]),
            start("c"),
            call("get_values"),
            call("write_component"),
            end("c", "Script completed\nScript failed\n" + PRIVATE),
            end("other", "Script failed"),
        ]
    )
    assert report["code_mode"] == {
        "execs": 3,
        "script_failures": 1,
        "host_disabled": 1,
        "multiple_mutations": 1,
    }
    assert PRIVATE not in json.dumps(report)


def cli(data, *args):
    return subprocess.run(
        [sys.executable, "-S", "-m", MODULE, *args],
        cwd=Path(__file__).parents[3],
        input=data,
        capture_output=True,
        check=False,
    )


def test_stdin_only_never_echoes_unknown_names_metadata_or_invalid_input():
    data = (
        event("session_meta", model=PRIVATE, account=PRIVATE)
        + call(PRIVATE, {"error": PRIVATE})
        + call("get_values", server=PRIVATE)
        + event(
            "token_usage_record", response_id=PRIVATE, usage={"input_tokens": PRIVATE}
        )
        + event(
            "event_msg",
            type="item_completed",
            item={"type": "McpToolCall", "tool": [PRIVATE]},
        )
        + PRIVATE
    ).encode() + b"\xff\n"
    result = cli(data)
    assert result.returncode == 0
    assert result.stderr == b"" and PRIVATE.encode() not in result.stdout
    report = json.loads(result.stdout)
    assert report["by_tool"] == {}
    assert report["unrecognized_mcp_calls"] == 3
    assert report["malformed_lines"] == 1
    assert report["invalid_usage_records"] == 1
    refused = cli(b"", PRIVATE)
    assert refused.returncode != 0 and not refused.stdout
    assert PRIVATE.encode() not in refused.stderr


def test_invalid_usage_cannot_create_negative_or_inflated_totals():
    usage = {"input_tokens": 2, "cached_input_tokens": 1, "output_tokens": 1}
    records = [
        usage | {"input_tokens": True},
        usage | {"cached_input_tokens": 3},
        usage | {"output_tokens": -1},
        usage,
    ]
    report = summarize(
        event("token_usage_record", response_id=PRIVATE, usage=value)
        for value in records
    )
    assert report["invalid_usage_records"] == 3
    assert report["tokens"]["responses"] == 1
    assert report["tokens"]["total_tokens"] == 3


def test_read_failure_hides_the_underlying_error(monkeypatch):
    def broken():
        yield b"{}\n"
        raise OSError(PRIVATE)

    monkeypatch.setattr(sys, "argv", [MODULE])
    monkeypatch.setattr(sys, "stdin", Mock(buffer=broken()))
    with pytest.raises(SystemExit) as failure:
        main()
    assert PRIVATE not in str(failure.value)


def test_code_mode_retains_tracking_across_yield_wait_and_turn_abort():
    def start(identifier):
        return event(
            "response_item",
            type="custom_tool_call",
            name="exec",
            call_id=identifier,
            input=PRIVATE,
        )

    def end(identifier, output):
        return event(
            "response_item",
            type="custom_tool_call_output",
            call_id=identifier,
            output=output,
        )

    def wait_call(identifier, cell_id):
        return event(
            "response_item",
            type="function_call",
            name="wait",
            call_id=identifier,
            arguments=json.dumps({"cell_id": cell_id}),
        )

    def wait_out(identifier, output):
        return event(
            "response_item",
            type="function_call_output",
            call_id=identifier,
            output=output,
        )

    # Yielded script performs one write before yield and one after, then fails on wait.
    no_hint_write = event(
        "event_msg",
        type="item_completed",
        item={
            "type": "McpToolCall",
            "server": "aberration",
            "tool": "replay_graph_run",
            "status": "completed",
            "result": {"isError": False, "content": []},
        },
    )
    report = summarize(
        [
            start("aborted"),
            event("event_msg", type="turn_aborted"),
            start("yielded"),
            call("write_component", {"build_state": "built"}),
            end("yielded", "Script running with cell ID 7\npartial"),
            no_hint_write,
            wait_call("w1", 7),
            wait_out("w1", "Script running with cell ID 7"),
            wait_call("w2", 7),
            wait_out(
                "w2",
                [
                    {"type": "metadata"},
                    {"type": "input_text", "text": "Script failed\n" + PRIVATE},
                ],
            ),
        ]
    )
    assert report["code_mode"] == {
        "execs": 2,
        "script_failures": 1,
        "host_disabled": 0,
        "multiple_mutations": 1,
    }
    assert PRIVATE not in json.dumps(report)


def test_null_cached_input_tokens_is_treated_as_zero():
    report = summarize(
        [
            event(
                "token_usage_record",
                response_id="r-null-cache",
                usage={
                    "input_tokens": 20,
                    "cached_input_tokens": None,
                    "output_tokens": 5,
                },
            )
        ]
    )
    assert report["invalid_usage_records"] == 0
    assert report["tokens"] == {
        "responses": 1,
        "input_tokens": 20,
        "cached_input_tokens": 0,
        "uncached_input_tokens": 20,
        "output_tokens": 5,
        "total_tokens": 25,
    }
