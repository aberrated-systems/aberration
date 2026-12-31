"""Bounds on the evidence returned to a caller are independent of tick count."""

import json
import zlib
from unittest.mock import AsyncMock

import pytest
from off_key_core.schemas.components import GraphRecordingQuery
from off_key_domain.errors import ConflictError, ValidationError
from off_key_domain.services.components.graph_inputs import parse_inline_readings_csv
from off_key_domain.services.components.graph_runs import (
    PAGE_BYTES,
    freeze_inputs,
    recording_page,
    thaw_inputs,
)


def test_recording_page_continues_at_the_first_tick_outside_the_byte_budget():
    rows = [{"time": i, "ports": {"sensor": i, "event": "x" * 17000}} for i in range(5)]
    chunks = [zlib.compress(json.dumps(rows).encode())]
    page = recording_page("a", chunks, GraphRecordingQuery())
    assert len(page.ticks) == 2 and page.next_start_ms == 2
    assert len(page.model_dump_json()) < PAGE_BYTES
    tail = recording_page(
        "a", chunks, GraphRecordingQuery(start_ms=2, ports=["sensor"])
    )
    assert [tick.ports for tick in tail.ticks] == [{"sensor": i} for i in range(2, 5)]
    assert tail.next_start_ms is None


def test_recording_does_not_skip_an_oversized_tick():
    row = {"time": 1, "ports": {"alarm": "x" * PAGE_BYTES, "sensor": 3}}
    chunks = [zlib.compress(json.dumps([row]).encode())]
    with pytest.raises(ValidationError, match="fewer ports"):
        recording_page("a", chunks, GraphRecordingQuery())
    page = recording_page("a", chunks, GraphRecordingQuery(ports=["sensor"]))
    assert page.ticks[0].ports == {"sensor": 3}


async def test_replay_refuses_to_change_the_frozen_host_input():
    inputs = parse_inline_readings_csv("time,x\n0,1.5\n1000,\n", [("x", 1)], 2)
    csv, times = inputs.csv(1000)
    snapshot = freeze_inputs(inputs, csv, None, None, 2, 1000)
    assert await thaw_inputs(AsyncMock(), snapshot) == (inputs, csv, times)
    snapshot.max_stale_ms = None
    with pytest.raises(ConflictError, match="original inputs"):
        await thaw_inputs(AsyncMock(), snapshot)


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ({"pump": "r1"}, {"pump": "r2"}, ["model_revisions"]),
        ({"pump": "r1"}, {"pump": None}, ["unknown_model_revision"]),
        ({"pump": "r1"}, {}, []),
    ],
)
def test_comparison_checks_shared_models(a, b, expected):
    from off_key_domain.services.components.graph_runs import model_differences

    assert model_differences(a, b) == expected
