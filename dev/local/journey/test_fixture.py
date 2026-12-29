"""Fast checks without an installation or participant credentials."""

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
