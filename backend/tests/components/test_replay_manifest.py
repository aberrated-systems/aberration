"""Replays retain the inputs that determined an experiment, without raw readings."""

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from off_key_core.components import handle_host_call
from off_key_core.db.models import User
from off_key_core.schemas.components import GraphReplayCreate
from off_key_domain.services.components.graph_inputs import Column, GraphInputs
from off_key_domain.services.components.graph_runs import GraphRunAccess
from off_key_domain.services.components.graph_validation import GraphArtifacts
from off_key_domain.services.components.library import ComponentLibrary
from off_key_domain.services.components.sandbox import Ran

READING = {"source": "plant", "entity": "oven", "field": "temperature"}
GRAPH = {
    "format": "aberration.graph/1",
    "title": "Temperature",
    "inputs": [{"id": "x", "reading": READING}],
    "nodes": [{"id": "a", "component": "rule@1", "digest": "sha256:" + "f" * 64}],
    "wires": [{"from": "x", "to": "a.x"}],
}
HEADER = {
    "format": "aberration.recording/1",
    "graph": "sha256:" + "a" * 64,
    "host": "0.1.0",
}
CSV = "time,x\n1000,123.5\n"


async def replay(request, labels=None):
    sandbox = AsyncMock()
    tick = {
        "time": 1000,
        "ports": {"x": 123.5},
        "attributions": [{"node": "a", "score": 1.0, "feature_scores": [1.0]}],
    }
    sandbox.replay_graph.return_value = Ran(lines=[HEADER, tick])
    library = ComponentLibrary(AsyncMock(), sandbox=sandbox)
    library.session.add = Mock()
    library.session.add_all = Mock()
    library._resolve_graph_artifacts = AsyncMock(
        return_value=GraphArtifacts({}, [], [])
    )
    with (
        patch(
            "off_key_domain.services.components.graph_inputs._dataset_inputs",
            AsyncMock(
                return_value=GraphInputs(
                    {"x": Column([(1000, 123.5)])}, None, labels=labels
                )
            ),
        ),
        patch("off_key_domain.services.components.graph_runs.save_run", AsyncMock()),
    ):
        return await library.replay_graph(GraphRunAccess(User(), True), request)


async def test_inline_manifest_fingerprints_the_csv_without_raw_values(
    monkeypatch,
):
    monkeypatch.setenv("OFF_KEY_REVISION", "commit-1")
    request = GraphReplayCreate(graph=GRAPH, readings_csv=CSV)
    result = await replay(request)
    manifest = result.manifest
    assert manifest.graph == GRAPH
    assert manifest.graph_digest == HEADER["graph"]
    assert manifest.host == HEADER["host"]
    assert manifest.core_revision == "commit-1"
    assert manifest.source == "inline"
    assert manifest.input_digest == "sha256:" + sha256(CSV.encode()).hexdigest()
    assert manifest.fuel == 10_000_000
    assert manifest.model_revisions == {}
    assert "123.5" not in manifest.model_dump_json()
    assert result.recording is None
    changed = await replay(
        request.model_copy(update={"readings_csv": CSV.replace("123.5", "123.6")})
    )
    assert changed.manifest.input_digest != manifest.input_digest


@pytest.mark.parametrize(
    ("bindings", "target"),
    [
        ({"x": ["sensor-a"]}, "sensor-a"),
        ({"x": ["sensor-b"]}, "sensor-b"),
        (None, "plant/oven/temperature"),
    ],
)
async def test_inline_manifest_preserves_sensor_attribution(bindings, target):
    result = await replay(
        GraphReplayCreate(graph=GRAPH, readings_csv=CSV, bindings=bindings)
    )
    manifest = result.manifest
    assert result.peak_attributions[0].target == target
    assert manifest.bindings == bindings
    assert manifest.input_digest == "sha256:" + sha256(CSV.encode()).hexdigest()
    assert "123.5" not in manifest.model_dump_json()

    repeated = await replay(
        GraphReplayCreate(
            graph=manifest.graph, readings_csv=CSV, bindings=manifest.bindings
        )
    )
    assert repeated.peak_attributions == result.peak_attributions
    assert repeated.manifest.input_digest == manifest.input_digest


async def test_visible_label_edits_change_the_manifest_but_holdouts_stay_private():
    request = GraphReplayCreate(
        graph=GRAPH, bindings={"x": ["sensor"]}, dataset_id="frozen", max_stale_ms=100
    )
    first = (await replay(request, [(1000, 1010)])).manifest
    second = (await replay(request, [(1000, 1011)])).manifest
    hidden = (await replay(request, None)).manifest
    assert first.dataset_id == "frozen"
    assert first.source == "dataset"
    assert first.bindings == request.bindings
    assert first.max_stale_ms == 100
    assert first.input_digest == second.input_digest == hidden.input_digest
    assert first.labels_digest and first.labels_digest != second.labels_digest
    assert hidden.labels_digest is None


async def test_manifest_ignores_labels_outside_the_replayed_window():
    request = GraphReplayCreate(
        graph=GRAPH, bindings={"x": ["sensor"]}, dataset_id="frozen"
    )
    overlapping = [(990, 1010)]
    outside = [(900, 999), (1001, 1100)]
    baseline = await replay(request, overlapping)
    extended = await replay(request, [outside[0], *overlapping, outside[1]])
    unlabelled = await replay(request, outside)
    assert baseline.manifest.labels_digest is not None
    assert extended.label_evaluation == baseline.label_evaluation
    assert extended.manifest.labels_digest == baseline.manifest.labels_digest
    assert unlabelled.label_evaluation is None
    assert unlabelled.manifest.labels_digest is None


@pytest.mark.parametrize("task", ["forecast", "infer"])
def test_observe_real_model_revision_and_refuse_mixed_revisions(task):
    client = Mock()
    reply = SimpleNamespace(
        model="chosen",
        revision="weights-a",
        scores=[1],
        feature_scores=None,
        levels=(0.5,),
        quantiles=[[[1]]],
    )
    client.forecast.return_value = client.score_window.return_value = reply
    message = {
        "call": task,
        "model": "chosen",
        "horizon": 1,
        "series": [[1]],
        "task": "score_window",
        "windows": [[[1]]],
    }
    revisions = {}
    assert handle_host_call(message, client, observed_revisions=revisions)["ok"]
    assert revisions == {"chosen": "weights-a"}
    reply.revision = "weights-b"
    failed = handle_host_call(message, client, observed_revisions=revisions)
    assert not failed["ok"] and not failed["retryable"]
    assert "revision" in failed["error"]
    assert revisions == {"chosen": "weights-a"}


async def test_replay_reports_the_revision_used_by_the_host_call(monkeypatch):
    from off_key_domain.services.components import library as implementation

    router = Mock()
    router.forecast.return_value = SimpleNamespace(
        model="chosen", revision="weights-a", levels=(0.5,), quantiles=[[[1]]]
    )
    monkeypatch.setattr(implementation, "graph_uses_remote_models", lambda _: True)
    monkeypatch.setattr(implementation, "resolve_inference_urls", lambda: ("local", ""))
    monkeypatch.setattr(implementation, "ensure_remote_models", AsyncMock())
    monkeypatch.setattr(implementation, "inference_router", lambda **_: router)

    async def run(*args, host_call_handler):
        reply = host_call_handler(
            {"call": "forecast", "model": "chosen", "horizon": 1, "series": [[123.5]]}
        )
        assert reply["ok"]
        return Ran(lines=[HEADER, {"time": 1000, "ports": {}}])

    sandbox = AsyncMock()
    sandbox.replay_graph.side_effect = run
    library = ComponentLibrary(AsyncMock(), sandbox=sandbox)
    library.session.add = Mock()
    library.session.add_all = Mock()
    library._resolve_graph_artifacts = AsyncMock(
        return_value=GraphArtifacts({}, [], [])
    )
    result = await library.replay_graph(
        GraphRunAccess(User(), True), GraphReplayCreate(graph=GRAPH, readings_csv=CSV)
    )
    assert result.manifest.model_revisions == {"chosen": "weights-a"}


async def test_inline_replay_manifest_keeps_max_stale_ms():
    sandbox = AsyncMock()
    sandbox.replay_graph.return_value = Ran(
        lines=[HEADER, {"time": 1000, "ports": {}}, {"time": 2000, "ports": {}}]
    )
    library = ComponentLibrary(AsyncMock(), sandbox=sandbox)
    library.session.add = Mock()
    library.session.add_all = Mock()
    library._resolve_graph_artifacts = AsyncMock(
        return_value=GraphArtifacts({}, [], [])
    )
    result = await library.replay_graph(
        GraphRunAccess(User(), True),
        GraphReplayCreate(
            graph=GRAPH,
            readings_csv="time,x\n1000,1.0\n2000,\n",
            max_stale_ms=1000,
        ),
    )
    assert result.manifest.source == "inline"
    assert result.manifest.max_stale_ms == 1000
    assert result.coverage.max_stale_ms == 1000
