"""Summarize one private trial session from JSONL on stdin."""

import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
from uuid import UUID

STAGES = ("discovery", "protocol", "repair", "return-window", "reviewer")


def stage_marker(stage):
    if stage not in STAGES:
        raise ValueError("Unknown trial stage.")
    return f"[Aberration trial {stage}]"


STAGE_MARKERS = {stage_marker(name): name for name in STAGES}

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
    "compare_graph_runs",
    "get_monitor_evidence_window",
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


MUTATING = REPLAYS | {
    "write_component",
    "create_monitor_review",
    "recommend_monitor_action",
}
YIELD_PREFIX = "Script running with cell ID "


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


def token_counts():
    return Counter(
        responses=0,
        input_tokens=0,
        cached_input_tokens=0,
        uncached_input_tokens=0,
        output_tokens=0,
        total_tokens=0,
    )


def stage_counts():
    return {
        "mcp": call_counts(),
        "by_tool": defaultdict(call_counts),
        "tokens": token_counts(),
        "repeats_from_prior_stages": 0,
        "active_seconds": None,
        "completed_turns": 0,
        "aborted_turns": 0,
    }


def timestamp(event):
    try:
        stamp = datetime.fromisoformat(event["timestamp"])
        return stamp.timestamp() if stamp.tzinfo else None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def message_stage(item):
    content = item.get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict):
        message = content[0].get("text")
        if isinstance(message, str):
            return STAGE_MARKERS.get(message.partition("\n")[0].strip(), "unlabelled")
    return "unlabelled"


def answers(result):
    content = result.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                yield object_from(part.get("text")) or {}


def _output_status(output):
    if isinstance(output, str):
        return output.partition("\n")[0].strip()
    if isinstance(output, list):
        for part in output:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                line = part["text"].partition("\n")[0].strip()
                if line:
                    return line
    return ""


def _wait_cell_id(payload):
    raw = payload.get("arguments")
    if raw is None:
        raw = payload.get("input")
    data = object_from(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        return None
    cell = data.get("cell_id")
    if isinstance(cell, bool) or cell is None:
        return None
    text = str(cell).strip()
    return text or None


class Session:
    def __init__(self):
        self.arguments = set()
        self.stage_arguments = defaultdict(set)
        self.stage = "unlabelled"
        self.in_task = False
        self.awaiting_message = False
        self.started = None
        self.elapsed = 0.0
        self.invalid_clocks = set()
        self.responses = set()
        self.rollouts = set()
        self.running = {}
        self.waits = {}
        self.report = {
            "mcp": call_counts(),
            "by_tool": defaultdict(call_counts),
            "first_passing_replay_call": None,
            "first_passing_graph_replay_call": None,
            "code_mode": Counter(
                execs=0, script_failures=0, host_disabled=0, multiple_mutations=0
            ),
            "tokens": token_counts(),
            "by_stage": defaultdict(stage_counts),
            "active_seconds": None,
            "active_seconds_to_first_graph_pass": None,
            "repair_seconds": [],
            "unrecognized_mcp_calls": 0,
            "malformed_lines": 0,
            "invalid_usage_records": 0,
            "incomplete_turns": 0,
        }

    @property
    def current(self):
        return self.report["by_stage"][self.stage]

    def duration(self, event):
        end = timestamp(event)
        if self.started is None or end is None or end < self.started:
            return None
        return end - self.started

    def end_task(self, event, outcome):
        if outcome is None:
            self.report["incomplete_turns"] += 1
        duration = self.duration(event)
        if self.stage == "repair":
            self.report["repair_seconds"].append(
                round(duration, 6) if duration is not None else None
            )
        if duration is None:
            self.invalid_clocks.add(self.stage)
            self.current["active_seconds"] = None
        elif self.stage not in self.invalid_clocks:
            self.elapsed += duration
            previous = self.current["active_seconds"] or 0
            self.current["active_seconds"] = round(previous + duration, 6)
        self.report["active_seconds"] = (
            None if self.invalid_clocks else round(self.elapsed, 6)
        )
        if outcome:
            self.current[outcome] += 1
        self.in_task = False
        self.started = None
        self._clear_unclosed_execs()

    def usage(self, payload):
        key = payload.get("response_id")
        usage = payload.get("usage")
        if not isinstance(key, str) or not key or not isinstance(usage, dict):
            self.report["invalid_usage_records"] += 1
            return
        if key in self.responses:
            return
        inputs = usage.get("input_tokens")
        cached = usage.get("cached_input_tokens")
        cached = 0 if cached is None else cached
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
        counts = {
            "responses": 1,
            "input_tokens": inputs,
            "cached_input_tokens": cached,
            "uncached_input_tokens": inputs - cached,
            "output_tokens": outputs,
            "total_tokens": inputs + outputs,
        }
        self.report["tokens"].update(counts)
        self.current["tokens"].update(counts)

    def _finish_script(self, script_key, status):
        counts = self.report["code_mode"]
        counts["multiple_mutations"] += self.running.pop(script_key) > 1
        counts["script_failures"] += status.startswith("Script failed")
        counts["host_disabled"] += "code-mode host is disabled" in status

    def _clear_unclosed_execs(self):
        counts = self.report["code_mode"]
        for key in [k for k in self.running if k[0] == "call"]:
            counts["multiple_mutations"] += self.running.pop(key) > 1

    def code_mode(self, payload):
        key = payload.get("call_id")
        if not isinstance(key, str) or not key:
            return
        kind = payload.get("type")
        name = payload.get("name")
        if kind == "custom_tool_call" and name == "exec":
            self.running[("call", key)] = 0
            self.report["code_mode"]["execs"] += 1
            return
        if kind in {"function_call", "custom_tool_call"} and name == "wait":
            cell_id = _wait_cell_id(payload)
            if cell_id is not None:
                self.waits[key] = cell_id
            return
        if kind == "custom_tool_call_output" and ("call", key) in self.running:
            status = _output_status(payload.get("output"))
            if status.startswith(YIELD_PREFIX):
                cell_id = status.removeprefix(YIELD_PREFIX).strip().rstrip(".")
                if cell_id:
                    self.running[("cell", cell_id)] = self.running.pop(("call", key))
                    return
            self._finish_script(("call", key), status)
            return
        if (
            kind in {"function_call_output", "custom_tool_call_output"}
            and key in self.waits
        ):
            cell_id = self.waits.pop(key)
            status = _output_status(payload.get("output"))
            if status.startswith(YIELD_PREFIX):
                return
            if ("cell", cell_id) in self.running:
                self._finish_script(("cell", cell_id), status)

    def repeated(self, tool, args):
        if not isinstance(args, dict):
            return False
        key = (tool, sha256(json.dumps(args, sort_keys=True).encode()).digest())
        repeated = key in self.arguments
        seen_here = self.stage_arguments[self.stage]
        if repeated and key not in seen_here:
            self.current["repeats_from_prior_stages"] += 1
        seen_here.add(key)
        self.arguments.add(key)
        return repeated

    def call(self, item, event):
        name = item.get("tool")
        if (
            item.get("server") != "aberration"
            or not isinstance(name, str)
            or name not in TOOLS
        ):
            self.report["unrecognized_mcp_calls"] += 1
            return
        hint = item.get("readOnlyHint")
        mutates = (hint is False) if isinstance(hint, bool) else (name in MUTATING)
        if len(self.running) == 1 and mutates:
            self.running[next(iter(self.running))] += 1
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
        for counts in (
            total,
            self.report["by_tool"][name],
            self.current["mcp"],
            self.current["by_tool"][name],
        ):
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
                duration = self.duration(event)
                if duration is not None and not self.invalid_clocks:
                    self.report["active_seconds_to_first_graph_pass"] = round(
                        self.elapsed + duration, 6
                    )

    def completed_item(self, event, item):
        if not isinstance(item, dict):
            return
        if item.get("type") == "UserMessage" and self.in_task and self.awaiting_message:
            self.awaiting_message = False
            self.stage = message_stage(item)
        elif item.get("type") == "McpToolCall":
            self.call(item, event)

    def add(self, event):
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return
        kind = event.get("type")
        if kind == "session_meta":
            try:
                self.rollouts.add(UUID(str(payload.get("id"))))
            except ValueError:
                pass
        elif kind == "token_usage_record":
            self.usage(payload)
        elif kind == "response_item":
            self.code_mode(payload)
        elif kind == "event_msg":
            msg_type = payload.get("type")
            if msg_type == "task_started":
                if self.in_task:
                    self.end_task({}, None)
                self.stage = "unlabelled"
                self.started = timestamp(event)
                self.in_task = self.awaiting_message = True
            elif msg_type == "item_completed":
                self.completed_item(event, payload.get("item"))
            elif msg_type in {"turn_aborted", "task_complete"}:
                self.end_task(
                    event,
                    "aborted_turns"
                    if msg_type == "turn_aborted"
                    else "completed_turns",
                )


def incomplete(session):
    return any(
        session.get(k)
        for k in (
            "malformed_lines",
            "invalid_usage_records",
            "unrecognized_mcp_calls",
            "incomplete_turns",
        )
    )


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
    if session.in_task:
        session.end_task({}, None)
    for mutations in session.running.values():
        session.report["code_mode"]["multiple_mutations"] += mutations > 1
    session.running.clear()
    session.report["rollout_digest"] = (
        "sha256:" + sha256(session.rollouts.pop().bytes).hexdigest()
        if len(session.rollouts) == 1
        else None
    )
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
