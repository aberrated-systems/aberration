"""A containerized Core can only request sealed component operations."""

import asyncio
import json
import socket
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from off_key_core.config.components import ComponentSettings
from off_key_domain.errors import PayloadTooLargeError
from off_key_domain.services.components import sandbox, sandbox_socket, sandbox_worker
from off_key_domain.services.components.sandbox import (
    Built,
    Ran,
    Sandbox,
    SandboxUnavailable,
)
from off_key_domain.services.components.sandbox_socket import (
    MAX_FRAME,
    Answer,
    Ready,
    SocketSandbox,
    receive,
)
from off_key_domain.services.components.sandbox_worker import (
    _bound_socket,
    check,
    listen,
)

COMPONENTS = Path(__file__).parents[3] / "components"
WASM = b"\0asm\xff\x80"


@pytest.fixture
def path():
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory) / "worker.sock"


@pytest.fixture
def local():
    runner = Mock(spec=Sandbox)
    runner.settings = ComponentSettings(COMPONENTS_DIR=COMPONENTS)
    runner.build.return_value = Built(True, "", 0.1, WASM, {"title": "Template"})
    runner.replay.return_value = Ran([{"outputs": {"y": 6.0}}])
    runner.replay_graph.return_value = Ran(
        [{"format": "aberration.recording/1"}, {"ports": {"scale.y": 6.0}}]
    )
    return runner


@pytest.fixture
def client(path):
    return SocketSandbox(
        ComponentSettings(COMPONENTS_DIR=COMPONENTS, COMPONENT_SANDBOX_SOCKET=path)
    )


async def test_worker_checks_the_template_before_serving_and_from_core(
    local, path, client
):
    async with listen(local, path):
        assert path.stat().st_mode & 0o777 == 0o660
        assert local.replay_graph.await_count == 1
        await check(client)
        assert local.replay_graph.await_count == 2
        assert local.replay_graph.await_args.args[1] == {"template": WASM}
        assert local.replay.await_args.args[0] == WASM
        local.build.return_value = Built(False, "Compiler refused the draft.", 0.25)
        assert await client.build("draft", "0.12.0") == local.build.return_value
        local.build.assert_awaited_with("draft", "0.12.0")
    assert not path.exists()
    with pytest.raises(SandboxUnavailable):
        await client.build("draft", "0.12.0")


async def test_worker_relays_model_calls_to_core_and_preserves_partial_failure(
    local, path, client
):
    call = {"call": "forecast", "model": "chosen", "series": [[2.3]]}
    handler = Mock(return_value={"ok": True, "quantiles": [[[5.2]]]})
    stopped = Ran([{"time": 1000, "ports": {"a.x": None}}], "stopped at tick 1", 0.2)

    async def record(*args, host_call_handler):
        stdin = Mock(drain=AsyncMock())
        assert await sandbox._maybe_handle_host_call(
            json.dumps(call).encode(), stdin, host_call_handler, 0
        ) == (True, 1)
        assert json.loads(stdin.write.call_args.args[0]) == handler.return_value
        return stopped

    async with listen(local, path):
        local.replay_graph.side_effect = record
        result = await client.replay_graph(
            {}, {}, "time,x\n1000,2.3\n", 5000, host_call_handler=handler
        )
    handler.assert_called_once_with(call)
    assert result == stopped


async def test_worker_reclaims_a_socket_after_a_crash(local, path, client):
    with socket.socket(socket.AF_UNIX) as previous:
        previous.bind(str(path))
        previous.listen()
    async with listen(local, path):
        await client.ready()
    assert not path.exists()


async def test_worker_refuses_to_replace_an_existing_socket(local, path, client):
    async with listen(local, path):
        with pytest.raises(OSError):
            async with listen(local, path):
                pytest.fail("A second worker must not displace a running worker")
        await client.ready()


def test_second_worker_cannot_claim_a_socket_during_startup(path):
    with _bound_socket(path):
        inode = path.stat().st_ino
        with pytest.raises(OSError), _bound_socket(path):
            pytest.fail("A second worker must not displace a starting worker")
        assert path.stat().st_ino == inode


def test_worker_leaves_an_unrelated_listener_running(path):
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        inode = path.stat().st_ino
        with pytest.raises(OSError), _bound_socket(path):
            pytest.fail("A worker must not displace a listening socket")
        assert path.stat().st_ino == inode


def test_worker_leaves_files_and_symlinks_alone(path):
    path.write_text("keep")
    with pytest.raises(OSError), _bound_socket(path):
        pytest.fail("A worker must not replace a file")
    assert path.read_text() == "keep"
    path.unlink()
    other = path.with_name("other.sock")
    with socket.socket(socket.AF_UNIX) as previous:
        previous.bind(str(other))
    path.symlink_to(other)
    with pytest.raises(OSError), _bound_socket(path):
        pytest.fail("A worker must not replace a symlink")
    assert path.is_symlink() and other.is_socket()


async def test_worker_requires_a_private_directory_and_a_local_sandbox(
    local, path, client
):
    with pytest.raises(SandboxUnavailable, match="delegate"):
        async with listen(client, path):
            pytest.fail("A worker must not relay work to another worker")
    path.parent.chmod(0o770)
    with pytest.raises(SandboxUnavailable, match="private directory"):
        async with listen(local, path):
            pytest.fail("The socket directory must not allow group writes")
    local.ready.assert_not_called()


async def test_refuse_a_broken_worker_before_opening_its_socket(local, path):
    local.ready.side_effect = SandboxUnavailable("Cannot seal")
    with pytest.raises(SandboxUnavailable, match="Cannot seal"):
        async with listen(local, path):
            pytest.fail("A failed probe must not open the socket")
    assert not path.exists()
    local.ready.side_effect = None
    local.replay_graph.return_value = Ran(failure="Wrong component")
    with pytest.raises(SandboxUnavailable, match="graph replay"):
        async with listen(local, path):
            pytest.fail("A failed graph must not open the socket")
    assert not path.exists()


@pytest.mark.parametrize(
    "job",
    [
        {"operation": "build", "source": "src", "version": "0.1.0\n"},
        {"operation": "ready", "command": ["arbitrary"]},
        {
            "operation": "record",
            "graph": {},
            "artifacts": {"../file": "AAAA"},
            "host_calls": False,
            "csv": "",
            "fuel": 1000,
        },
        {
            "operation": "replay",
            "wasm": "AAAA",
            "csv": "",
            "settings": {},
            "fuel": 10_000_001,
        },
        {
            "operation": "replay",
            "wasm": "AAAA",
            "csv": "7" * 17,
            "settings": {},
            "fuel": 1000,
        },
        None,
    ],
)
async def test_untrusted_frames_cannot_change_worker_paths_or_limits(
    local, path, job, monkeypatch
):
    monkeypatch.setattr(sandbox_socket, "MAX_OUTPUT", 16)
    async with listen(local, path):
        local.reset_mock()
        reader, writer = await asyncio.open_unix_connection(path)
        try:
            data = json.dumps(job).encode()
            writer.write(
                (MAX_FRAME + 1).to_bytes(4)
                if job is None
                else len(data).to_bytes(4) + data
            )
            await writer.drain()
            assert Answer.model_validate_json(await receive(reader)).unavailable
            assert local.mock_calls == []
        finally:
            writer.close()


async def test_busy_worker_refuses_more_work_without_queuing_it(local, path, client):
    started = asyncio.Event()
    done = asyncio.Event()

    async def replay(*args):
        started.set()
        await done.wait()
        return Ran()

    async with listen(local, path):
        local.replay.side_effect = replay
        pending = asyncio.create_task(client.replay(WASM, "", {}, 1000))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            with pytest.raises(SandboxUnavailable):
                await client.ready()
        finally:
            done.set()
            await pending
        await client.ready()


async def test_stalled_worker_cannot_extend_the_replay_deadline(client, monkeypatch):
    sender, stalled = socket.socketpair()
    with stalled:
        sender.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        reader, writer = await asyncio.open_unix_connection(sock=sender)
        monkeypatch.setattr(
            asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer))
        )
        monkeypatch.setattr(sandbox_socket, "deadline", lambda *_: 0)
        with pytest.raises(SandboxUnavailable):
            await asyncio.wait_for(client.replay(WASM, "0" * (1 << 20), {}, 1000), 1)
        assert writer.transport.get_write_buffer_size() == 0


@pytest.mark.parametrize("invalid", [False, True])
async def test_worker_closes_a_stalled_response(local, path, monkeypatch, invalid):
    release = asyncio.Event()

    async def stalled(answer, writer):
        await release.wait()

    monkeypatch.setattr(Answer, "send", stalled)
    monkeypatch.setattr(sandbox_worker, "deadline", lambda *_: 0)
    async with listen(local, path):
        reader, writer = await asyncio.open_unix_connection(path)
        try:
            if invalid:
                writer.write((0).to_bytes(4))
            else:
                await Ready().send(writer)
            assert await asyncio.wait_for(reader.read(1), 2) == b""
        finally:
            release.set()
            writer.close()


@pytest.mark.parametrize("graph", [False, True])
async def test_oversized_readings_are_rejected_without_exposing_values(
    local, path, client, graph, monkeypatch
):
    async def replay(csv):
        if graph:
            await client.replay_graph({}, {}, csv, 1000)
        else:
            await client.replay(WASM, csv, {}, 1000)

    csv = "time,x\n1000,777\n"
    monkeypatch.setattr(sandbox_socket, "MAX_OUTPUT", len(csv))
    async with listen(local, path):
        await replay(csv)
    with pytest.raises(PayloadTooLargeError, match="shorter") as error:
        await replay(csv + "7")
    assert "777" not in str(error.value)
    assert error.value.__context__ is None


async def test_oversized_encoded_job_reports_the_replay_limit(
    local, path, client, monkeypatch
):
    monkeypatch.setattr(sandbox_socket, "MAX_FRAME", 128)
    async with listen(local, path):
        with pytest.raises(PayloadTooLargeError, match="shorter"):
            await client.replay_graph({"title": "a" * 128}, {}, "time,x\n1,2\n", 1000)


async def test_an_interrupted_probe_never_marks_the_worker_ready(tmp_path, monkeypatch):
    local = Sandbox(
        ComponentSettings(
            COMPONENTS_DIR=tmp_path / "components",
            COMPONENT_BUILD_DIR=tmp_path / "build",
            COMPONENT_HOST=tmp_path / "aberration-host",
        )
    )
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: name)
    monkeypatch.setattr(sandbox, "_find_tools", lambda: object())
    probe = AsyncMock(side_effect=[asyncio.CancelledError, OSError("no mounts")])
    monkeypatch.setattr(local, "_sealed", probe)
    with pytest.raises(asyncio.CancelledError):
        await local.ready()
    with pytest.raises(SandboxUnavailable):
        await local.ready()
    assert probe.await_count == 2


async def test_a_configured_worker_is_required_even_if_local_builds_are_possible(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("COMPONENT_SANDBOX_SOCKET", str(tmp_path / "absent.sock"))
    sandbox.get_component_settings.cache_clear()
    sandbox.get_sandbox.cache_clear()
    try:
        client = sandbox.get_sandbox()
        assert tmp_path / "absent.sock" == client.settings.COMPONENT_SANDBOX_SOCKET
        with pytest.raises(SandboxUnavailable, match="worker"):
            await client.ready()
    finally:
        sandbox.get_component_settings.cache_clear()
        sandbox.get_sandbox.cache_clear()
