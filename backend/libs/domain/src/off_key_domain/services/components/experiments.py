"""Portable replay inputs and observed runtime versions."""

import os
from collections.abc import Mapping, Sequence
from hashlib import sha256
from typing import Any

from off_key_core.models.pipeline_digest import digest
from off_key_core.schemas.components import GraphReplayCreate, GraphReplayManifest


def replay_manifest(
    request: GraphReplayCreate,
    csv: str,
    lines: Sequence[Mapping[str, Any]],
    labels: list[tuple[int, int]] | None,
    model_revisions: dict[str, str | None],
    fuel: int,
) -> GraphReplayManifest:
    """Fingerprint exactly what the host received, excluding hidden label data."""
    header = (
        lines[0] if lines and lines[0].get("format") == "aberration.recording/1" else {}
    )
    inline = request.readings_csv is not None
    source = "dataset" if request.dataset_id is not None else "history"
    return GraphReplayManifest(
        graph=request.graph,
        graph_digest=header.get("graph"),
        host=header.get("host"),
        core_revision=os.getenv("OFF_KEY_REVISION"),
        source="inline" if inline else source,
        dataset_id=request.dataset_id,
        bindings=None if inline else request.bindings,
        input_digest=f"sha256:{sha256(csv.encode()).hexdigest()}",
        labels_digest=f"sha256:{digest(labels)}" if labels else None,
        max_stale_ms=None if inline else request.max_stale_ms,
        fuel=fuel,
        model_revisions=model_revisions,
    )
