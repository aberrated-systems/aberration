"""Small hand-counted examples for graph runs and live evidence."""

from datetime import UTC, datetime

from off_key_core.schemas.alarm_review import AlarmPolicy
from off_key_domain.services.alarm_review import AlarmReviewer, add_evidence
from off_key_domain.services.components.replays import summarize_graph

EVENT = {"reason": "high", "strength": 2}


def test_multi_lane_firings_count_once_per_tick_and_respect_the_exact_gap_limit():
    alarms = {"a.fired": [EVENT, EVENT], "b.alarm": EVENT}
    result = summarize_graph(
        [{"time": t, "ports": alarms} for t in (0, 1000, 2001)],
        alarm_policy=AlarmPolicy(max_gap_ms=1000),
    )
    review = result["alarms"]
    assert result["fired_count"] == 9
    assert review.count == 2 and review.firing_ticks == 3
    assert [episode.results for episode in review.listed] == [2, 1]
    assert review.gap_count == 1 and review.gap_seconds == 1.001
    assert review.gaps[0].reasons == ["time_gap"]
    assert review.evaluated_seconds == 1 and review.episodes_per_day == 172800
    assert review.false_alarms_per_day is None and result["label_evaluation"] is None


def test_isolated_firing_and_empty_window_have_no_rate():
    reviewer = AlarmReviewer(AlarmPolicy())
    empty = reviewer.result()
    assert empty.episodes_per_day is None and empty.start is empty.end is None
    reviewer.add(time=0, sequence=1, scorable=True, fired=True)
    isolated = reviewer.result()
    assert isolated.count == 1 and isolated.episodes_per_day is None
    reviewer.add(time=1000, sequence=2, scorable=False, fired=True)
    reviewer.add(time=2000, sequence=3, scorable=True, fired=True)
    split = reviewer.result()
    assert split.evaluated_seconds == 0 and split.episodes_per_day is None
    assert split.gap_count == 1 and split.gap_seconds == 2
    assert split.count == 2 and split.excluded_firing_ticks == 1


def test_warmup_and_missing_ticks_exclude_labels_and_split_time_once():
    summary = summarize_graph(
        [
            {"time": i * 1000, "ports": {"x": x, "rule.fired": EVENT}}
            for i, x in enumerate([1, 2, None, 3, 4])
        ],
        graph={"inputs": [{"id": "x", "reading": {}}]},
        alarm_policy=AlarmPolicy(warmup_ticks=2),
        labels=[(0, 1500), (2000, 2000), (3000, 3000)],
    )
    review = summary["alarms"]
    assert review.warmup_ticks == 2 and review.unavailable_ticks == 1
    assert review.gap_count == 1 and review.gap_seconds == 3
    assert review.gaps[0].reasons == ["unavailable", "warmup"]
    assert review.evaluated_seconds == 1 and review.evaluated_ticks == 2
    assert review.excluded_firing_ticks == 3 and review.count == 1
    labels = summary["label_evaluation"]
    assert labels["caught"] == 1 and labels["missed"] == 0
    assert len(labels["excluded_labels"]) == 2
    assert labels["precision"] is None and labels["unmatched_firings"] == 1
    assert labels["labelled_firing_fraction"] == 0.5
    assert review.false_alarms_per_day is None


def test_sequence_gaps_and_resets_break_episodes_even_at_regular_cadence():
    reviewer = AlarmReviewer(AlarmPolicy())
    for i, sequence in enumerate((7, 8, 10, 1, 2)):
        reviewer.add(
            time=i * 1000,
            sequence=sequence,
            scorable=True,
            fired=True,
            muted=i != 1,
            score=10 - i,
        )
    review = reviewer.result()
    assert review.evaluated_seconds == review.gap_seconds == 2
    assert review.gap_count == 2 and all(
        g.reasons == ["sequence_gap"] for g in review.gaps
    )
    assert review.count == 3 and review.muted_ticks == 4
    first, second, last = review.listed
    assert not first.muted and first.muted_ticks == 1 and first.score == 10
    assert second.score == 8 and last.score == 7
    assert second.muted and last.muted


def test_unknown_graph_inputs_are_distinct_from_quiet_scoring():
    reviewer = AlarmReviewer(AlarmPolicy())
    for i, scorable in enumerate([None, True, True]):
        add_evidence(
            reviewer,
            {
                "timestamp": datetime.fromtimestamp(i, UTC),
                "sequence_number": i + 1,
                "strategy": "component_graph",
                "scorable": scorable,
                "muted": i == 0,
                "alarm": False,
                "threshold": 1,
                "anomaly_score": 0,
                "detector_results": [],
            },
        )
    result = reviewer.result()
    assert result.unknown_ticks == 1 and result.gaps[0].reasons == ["unknown"]
    assert result.excluded_muted_ticks == 1 and not result.muted_ticks
    assert result.excluded[0].reason == "unknown" and result.excluded[0].muted
    assert result.evaluated_seconds == 1 and result.episodes_per_day == 0
    assert result.false_alarms_per_day is None


def test_listing_limits_never_clip_episode_or_gap_counts():
    reviewer = AlarmReviewer(AlarmPolicy(max_gap_ms=1000))
    for i in range(25):
        reviewer.add(time=i * 2000, sequence=i + 1, scorable=True, fired=True)
    result = reviewer.result()
    assert result.count == 25 and result.gap_count == 24
    assert len(result.gaps) == len(result.listed) == 20
    assert result.listed[0].start.timestamp() == 10
    assert result.listed[-1].end.timestamp() == 48
    assert result.gap_seconds == 48 and result.episodes_per_day is None


def test_add_evidence_preserves_submillisecond_window_boundaries():
    from datetime import UTC, datetime

    from off_key_domain.services.alarm_review import add_evidence

    first = datetime(2026, 12, 1, 0, 0, 1, 123600, tzinfo=UTC)
    last = datetime(2026, 12, 1, 0, 0, 2, 123400, tzinfo=UTC)
    review = AlarmReviewer(AlarmPolicy())
    for seq, ts in enumerate((first, last), start=1):
        add_evidence(
            review,
            {
                "timestamp": ts,
                "sequence_number": seq,
                "strategy": "component_graph",
                "scorable": True,
                "alarm": False,
                "muted": False,
                "anomaly_score": 0.0,
                "threshold": 1.0,
                "detector_results": [],
            },
        )
    result = review.result()
    assert result.start == first
    assert result.end == last
