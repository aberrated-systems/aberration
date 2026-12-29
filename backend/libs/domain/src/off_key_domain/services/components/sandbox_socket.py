"""One bounded component job per local connection. Core handles model calls."""

import asyncio
import contextlib
from typing import Annotated, Any, Literal

from off_key_core.config.components import ComponentSettings
from off_key_core.schemas.components import MAX_SOURCE
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from ...errors import PayloadTooLargeError
from .sandbox import (
    MAX_HOST_CALLS,
    MAX_OUTPUT,
    MAX_WASM,
    Built,
    Ran,
    Sandbox,
    SandboxUnavailable,
)

MAX_FRAME = 96 << 20
UNAVAILABLE = "The component sandbox worker is unavailable. Ask your operator."
Wasm = Annotated[bytes, Field(min_length=1, max_length=MAX_WASM)]
ArtifactName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]


class Message(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        hide_input_in_errors=True,
        ser_json_bytes="base64",
        val_json_bytes="base64",
    )

    async def send(self, writer: asyncio.StreamWriter) -> None:
        body = self.model_dump_json().encode()
        if len(body) > MAX_FRAME:
            if isinstance(self, Readings):
                raise PayloadTooLargeError(
                    f"The replay job exceeds {MAX_FRAME >> 20} MiB. "
                    "Choose a shorter time range or use fewer components."
                )
            raise SandboxUnavailable("The component job exceeds the worker size limit.")
        writer.write(len(body).to_bytes(4))
        writer.write(body)
        await writer.drain()


async def receive(reader: asyncio.StreamReader) -> bytes:
    size = int.from_bytes(await reader.readexactly(4))
    if not 0 < size <= MAX_FRAME:
        raise ValueError("Invalid component job size")
    return await reader.readexactly(size)


class Ready(Message):
    operation: Literal["ready"] = "ready"


class Build(Message):
    operation: Literal["build"] = "build"
    source: str = Field(min_length=1, max_length=MAX_SOURCE)
    version: str = Field(pattern=r"^0\.[0-9]{1,10}\.0$")


class Readings(Message):
    csv: str
    fuel: int = Field(ge=1, le=10_000_000)

    @field_validator("csv")
    @classmethod
    def limit_readings(cls, csv: str) -> str:
        if len(csv) > MAX_OUTPUT:
            raise PayloadTooLargeError(
                f"The replay readings exceed {MAX_OUTPUT >> 20} MiB. "
                "Choose a shorter time range or use fewer readings."
            )
        return csv


class Replay(Readings):
    operation: Literal["replay"] = "replay"
    wasm: Wasm
    settings: dict[str, Any]


class Record(Readings):
    operation: Literal["record"] = "record"
    graph: dict[str, Any]
    artifacts: dict[ArtifactName, Wasm]
    host_calls: bool


Job = Ready | Build | Replay | Record
JOBS = TypeAdapter(Annotated[Job, Field(discriminator="operation")])


class Answer(Message):
    built: Built | None = None
    ran: Ran | None = None
    call: dict[str, Any] | None = None
    unavailable: bool = False


class ModelReply(Message):
    reply: dict[str, Any]


def deadline(settings: ComponentSettings, job: Job) -> float:
    if isinstance(job, Build):
        return settings.COMPONENT_BUILD_SECONDS + 25
    if isinstance(job, Readings):
        return settings.COMPONENT_REPLAY_SECONDS + 10
    return 10


class SocketSandbox(Sandbox):
    """Delegate all execution to the selected worker, including readiness."""

    async def _request(self, job: Job, handler=None) -> Answer:
        path = self.settings.COMPONENT_SANDBOX_SOCKET
        assert path is not None
        try:
            async with asyncio.timeout(deadline(self.settings, job)):
                reader, writer = await asyncio.open_unix_connection(path)
                try:
                    await job.send(writer)
                    for count in range(MAX_HOST_CALLS + 1):
                        answer = Answer.model_validate_json(await receive(reader))
                        if answer.unavailable:
                            raise SandboxUnavailable(UNAVAILABLE)
                        if answer.call is None:
                            return answer
                        if handler is None or count == MAX_HOST_CALLS:
                            raise SandboxUnavailable(UNAVAILABLE)
                        reply = await asyncio.to_thread(handler, answer.call)
                        await ModelReply(reply=reply).send(writer)
                finally:
                    if writer.transport.get_write_buffer_size():
                        writer.transport.abort()
                    else:
                        writer.close()
                        with contextlib.suppress(OSError):
                            await writer.wait_closed()
        except (OSError, EOFError, ValueError) as exc:
            raise SandboxUnavailable(UNAVAILABLE) from exc
        raise SandboxUnavailable(UNAVAILABLE)

    async def ready(self) -> None:
        await self._request(Ready())

    async def build(self, source: str, version: str) -> Built:
        answer = await self._request(Build(source=source, version=version))
        if answer.built is None:
            raise SandboxUnavailable(UNAVAILABLE)
        return answer.built

    async def replay(
        self, wasm: bytes, csv: str, settings: dict[str, Any], fuel: int
    ) -> Ran:
        answer = await self._request(
            Replay(wasm=wasm, csv=csv, settings=settings, fuel=fuel)
        )
        if answer.ran is None:
            raise SandboxUnavailable(UNAVAILABLE)
        return answer.ran

    async def replay_graph(
        self,
        graph: dict[str, Any],
        artifacts: dict[str, bytes],
        csv: str,
        fuel: int,
        *,
        host_call_handler=None,
    ) -> Ran:
        job = Record(
            graph=graph,
            artifacts=artifacts,
            csv=csv,
            fuel=fuel,
            host_calls=host_call_handler is not None,
        )
        answer = await self._request(job, host_call_handler)
        if answer.ran is None:
            raise SandboxUnavailable(UNAVAILABLE)
        return answer.ran
