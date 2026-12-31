"""A blind reviewer can independently inspect one comparison and respond once."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from off_key_api_gateway.api.mcp_server import add_mcp
from off_key_api_gateway.providers import get_component_library
from off_key_core.db.models import MonitorReview
from off_key_core.schemas.alarm_review import AlarmPolicy
from off_key_core.schemas.components import GraphRecordingPage
from off_key_domain.services.alarm_review import AlarmReviewer
from off_key_domain.services.components import graph_runs
from off_key_domain.services.components.library import ComponentLibrary

from tests.support.gateway import (
    BY_KEY,
    BY_MEMBER,
    Callers,
    agent,
    gateway_app,
    member,
    returning,
)
from tests.support.http import asgi_client

BRIEF = {
    "review_id": "run-off",
    "objective": "Detect loss of flow at constant speed.",
    "constraints": ["Allow startup."],
}
REVIEWS = "/v1/components/monitor-reviews"
URL = f"{REVIEWS}/run-off"
THEN = "2026-03-01T00:00:00Z"
NOTE = {"action": "request_data", "note": "Check startup.", "expected_revision": 1}


@pytest.fixture
def review():
    alarms = AlarmReviewer(AlarmPolicy(max_gap_ms=1500))
    for i in range(2):
        alarms.add(
            time=i * 1000, sequence=i + 1, scorable=True, fired=bool(i), muted=bool(i)
        )
    run = dict(
        graph_digest="sha256:graph",
        runtime_revision="1",
        passed=True,
        truncated=False,
        evaluated_seconds=1,
        episodes=1,
        episodes_per_day=86400,
    )
    return MonitorReview(
        id=BRIEF["review_id"],
        selected_run_id="a",
        baseline_run_id="b",
        shadow_monitor_id="shadow",
        evidence={
            "objective": "private objective",
            "constraints": ["private constraint"],
            "protocol": "private conclusion",
            "version_digest": "sha256:" + "1" * 64,
            "dataset_id": None,
            "inputs_digest": "sha256:data",
            "bindings": {"flow": ["sensor"]},
            "max_stale_ms": 0,
            "fuel": 1000,
            "selected": run | {"run_id": "a"},
            "baseline": run | {"run_id": "b"},
            "shadow_start": THEN,
            "shadow_end": "2026-03-01T00:00:01Z",
            "shadow": alarms.result().model_dump(mode="json")
            | {
                "monitor_id": "shadow",
                "shadow": True,
                "running_since": THEN,
                "complete": True,
            },
            "cases": [
                {
                    "source": "selected",
                    "time_ms": 1000,
                    "ports": ["flow", "rule.fired"],
                    "finding": "private interpretation",
                    "stance": "for",
                    "values": {
                        "flow": 42,
                        "rule.fired": {"reason": "private text", "strength": 1},
                    },
                    "observation": None,
                }
            ],
        },
        recommendations=[
            {
                "action": "request_approval",
                "note": "private verdict",
                "author": {"id": 4, "name": "private author", "kind": "member"},
                "created_at": THEN,
            }
        ],
        decision=None,
    )


@pytest.fixture
def gateway(monkeypatch, review):
    key = agent()
    key.blind_review = BRIEF
    Callers(monkeypatch, agent=key, member=member("admin"))
    session = AsyncMock()
    session.expunge = MagicMock()
    session.get.return_value = review
    library = ComponentLibrary(session, sandbox=MagicMock())
    library.require_graph_run = AsyncMock(
        return_value=(None, SimpleNamespace(id="same", dataset_id=None))
    )
    page = GraphRecordingPage.model_validate(
        {
            "run_id": "a",
            "ticks": [{"time": 1000, "ports": review.evidence["cases"][0]["values"]}],
            "next_start_ms": None,
        }
    )
    monkeypatch.setattr(graph_runs, "read_recording", AsyncMock(return_value=page))
    return gateway_app(
        session=session, overrides={get_component_library: returning(library)}
    )


async def test_http_shows_operator_brief_and_primary_evidence_only(gateway, review):
    async with asgi_client(gateway) as client:
        response = await client.get(URL, headers=BY_KEY)
        assert response.status_code == 200
        assert "private" not in response.text
        view = response.json()
        assert view["objective"] == BRIEF["objective"]
        assert view["constraints"] == BRIEF["constraints"]
        assert not {"recommendations", "decision", "protocol"} & view.keys()
        assert view["revision"] == 1
        for field in (
            "version_digest",
            "inputs_digest",
            "bindings",
            "max_stale_ms",
            "fuel",
            "selected",
            "baseline",
            "shadow",
        ):
            assert view[field] == review.evidence[field]
        [case] = view["cases"]
        assert case["values"]["flow"] == 42
        assert case["values"]["rule.fired"]["strength"] == 1
        assert not {"finding", "stance"} & case.keys()
        recording = await client.get(
            "/v1/components/graph-runs/a/recording", headers=BY_KEY
        )
        assert recording.status_code == 200 and "private" not in recording.text
        full = (await client.get(URL, headers=BY_MEMBER)).json()
        assert full["cases"][0]["finding"] == "private interpretation"
        assert full["cases"][0]["values"]["rule.fired"]["reason"] == "private text"
        assert full["recommendations"][0]["note"] == "private verdict"


async def test_scope_is_enforced_even_on_direct_http_calls(gateway):
    async with asgi_client(gateway) as client:
        for method, path in (
            ("GET", f"{REVIEWS}/another"),
            ("POST", f"{REVIEWS}/another/recommendations"),
            ("POST", REVIEWS),
            ("GET", "/v1/monitors/shadow"),
            ("GET", "/v1/monitors/other/alarms"),
            ("GET", "/v1/components/graph-runs/other"),
            ("GET", "/v1/components/graph-runs/other/recording"),
            ("GET", "/v1/readings/other/measurements/buckets"),
            ("GET", "/v1/components"),
            ("GET", "/v1/conversations"),
            ("POST", "/v1/monitors/component-graph"),
            ("POST", f"{URL}/decision"),
        ):
            result = await client.request(method, path, headers=BY_KEY, json=NOTE)
            assert result.status_code == 403, path


async def test_another_blind_response_and_a_member_decision_never_unlock(
    gateway, review
):
    review.recommendations.append(
        review.recommendations[0]
        | {
            "author": {"id": 9, "name": "another", "kind": "agent"},
            "blind": True,
        }
    )
    review.decision = {
        "author": {"id": 1, "name": "operator", "kind": "member"},
        "expected_revision": 2,
        "version_digest": review.evidence["version_digest"],
        "outcome": "decline",
        "note": "private decision",
        "created_at": THEN,
    }
    async with asgi_client(gateway) as client:
        rejected = await client.post(
            f"{URL}/recommendations",
            headers=BY_KEY,
            json=NOTE | {"expected_revision": 3},
        )
        assert rejected.status_code == 409 and "private" not in rejected.text
        response = await client.get(URL, headers=BY_KEY)
        assert response.status_code == 200 and response.json()["revision"] == 3
        assert "private" not in response.text and "decision" not in response.json()


async def test_mcp_stays_blind_until_this_key_records_one_recommendation(
    gateway, review
):
    async with (
        add_mcp(gateway)(),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=gateway), headers=BY_KEY
        ) as http,
        Client(
            streamable_http_client("http://gateway/v1/mcp", http_client=http)
        ) as mcp,
    ):
        tools = (await mcp.list_tools()).tools
        assert {tool.name for tool in tools} == {
            "get_monitor_review",
            "get_graph_run",
            "get_graph_run_recording",
            "get_values",
            "get_monitor_alarms",
            "recommend_monitor_action",
        }
        assert (await mcp.call_tool("read_library", {})).is_error
        assert (await mcp.call_tool("get_graph_run", {"run_id": "elsewhere"})).is_error
        args = {"review_id": review.id}
        summary = await mcp.call_tool("get_monitor_review", args | {"summary": True})
        assert json.loads(summary.content[0].text) == {"id": review.id, "revision": 1}
        submit = "recommend_monitor_action"
        stale = await mcp.call_tool(submit, args | NOTE | {"expected_revision": 2})
        assert stale.is_error and "private" not in stale.content[0].text
        pre = await mcp.call_tool("get_monitor_review", args)
        assert not pre.is_error and "private" not in pre.content[0].text
        sent = await mcp.call_tool(submit, args | NOTE)
        assert not sent.is_error
        updated = json.loads(sent.content[0].text)
        assert updated["revision"] == 2
        assert updated["recommendations"][1]["blind"] is True
        assert updated["recommendations"][0]["note"] == "private verdict"
        full = await mcp.call_tool("get_monitor_review", args)
        assert json.loads(full.content[0].text) == updated
        second = await mcp.call_tool(submit, args | NOTE | {"expected_revision": 2})
        assert second.is_error and len(review.recommendations) == 2
