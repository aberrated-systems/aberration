"""Portable replay inputs and observed runtime versions."""

import os
from collections.abc import Mapping, Sequence
from typing import Any

from off_key_core.db.models import GraphRunSnapshot
from off_key_core.models.pipeline_digest import digest
from off_key_core.schemas.components import GraphReplayManifest


def replay_manifest(
    graph: dict[str, Any],
    snapshot: GraphRunSnapshot,
    inline: bool,
    lines: Sequence[Mapping[str, Any]],
    labels: list[tuple[int, int]] | None,
    model_revisions: dict[str, str | None],
    fuel: int,
) -> GraphReplayManifest:
    """Fingerprint exactly what the host received, excluding hidden label data."""
    header = (
        lines[0] if lines and lines[0].get("format") == "aberration.recording/1" else {}
    )
    source = "dataset" if snapshot.dataset_id is not None else "history"
    return GraphReplayManifest(
        graph=graph,
        graph_digest=header.get("graph"),
        host=header.get("host"),
        core_revision=os.getenv("OFF_KEY_REVISION"),
        source="inline" if inline else source,
        dataset_id=snapshot.dataset_id,
        bindings=snapshot.bindings,
        input_digest=snapshot.inputs_digest,
        labels_digest=f"sha256:{digest(labels)}" if labels else None,
        max_stale_ms=None if inline else snapshot.max_stale_ms,
        fuel=fuel,
        model_revisions=model_revisions,
    )
