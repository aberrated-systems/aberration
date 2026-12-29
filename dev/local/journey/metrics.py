"""Summarize one private trial session from JSONL on stdin."""

import json
import sys
from collections import Counter, defaultdict
from hashlib import sha256

GRAPH_REPLAYS = {"replay_graph", "replay_graph_run"}
REPLAYS = GRAPH_REPLAYS | {"replay_component"}
TOOLS = REPLAYS | {
    "get_access",
    "get_system_health",
    "list_devices",
    "list_readings",
    "profile_reading",
    "get_values",
    "read_library",
    "get_dataset",
    "get_dataset_values",
    "profile_series",
    "get_graph_run",
    "get_graph_run_recording",
    "list_monitors",
    "get_monitor",
    "get_monitor_alarms",
    "find_alarms",
    "get_monitor_review",
    "get_component_template",
    "write_component",
    "get_graph_template",
    "validate_graph",
    "create_monitor_review",
    "recommend_monitor_action",
}


def object_from(value):
    try:
        data = json.loads(value)
    except (ValueError, TypeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def call_counts():
    return Counter(
        calls=0,
        successes=0,
        failures=0,
        unknown=0,
        errors=0,
        failed_replays=0,
        failed_builds=0,
        repeated_arguments=0,
    )


def answers(result):
    content = result.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                yield object_from(part.get("text")) or {}


class Session:
    def __init__(self):
        self.arguments = set()
        self.responses = set()
        self.active = {}
        self.report = {
            "mcp": call_counts(),
            "by_tool": defaultdict(call_counts),
            "first_passing_replay_call": None,
            "first_passing_graph_replay_call": None,
            "code_mode": Counter(
                execs=0, script_failures=0, host_disabled=0, multiple_mutations=0
            ),
            "tokens": Counter(
                responses=0,
                input_tokens=0,
                cached_input_tokens=0,
                uncached_input_tokens=0,
                output_tokens=0,
                total_tokens=0,
            ),
            "unrecognized_mcp_calls": 0,
            "malformed_lines": 0,
            "invalid_usage_records": 0,
        }

    def usage(self, payload):
        key = payload.get("response_id")
        usage = payload.get("usage")
        if not isinstance(key, str) or not key or not isinstance(usage, dict):
            self.report["invalid_usage_records"] += 1
            return
        if key in self.responses:
            return
        inputs = usage.get("input_tokens")
        cached = usage.get("cached_input_tokens", 0)
        outputs = usage.get("output_tokens")
        if (
            not all(
                type(n) is int and 0 <= n < 2**63 for n in (inputs, cached, outputs)
            )
            or cached > inputs
        ):
            self.report["invalid_usage_records"] += 1
            return
        self.responses.add(key)
        self.report["tokens"].update(
            responses=1,
            input_tokens=inputs,
            cached_input_tokens=cached,
            uncached_input_tokens=inputs - cached,
            output_tokens=outputs,
            total_tokens=inputs + outputs,
        )

    def code_mode(self, payload):
        key = payload.get("call_id")
        if not isinstance(key, str) or not key:
            return
        counts = self.report["code_mode"]
        if payload.get("type") == "custom_tool_call" and payload.get("name") == "exec":
            self.active[key] = 0
            counts["execs"] += 1
        elif payload.get("type") == "custom_tool_call_output" and key in self.active:
            counts["multiple_mutations"] += self.active.pop(key) > 1
            output = payload.get("output")
            if isinstance(output, list) and output and isinstance(output[0], dict):
                output = output[0].get("text")
            if isinstance(output, str):
                status = output.partition("\n")[0].strip()
                counts["script_failures"] += status == "Script failed"
                counts["host_disabled"] += status == "code-mode host is disabled"

    def repeated(self, tool, args):
        if not isinstance(args, dict):
            return False
        key = (tool, sha256(json.dumps(args, sort_keys=True).encode()).digest())
        repeated = key in self.arguments
        self.arguments.add(key)
        return repeated

    def call(self, item):
        name = item.get("tool")
        if (
            item.get("server") != "aberration"
            or not isinstance(name, str)
            or name not in TOOLS
        ):
            self.report["unrecognized_mcp_calls"] += 1
            return
        if len(self.active) == 1 and item.get("readOnlyHint") is False:
            self.active[next(iter(self.active))] += 1
        result = item.get("result")
        if not isinstance(result, dict):
            result = {}
        error = item.get("status") == "failed" or result.get("isError") is True
        replies = (
            list(answers(result))
            if name in REPLAYS or name == "write_component"
            else []
        )
        failed = name in REPLAYS and any(r.get("passed") is False for r in replies)
        build_failed = name == "write_component" and any(
            r.get("build_state") == "failed" for r in replies
        )
        succeeded = item.get("status") == "completed" and bool(result)
        if name in REPLAYS:
            succeeded &= any(r.get("passed") is True for r in replies)
        elif name == "write_component":
            succeeded &= any(r.get("build_state") == "built" for r in replies)
        if error or failed or build_failed:
            outcome = "failures"
        else:
            outcome = "successes" if succeeded else "unknown"
        repeated = self.repeated(name, item.get("arguments"))
        total = self.report["mcp"]
        for counts in (total, self.report["by_tool"][name]):
            counts["calls"] += 1
            counts[outcome] += 1
            counts["errors"] += error
            counts["failed_replays"] += failed
            counts["failed_builds"] += build_failed
            counts["repeated_arguments"] += repeated
        if name in REPLAYS and outcome == "successes":
            if self.report["first_passing_replay_call"] is None:
                self.report["first_passing_replay_call"] = total["calls"]
            if (
                name in GRAPH_REPLAYS
                and self.report["first_passing_graph_replay_call"] is None
            ):
                self.report["first_passing_graph_replay_call"] = total["calls"]

    def add(self, event):
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return
        kind = event.get("type")
        if kind == "token_usage_record":
            self.usage(payload)
        elif kind == "response_item":
            self.code_mode(payload)
        elif kind == "event_msg" and payload.get("type") == "item_completed":
            item = payload.get("item")
            if isinstance(item, dict) and item.get("type") == "McpToolCall":
                self.call(item)


def summarize(lines):
    """Count completed trial calls and model responses without retaining their contents."""
    session = Session()
    for line in lines:
        if not line.strip():
            continue
        event = object_from(line)
        if event is None:
            session.report["malformed_lines"] += 1
        else:
            session.add(event)
    return session.report


def main():
    if len(sys.argv) != 1:
        sys.exit(
            "Supply one JSONL session on standard input. No arguments are accepted."
        )
    try:
        report = summarize(sys.stdin.buffer)
    except (OSError, ValueError, RecursionError):
        raise SystemExit("Could not read the session. Check the JSONL input.") from None
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
