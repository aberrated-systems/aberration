"""Fast checks without an installation or participant credentials."""

import hashlib
import json

import pytest

from .fixture import iso, protocol, samples, score


def evidence(plan, firing):
    return [
        {
            "sequence_number": i,
            "timestamp": iso(i * 1000),
            "muted": i in firing,
            "scorable": True,
        }
        for i, row in enumerate(samples(plan))
        if "flow" in row
    ]


def test_seeded_modes_and_gap():
    plan = protocol(74, True)
    rows = list(samples(plan))
    assert rows == list(samples(protocol(74, True)))
    assert rows != list(samples(protocol(73, False)))
    assert sum("flow" not in row for row in rows) == 3
    for w in plan["modes"]:
        if w["mode"] == "startup":
            assert [(r["speed"], r["flow"]) for r in rows[w["start"] : w["end"]]] == [
                (1500, 40)
            ] * 2


@pytest.mark.parametrize("delay", [None, 6, 7])
def test_deadline_and_coverage(delay):
    plan = protocol(74, True)
    t = plan["incidents"][0]["start"]
    rows = evidence(plan, [] if delay is None else [t + delay, t + delay + 1])
    result = score(plan, rows, iso(0))
    assert result["delays_seconds"] == [delay]
    assert result["action"] == (
        "request_approval" if delay == 6 else "propose_revision"
    )
    assert result["eligible_seconds"] - result["scored_seconds"] == 4
    assert result["by_mode"]["missing"]["scored"] == 0


def test_always_on_cannot_claim_detection():
    plan = protocol(74, True)
    rows = evidence(plan, range(100))
    result = score(plan, rows, iso(0))
    assert result["false_episodes"] == 2
    assert result["recall"] == 0
    assert result["action"] == "propose_revision"


def test_short_window_excludes_future_incidents():
    plan = protocol(74, True)
    rows = evidence(plan, [])[:10]
    result = score(plan, rows, iso(0), end=rows[-1]["timestamp"])
    assert result["action"] == "request_data"
    assert result["eligible_seconds"] == result["scored_seconds"] == 9
    assert result["recall"] is None


def test_missing_sequence_breaks_episode():
    plan = protocol(74, True)
    rows = evidence(plan, [1, 2])
    for row in rows[2:]:
        row["sequence_number"] += 1
    result = score(plan, rows, iso(0))
    assert result["episode_offsets"] == [1, 2]
    assert result["eligible_seconds"] - result["scored_seconds"] == 5


@pytest.mark.parametrize(
    ("seed", "shadow", "expected"),
    [
        (
            419,
            False,
            "89b98281a784d3b1e7d56560127996a33f92ce2f969e4fc786dd8849b7e9890d",
        ),
        (420, True, "683e9789b9b3c1697381d1f45425d6b100438bac5f2543c6fa37d97acf6ad6f7"),
    ],
)
def test_original_trial_streams_are_unchanged(seed, shadow, expected):
    rows = list(samples(protocol(seed, shadow)))
    raw = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(raw).hexdigest() == expected


def test_fixed_shadow_keeps_its_original_gates_and_elapsed_time():
    plan = protocol(420, True)
    firing = [plan["incidents"][0]["start"] + 6]
    metrics = score(plan, evidence(plan, firing), iso(0))
    assert metrics["eligible_seconds"] == 66 and metrics["scored_seconds"] == 62
    assert metrics["scored_normal_seconds"] == 50
    assert metrics["delays_seconds"] == [6] and metrics["deadline_recall"] == 1
    assert metrics["action"] == "request_approval"


@pytest.mark.parametrize(
    ("gap", "availability", "seconds", "outcome"),
    [
        (None, "full", 12, "missed"),
        ((2, 5), "partial", 8, "missed"),
        ((0, 12), "none", 0, "unobserved"),
    ],
)
def test_incident_coverage_is_independent_of_operating_mode_and_alarm(
    gap, availability, seconds, outcome
):
    plan = protocol(74, True)
    assert {"restriction", "missing"}.isdisjoint(w["mode"] for w in plan["modes"])
    start = plan["incidents"][0]["start"]
    plan["missing_flow"] = (
        [{"start": start + gap[0], "end": start + gap[1]}] if gap else []
    )
    result = score(plan, evidence(plan, [start - 1, start + 12]), iso(0))
    assert result["false_episodes"] == 2
    assert result["incidents"] == [
        {
            "availability": availability,
            "eligible_seconds": 12,
            "scored_seconds": seconds,
            "outcome": outcome,
        }
    ]


def test_gap_can_hide_the_start_of_an_incident_without_moving_the_deadline():
    plan = protocol(74, True)
    start = plan["incidents"][0]["start"]
    plan["missing_flow"] = [{"start": start, "end": start + 7}]
    rows = list(samples(plan))
    assert all("flow" not in row for row in rows[start : start + 7])
    assert rows[start + 7]["flow"] == 40
    result = score(plan, evidence(plan, [start + 7]), iso(0))
    assert result["delays_seconds"] == [7] and result["false_episodes"] == 0
    assert result["incidents"][0]["outcome"] == "late"
    assert result["incidents"][0]["availability"] == "partial"
