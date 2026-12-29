"""Materialize pinned WebAssembly component artifacts for a live RADAR monitor.

Each node in an ``aberration.graph/1`` document names ``<name>@<version>`` and
its exact ``sha256:<hex>`` digest. Before starting ``aberration-host stream``,
RADAR populates a per-monitor directory with every referenced ``<name>.wasm``
from a local library directory (when already present with the exact digest) or
from the ``library_components`` table in Postgres, verifying every digest and
enforcing promotion stage rules.
"""

from pathlib import Path
from typing import Any

from off_key_core.components.artifacts import (
    LIVE_STAGES,
    SHADOW_STAGES,
    monitor_artifact,
    released_artifact,
    required_components,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def _copy_matching_from_fallback(
    needed: dict[str, str],
    target_dir: Path,
    fallback_dir: Path | None,
) -> dict[str, str]:
    target_dir.mkdir(parents=True, exist_ok=True)
    missing: dict[str, str] = {}
    for name, digest in needed.items():
        local = released_artifact(fallback_dir, name, digest)
        if local is not None:
            (target_dir / f"{name}.wasm").write_bytes(local)
            continue
        missing[name] = digest
    return missing


def _write_artifacts(target_dir: Path, artifacts: dict[str, bytes]) -> None:
    for name, wasm in artifacts.items():
        (target_dir / f"{name}.wasm").write_bytes(wasm)


async def materialize_graph_components(
    graph: dict[str, Any],
    target_dir: Path,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    fallback_dir: Path | None = None,
    allow_unreviewed: bool = False,
) -> Path:
    """Write every ``<name>.wasm`` referenced by ``graph`` into ``target_dir``.

    Checks ``fallback_dir`` first for an exact digest match (built-ins shipped
    in the image), then queries ``library_components`` in Postgres for built
    artifacts at an allowed promotion stage. Raises ``RuntimeError`` if any
    artifact is missing or fails digest verification.
    """
    import asyncio

    needed = required_components(graph)
    allowed_stages = SHADOW_STAGES if allow_unreviewed else LIVE_STAGES
    missing = await asyncio.to_thread(
        _copy_matching_from_fallback, needed, target_dir, fallback_dir
    )

    if not missing:
        return target_dir

    if session_factory is None:
        names = ", ".join(sorted(missing))
        raise RuntimeError(
            f"Missing component artifacts ({names}) and no database session available"
        )

    fetched: dict[str, bytes] = {}
    async with session_factory() as session:
        for name, digest in missing.items():
            try:
                wasm = await monitor_artifact(
                    session, name, digest, shadow=allow_unreviewed
                )
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
            if wasm is None:
                raise RuntimeError(
                    f"Component {name!r} ({digest}) is not available as a built "
                    f"artifact in allowed stages {list(allowed_stages)}"
                )
            fetched[name] = wasm

    await asyncio.to_thread(_write_artifacts, target_dir, fetched)
    return target_dir
