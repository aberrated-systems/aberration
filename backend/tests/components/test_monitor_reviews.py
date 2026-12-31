"""Public handoff from a proposal-only key to a second reviewer and an operator."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx2
import pytest_asyncio
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from off_key_api_gateway.api.mcp_server import add_mcp
from off_key_core.db.models import (
    DesignConversation,
    DojoDataset,
    DojoSeries,
    LibraryComponent,
    MonitoringEvidence,
    Telemetry,
)
from sqlalchemy import delete, update

from tests.support.component_library import PATH, shadow_monitor
from tests.support.component_library import graph as graph
from tests.support.component_library import graph_dataset as graph_dataset
from tests.support.component_library import library as library
from tests.support.http import asgi_client

REVIEWS = f"{PATH}/monitor-reviews"
START = datetime(2026, 2, 1, tzinfo=UTC)


@pytest_asyncio.fixture
async def handoff(library, graph_dataset, member_database):
    monitor = await shadow_monitor(library, member_database)
    bindings = [
        {
            "slot_id": rid,
            "reading_id": rid,
            "input_key": key,
            "entity_id": "pump",
            "accepted_topic": f"site/{rid}",
        }
        for rid, key in [("a", "flow"), ("b", "speed")]
    ]
    monitor["configuration"] = {
        "component_graph": {
            "graph": graph_dataset["graph"],
            "bindings": bindings,
            "input_lanes": {"x": ["flow", "speed"]},
            "max_stale_ms": 1000,
        }
    }
    async with library.sessions.begin() as session:
        await session.execute(update(LibraryComponent).values(stage="tested"))
        await session.execute(update(DojoDataset).values(origin="history"))
        await session.execute(update(DojoSeries).values(reading_id=DojoSeries.id))
        session.add(
            DesignConversation(
                id="chat", title="Pump", member_id=2, agent_id=10, state="idle"
            )
        )
        for i in range(3):
            session.add(
                MonitoringEvidence(
                    service_id="shadow",
                    timestamp=START + timedelta(seconds=i),
                    sequence_number=i + 1,
                    reading_ids=["a", "b"],
                    input_timestamps={},
                    strategy="component_graph",
                    scorable=True,
                    alarm=False,
                    muted=i == 1,
                    anomaly_score=2 if i == 1 else 0,
                    threshold=1,
                )
            )
    body = graph_dataset | {"max_stale_ms": 1000, "alarm_policy": {"max_gap_ms": 1500}}
    by = library.headers["key"]
    async with asgi_client(library.app) as client:
        response = await client.post(f"{PATH}/replay-graph", json=body, headers=by)
        assert response.status_code == 200, response.text
        chosen = response.json()
        original = body["graph"]
        baseline = original | {
            "nodes": [original["nodes"][0] | {"settings": {"threshold": 42}}]
        }
        repeated = await client.post(
            f"{PATH}/graph-runs/{chosen['run_id']}/replay",
            json={"graph": baseline},
            headers=by,
        )
        assert repeated.status_code == 200, repeated.text
    request = {
        "objective": "Detect a loss of flow at constant speed.",
        "constraints": ["Allow normal startup."],
        "protocol": "Compare a fixed threshold and check startup in shadow.",
        "selected_run_id": chosen["run_id"],
        "baseline_run_id": repeated.json()["run_id"],
        "shadow_monitor_id": "shadow",
        "shadow_start": START.isoformat(),
        "shadow_end": (START + timedelta(seconds=2)).isoformat(),
        "cases": [
            {
                "source": "selected",
                "stance": "for",
                "time_ms": chosen["fired"][0]["time"],
                "ports": ["rule.fired"],
                "finding": "The rule caught the restriction.",
            },
            {
                "source": "baseline",
                "stance": "for",
                "time_ms": chosen["fired"][0]["time"],
                "ports": ["x"],
                "finding": "Same measurements in the baseline.",
            },
            {
                "source": "shadow",
                "stance": "against",
                "time_ms": int(START.timestamp() * 1000) + 1000,
                "finding": "The startup event needs investigation.",
            },
        ],
        "recommendation": {
            "action": "request_data",
            "note": "Collect another startup.",
        },
    }
    return request, monitor


async def test_another_key_reopens_a_review_after_chat_and_evidence_expire(
    library, handoff
):
    request, monitor = handoff
    app, by = library.app, library.headers
    async with asgi_client(app) as client:
        response = await client.post(REVIEWS, json=request, headers=by["key"])
        assert response.status_code == 201, response.text
        review = response.json()
        url = f"{REVIEWS}/{review['id']}"
        assert review["revision"] == 1 and review["decision"] is None
        assert review["decision_member_permissions"] == ["manage_monitors", "use_dojo"]
        assert review["shadow"]["policy"]["max_gap_ms"] == 1500
        assert review["shadow"]["evaluated_seconds"] == 2
        assert review["shadow"]["muted_ticks"] == 1
        assert review["bindings"] == {"x": ["a", "b"]}
        assert review["cases"][0]["values"]["rule.fired"]["reason"] == "high"
        assert review["cases"][1]["values"]["x"] == [4.0, 4.0]
        assert review["cases"][2]["observation"]["muted"]
        assert review["selected"]["run_id"] == request["selected_run_id"]
        assert review["baseline"]["run_id"] == request["baseline_run_id"]
        assert review["recommendations"][0]["author"]["kind"] == "agent"
        assert (
            await client.delete("/v1/conversations/chat", headers=by["admin"])
        ).status_code == 204
    async with library.sessions.begin() as session:
        await session.execute(delete(MonitoringEvidence))
    monitor.clear()
    async with (
        add_mcp(app)(),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), headers=by["other key"]
        ) as http,
        Client(
            streamable_http_client("http://gateway/v1/mcp", http_client=http)
        ) as mcp,
    ):

        async def call(tool, **params):
            result = await mcp.call_tool(tool, params)
            assert not result.is_error, result.content
            return json.loads(result.content[0].text)

        assert await call("get_monitor_review", review_id=review["id"]) == review
        for key in ("selected", "baseline"):
            reopened = await call("get_graph_run", run_id=review[key]["run_id"])
            assert reopened["inputs_digest"] == review["inputs_digest"]
        updated = await call(
            "recommend_monitor_action",
            review_id=review["id"],
            expected_revision=1,
            action="propose_revision",
            note="Gate the rule on steady speed.",
        )
        assert updated["revision"] == 2
        assert updated["recommendations"][1]["author"]["name"] == "Other"
        ready = await call(
            "recommend_monitor_action",
            review_id=review["id"],
            expected_revision=2,
            action="request_approval",
            note="Operator confirmed the startup was a fault.",
        )
    decision = {
        "expected_revision": 3,
        "version_digest": review["version_digest"],
        "outcome": "approve",
        "note": "Verified on the pump log.",
    }
    async with asgi_client(app) as client:
        for actor, change, status in (
            ("other key", {}, 403),
            ("member", {}, 403),
            ("admin", {"expected_revision": 2}, 409),
            ("admin", {"version_digest": "sha256:" + "0" * 64}, 409),
            ("admin", {}, 200),
            ("admin", {}, 409),
        ):
            response = await client.post(
                f"{url}/decision", json=decision | change, headers=by[actor]
            )
            assert response.status_code == status, response.text
        closed = (await client.get(url, headers=by["other key"])).json()
        assert closed["decision"]["outcome"] == "approve"
        assert closed["decision"]["version_digest"] == review["version_digest"]
        assert closed["decision"]["author"]["kind"] == "member"
        assert closed["shadow"] == ready["shadow"] == review["shadow"]
        assert closed["recommendations"] == ready["recommendations"]
        late = await client.post(
            f"{url}/recommendations",
            headers=by["key"],
            json={
                "expected_revision": closed["revision"],
                "action": "request_data",
                "note": "More.",
            },
        )
        assert late.status_code == 409


async def test_blind_reviewer_reopens_the_pinned_comparison_and_responds_once(
    library, handoff
):
    request, _ = handoff
    by = library.headers
    async with asgi_client(library.app) as client:
        created = await client.post(REVIEWS, json=request, headers=by["key"])
        review = created.json()
        url = f"{REVIEWS}/{review['id']}"
        brief = {
            "review_id": review["id"],
            "objective": "Detect reduced flow.",
            "constraints": ["Respond within six seconds."],
        }
        body = {"name": "Independent", "blind_review": brief}
        refused = await client.post(
            "/v1/agents", json=body | {"starts": "live"}, headers=by["admin"]
        )
        assert refused.status_code == 422
        response = await client.post("/v1/agents", json=body, headers=by["admin"])
        assert response.status_code == 201, response.text
        key = response.json()
        blind = {"Authorization": f"Bearer {key['key']}"}
        me = await client.get("/v1/agents/me", headers=blind)
        assert me.json()["blind_review"] == brief
        grant = await client.patch(
            f"/v1/agents/{key['id']}", json={"starts": "shadow"}, headers=by["admin"]
        )
        assert grant.status_code == 422
        for side in ("selected", "baseline"):
            path = f"{PATH}/graph-runs/{review[side]['run_id']}"
            full = (await client.get(path, headers=by["key"])).json()
            opened = (await client.get(path, headers=blind)).json()
            assert opened["inputs_digest"] == review["inputs_digest"]
            assert opened["result"]["coverage"] == full["result"]["coverage"]
            assert "title" not in opened["graph"]
            assert opened["result"]["manifest"]["graph"] == opened["graph"]
            assert opened["graph"]["nodes"] == full["graph"]["nodes"]
            assert opened["bindings"] == full["bindings"]
        view = (await client.get(url, headers=blind)).json()
        assert view["objective"] == brief["objective"]
        assert view["cases"][2]["observation"] == review["cases"][2]["observation"]
        assert "recommendations" not in view
        note = {
            "expected_revision": 1,
            "action": "request_data",
            "note": "More samples.",
        }
        replies = await asyncio.gather(
            *(
                client.post(f"{url}/recommendations", headers=blind, json=note)
                for _ in range(2)
            )
        )
        assert sorted(reply.status_code for reply in replies) == [200, 409]
        again = await client.post(
            f"{url}/recommendations",
            headers=blind,
            json=note | {"expected_revision": 2},
        )
        assert again.status_code == 409
        reopened = (await client.get(url, headers=blind)).json()
        assert reopened == (await client.get(url, headers=by["admin"])).json()
        assert [r["blind"] for r in reopened["recommendations"]] == [False, True]


async def test_review_only_accepts_matched_runs_shadow_and_real_cases(
    library, handoff, graph_dataset
):
    request, monitor = handoff
    config = monitor["configuration"]["component_graph"]
    by = library.headers["key"]
    async with asgi_client(library.app) as client:

        async def reject(**changes):
            response = await client.post(REVIEWS, json=request | changes, headers=by)
            assert response.status_code == 422, response.text
            return response.text

        separate = await client.post(
            f"{PATH}/replay-graph",
            headers=by,
            json=graph_dataset
            | {"max_stale_ms": 1000, "alarm_policy": {"max_gap_ms": 1500}},
        )
        assert "frozen inputs" in await reject(
            baseline_run_id=separate.json()["run_id"]
        )
        await reject(baseline_run_id=request["selected_run_id"])
        await reject(shadow_end=request["shadow_start"])
        monitor["shadow"] = False
        assert "shadow monitor" in await reject()
        monitor["shadow"] = True
        for changes in (
            {"fuel": 20_000_000},
            {"max_stale_ms": None},
            {"input_lanes": {"x": ["speed", "flow"]}},
            {"graph": config["graph"] | {"nodes": []}},
            {"held_seconds": {"flow": 1.0}},
        ):
            monitor["configuration"]["component_graph"] = config | changes
            assert "selected run" in await reject()
        monitor["configuration"]["component_graph"] = config
        replay, _, shadow = request["cases"]
        for case in (
            replay | {"time_ms": replay["time_ms"] + 1},
            replay | {"ports": ["missing"]},
            replay | {"ports": None},
            replay | {"values": {"x": [0.0, 0.0]}},
            shadow | {"time_ms": shadow["time_ms"] + 1},
            shadow | {"ports": ["x"]},
            shadow | {"observation": {"muted": False}},
        ):
            await reject(cases=[case])
        async with library.sessions.begin() as session:
            await session.execute(update(DojoSeries).values(reading_id=None))
        assert "recorded reading" in await reject()


async def test_review_rechecks_drafts_dojo_visibility_and_dataset_erasure(
    library, handoff
):
    request, _ = handoff
    by = library.headers
    async with asgi_client(library.app) as client:
        response = await client.post(REVIEWS, json=request, headers=by["key"])
        url = f"{REVIEWS}/{response.json()['id']}"
        assert (await client.get(url, headers=by["member"])).status_code == 403
        async with library.sessions.begin() as session:
            await session.execute(update(LibraryComponent).values(stage="draft"))
        hidden = await client.get(url, headers=by["other key"])
        assert hidden.status_code == 404
        assert hidden.json()["detail"] == "Monitor review not found."
        assert (await client.get(url, headers=by["key"])).status_code == 200
        async with library.sessions.begin() as session:
            await session.execute(
                update(DojoDataset).values(source={"labels_hidden": True})
            )
        assert (await client.get(url, headers=by["key"])).status_code == 403
        attempt = await client.post(
            f"{url}/recommendations",
            headers=by["key"],
            json=request["recommendation"] | {"expected_revision": 1},
        )
        assert attempt.status_code == 403
        assert (await client.get(url, headers=by["admin"])).json()["revision"] == 1
        refused = await client.delete("/v1/dojo/datasets/d", headers=by["key"])
        assert refused.status_code == 403 and "monitor reviews" in refused.text
        deleted = await client.delete("/v1/dojo/datasets/d", headers=by["admin"])
        assert deleted.status_code == 204, deleted.text
        assert (await client.get(url, headers=by["admin"])).status_code == 404


async def test_empty_shadow_can_prompt_more_work_but_cannot_be_approved(
    library, handoff
):
    request, _ = handoff
    app, by = library.app, library.headers
    request.update(
        shadow_start=(START - timedelta(days=1)).isoformat(),
        shadow_end=(START - timedelta(seconds=1)).isoformat(),
        cases=request["cases"][:1],
    )
    async with (
        add_mcp(app)(),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), headers=by["key"]
        ) as http,
        Client(
            streamable_http_client("http://gateway/v1/mcp", http_client=http)
        ) as mcp,
    ):
        result = await mcp.call_tool("create_monitor_review", request)
        assert not result.is_error, result.content
        review = json.loads(result.content[0].text)
    assert review["shadow"]["evaluated_seconds"] == 0
    url = f"{REVIEWS}/{review['id']}"
    decision = {
        "expected_revision": 1,
        "version_digest": review["version_digest"],
        "note": "The monitor has no evidence.",
        "outcome": "approve",
    }
    async with asgi_client(app) as client:
        response = await client.post(
            f"{url}/recommendations",
            headers=by["key"],
            json={
                "expected_revision": 1,
                "action": "request_approval",
                "note": "Ready.",
            },
        )
        assert response.status_code == 422 and "scored time" in response.text
        response = await client.post(
            f"{url}/decision", headers=by["admin"], json=decision
        )
        assert response.status_code == 409
        response = await client.post(
            f"{url}/decision",
            headers=by["admin"],
            json=decision | {"outcome": "decline"},
        )
        assert response.json()["decision"]["outcome"] == "decline"


async def test_one_writer_per_revision_and_no_self_approval(library, handoff):
    request, _ = handoff
    by = library.headers
    async with asgi_client(library.app) as client:
        response = await client.post(REVIEWS, json=request, headers=by["key"])
        review = response.json()
        url = f"{REVIEWS}/{review['id']}"
        proposals = await asyncio.gather(
            *(
                client.post(
                    f"{url}/recommendations",
                    headers=by[key],
                    json=request["recommendation"]
                    | {"expected_revision": 1, "note": key},
                )
                for key in ("key", "other key")
            )
        )
        assert sorted(r.status_code for r in proposals) == [200, 409]
        response = await client.post(
            f"{url}/recommendations",
            headers=by["admin"],
            json={
                "expected_revision": 2,
                "action": "request_approval",
                "note": "Ready.",
            },
        )
        assert response.json()["revision"] == 3
        response = await client.post(
            f"{url}/decision",
            headers=by["admin"],
            json={
                "expected_revision": 3,
                "version_digest": review["version_digest"],
                "outcome": "approve",
                "note": "My design.",
            },
        )
        assert response.status_code == 422 and "another member" in response.text


async def test_history_needs_no_dojo_grant_and_inline_values_cannot_claim_readings(
    library, handoff, graph_dataset
):
    request, _ = handoff
    by = library.headers
    now = datetime.now(UTC)
    async with library.sessions.begin() as session:
        session.add_all(
            Telemetry(reading_id=rid, timestamp=now - timedelta(seconds=i), value=i)
            for rid in ("a", "b")
            for i in (1, 2, 3)
        )
    body = graph_dataset | {"dataset_id": None, "max_stale_ms": 1000}
    baseline = body["graph"] | {
        "nodes": [body["graph"]["nodes"][0] | {"settings": {"threshold": 42}}]
    }
    async with asgi_client(library.app) as client:

        async def review(**source):
            selected = await client.post(
                f"{PATH}/replay-graph", json=body | source, headers=by["key"]
            )
            run_id = selected.json()["run_id"]
            other = await client.post(
                f"{PATH}/graph-runs/{run_id}/replay",
                json={"graph": baseline},
                headers=by["key"],
            )
            return await client.post(
                REVIEWS,
                headers=by["key"],
                json=request
                | {
                    "selected_run_id": run_id,
                    "baseline_run_id": other.json()["run_id"],
                    "cases": request["cases"][2:],
                    "recommendation": {
                        "action": "request_approval",
                        "note": "Check the startup.",
                    },
                },
            )

        unverified = await review(
            readings_csv="time,x[0],x[1]\n1000,3,3\n2000,2,2\n3000,1,1"
        )
        assert unverified.status_code == 422 and "known IDs" in unverified.text
        response = await review()
        assert response.status_code == 201, response.text
        saved = response.json()
        assert saved["decision_member_permissions"] == ["manage_monitors"]
        decided = await client.post(
            f"{REVIEWS}/{saved['id']}/decision",
            headers=by["member"],
            json={
                "expected_revision": 1,
                "version_digest": saved["version_digest"],
                "outcome": "decline",
                "note": "Check a longer window first.",
            },
        )
        assert decided.status_code == 200, decided.text


async def test_capture_shadow_closes_stream_on_early_validation_error():
    from types import SimpleNamespace

    import pytest
    from off_key_core.schemas.monitor_reviews import MonitorReviewCreate
    from off_key_core.schemas.pipelines import MonitorDetail
    from off_key_domain.errors import ValidationError
    from off_key_domain.services.components.monitor_reviews import _capture_shadow

    closed = False

    async def stream(**_kwargs):
        nonlocal closed
        try:
            yield {
                "newest_rank": 1,
                "strategy": "component_graph",
                "alarm": True,
                "muted": False,
                "timestamp": START,
                "sequence_number": 1,
                "scorable": True,
                "anomaly_score": 1.0,
                "threshold": 1.0,
                "detector_results": [],
            }
        finally:
            closed = True

    data = SimpleNamespace(alarm_observations=stream)
    monitor = MonitorDetail.model_validate(
        {
            "id": "m-1",
            "name": "shadow",
            "status": True,
            "shadow": True,
            "stream_ids": ["r-1"],
            "configuration": {},
        }
    )
    request = MonitorReviewCreate(
        selected_run_id="run-a",
        baseline_run_id="run-b",
        shadow_monitor_id="m-1",
        shadow_start=START,
        shadow_end=START + timedelta(seconds=10),
        objective="Check shadow",
        constraints=["Keep false alarms low"],
        protocol="Check 10 seconds",
        cases=[],
        recommendation={"action": "request_data", "note": "Need more time"},
    )
    run = SimpleNamespace(result={"alarms": {"policy": {}}})

    with pytest.raises(ValidationError, match="outside shadow mode"):
        await _capture_shadow(data, monitor, request, run)
    assert closed
