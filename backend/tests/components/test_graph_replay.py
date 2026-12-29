"""Unit tests for multi-node component-graph replay summarization and label scoring."""

import json
from pathlib import Path

from off_key_domain.services.components.graph_inputs import parse_inline_readings_csv
from off_key_domain.services.components.replays import summarize_graph


def test_summarize_graph_counts_event_firings_and_evaluates_labels():
    lines = [
        {
            "format": "aberration.recording/1",
            "ports": [
                {"id": "x", "type": "value"},
                {"id": "score.out", "type": "score"},
                {"id": "rule.alarm", "type": "alarm"},
            ],
        },
        {
            "tick": 0,
            "time": 10_000,
            "ports": {"x": 1.0, "score.out": 0.2, "rule.alarm": None},
        },
        {
            "tick": 1,
            "time": 20_000,
            "ports": {
                "x": 9.0,
                "score.out": 4.5,
                "rule.alarm": {"reason": "high z-score", "strength": 4.5},
            },
        },
        {
            "tick": 2,
            "time": 30_000,
            "ports": {
                "x": 1.0,
                "score.out": 3.2,
                "rule.alarm": {"reason": "false alarm", "strength": 3.2},
            },
        },
    ]
    summary = summarize_graph(lines, labels=[(9_000, 11_000), (18_000, 25_000)])
    assert summary["ticks"] == 3
    assert summary["fired_count"] == 2
    assert summary["stopped"] is None
    assert [item["port"] for item in summary["fired"]] == ["rule.alarm", "rule.alarm"]
    assert summary["label_evaluation"] == {
        "total_labels": 2,
        "excluded_labels": [],
        "caught": 1,
        "missed": 1,
        "unmatched_firings": 1,
        "detection_delays_seconds": [2.0],
        "precision": None,
        "labelled_firing_fraction": 0.5,
        "recall": 0.5,
    }


def test_unobserved_incidents_are_not_misses_or_false_firings():
    alarm = {"reason": "high", "strength": 2}
    lines = [
        {"time": 1000, "ports": {"x": [1, 2], "rule.alarm": None}},
        {"time": 2000, "ports": {"x": [3, None], "rule.alarm": alarm}},
        {"time": 3000, "ports": {"x": [4, 5], "rule.alarm": alarm}},
    ]
    summary = summarize_graph(
        lines,
        graph={"inputs": [{"id": "x", "readings": [{}, {}]}]},
        labels=[(0, 500), (1900, 2100), (2900, 3100), (3500, 4000)],
    )
    result = summary["label_evaluation"]
    assert result["missed"] == 0
    assert result["caught"] == result["total_labels"] == 1
    assert len(result["excluded_labels"]) == 3
    assert result["recall"] == result["precision"] == 1
    assert result["detection_delays_seconds"] == [0.1]
    assert summary["ticks"] == 3 and summary["fired_count"] == 2
    assert summary["scored_ticks"] == 2 and summary["scored_firings"] == 1
    assert summary["missing_ticks"] == {"x[0]": 0, "x[1]": 1}


def test_summarize_graph_captures_stopped_failure():
    lines = [
        {"format": "aberration.recording/1", "ports": []},
        {"tick": 0, "time": 1000, "ports": {}},
        {
            "stopped": {
                "node": "rule",
                "tick": 1,
                "time": 2000,
                "reason": "fuel exhausted",
            }
        },
    ]
    summary = summarize_graph(lines)
    assert summary["ticks"] == 1
    assert summary["stopped"] == {
        "tick": 1,
        "time": 2000,
        "reason": "fuel exhausted",
    }


def test_no_eligible_tick_leaves_metrics_undefined_even_with_raw_firings():
    alarm = {"reason": "high", "strength": 2}
    summary = summarize_graph(
        [
            {"time": 0, "ports": {"x": None, "rule.alarm": [alarm, alarm]}},
            {"failure": {"tick": 1, "time": 1000, "reason": "stopped"}},
        ],
        graph={"inputs": [{"id": "x", "reading": {}}]},
        labels=[(0, 1000)],
    )
    assert summary["stopped"]["tick"] == 1
    assert summary["fired_count"] == 2 and summary["scored_firings"] == 0
    evaluation = summary["label_evaluation"]
    assert evaluation["total_labels"] == evaluation["unmatched_firings"] == 0
    assert evaluation["precision"] is evaluation["recall"] is None
    assert len(evaluation["excluded_labels"]) == 1


def test_coverage_matches_the_hosts_multichannel_oven_recording():
    fixtures = Path(__file__).parents[3] / "components" / "fixtures"
    graph = json.loads((fixtures / "graphs" / "smooth-then-spike.json").read_text())
    inputs = parse_inline_readings_csv(
        (fixtures / "oven.csv").read_text(), [("temp", 2)], max_ticks=2000
    )
    recording = fixtures / "smooth-then-spike.recording.jsonl"
    lines = [json.loads(row) for row in recording.read_text().splitlines()]
    for row in lines:
        for event in row.get("ports", {}).get("spike.fired", []):
            if event:
                event.setdefault("reason", "spike")
    summary = summarize_graph(lines, graph=graph)
    _, times = inputs.csv(None)
    coverage = inputs.coverage(summary, len(times), 2000, None)
    assert coverage.requested == coverage.executed == coverage.scored
    assert coverage.loaded_ticks == summary["ticks"] == 2000
    assert coverage.scored_ticks == 1984 and coverage.incomplete_ticks == 16
    assert coverage.inputs["temp[0]"].missing_ticks == 10
    assert coverage.inputs["temp[1]"].missing_ticks == 6
    assert coverage.scored_firings == summary["fired_count"] == 111
    review = summary["alarms"]
    assert review.count == 56 and review.firing_ticks == 111
    assert review.evaluated_seconds == 1981 and review.gap_seconds == 18


def test_an_event_consumed_by_a_quiet_step_is_not_a_monitor_firing():
    graph = {"wires": [{"from": "rule.fired", "to": "debounce.in"}]}
    event = {"reason": "transient", "strength": 2}
    summary = summarize_graph(
        [
            {"time": 0, "ports": {"rule.fired": event, "debounce.alarm": None}},
            {"time": 1000, "ports": {"rule.fired": event, "debounce.alarm": event}},
        ],
        graph=graph,
        labels=[(0, 0), (1000, 1000)],
    )
    assert summary["fired_count"] == 1
    assert [row["port"] for row in summary["fired"]] == ["debounce.alarm"]
    assert summary["label_evaluation"]["caught"] == 1


def test_only_terminal_events_count_and_alarm_evidence_survives():
    graph = {"wires": [{"from": "rule.fired", "to": "debounce.in"}]}
    event = {"reason": "transient", "strength": 2.0}
    alarm = {**event, "evidence_from": 100, "evidence_to": 200}
    lines = [
        {"time": 100, "ports": {"rule.fired": event, "debounce.out": None}},
        {"time": 200, "ports": {"rule.fired": event, "debounce.out": alarm}},
    ]
    summary = summarize_graph(lines, graph=graph, labels=[(100, 150)])
    assert summary["fired_count"] == 1
    assert summary["fired"] == [
        {"time": 200, "port": "debounce.out", "lane": 0, **alarm}
    ]
    assert summary["label_evaluation"]["missed"] == 1


def test_declared_ports_reject_malformed_events_and_count_past_preview_limit():
    event = {"reason": "feature", "strength": 1}
    lines = [
        {"format": "aberration.recording/1", "ports": [{"id": "r.f", "type": "event"}]},
        {
            "time": 1,
            "ports": {
                "r.score": event,
                "r.f": [
                    None,
                    {"reason": "missing strength"},
                    {**event, "strength": True},
                ],
            },
        },
        {"time": 2, "ports": {"r.f": [event] * 201}},
        {"time": 3, "ports": {"r.f": event}},
    ]
    summary = summarize_graph(lines, labels=[(3, 4)])
    assert summary["fired_count"] == 202
    assert len(summary["fired"]) == 200
    assert summary["fired"][-1]["lane"] == 199
    assert summary["label_evaluation"]["caught"] == 1
