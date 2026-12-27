"""The composer example and server use the same event timeline."""

import json
from pathlib import Path

from off_key_domain.services.components.replays import summarize_graph


def test_oven_replay_includes_every_feature_and_scores_the_first_spike():
    fixtures = (
        Path(__file__).resolve().parents[3] / "frontend/src/features/composer/fixtures"
    )
    graph = json.loads((fixtures / "oven.graph.json").read_text())
    lines = [
        json.loads(line)
        for line in (fixtures / "oven.recording.jsonl").read_text().splitlines()
    ]
    first = lines[556]["time"]
    summary = summarize_graph(lines, graph=graph, labels=[(first, first + 500)])
    assert summary["fired_count"] == 46
    assert len({event["time"] for event in summary["fired"]}) == 45
    assert summary["fired"][0]["port"] == "spike.fired"
    assert summary["fired"][0]["lane"] == 1
    assert summary["label_evaluation"]["caught"] == 1
    assert summary["label_evaluation"]["detection_delays_seconds"] == [0]
