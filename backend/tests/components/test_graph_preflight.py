"""Refuse malformed graphs before reading telemetry or creating replay state."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from off_key_api_gateway.api.mcp_tools import GraphReplayArgs
from off_key_core.components import HOST_BUILTINS, WINDOW_SCORER_NAME
from off_key_core.db.models import GraphRun, GraphRunSnapshot, User
from off_key_core.schemas.components import (
    GraphReplayCreate,
    GraphRunReplay,
    GraphValidationRequest,
)
from off_key_domain.errors import ValidationError as DomainError
from off_key_domain.services.components.graph_runs import GraphRunAccess
from off_key_domain.services.components.graph_validation import check_graph
from off_key_domain.services.components.library import ComponentLibrary
from pydantic import ValidationError
from sqlalchemy import func, select

from tests.support.component_library import PATH
from tests.support.component_library import graph as graph
from tests.support.component_library import graph_dataset as graph_dataset
from tests.support.component_library import library as library
from tests.support.http import asgi_client

SCORER = HOST_BUILTINS[WINDOW_SCORER_NAME]
READING = {"source": "plant", "entity": "motor", "field": "power"}
NODE = {"id": "score", "component": SCORER.component, "digest": SCORER.digest}
GRAPH = {
    "format": "aberration.graph/1",
    "title": "Motor",
    "inputs": [{"id": "power", "reading": READING}],
    "nodes": [NODE],
    "wires": [{"from": "power", "to": "score.x"}],
}
BINDINGS = {"power": ["p"]}


@pytest.mark.parametrize(
    "change, field",
    [
        ({"format": "aberration.graph/2"}, "format"),
        ({"schema": "aberration.graph/1"}, "schema"),
        ({"title": None}, "title"),
        ({"inputs": []}, "inputs"),
        ({"inputs": [{"id": "x", "reading": "x"}]}, "inputs.0.reading"),
        (
            {"inputs": [{"id": "x", "reading": {"name": "x"}}]},
            "inputs.0.reading.source",
        ),
        (
            {"inputs": [{"id": "x", "readings": [{"id": "x"}]}]},
            "inputs.0.readings.0.entity",
        ),
        ({"inputs": [{"id": "x", "readings": []}]}, "inputs.0.readings"),
        (
            {
                "inputs": [
                    {"id": "x", "readings": [READING, READING], "reading": READING}
                ]
            },
            "inputs.0",
        ),
        ({"nodes": []}, "nodes"),
        ({"nodes": [{"id": "n", "digest": SCORER.digest}]}, "nodes.0.component"),
        ({"nodes": [NODE | {"component": {"name": "binary"}}]}, "nodes.0.component"),
        ({"nodes": [NODE | {"component": "scorer"}]}, "nodes.0.component"),
        ({"nodes": [NODE | {"component": "scorer@"}]}, "nodes.0.component"),
        ({"nodes": [NODE | {"digest": "not-a-digest"}]}, "nodes.0.digest"),
        ({"edges": []}, "edges"),
        ({"outputs": ["score.score"]}, "outputs"),
        ({"wires": [{"from": "power", "to": "score"}]}, "wires.0.to"),
    ],
)
def test_graph_documents_are_checked_on_all_replay_paths(change, field):
    document = GRAPH | change
    for model in (GraphReplayCreate, GraphReplayArgs, GraphRunReplay):
        params = {} if model is GraphRunReplay else {"bindings": BINDINGS}
        with pytest.raises(ValidationError) as error:
            model(graph=document, **params)
        assert f"graph.{field}" in str(error.value)


@pytest.mark.parametrize(
    "bindings",
    [
        None,
        {},
        {"missing": ["p"]},
        {"power": []},
        {"power": [""]},
        {"power": ["p", "q"]},
    ],
)
def test_bindings_match_each_input_even_when_inline_attribution_is_optional(bindings):
    for model in (GraphReplayCreate, GraphReplayArgs):
        with pytest.raises(ValidationError, match="bindings"):
            model(graph=GRAPH, bindings=bindings)
    if bindings is not None:
        with pytest.raises(ValidationError, match="bindings"):
            GraphReplayCreate(
                graph=GRAPH, bindings=bindings, readings_csv="time,power\n0,1"
            )


async def test_validation_checks_cards_and_dataset_metadata_only(
    library, graph_dataset, monkeypatch
):
    by = library.headers
    sandbox = AsyncMock()
    monkeypatch.setattr(library.sandbox, "replay_graph", sandbox)
    monkeypatch.setattr(
        "off_key_domain.services.components.graph_inputs._load_column",
        AsyncMock(side_effect=AssertionError),
    )
    monkeypatch.setattr(
        "off_key_domain.services.components.library.resolve_inference_urls",
        Mock(side_effect=AssertionError),
    )
    url = f"{PATH}/validate-graph"
    async with asgi_client(library.app) as client:

        async def validate(body, caller="key"):
            return await client.post(url, json=body, headers=by[caller])

        result = await validate(graph_dataset)
        assert result.status_code == 200, result.text
        data = result.json()
        assert data["valid"] and data["input_widths"] == {"x": 2}
        assert not data["warnings"]
        [draft] = data["component_eligibility"]["pins"]
        assert draft["stage"] == "draft"
        assert draft["live_action"] == draft["shadow_action"] == "replay_component"
        assert (await validate(graph_dataset, "member")).status_code == 403
        denied = await validate(graph_dataset, "other key")
        assert denied.status_code == 422 and draft["component_id"] not in denied.text
        unknown = await validate(graph_dataset | {"bindings": {"x": ["absent", "a"]}})
        assert unknown.status_code == 422 and "absent" in unknown.text
        valid = await validate({"graph": GRAPH, "bindings": BINDINGS})
        assert valid.status_code == 200 and valid.json()["valid"]
        for node, field in (
            (NODE | {"component": f"{SCORER.name}@2"}, "component"),
            (NODE | {"digest": "sha256:" + "a" * 64}, "digest"),
            (NODE | {"settings": {"context": -5}}, "context"),
        ):
            invalid = await validate(
                {"graph": GRAPH | {"nodes": [node]}, "bindings": BINDINGS}
            )
            assert invalid.status_code == 422 and field in invalid.text
    sandbox.assert_not_called()
    async with library.sessions() as session:
        for table in (GraphRun, GraphRunSnapshot):
            assert await session.scalar(select(func.count()).select_from(table)) == 0


async def test_bad_card_or_wires_stop_before_input_work(
    library, graph_dataset, monkeypatch
):
    by = library.headers["key"]
    original = graph_dataset["graph"]
    node = original["nodes"][0]
    async with asgi_client(library.app) as client:
        run = await client.post(f"{PATH}/replay-graph", json=graph_dataset, headers=by)
        assert run.status_code == 200, run.text
        saved = run.json()
        assert saved["manifest"]["graph"] == original
        replay = f"{PATH}/graph-runs/{saved['run_id']}/replay"
        monkeypatch.setattr(
            "off_key_domain.services.components.library.load_graph_inputs",
            AsyncMock(side_effect=AssertionError),
        )
        monkeypatch.setattr(
            "off_key_domain.services.components.graph_runs.thaw_inputs",
            AsyncMock(side_effect=AssertionError),
        )
        for change, field in (
            ({"nodes": [node | {"component": "slow-drift@1"}]}, "component"),
            ({"nodes": [node | {"digest": "sha256:" + "1" * 64}]}, "digest"),
            ({"wires": []}, "wires"),
            ({"wires": original["wires"] * 2}, "wires"),
            ({"wires": [{"from": "x", "to": "rule.missing"}]}, "wires"),
            ({"wires": [{"from": "x.out", "to": "rule.x"}]}, "wires"),
            ({"wires": [{"from": "rule.level", "to": "rule.x"}]}, "wires"),
        ):
            document = original | change
            for path, body in (
                (replay, {"graph": document}),
                (f"{PATH}/replay-graph", graph_dataset | {"graph": document}),
            ):
                invalid = await client.post(path, json=body, headers=by)
                assert invalid.status_code == 422 and field in invalid.text


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"nodes": [NODE | {"settings": {"context": -5}}]}, "context"),
        ({"nodes": [NODE | {"settings": {"stride": True}}]}, "stride"),
        ({"nodes": [NODE | {"settings": {"model": "missing"}}]}, "model"),
        ({"nodes": [NODE | {"digest": "sha256:" + "1" * 64}]}, "digest"),
        ({"nodes": [NODE | {"component": f"{SCORER.name}@2"}]}, "component"),
        ({"nodes": [NODE | {"id": "power"}]}, "id"),
        ({"wires": [{"from": "power", "to": "score.missing"}]}, "wires"),
        ({"wires": [{"from": "score.score", "to": "score.x"}]}, "wires"),
        ({"wires": GRAPH["wires"] * 2}, "wires"),
        ({"wires": []}, "wires"),
        (
            {
                "nodes": [NODE, NODE | {"id": "other"}],
                "wires": GRAPH["wires"] + [{"from": "score.score", "to": "other.x"}],
            },
            "features",
        ),
    ],
)
async def test_bad_host_graph_is_rejected_before_freezing_or_inference(
    change, reason, monkeypatch
):

    fail = Mock(side_effect=AssertionError)
    monkeypatch.setattr(
        "off_key_domain.services.components.graph_runs.freeze_inputs", fail
    )
    monkeypatch.setattr(
        "off_key_domain.services.components.library.resolve_inference_urls", fail
    )
    request = GraphReplayCreate(graph=GRAPH | change, readings_csv="time,power\n0,1")
    service = ComponentLibrary(AsyncMock(), sandbox=AsyncMock())
    with pytest.raises(DomainError, match=reason):
        await service.replay_graph(GraphRunAccess(User(), False), request)
    assert not service.session.mock_calls
    service.sandbox.replay_graph.assert_not_called()


def test_one_lane_uses_the_host_scalar_column_name():
    document = GRAPH | {"inputs": [{"id": "power", "readings": [READING]}]}
    with pytest.raises(ValidationError, match="Use reading for one"):
        GraphReplayCreate(graph=document, bindings=BINDINGS)


def test_two_per_feature_inputs_must_match_or_broadcast():

    card = {
        "version": "1",
        "inputs": [
            {"name": name, "shape": "per-feature", "type": "features"}
            for name in ("a", "b")
        ],
        "outputs": [],
        "settings": [],
    }
    doc = GRAPH | {
        "inputs": [
            {"id": "first", "readings": [READING] * 2},
            {"id": "second", "readings": [READING] * 3},
        ],
        "nodes": [NODE | {"component": "compare@1"}],
        "wires": [
            {"from": "first", "to": "score.a"},
            {"from": "second", "to": "score.b"},
        ],
    }
    with pytest.raises(DomainError, match="width"):
        check_graph(doc, {"compare": card})
    doc["inputs"][1] = {"id": "second", "reading": READING}
    check_graph(doc, {"compare": card})


async def test_validation_never_contacts_the_model_or_creates_a_run(monkeypatch):
    service = ComponentLibrary(AsyncMock(), sandbox=AsyncMock())
    request = GraphValidationRequest(graph=GRAPH, bindings=BINDINGS)
    monkeypatch.setattr(
        "off_key_domain.services.components.library.resolve_inference_urls",
        Mock(side_effect=AssertionError),
    )
    result = await service.validate_graph(GraphRunAccess(User(), False), request)
    assert result.valid and result.input_widths == {"power": 1}
    assert result.component_eligibility.shadow_eligible
    assert result.component_eligibility.live_eligible
    assert result.component_eligibility.pins == []
    assert request.model_dump()["graph"] == GRAPH
    assert not service.session.mock_calls
    service.sandbox.replay_graph.assert_not_called()


async def test_saved_graph_and_replacement_are_checked_before_thawing(monkeypatch):
    service = ComponentLibrary(AsyncMock(), sandbox=AsyncMock())
    run = SimpleNamespace(graph=GRAPH)
    snapshot = SimpleNamespace(bindings=BINDINGS)
    service.require_graph_run = AsyncMock(return_value=(run, snapshot))
    monkeypatch.setattr(
        "off_key_domain.services.components.graph_runs.thaw_inputs",
        AsyncMock(side_effect=AssertionError),
    )
    access = GraphRunAccess(User(), False)
    invalid = GraphRunReplay(graph=GRAPH | {"wires": []})
    with pytest.raises(DomainError, match="wires"):
        await service.replay_graph_run(access, "run", invalid)
    renamed = GraphRunReplay(
        graph=GRAPH
        | {
            "inputs": [{"id": "other", "reading": READING}],
            "wires": [{"from": "other", "to": "score.x"}],
        }
    )
    with pytest.raises(DomainError, match="Keep the original graph's input IDs"):
        await service.replay_graph_run(access, "run", renamed)
    run.graph = {key: value for key, value in GRAPH.items() if key != "title"}
    with pytest.raises(DomainError, match="title"):
        await service.replay_graph_run(access, "run", GraphRunReplay())


def test_cardless_release_node_keeps_downstream_per_feature_width_unknown():
    scale = {
        "version": "1",
        "inputs": [{"name": "x", "shape": "per-feature", "type": "value"}],
        "outputs": [{"name": "y", "shape": "per-feature", "type": "score"}],
        "settings": [],
    }
    joint = {
        "version": "1",
        "inputs": [{"name": "s", "shape": "joint", "type": "score"}],
        "outputs": [],
        "settings": [],
    }
    doc = GRAPH | {
        "inputs": [{"id": "power", "readings": [READING] * 2}],
        "nodes": [
            {"id": "rel", "component": "moving-mad@1", "digest": "sha256:" + "0" * 64},
            {"id": "mid", "component": "scale@1", "digest": "sha256:" + "1" * 64},
            {"id": "end", "component": "joint@1", "digest": "sha256:" + "2" * 64},
        ],
        "wires": [
            {"from": "power", "to": "rel.x"},
            {"from": "rel.y", "to": "mid.x"},
            {"from": "mid.y", "to": "end.s"},
        ],
    }
    # Without fabricating width 1 on mid.y, end.s sees an unknown outlet rather
    # than a proven scalar, and mid.y is omitted from outlets.
    from off_key_domain.services.components.graph_validation import _check_ports

    outlets = {}
    _check_ports("mid", scale, {"mid.x": "rel.y"}, outlets)
    assert "mid.y" not in outlets
    check_graph(doc, {"scale": scale, "joint": joint})


async def test_resolve_graph_artifacts_filters_agent_visibility_in_sql():
    from off_key_core.db.models import Agent

    executed = []

    async def fake_execute(stmt):
        executed.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    session = SimpleNamespace(execute=fake_execute)
    service = ComponentLibrary(session, sandbox=AsyncMock())
    doc = GRAPH | {
        "nodes": [
            {"id": "custom", "component": "my-rule@1", "digest": "sha256:" + "b" * 64}
        ],
        "wires": [{"from": "power", "to": "custom.x"}],
    }
    with pytest.raises(DomainError, match="No visible build"):
        await service._resolve_graph_artifacts(Agent(id="agent-b"), doc)
    assert len(executed) == 1
    sql = executed[0]
    assert "library_components.stage != 'draft'" in sql
    assert "library_components.agent_id = 'agent-b'" in sql
    assert "ORDER BY library_components.version DESC" in sql
