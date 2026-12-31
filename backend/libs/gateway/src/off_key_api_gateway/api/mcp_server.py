"""The gateway as an MCP server, at `/v1/mcp`.

An agent connects with its key and finds the operations a key may call as
tools (`mcp_tools`). A tool calls the gateway's own routes in-process, with the
key it was called with, so the routes go on deciding who may do what and how
often. Nothing here holds state between requests: every request carries its
key, and any replica answers it.
"""

import json
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import Any, cast

import httpx2
import mcp_types as types
from fastapi import FastAPI
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel.server import Server
from mcp.server.transport_security import TransportSecuritySettings
from off_key_core.auth.agents import AgentStarts
from off_key_core.config.logs import correlation_headers
from off_key_core.schemas.agents import AgentProfile
from pydantic import ValidationError
from starlette.datastructures import State
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from .mcp_tools import INSTRUCTIONS, TOOLS, Api, ApiRefusal, Tool
from .rate_limiter import client_ip

MCP_PATH = "/v1/mcp"


def _offered(tool: Tool, agent: AgentProfile) -> bool:
    if agent.blind_review is not None:
        return tool.name in {
            "get_monitor_review",
            "get_graph_run",
            "get_graph_run_recording",
            "get_monitor_alarms",
            "get_values",
            "recommend_monitor_action",
        }
    return agent.starts != AgentStarts.nothing or not tool.starts


def _caller(ctx: ServerRequestContext) -> State:
    """What the door left on the HTTP request, which is the only way in."""
    return cast(Request, ctx.request).state


async def _list_tools(
    ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
) -> types.ListToolsResult:
    agent = _caller(ctx).api.agent
    return types.ListToolsResult(
        tools=[
            types.Tool(
                name=tool.name,
                description=tool.description,
                input_schema=tool.schema(),
                annotations=types.ToolAnnotations(
                    read_only_hint=not tool.changes,
                    destructive_hint=tool.deletes,
                    open_world_hint=False,
                ),
            )
            for tool in TOOLS.values()
            if _offered(tool, agent)
        ]
    )


def _execution_error(name: str, result: Any) -> str | None:
    """Report failed executions while allowing callers to read their results."""
    if not isinstance(result, Mapping):
        return None
    if name == "write_component" and result.get("build_state") == "failed":
        return "Build failed. Check build_log and use the latest id as parent_id."
    if name in {
        "replay_component",
        "replay_graph",
        "replay_graph_run",
    } and not result.get("passed"):
        failure = result.get("failure")
        reason = failure["reason"] if failure else "Execution stopped early."
        return f"Replay failed after {result.get('ticks', 0)} ticks. {reason}"
    return None


def _answer(said: Any = None, *, error: str | None = None) -> types.CallToolResult:
    if error is not None:
        extra = (
            {k: v for k, v in said.items() if k != "error"}
            if isinstance(said, Mapping)
            else {}
        )
        said = {"error": error, **extra}
    text = said if isinstance(said, str) else json.dumps(said, separators=(",", ":"))
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)], is_error=error is not None
    )


def _problems(error: ValidationError) -> str:
    """Where each argument is wrong and how, without echoing what was sent."""
    return "; ".join(
        f"{'.'.join(str(part) for part in problem['loc']) or 'arguments'}: "
        f"{problem['msg']}"
        for problem in error.errors(include_url=False, include_input=False)
    )


async def _call_tool(
    ctx: ServerRequestContext, params: types.CallToolRequestParams
) -> types.CallToolResult:
    state = _caller(ctx)
    tool = TOOLS.get(params.name)
    if tool is None:
        return _answer(error=f"There is no tool called {params.name}")
    if not _offered(tool, state.api.agent):
        if state.api.agent.blind_review is not None:
            return _answer(error="This key can only assess its assigned review.")
        return _answer(
            error=f"This key may not start monitors, so {params.name} is not offered "
            "to it. Save the graph with save_graph and share it in the "
            "conversation so a member can start it. get_access says what the "
            "key may do.",
        )
    try:
        arguments = tool.arguments.model_validate(params.arguments or {})
    except ValidationError as error:
        return _answer(error=_problems(error))
    try:
        result = await tool.call(state.api, arguments)
    except ApiRefusal as refusal:
        # In the API's own words, which say what to change.
        return _answer(error=refusal.detail)
    return _answer(result, error=_execution_error(tool.name, result))


class _Door:
    """Let an agent's key in, and hand its request to the MCP server."""

    # The rate limiter names every route after its endpoint.
    __name__ = "mcp"

    def __init__(self, client: httpx2.AsyncClient, serve):
        self.client = client
        self.serve = serve

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope)
        # The routes count the calls of a tool against the agent's own address.
        headers = {"X-Forwarded-For": client_ip(request), **correlation_headers()}
        if authorization := request.headers.get("authorization"):
            headers["Authorization"] = authorization
        try:
            api = await Api.signed_in(self.client, headers)
        except ApiRefusal as refusal:
            answer = JSONResponse({"detail": refusal.detail}, refusal.status)
            if refusal.status == 401:
                answer.headers["WWW-Authenticate"] = "Bearer"
            if refusal.retry_after:
                answer.headers["Retry-After"] = refusal.retry_after
            await answer(scope, receive, send)
            return
        request.state.api = api
        await self.serve(scope, receive, send)


def add_mcp(app: FastAPI):
    """Add `/v1/mcp` to the gateway.

    Returns what the app's lifespan runs for as long as the app does.
    """
    server = Server(
        "off-key",
        title="Monitoring designs",
        instructions=INSTRUCTIONS,
        on_list_tools=_list_tools,
        on_call_tool=_call_tool,
    )
    # One JSON answer per request and no session, so a proxy has nothing to
    # hold open and replicas need not share anything. The key is the access
    # check; a browser cannot send it for another site, so the check on the
    # Host header has nothing to add behind a proxy that rewrites it.
    server.streamable_http_app(
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )
    sessions = server.session_manager
    client = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://gateway",
        # In-process calls: a proxy named in the environment is not for them,
        # and compressing an answer only to read it again costs for nothing.
        trust_env=False,
        headers={"Accept-Encoding": "identity"},
    )
    app.router.routes.append(
        Route(
            MCP_PATH, endpoint=_Door(client, sessions.handle_request), methods=["POST"]
        )
    )

    @asynccontextmanager
    async def running() -> AsyncGenerator[None]:
        async with client, sessions.run():
            yield

    return running
