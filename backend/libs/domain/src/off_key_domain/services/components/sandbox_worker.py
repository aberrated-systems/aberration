"""Serve a sealed Linux sandbox over a private Unix socket, or verify it."""

import argparse
import asyncio
import contextlib
import errno
import fcntl
import os
import signal
import socket
import stat
from hashlib import sha256
from pathlib import Path

from ...errors import PayloadTooLargeError
from .sandbox import Sandbox, SandboxUnavailable, get_sandbox
from .sandbox_socket import (
    JOBS,
    Answer,
    Build,
    Job,
    ModelReply,
    Ready,
    Replay,
    deadline,
    receive,
)


async def check(sandbox: Sandbox) -> None:
    """Prove that a template compiles and runs on both replay paths."""
    await sandbox.ready()
    root = sandbox.settings.COMPONENTS_DIR
    if not root or not sandbox.wit():
        raise SandboxUnavailable("The component template or WIT contract is missing.")
    source = (root / "template/src/lib.rs").read_text()
    built = await sandbox.build(source, "0.1.0")
    if not built.ok or not built.wasm:
        raise SandboxUnavailable(f"Cannot build the component template. {built.log}")
    csv = "time,x\n1000,3\n"
    settings = {"factor": 2}
    fuel = 10_000_000
    ran = await sandbox.replay(built.wasm, csv, settings, fuel)
    if ran.failure or len(ran.lines) != 1 or ran.lines[0].get("outputs") != {"y": 6.0}:
        raise SandboxUnavailable("The template failed single-component replay.")
    graph = {
        "format": "aberration.graph/1",
        "title": "Worker check",
        "inputs": [
            {"id": "x", "reading": {"source": "test", "entity": "test", "field": "x"}}
        ],
        "nodes": [
            {
                "id": "scale",
                "component": "template@0.1.0",
                "digest": "sha256:" + sha256(built.wasm).hexdigest(),
                "settings": settings,
            }
        ],
        "wires": [{"from": "x", "to": "scale.x"}],
    }
    recorded = await sandbox.replay_graph(graph, {"template": built.wasm}, csv, fuel)
    if (
        recorded.failure
        or len(recorded.lines) != 2
        or recorded.lines[0].get("format") != "aberration.recording/1"
        or recorded.lines[1].get("ports", {}).get("scale.y") != 6.0
    ):
        raise SandboxUnavailable("The template failed pinned graph replay.")


async def _run(sandbox: Sandbox, job: Job, reader, writer) -> Answer:
    if isinstance(job, Ready):
        await sandbox.ready()
        return Answer()
    if isinstance(job, Build):
        return Answer(built=await sandbox.build(job.source, job.version))
    if isinstance(job, Replay):
        return Answer(
            ran=await sandbox.replay(job.wasm, job.csv, job.settings, job.fuel)
        )

    async def host_call(message):
        await Answer(call=message).send(writer)
        return ModelReply.model_validate_json(await receive(reader)).reply

    ran = await sandbox.replay_graph(
        job.graph,
        job.artifacts,
        job.csv,
        job.fuel,
        host_call_handler=host_call if job.host_calls else None,
    )
    return Answer(ran=ran)


@contextlib.asynccontextmanager
async def listen(sandbox: Sandbox, path: Path):
    """Accept one bounded operation at a time after a full sealed check."""
    if sandbox.settings.COMPONENT_SANDBOX_SOCKET:
        raise SandboxUnavailable("A sandbox worker cannot delegate to another worker.")
    if not path.is_absolute() or path.parent.stat().st_mode & 0o022:
        raise SandboxUnavailable("Use an absolute socket path in a private directory.")
    await check(sandbox)
    busy = asyncio.Lock()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            if busy.locked():
                raise SandboxUnavailable("Busy")
            async with busy:
                async with asyncio.timeout(10):
                    job = JOBS.validate_json(await receive(reader))
                async with asyncio.timeout(deadline(sandbox.settings, job)):
                    answer = await _run(sandbox, job, reader, writer)
                    await answer.send(writer)
        except TimeoutError:
            writer.transport.abort()
        except (
            ValueError,
            EOFError,
            OSError,
            SandboxUnavailable,
            PayloadTooLargeError,
        ):
            try:
                async with asyncio.timeout(1):
                    await Answer(unavailable=True).send(writer)
            except OSError:
                writer.transport.abort()
        finally:
            writer.close()

    with _bound_socket(path) as sock:
        async with await asyncio.start_unix_server(serve, sock=sock):
            yield


def _unlink_if_unchanged(path: Path, entry: os.stat_result) -> None:
    with contextlib.suppress(FileNotFoundError):
        if os.path.samestat(entry, path.lstat()):
            path.unlink()


def _remove_stale_socket(path: Path) -> None:
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(entry.st_mode):
        return
    with socket.socket(socket.AF_UNIX) as probe:
        probe.setblocking(False)
        if probe.connect_ex(str(path)) == errno.ECONNREFUSED:
            _unlink_if_unchanged(path, entry)


@contextlib.contextmanager
def _bound_socket(path: Path):
    with (
        path.with_name(path.name + ".lock").open("a") as lock,
        socket.socket(socket.AF_UNIX) as sock,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _remove_stale_socket(path)
        sock.bind(str(path))
        entry = path.lstat()
        try:
            path.chmod(0o660)
            yield sock
        finally:
            _unlink_if_unchanged(path, entry)


async def _main(path: Path | None) -> None:
    sandbox = get_sandbox()
    if path is None:
        await check(sandbox)
        print("Component build, replay and pinned graph replay passed.")
        return
    if os.geteuid() == 0:
        raise SandboxUnavailable("Run the worker as an unprivileged user.")
    done = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, done.set)
    async with listen(sandbox, path):
        print(f"Component worker ready at {path}", flush=True)
        await done.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--listen", type=Path, help="Absolute path of the new Unix socket."
    )
    mode.add_argument(
        "--check", action="store_true", help="Verify the configured sandbox and exit."
    )
    try:
        asyncio.run(_main(parser.parse_args().listen))
    except (OSError, SandboxUnavailable) as exc:
        raise SystemExit(str(exc)) from exc
