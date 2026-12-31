"""The component library through the API's routes against real PostgreSQL.

The sandbox is a stand-in that builds any source and replays what it is told,
so these tests check the library: content addresses, versions, who sees a
draft, replays as evidence and the promotion policy. test_sandbox builds for
real.
"""

import json
from datetime import UTC, datetime, timedelta

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from off_key_api_gateway.api.assistant import as_hosted_agent
from off_key_api_gateway.api.mcp_server import add_mcp
from off_key_core.config.components import ComponentSettings
from off_key_core.db.dojo import DojoDataset, DojoLabel, DojoPoint
from off_key_core.db.models import (
    DesignConversation,
    DesignMessage,
    GraphRun,
    GraphRunChunk,
    GraphRunSnapshot,
    HostedAgent,
    LibraryComponent,
    MonitoringEvidence,
    Telemetry,
)
from off_key_domain.services.components.library import content_id
from sqlalchemy import func, select, update

from tests.support.component_library import CARD, PATH, SOURCE, shadow_monitor, write
from tests.support.component_library import graph as graph
from tests.support.component_library import graph_dataset as graph_dataset
from tests.support.component_library import library as library
from tests.support.http import asgi_client


async def test_a_draft_is_content_addressed_and_never_edited(library):
    by = library.headers
    async with asgi_client(library.app) as client:
        first = await write(client, by["key"])
        assert first.status_code == 201
        body = first.json()
        assert body["id"] == content_id("slow-drift", SOURCE)
        assert (body["version"], body["stage"], body["build_state"]) == (
            1,
            "draft",
            "unbuilt",
        )
        assert (body["written_by"], body["author_name"]) == ("agent", "Claude Code")

        again = await write(client, by["key"])
        assert again.status_code == 200 and again.json()["id"] == body["id"]

        changed = SOURCE.replace("v1", "v2")
        taken = await write(client, by["key"], changed)
        assert taken.status_code == 409
        assert body["id"] in taken.json()["detail"]

        second = await write(client, by["key"], changed, parent_id=body["id"])
        assert second.status_code == 201
        assert (
            second.json()["version"] == 2 and second.json()["parent_id"] == body["id"]
        )
        assert "-// v1\n+// v2" in second.json()["diff"]
        assert [item["version"] for item in second.json()["versions"]] == [1, 2]

        stale = await write(
            client, by["key"], SOURCE.replace("v1", "v3"), parent_id=body["id"]
        )
        assert stale.status_code == 409

        refused = await write(
            client, by["key"], SOURCE + 'const X: &str = include_str!("/etc/passwd");'
        )
        assert refused.status_code == 422
        assert "include_str" in refused.json()["detail"]


async def test_another_key_sees_no_draft_but_members_see_all(library):
    by = library.headers
    async with asgi_client(library.app) as client:
        draft = (await write(client, by["key"])).json()
        hidden = await client.get(f"{PATH}/{draft['id']}", headers=by["other key"])
        assert hidden.status_code == 404
        assert (await client.get(PATH, headers=by["other key"])).json() == []
        seen = await client.get(f"{PATH}/{draft['id']}", headers=by["member"])
        assert seen.status_code == 200 and seen.json()["source"] == SOURCE
        assert [
            item["id"] for item in (await client.get(PATH, headers=by["member"])).json()
        ] == [draft["id"]]


async def test_another_key_can_neither_follow_nor_read_a_draft_through_its_name(
    library,
):
    by = library.headers
    async with asgi_client(library.app) as client:
        draft = (await write(client, by["key"])).json()
        taken = await write(client, by["other key"], SOURCE.replace("v1", "v2"))
        assert taken.status_code == 409 and draft["id"] not in taken.json()["detail"]
        follow = await write(
            client, by["other key"], SOURCE.replace("v1", "v2"), parent_id=draft["id"]
        )
        assert follow.status_code == 409
        same = await write(client, by["other key"])
        assert same.status_code == 409


async def test_a_build_keeps_the_card_and_a_failed_one_its_log(library):
    by = library.headers
    async with asgi_client(library.app) as client:
        draft = (await write(client, by["key"])).json()
        built = await client.post(f"{PATH}/{draft['id']}/build", headers=by["key"])
        assert built.status_code == 200
        assert built.json()["build_state"] == "built"
        assert built.json()["card"]["title"] == "Slow drift"
        assert built.json()["wasm_digest"].startswith("sha256:")
        read = (await client.get(f"{PATH}/{draft['id']}", headers=by["key"])).json()
        assert (read["title"], read["role"]) == ("Slow drift", "rule")

        broken = (
            await write(client, by["key"], SOURCE + "// broken", name="broken-one")
        ).json()
        failed = await client.post(f"{PATH}/{broken['id']}/build", headers=by["key"])
        assert failed.json()["build_state"] == "failed"
        assert "expected item" in failed.json()["build_log"]
        replay = await client.post(
            f"{PATH}/{broken['id']}/replays",
            json={"reading_id": "oven/temperature"},
            headers=by["key"],
        )
        assert replay.status_code == 422 and "does not build" in replay.json()["detail"]


async def test_a_passing_replay_makes_the_draft_tested_and_is_recorded(library):
    by = library.headers
    async with asgi_client(library.app) as client:
        draft = (await write(client, by["key"])).json()
        replay = await client.post(
            f"{PATH}/{draft['id']}/replays",
            json={"reading_id": "oven/temperature", "days": 1, "settings": {"size": 5}},
            headers=by["key"],
        )
        assert replay.status_code == 201, replay.text
        body = replay.json()
        assert (body["ticks"], body["passed"], body["failure"]) == (100, True, None)
        assert body["bindings"] == {"x": "oven/temperature"}
        assert library.sandbox.replays == [{"rows": 100, "settings": {"size": 5}}]
        summary = body["summary"]
        assert summary["fired_count"] == 49
        assert summary["fired"][0]["reason"] == "level crept up"
        assert (
            summary["fuel"]["max"] == 1099 and summary["fuel"]["budget"] == 10_000_000
        )
        assert summary["inputs"]["x"][0][1] == 30.0
        assert "level" in summary["outputs"] and "fired" not in summary["outputs"]

        read = (await client.get(f"{PATH}/{draft['id']}", headers=by["member"])).json()
        assert read["stage"] == "tested"
        assert read["replays"][0]["id"] == body["id"]
        [promotion] = read["promotions"]
        assert promotion | {"created_at": None, "decided_at": None, "id": None} == {
            "id": None,
            "component_id": draft["id"],
            "from_stage": "draft",
            "to_stage": "tested",
            "target": None,
            "level": "replay",
            "state": "approved",
            "requested_by": "Claude Code",
            "decided_by": "replay",
            "replay_id": body["id"],
            "note": "Ran all 100 ticks without a failure.",
            "created_at": None,
            "decided_at": None,
        }
        again = await client.get(
            f"{PATH}/{draft['id']}/replays/{body['id']}", headers=by["member"]
        )
        assert again.json() == body


async def test_a_failed_replay_keeps_the_draft_and_says_where(library):
    by = library.headers
    library.sandbox.fail_at = 7
    async with asgi_client(library.app) as client:
        draft = (await write(client, by["key"])).json()
        replay = (
            await client.post(
                f"{PATH}/{draft['id']}/replays",
                json={"reading_id": "oven/temperature"},
                headers=by["key"],
            )
        ).json()
        assert (replay["ticks"], replay["passed"]) == (7, False)
        assert replay["failure"]["tick"] == 7
        assert replay["failure"]["reason"].endswith("<script>alert(1)</script>")
        read = (await client.get(f"{PATH}/{draft['id']}", headers=by["key"])).json()
        assert read["stage"] == "draft" and read["promotions"] == []
        review = await client.post(
            f"{PATH}/{draft['id']}/reviews",
            json={"target": "shadow"},
            headers=by["key"],
        )
        assert (
            review.status_code == 422 and "Replay it first" in review.json()["detail"]
        )


async def test_a_replay_needs_recorded_values_of_each_input(library):
    by = library.headers
    async with asgi_client(library.app) as client:
        draft = (await write(client, by["key"])).json()
        none = await client.post(
            f"{PATH}/{draft['id']}/replays",
            json={"reading_id": "pump/unknown"},
            headers=by["key"],
        )
        assert (
            none.status_code == 422 and "no recorded numbers" in none.json()["detail"]
        )
        wrong = await client.post(
            f"{PATH}/{draft['id']}/replays",
            json={"bindings": {"y": "oven/temperature"}},
            headers=by["key"],
        )
        assert (
            wrong.status_code == 422
            and "exactly the inputs x" in wrong.json()["detail"]
        )


async def passing_version(client, by, name="slow-drift"):
    draft = (await write(client, by["key"], name=name)).json()
    await client.post(
        f"{PATH}/{draft['id']}/replays",
        json={"reading_id": "oven/temperature"},
        headers=by["key"],
    )
    return draft["id"]


async def test_by_default_a_member_decides_each_review(library):
    by = library.headers
    async with asgi_client(library.app) as client:
        component = await passing_version(client, by)
        asked = await client.post(
            f"{PATH}/{component}/reviews",
            json={"target": "live", "note": "Caught the drift."},
            headers=by["key"],
        )
        assert asked.status_code == 201
        assert asked.json() | {"created_at": None, "id": None} == {
            "id": None,
            "component_id": component,
            "from_stage": "tested",
            "to_stage": "reviewed",
            "target": "live",
            "level": "ask",
            "state": "waiting",
            "requested_by": "Claude Code",
            "decided_by": None,
            "replay_id": asked.json()["replay_id"],
            "note": "Caught the drift.",
            "created_at": None,
            "decided_at": None,
        }
        assert asked.json()["replay_id"] is not None
        twice = await client.post(
            f"{PATH}/{component}/reviews", json={"target": "live"}, headers=by["key"]
        )
        assert twice.json()["id"] == asked.json()["id"]

        decision = f"{PATH}/{component}/reviews/{asked.json()['id']}"
        refused = await client.post(
            decision, json={"decision": "approve"}, headers=by["key"]
        )
        assert refused.status_code == 403
        approved = await client.post(
            decision,
            json={"decision": "approve", "note": "Looks right."},
            headers=by["member"],
        )
        assert approved.json()["state"] == "approved"
        assert approved.json()["decided_by"] == "m1@example.test"
        assert approved.json()["note"] == "Caught the drift.\n\nLooks right."
        assert approved.json()["target"] == "live"
        assert "stub" not in approved.json()
        again = await client.post(
            decision, json={"decision": "decline"}, headers=by["member"]
        )
        assert again.status_code == 409
        read = (await client.get(f"{PATH}/{component}", headers=by["member"])).json()
        assert read["stage"] == "reviewed" and read["reviewed_for"] == ["live"]
        assert [(item["to_stage"], item["state"]) for item in read["promotions"]] == [
            ("tested", "approved"),
            ("reviewed", "approved"),
        ]


async def test_the_policy_is_set_per_target_role_and_agent_key(library):
    by = library.headers
    async with asgi_client(library.app) as client:
        rules = {
            "rules": [
                {"target": "shadow", "level": "reviewer"},
                {
                    "target": "shadow",
                    "role": "rule",
                    "agent_id": 10,
                    "level": "automatic",
                },
                {"target": "live", "role": "transform", "level": "automatic"},
            ]
        }
        refused = await client.put(
            "/v1/component-policy", json=rules, headers=by["member"]
        )
        assert refused.status_code == 403
        assert (
            await client.put("/v1/component-policy", json=rules, headers=by["key"])
        ).status_code == 403
        saved = await client.put(
            "/v1/component-policy", json=rules, headers=by["admin"]
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["default"] == "ask" and len(saved.json()["rules"]) == 3
        read = await client.get("/v1/component-policy", headers=by["key"])
        assert read.json() == saved.json()

        trusted = await passing_version(client, by)
        shadow = (
            await client.post(
                f"{PATH}/{trusted}/reviews",
                json={"target": "shadow"},
                headers=by["key"],
            )
        ).json()
        assert (shadow["level"], shadow["state"], shadow["decided_by"]) == (
            "automatic",
            "approved",
            "policy: automatic",
        )
        live = (
            await client.post(
                f"{PATH}/{trusted}/reviews", json={"target": "live"}, headers=by["key"]
            )
        ).json()
        assert (live["level"], live["state"]) == ("ask", "waiting")
        read = (await client.get(f"{PATH}/{trusted}", headers=by["key"])).json()
        assert read["stage"] == "reviewed"

    async with asgi_client(library.app) as client:
        fresh = await passing_version(client, by, name="other-drift")
    async with library.sessions() as session:
        row = await session.get(LibraryComponent, fresh)
        row.agent_id = 11
        await session.commit()
    async with asgi_client(library.app) as client:
        reviewer = (
            await client.post(
                f"{PATH}/{fresh}/reviews",
                json={"target": "shadow"},
                headers=by["member"],
            )
        ).json()
        assert (reviewer["level"], reviewer["state"]) == ("reviewer", "waiting")
        assert "A member must decide" in reviewer["note"]
        assert reviewer["decided_by"] is None

        duplicate = await client.put(
            "/v1/component-policy",
            json={
                "rules": [
                    {"target": "live", "level": "ask"},
                    {"target": "live", "level": "automatic"},
                ]
            },
            headers=by["admin"],
        )
        assert duplicate.status_code == 422
        unknown = await client.put(
            "/v1/component-policy",
            json={"rules": [{"target": "live", "agent_id": 99, "level": "automatic"}]},
            headers=by["admin"],
        )
        assert unknown.status_code == 422


async def test_a_draft_names_the_chat_it_came_from(library):
    by = library.headers
    async with library.sessions() as session:
        session.add(
            DesignConversation(
                id="chat-1", title="Oven", member_id=1, agent_id=10, state="idle"
            )
        )
        session.add(
            DesignConversation(
                id="chat-2", title="Other", member_id=2, agent_id=11, state="idle"
            )
        )
        await session.commit()
    async with asgi_client(library.app) as client:
        written = await write(client, by["key"], conversation_id="chat-1")
        assert written.json()["conversation_id"] == "chat-1"
        foreign = await write(
            client, by["key"], SOURCE + "// x", name="x-drift", conversation_id="chat-2"
        )
        assert foreign.status_code == 422


async def test_a_member_does_not_decide_their_own_request(library):
    by = library.headers
    async with asgi_client(library.app) as client:
        component = await passing_version(client, by)
        asked = await client.post(
            f"{PATH}/{component}/reviews",
            json={"target": "shadow"},
            headers=by["member"],
        )
        own = await client.post(
            f"{PATH}/{component}/reviews/{asked.json()['id']}",
            json={"decision": "approve"},
            headers=by["member"],
        )
        assert own.status_code == 422 and "another member" in own.json()["detail"]
        other = await client.post(
            f"{PATH}/{component}/reviews/{asked.json()['id']}",
            json={"decision": "approve"},
            headers=by["admin"],
        )
        assert other.json()["state"] == "approved"


async def test_a_reply_shows_only_versions_its_key_may_read(library):
    by = library.headers
    async with library.sessions() as session:
        session.add_all(
            [
                DesignConversation(
                    id="mine", title="Oven", member_id=1, agent_id=10, state="idle"
                ),
                DesignConversation(
                    id="theirs", title="Oven", member_id=1, agent_id=11, state="idle"
                ),
            ]
        )
        await session.commit()

    def post(conversation, *parts, who="key"):
        return client.post(
            f"/v1/conversations/{conversation}/messages",
            json={"parts": [{"type": "text", "text": "Here."}, *parts]},
            headers=by[who],
        )

    async with asgi_client(library.app) as client:
        draft = (await write(client, by["key"])).json()
        other = (await write(client, by["key"], SOURCE + "// b", name="b-drift")).json()
        replay = (
            await client.post(
                f"{PATH}/{draft['id']}/replays",
                json={
                    "reading_id": "oven/temperature",
                    "days": 1,
                    "settings": {"size": 5},
                },
                headers=by["key"],
            )
        ).json()
        card = {"type": "component", "component_id": other["id"]}
        shown = {
            "type": "replay",
            "component_id": draft["id"],
            "replay_id": replay["id"],
        }
        assert (await post("mine", card, shown)).status_code == 201
        assert (await post("theirs", card, who="other key")).status_code == 422
        mixed = shown | {"component_id": other["id"]}
        assert (await post("mine", mixed)).status_code == 422
        assert (await post("mine", card, who="member")).status_code == 422
        tested = {"type": "component", "component_id": draft["id"]}
        assert (await post("theirs", tested, who="other key")).status_code == 201


async def test_the_tick_limit_is_shared_by_every_input_before_loading(
    library, monkeypatch
):
    from off_key_core.config.components import get_component_settings

    monkeypatch.setenv("COMPONENT_REPLAY_TICKS", "40")
    get_component_settings.cache_clear()
    monkeypatch.setitem(
        CARD,
        "inputs",
        [
            {"name": port, "description": "", "type": "value", "shape": "per-feature"}
            for port in ("x", "y")
        ],
    )
    by = library.headers
    try:
        async with asgi_client(library.app) as client:
            draft = (await write(client, by["key"])).json()
            replay = await client.post(
                f"{PATH}/{draft['id']}/replays",
                json={
                    "bindings": {"x": "oven/temperature", "y": "oven/temperature"},
                    "days": 1,
                },
                headers=by["key"],
            )
    finally:
        get_component_settings.cache_clear()
    assert replay.status_code == 201, replay.text
    assert replay.json()["ticks"] == library.sandbox.replays[-1]["rows"] == 20


async def test_template_validates_and_replays_unchanged_over_mcp(
    library, graph_dataset
):
    transport = httpx2.ASGITransport(app=library.app)
    async with (
        add_mcp(library.app)(),
        httpx2.AsyncClient(transport=transport, headers=library.headers["key"]) as http,
        Client(
            streamable_http_client("http://gateway/v1/mcp", http_client=http)
        ) as mcp,
    ):

        async def call(name, arguments):
            result = await mcp.call_tool(name, arguments)
            assert not result.is_error, result.content
            return json.loads(result.content[0].text)

        [step] = await call("read_library", {"name": "slow-drift"})
        template = await call(
            "get_graph_template", {"component_id": step["id"], "bindings": {"x": "a"}}
        )
        request = template | {"dataset_id": graph_dataset["dataset_id"]}
        check = await call("validate_graph", request)
        assert check["valid"] and check["input_widths"] == {"x": 1}
        assert check["warnings"] == []
        eligibility = check["component_eligibility"]
        assert not eligibility["shadow_eligible"] and not eligibility["live_eligible"]
        [pin] = eligibility["pins"]
        assert pin["component_id"] == step["id"]
        assert pin["stage"] == "draft" and pin["shadow_action"] == "replay_component"
        run = await call("replay_graph", request)
        assert run["passed"] and run["ticks"] > 0
        assert run["manifest"]["graph"] == template["graph"]
        saved = await call("get_graph_run", {"run_id": run["run_id"]})
        assert saved["component_eligibility"] == eligibility
        replay = await call(
            "replay_component",
            {
                "component_id": step["id"],
                "bindings": {"x": "oven/temperature"},
                "max_stale_ms": 0,
            },
        )
        assert replay["passed"]
        after = await call("get_graph_run", {"run_id": run["run_id"]})
        assert after["result"] == saved["result"]
        ready = after["component_eligibility"]
        assert ready == (await call("validate_graph", request))["component_eligibility"]
        assert ready["shadow_eligible"] and not ready["live_eligible"]
        [tested] = ready["pins"]
        assert tested["stage"] == "tested" and tested["shadow_action"] is None
        assert tested["live_action"] == "request_component_review"
    async with asgi_client(library.app) as client:
        opened = await client.get(
            f"{PATH}/graph-runs/{run['run_id']}", headers=library.headers["other key"]
        )
        assert (
            opened.status_code == 200
            and opened.json()["component_eligibility"] == ready
        )


async def test_eligibility_distinguishes_shadow_and_live_reviews(library, graph):
    by = library.headers
    async with asgi_client(library.app) as client:

        async def check():
            response = await client.post(
                f"{PATH}/validate-graph",
                headers=by["key"],
                json={"graph": graph, "bindings": {"x": ["a", "b"]}},
            )
            assert response.status_code == 200, response.text
            return response.json()["component_eligibility"]

        [pin] = (await check())["pins"]
        assert pin["wasm_digest"] == graph["nodes"][0]["digest"]
        root = f"{PATH}/{pin['component_id']}"
        test = await client.post(
            f"{root}/replays",
            json={"reading_id": "oven/temperature"},
            headers=by["key"],
        )
        assert test.json()["passed"]
        for target in ("shadow", "live"):
            review = await client.post(
                f"{root}/reviews", json={"target": target}, headers=by["key"]
            )
            assert not (await check())["live_eligible"]
            decision = await client.post(
                f"{root}/reviews/{review.json()['id']}",
                json={"decision": "approve"},
                headers=by["member"],
            )
            assert decision.json()["state"] == "approved"
            eligibility = await check()
            assert eligibility["pins"][0]["stage"] == "reviewed"
            assert eligibility["shadow_eligible"]
            assert eligibility["live_eligible"] == (target == "live")


async def test_graph_coverage_and_holdouts_over_http_and_mcp(library, graph_dataset):
    request = graph_dataset
    sessions = library.sessions
    by = library.headers["key"]
    async with asgi_client(library.app) as client:
        response = await client.post(f"{PATH}/replay-graph", json=request, headers=by)
        assert response.status_code == 200, response.text
        replay = response.json()
        assert replay["passed"] and replay["ticks"] == 5
        evaluation = replay["label_evaluation"]
        assert evaluation["missed"] == 0
        assert evaluation["recall"] == 1
        assert evaluation["excluded_labels"] == [
            {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:00:01Z"}
        ]
        coverage = replay["coverage"]
        assert not coverage["truncated"] and coverage["per_input_limit"] is None
        assert coverage["requested"] == coverage["available"] == coverage["executed"]
        assert coverage["scored_ticks"] == 1
        assert (
            coverage["scored"]["start"]
            == coverage["scored"]["end"]
            == "2026-01-01T00:00:04Z"
        )
        fast, slow = coverage["inputs"]["x[0]"], coverage["inputs"]["x[1]"]
        assert not fast["truncated"] and not slow["truncated"]
        assert fast["available"]["start"] == "2026-01-01T00:00:03Z"
        assert fast["loaded"]["start"] == "2026-01-01T00:00:03Z"
        assert fast["missing_ticks"] == slow["missing_ticks"] == 2
        assert slow["loaded_values"] == fast["loaded_values"] == 3
        assert coverage["notes"]

    transport = httpx2.ASGITransport(app=library.app)
    async with (
        add_mcp(library.app)(),
        httpx2.AsyncClient(transport=transport, headers=by) as http,
        Client(
            streamable_http_client("http://gateway/v1/mcp", http_client=http)
        ) as mcp,
    ):

        async def run():
            result = await mcp.call_tool("replay_graph", request)
            assert not result.is_error, result.content
            return json.loads(result.content[0].text)

        repeated = await run()
        assert repeated["run_id"] != replay["run_id"]
        assert repeated == replay | {"run_id": repeated["run_id"]}
        async with sessions.begin() as session:
            await session.execute(
                update(DojoDataset).values(source={"labels_hidden": True})
            )
        hidden = await run()
        private = replay | {
            "label_evaluation": None,
            "manifest": replay["manifest"] | {"labels_digest": None},
        }
        assert hidden == private | {"run_id": hidden["run_id"]}
        async with sessions.begin() as session:
            await session.execute(DojoLabel.__table__.delete())
            await session.execute(update(DojoPoint).values(value=900))
        assert (await run())["coverage"]["scored_firings"] == 0
        ref = {"run_id": replay["run_id"]}
        opened = await mcp.call_tool("get_graph_run", ref)
        assert not opened.is_error
        assert json.loads(opened.content[0].text)["result"]["label_evaluation"] is None
        rerun = await mcp.call_tool("replay_graph_run", ref)
        assert not rerun.is_error
        repeated_hidden = json.loads(rerun.content[0].text)
        assert repeated_hidden == private | {
            "run_id": repeated_hidden["run_id"],
            "label_evaluation": None,
        }
        async with asgi_client(library.app) as client:
            member = await client.get(
                f"{PATH}/graph-runs/{replay['run_id']}",
                headers=library.headers["admin"],
            )
            assert member.json()["result"]["label_evaluation"] == evaluation
            frozen = await client.get(
                f"{PATH}/graph-runs/{repeated_hidden['run_id']}",
                headers=library.headers["admin"],
            )
            assert frozen.json()["result"]["label_evaluation"] == evaluation
        request["max_stale_ms"] = 1000
        held = await run()
        assert held["coverage"]["scored_ticks"] == 3
        assert held["coverage"]["inputs"]["x[1]"]["missing_ticks"] == 0
        assert held["coverage"]["scored"]["start"] == fast["loaded"]["start"]


async def test_history_coverage_distinguishes_the_request_from_retained_values(
    library, graph
):
    graph["inputs"] = [
        {
            "id": "x",
            "reading": {"source": "plant", "entity": "oven", "field": "temperature"},
        }
    ]
    by = library.headers["key"]
    async with asgi_client(library.app) as client:
        response = await client.post(
            f"{PATH}/replay-graph",
            json={"graph": graph, "bindings": {"x": ["oven/temperature"]}, "days": 7},
            headers=by,
        )
    assert response.status_code == 200, response.text
    replay = response.json()
    coverage = replay["coverage"]
    assert coverage["truncated"] and coverage["tick_limit"] == 6
    assert coverage["loaded_ticks"] == coverage["scored_ticks"] == replay["ticks"] == 6
    assert coverage["inputs"]["x"]["binding"] == "oven/temperature"
    assert (
        coverage["inputs"]["x"]["loaded"] == coverage["executed"] == coverage["scored"]
    )

    def span(window):
        return datetime.fromisoformat(window["end"]) - datetime.fromisoformat(
            window["start"]
        )

    assert span(coverage["requested"]) == timedelta(days=7)
    assert span(coverage["available"]) == timedelta(minutes=99)
    assert span(coverage["executed"]) == timedelta(minutes=5)
    assert replay["label_evaluation"] is None


async def test_inline_coverage_respects_empty_rows_and_early_failure(library, graph):
    async with asgi_client(library.app) as client:

        async def run(csv, **extra):
            response = await client.post(
                f"{PATH}/replay-graph",
                json={
                    "graph": graph,
                    "readings_csv": "time,x[0],x[1]\n" + csv,
                    **extra,
                },
                headers=library.headers["key"],
            )
            assert response.status_code == 200, response.text
            return response.json()

        empty = await run("0,,\n1000,,\n")
        assert empty["passed"] and empty["ticks"] == 2
        coverage = empty["coverage"]
        assert coverage["available"] is coverage["scored"] is None
        assert coverage["incomplete_ticks"] == 2 and coverage["scored_ticks"] == 0
        assert coverage["inputs"]["x[1]"]["missing_ticks"] == 2
        assert coverage["notes"]

        library.sandbox.fail_at = 3
        stopped = await run("0,4,0\n1000,,\n2000,1,\n3000,2,2\n", max_stale_ms=1000)
        coverage = stopped["coverage"]
        assert not stopped["passed"] and stopped["failure"]["tick"] == 3
        assert stopped["ticks"] == 3 and coverage["loaded_ticks"] == 4
        assert coverage["scored_ticks"] == 2 and coverage["incomplete_ticks"] == 1
        assert coverage["per_input_limit"] is None and not coverage["truncated"]
        assert coverage["requested"]["end"] == stopped["end"] == "1970-01-01T00:00:03Z"
        assert coverage["executed"]["end"] == "1970-01-01T00:00:02Z"
        assert coverage["scored"]["end"] == "1970-01-01T00:00:01Z"
        assert stopped["fired_count"] == 2 and stopped["fired_per_day"] is None
        assert stopped["alarms"]["count"] == 1
        assert stopped["alarms"]["episodes_per_day"] is None
        assert stopped["alarms"]["evaluated_seconds"] == 1
        url = f"{PATH}/graph-runs/{stopped['run_id']}"
        by = library.headers["key"]
        assert (await client.get(url, headers=by)).json()["result"] == stopped
        page = (await client.get(f"{url}/recording", headers=by)).json()
        assert [row["time"] for row in page["ticks"]] == [0, 1000, 2000]
        library.sandbox.fail_at = None
        completed = await client.post(f"{url}/replay", json={}, headers=by)
        assert completed.json()["ticks"] == 4 and completed.json()["passed"]

        async def compare(selected, baseline):
            return await client.get(
                f"{PATH}/graph-runs/{selected}/comparison",
                params={"baseline_id": baseline},
                headers=by,
            )

        current = completed.json()["run_id"]
        blocked = (await compare(current, stopped["run_id"])).json()
        assert "failed_run" in blocked["differences"]
        assert blocked["episode_delta"] is None
        other = await client.post(f"{url}/replay", json={}, headers=by)
        pair = (await compare(current, other.json()["run_id"])).json()
        assert pair["episode_delta"] == 0 and not pair["differences"]
        assert (await compare(current, empty["run_id"])).status_code == 422
        assert (await compare(current, current)).status_code == 422
        assert (await compare(current, "missing")).status_code == 404
        assert (await client.get(url, headers=by)).json()["result"] == stopped


async def test_graph_run_reopens_after_source_changes_and_replays_identical_inputs(
    library, graph, monkeypatch
):
    graph["inputs"] = [
        {
            "id": "x",
            "reading": {"source": "plant", "entity": "oven", "field": "temperature"},
        }
    ]
    bindings = {"x": ["oven/temperature"]}
    monkeypatch.setenv("OFF_KEY_REVISION", "original-build")
    by, other = library.headers["key"], library.headers["other key"]
    async with asgi_client(library.app) as client:
        response = await client.post(
            f"{PATH}/replay-graph",
            json={"graph": graph, "bindings": bindings, "max_stale_ms": 1000},
            headers=by,
        )
        assert response.status_code == 200, response.text
        replay = response.json()
        run_id = replay["run_id"]
        url = f"{PATH}/graph-runs/{run_id}"
        assert (await client.get(url, headers=other)).status_code == 404
        assert (await client.get(f"{url}/recording", headers=other)).status_code == 404
        assert (
            await client.post(f"{url}/replay", json={}, headers=other)
        ).status_code == 404
        assert (await client.get(url)).status_code == 401
        async with library.sessions.begin() as session:
            await session.execute(update(LibraryComponent).values(stage="tested"))
            await session.execute(update(Telemetry).values(value=999))
        monkeypatch.setenv("OFF_KEY_REVISION", "new-build")
        response = await client.get(url, headers=other)
        assert response.status_code == 200, response.text
        saved = response.json()
        assert saved["result"] == replay and saved["graph"] == graph
        assert saved["bindings"] == bindings and saved["source_run_id"] is None
        assert saved["runtime_revision"] == "original-build"
        assert saved["host_version"] == "1.2.3" and saved["fuel"] == 10_000_000
        assert saved["inputs_digest"].startswith("sha256:")
        assert saved["ports"] == ["x"]
        assert replay["coverage"]["max_stale_ms"] == 1000

        async def page(**query):
            response = await client.get(f"{url}/recording", params=query, headers=other)
            assert response.status_code == 200, response.text
            return response.json()

        first = await page(ports=["x"], limit=2)
        assert [row["ports"]["x"] for row in first["ticks"]] == [48.8, 49.0]
        cursor = first["next_start_ms"]
        assert cursor == first["ticks"][-1]["time"] + 60000
        last = await page(start_ms=cursor, end_ms=cursor + 60000)
        assert [row["ports"]["x"] for row in last["ticks"]] == [49.2, 49.4]
        assert last["next_start_ms"] is None
        for bad in (
            {"limit": 0},
            {"limit": 201},
            {"ports": ["unknown"]},
            {"start_ms": 3, "end_ms": 2},
        ):
            assert (
                await client.get(f"{url}/recording", params=bad, headers=other)
            ).status_code == 422
        wrong = graph | {"inputs": [graph["inputs"][0] | {"id": "y"}]}
        assert (
            await client.post(f"{url}/replay", json={"graph": wrong}, headers=other)
        ).status_code == 422

    transport = httpx2.ASGITransport(app=library.app)
    async with (
        add_mcp(library.app)(),
        httpx2.AsyncClient(transport=transport, headers=other) as http,
        Client(
            streamable_http_client("http://gateway/v1/mcp", http_client=http)
        ) as mcp,
    ):

        async def call(tool, **params):
            result = await mcp.call_tool(tool, {"run_id": run_id, **params})
            assert not result.is_error, result.content
            return json.loads(result.content[0].text)

        assert await call("get_graph_run") == saved
        assert await call("get_graph_run_recording", ports=["x"], limit=2) == first
        baseline = graph | {
            "nodes": [graph["nodes"][0] | {"settings": {"threshold": 49.2}}]
        }
        compared = await call("replay_graph_run", graph=baseline)
        assert compared["run_id"] != run_id
        assert compared["fired_count"] == 1 and replay["fired_count"] == 0
        assert compared["coverage"] == replay["coverage"] | {"scored_firings": 1}
        second = await call("get_graph_run", run_id=compared["run_id"])
        assert second["graph"] == baseline and second["source_run_id"] == run_id
        assert second["runtime_revision"] == "new-build"
        assert second["inputs_digest"] == saved["inputs_digest"]
        pair = await call("compare_graph_runs", baseline_id=second["id"])
        assert pair["inputs_digest"] == saved["inputs_digest"]
        assert pair["selected"]["alarms"]["count"] == 0
        assert pair["baseline"]["alarms"]["count"] == 1
        assert pair["differences"] == ["runtime_revision", "truncated"]
        assert pair["episode_delta"] is None
        assert "graph" not in pair["selected"]
        assert pair["selected"]["run_id"] == run_id
        assert pair["selected"]["alarms"] == replay["alarms"]
        rows = await call("get_graph_run_recording", run_id=compared["run_id"])
        assert len(rows["ticks"]) == 6 and rows["ticks"][:2] == first["ticks"]
        event = await call(
            "get_graph_run_recording",
            run_id=compared["run_id"],
            start_ms=cursor,
            end_ms=cursor,
            ports=["rule.fired"],
        )
        assert event["ticks"] == [
            {"time": cursor, "ports": {"rule.fired": {"reason": "high", "strength": 2}}}
        ]
        assert await call("get_graph_run") == saved


async def test_dataset_deletion_protects_other_runs_and_removes_recordings(
    library, graph_dataset
):
    by = library.headers
    async with asgi_client(library.app) as client:
        response = await client.post(
            f"{PATH}/replay-graph", json=graph_dataset, headers=by["admin"]
        )
        assert response.status_code == 200, response.text
        run = f"{PATH}/graph-runs/{response.json()['run_id']}"
        refused = await client.delete("/v1/dojo/datasets/d", headers=by["key"])
        assert refused.status_code == 403 and "Another caller" in refused.text
        assert (await client.get(run, headers=by["admin"])).status_code == 200
        deleted = await client.delete("/v1/dojo/datasets/d", headers=by["admin"])
        assert deleted.status_code == 204, deleted.text
        assert (await client.get(run, headers=by["admin"])).status_code == 404
    async with library.sessions() as session:
        for table in (GraphRun, GraphRunSnapshot, GraphRunChunk):
            assert await session.scalar(select(func.count()).select_from(table)) == 0


async def test_recording_seeks_across_chunks_and_keeps_hold_policy(
    library, graph, monkeypatch
):
    monkeypatch.setattr(
        "off_key_domain.services.components.library.get_component_settings",
        lambda: ComponentSettings(COMPONENT_REPLAY_TICKS=600),
    )
    csv = "time,x[0],x[1]\n" + "".join(
        f"{i},{i},{'' if i % 2 else i * 10}\n" for i in range(600)
    )
    by = library.headers["key"]
    async with asgi_client(library.app) as client:
        response = await client.post(
            f"{PATH}/replay-graph",
            json={
                "graph": graph,
                "readings_csv": csv,
                "max_stale_ms": 1,
                "include_recording": True,
            },
            headers=by,
        )
        assert response.status_code == 200, response.text
        original = response.json()
        assert len(original["recording"].splitlines()) == 601
        url = f"{PATH}/graph-runs/{original['run_id']}"
        saved = (await client.get(url, headers=by)).json()
        assert saved["result"] == original | {"recording": None}
        assert saved["ports"] == ["rule.fired", "x"]
        response = await client.get(
            f"{url}/recording",
            params={"start_ms": 255, "ports": ["x"], "limit": 200},
            headers=by,
        )
        page = response.json()
        assert page["ticks"][0] == {"time": 255, "ports": {"x": [255, 2540]}}
        assert [row["time"] for row in page["ticks"]] == list(range(255, 455))
        assert page["next_start_ms"] == 455
        final = await client.get(
            f"{url}/recording", params={"start_ms": 455, "limit": 200}, headers=by
        )
        assert final.json()["next_start_ms"] is None
        assert [row["time"] for row in final.json()["ticks"]] == list(range(455, 600))
        again = await client.post(f"{url}/replay", json={}, headers=by)
        assert again.json()["coverage"] == original["coverage"]


async def test_dataset_graph_runs_require_dojo_access(library, graph_dataset):
    by = library.headers
    async with asgi_client(library.app) as client:
        response = await client.post(
            f"{PATH}/replay-graph", json=graph_dataset, headers=by["key"]
        )
        run = f"{PATH}/graph-runs/{response.json()['run_id']}"
        member = by["member"]
        create = await client.post(
            f"{PATH}/replay-graph", json=graph_dataset, headers=member
        )
        assert create.status_code == 403
        assert (await client.get(run, headers=member)).status_code == 403
        assert (await client.get(f"{run}/recording", headers=member)).status_code == 403
        assert (
            await client.post(f"{run}/replay", json={}, headers=member)
        ).status_code == 403

    async with library.sessions.begin() as session:
        session.add(HostedAgent(agent_id=10))
    async with asgi_client(as_hosted_agent(library.app, 10, 1)) as hosted:
        assert (await hosted.get(run)).status_code == 403
        assert (await hosted.post(f"{run}/replay", json={})).status_code == 403
    async with asgi_client(as_hosted_agent(library.app, 10, 2)) as hosted:
        assert (await hosted.get(run)).status_code == 200


async def test_saved_chat_cannot_reveal_hidden_graph_metrics(library, graph_dataset):
    by = library.headers
    async with asgi_client(library.app) as client:
        response = await client.post(
            f"{PATH}/replay-graph", json=graph_dataset, headers=by["key"]
        )
        result = response.json()
        async with library.sessions.begin() as session:
            session.add(
                DesignConversation(
                    id="chat", title="Oven", member_id=2, agent_id=10, state="idle"
                )
            )
            await session.flush()
            session.add(
                DesignMessage(
                    conversation_id="chat",
                    author="agent",
                    author_name="Agent",
                    parts=[
                        {
                            "type": "graph",
                            "graph": graph_dataset["graph"],
                            "replay": result,
                        }
                    ],
                )
            )

        async def card(who):
            reply = await client.get("/v1/conversations/chat", headers=by[who])
            assert reply.status_code == 200, reply.text
            return reply.json()["messages"][0]["parts"][0]["replay"]

        assert (await card("key"))["label_evaluation"]["recall"] == 1
        async with library.sessions.begin() as session:
            await session.execute(
                update(DojoDataset).values(source={"labels_hidden": True})
            )
        hidden = await card("key")
        assert hidden["run_id"] == result["run_id"]
        assert hidden.get("label_evaluation") is None
        assert (await card("admin"))["label_evaluation"]["recall"] == 1


async def test_saved_replay_and_shadow_agree_on_episodes_and_scored_time(
    library, graph, member_database, monkeypatch
):
    """Two bursts, a quiet tick, an outage and an incomplete firing on both paths."""
    monkeypatch.setattr(
        "off_key_domain.services.components.library.get_component_settings",
        lambda: ComponentSettings(COMPONENT_REPLAY_TICKS=100),
    )
    await shadow_monitor(library, member_database)
    app = library.app
    sessions = library.sessions
    hours = [0, 1, 2, 3, 4, 5, 12, 13, 14, 15, 16]
    base = datetime(2026, 3, 1, tzinfo=UTC)
    lines = ["time,x[0],x[1]"]
    async with sessions() as session:
        for index, hour in enumerate(hours, 1):
            time = base + timedelta(hours=hour)
            firing = hour not in (1, 4, 16)
            lines.append(
                f"{int(time.timestamp()) * 1000},{4 if firing else 0},"
                f"{'' if hour == 14 else 1}"
            )
            session.add(
                MonitoringEvidence(
                    service_id="shadow",
                    timestamp=time,
                    sequence_number=index,
                    reading_ids=["a", "b"],
                    input_timestamps={},
                    strategy="component_graph",
                    scorable=hour != 14,
                    alarm=False,
                    muted=firing,
                    anomaly_score=2 if firing else 0,
                    threshold=1,
                )
            )
        await session.commit()

    policy = {"max_gap_ms": 3_600_000, "warmup_ticks": 1}
    url = "/v1/monitors/shadow/alarms"
    by = library.headers["key"]
    async with asgi_client(app) as client:
        response = await client.post(
            f"{PATH}/replay-graph",
            headers=by,
            json={
                "graph": graph,
                "readings_csv": "\n".join(lines),
                "alarm_policy": policy,
            },
        )
        assert response.status_code == 200, response.text
        replay = response.json()
        run = f"{PATH}/graph-runs/{replay['run_id']}"
        saved = (await client.get(run, headers=by)).json()["result"]
        repeated = await client.post(f"{run}/replay", json={}, headers=by)
        assert replay["alarms"] == saved["alarms"] == repeated.json()["alarms"]
        assert replay["fired_count"] == 8 and replay["fired_per_day"] == 24
        assert replay["coverage"]["scored_ticks"] == 9
        response = await client.get(url, params=policy, headers=by)
        assert response.status_code == 200, response.text
        live = response.json()
        assert live["shadow"] and live["complete"]
        raw = await client.get(
            "/v1/evidence/chart",
            params={"reading_id": "a", "monitor_id": "shadow", "alarm": True},
            headers=by,
        )
        assert raw.status_code == 200, raw.text
        assert len(raw.json()) == 8
        assert [
            row["sequence_number"] for row in raw.json() if not row["scorable"]
        ] == [9]
        assert [e["reason"] for e in live["excluded"]] == ["warmup", "unavailable"]
        assert live["muted_ticks"] == 6 and live["excluded_muted_ticks"] == 2
        assert all(e["muted"] for e in live["listed"])
        assert saved["alarms"]["muted_ticks"] == 0
        for report in (saved["alarms"], live):
            assert report["policy"] == policy
            assert report["evaluated_seconds"] == 6 * 3600
            assert report["gap_seconds"] == 10 * 3600
            assert report["evaluated_ticks"] == 9
            assert report["warmup_ticks"] == report["unavailable_ticks"] == 1
            assert report["gap_count"] == 3
            assert [g["reasons"] for g in report["gaps"]] == [
                ["warmup"],
                ["time_gap"],
                ["unavailable"],
            ]
            assert report["firing_ticks"] == 6 and report["excluded_firing_ticks"] == 2
            assert report["count"] == 4 and report["episodes_per_day"] == 16
            assert report["false_alarms_per_day"] is None
            assert [
                (datetime.fromisoformat(e["start"]).hour, e["results"])
                for e in report["listed"]
            ] == [(2, 2), (5, 1), (12, 2), (15, 1)]

        tail = (await client.get(url, params=policy | {"limit": 2}, headers=by)).json()
        assert not tail["complete"] and tail["ticks"] == 2
        assert tail["warmup_ticks"] == 0 and tail["evaluated_seconds"] == 3600
        bounds = {"start": tail["start"], "end": tail["end"]}
        exact = (
            await client.get(url, params=policy | bounds | {"limit": 2}, headers=by)
        ).json()
        assert exact == tail | {"complete": True}
        for invalid in (
            {"max_gap_ms": 0},
            {"warmup_ticks": -1},
            {"start": tail["end"], "end": tail["start"]},
        ):
            assert (
                await client.get(url, params=invalid, headers=by)
            ).status_code == 422

    async with (
        add_mcp(app)(),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), headers=by) as http,
        Client(
            streamable_http_client("http://gateway/v1/mcp", http_client=http)
        ) as mcp,
    ):
        result = await mcp.call_tool(
            "get_monitor_alarms", {"monitor_id": "shadow", **policy}
        )
        assert not result.is_error, result.content
        assert json.loads(result.content[0].text) == live
