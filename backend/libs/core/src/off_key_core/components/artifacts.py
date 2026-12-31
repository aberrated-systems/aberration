"""Pinned graph components shared by replay, monitor admission and RADAR."""

import hashlib
import re
from pathlib import Path
from typing import Any

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.components import ComponentPromotion, LibraryComponent
from .host_builtins import is_host_builtin, lookup_host_builtin

COMPONENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
LIVE_STAGES = ("reviewed", "live")
SHADOW_STAGES = ("tested", "reviewed", "live")


def artifact_digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def required_components(graph: dict[str, Any]) -> dict[str, str]:
    """Return ``{name: digest}`` for WebAssembly nodes in ``aberration.graph/1``.

    Host-backed built-in components are validated against their canonical digest
    here and omitted from the returned map since ``aberration-host`` provides
    them directly without a ``.wasm`` artifact on disk.
    """
    nodes = graph.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise ValueError("Component graph must declare at least one node")
    needed: dict[str, str] = {}
    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError("Each component graph node must be an object")
        spec = node.get("component")
        digest = node.get("digest")
        if not isinstance(spec, str) or "@" not in spec:
            raise ValueError(f"Invalid component specifier: {spec!r}")
        name = spec.split("@", 1)[0]
        if not COMPONENT_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid component name: {name!r}")
        if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
            raise ValueError(f"Invalid digest for component {name!r}: {digest!r}")
        if lookup_host_builtin(name) is not None:
            if not is_host_builtin(name, digest):
                raise ValueError(
                    f"Host built-in component {name!r} digest mismatch: {digest!r}"
                )
            continue
        previous = needed.get(name)
        if previous is not None and previous != digest:
            raise ValueError(
                f"Component {name!r} is referenced with conflicting digests "
                f"({previous} vs {digest})"
            )
        needed[name] = digest
    return needed


def released_artifact(directory: Path | None, name: str, digest: str) -> bytes | None:
    """Resolve only the named release or its exact archived build."""
    if directory is None:
        return None
    if not COMPONENT_NAME_RE.fullmatch(name) or not DIGEST_RE.fullmatch(digest):
        raise ValueError("Invalid built-in component pin")
    for filename in (f"{name}.wasm", f"{name}.{digest.removeprefix('sha256:')}.wasm"):
        path = directory / filename
        if path.is_file():
            data = path.read_bytes()
            if artifact_digest(data) == digest:
                return data
    return None


def monitor_stage_allowed(*, shadow: bool):
    """Apply the same promotion gate to inspection, launch and materialization."""
    if shadow:
        return LibraryComponent.stage.in_(SHADOW_STAGES)
    live_approved = exists(
        select(ComponentPromotion.id).where(
            ComponentPromotion.component_id == LibraryComponent.id,
            ComponentPromotion.to_stage == "reviewed",
            ComponentPromotion.target == "live",
            ComponentPromotion.state == "approved",
        )
    )
    return or_(
        LibraryComponent.stage == "live",
        (LibraryComponent.stage == "reviewed") & live_approved,
    )


async def monitor_artifact(
    session: AsyncSession, name: str, digest: str, *, shadow: bool
) -> bytes | None:
    stmt = (
        select(LibraryComponent.wasm)
        .where(
            LibraryComponent.name == name,
            LibraryComponent.wasm_digest == digest,
            LibraryComponent.build_state == "built",
            monitor_stage_allowed(shadow=shadow),
            LibraryComponent.wasm.is_not(None),
        )
        .limit(1)
    )
    wasm = (await session.execute(stmt)).scalar_one_or_none()
    if wasm is not None and artifact_digest(wasm) != digest:
        raise ValueError(f"Component {name!r} digest mismatch.")
    return wasm
