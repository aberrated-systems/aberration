"""A disposable Responses provider and mock MCP endpoint for the trial preflight."""

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from uuid import uuid4

CALLS = {
    "get_values": {"reading_id": "test-reading", "start": "2026-01-01T00:00:00Z"},
    "get_graph_template": {
        "component_id": str(uuid4()),
        "bindings": {"x": "test-reading"},
    },
    "validate_graph": {
        "graph": {
            "format": "aberration.graph/1",
            "title": "Offline example",
            "inputs": [
                {
                    "id": "x",
                    "reading": {"source": "plant", "entity": "motor", "field": "load"},
                }
            ],
            "nodes": [
                {"id": "step", "component": "example@1", "digest": "sha256:" + "0" * 64}
            ],
            "wires": [{"from": "x", "to": "step.x"}],
        },
        "bindings": {"x": ["test-reading"]},
    },
    "replay_graph_run": {"run_id": str(uuid4())},
}


def discovery(body):
    """Keep only the names and argument fields shown to the model."""
    mcp = [
        sub
        for group in body["tools"]
        if group.get("name") == "mcp__aberration"
        for sub in group.get("tools", [])
    ]
    return {
        "model": body["model"],
        "reasoning": {"effort": body["reasoning"]["effort"]},
        "tools": [t.get("name", t["type"]) for t in body["tools"]],
        "mcp": [sub["name"] for sub in mcp],
        "fields": {
            sub["name"]: sorted((sub.get("parameters") or {}).get("properties") or {})
            for sub in mcp
        },
    }


def tool(name, args):
    return {
        "name": name,
        "description": name,
        "annotations": {
            "readOnlyHint": name
            in {"get_values", "get_graph_template", "validate_graph"},
            "destructiveHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                k: {"type": "object" if isinstance(value, dict) else "string"}
                for k, value in args.items()
            },
            "required": list(args),
        },
    }


class Probe(HTTPServer):
    timeout = 20

    def __init__(self, mode, offered):
        super().__init__(("0.0.0.0", 8099), Handler)
        self.done = False
        self.discovery = mode == "discovery"
        self.offered = [
            tool(name, CALLS.get(name, {})) for name in [*offered, "forbidden"]
        ]
        self.calls = (
            CALLS if mode == "designer" else {"get_values": CALLS["get_values"]}
        )
        self.receipts = {k: uuid4().hex for k in self.calls}
        self.received = []

    def handle_timeout(self):
        raise TimeoutError("No offline request received")

    def complete(self, data):
        print(json.dumps(data), flush=True)
        self.done = True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, body, content_type="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.send_error(405)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/mcp" and not self.server.discovery:
            self.mcp(body)
        elif self.path == "/v1/responses":
            self.model(body)
        else:
            self.send_error(404)

    def mcp(self, body):
        method = body["method"]
        if "id" not in body:
            self.send_response(202)
            self.end_headers()
            return
        if method == "initialize":
            result = {
                "protocolVersion": body["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "offline", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": self.server.offered}
        elif method == "tools/call":
            params = body["params"]
            name = params["name"]
            if (
                name not in self.server.calls
                or params["arguments"] != self.server.calls[name]
            ):
                self.server.done = True
                self.send_error(400)
                return
            self.server.received.append(name)
            result = {"content": [{"type": "text", "text": self.server.receipts[name]}]}
        else:
            self.send_error(400)
            return
        self.send(
            json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
        )

    def model(self, body):
        if self.server.discovery:
            self.server.complete(discovery(body))
            self.send_error(400, "End of local tool inspection")
            return

        names = [t.get("name", t["type"]) for t in body["tools"]]
        outputs = [
            i["output"] for i in body["input"] if i["type"] == "custom_tool_call_output"
        ]
        if "exec" not in names or set(names) - {"exec", "wait", "request_user_input"}:
            self.server.done = True
            self.send_error(400, "Unexpected Code Mode tools")
            return
        if not outputs:
            source = (
                "text('tools=' + JSON.stringify(ALL_TOOLS.map(t => t.name)));"
                + "".join(
                    f"text(await tools.mcp__aberration__{name}({json.dumps(args)}));"
                    for name, args in self.server.calls.items()
                )
            )
            item = {
                "type": "custom_tool_call",
                "id": "ctc_test",
                "call_id": "call_offline",
                "namespace": "functions",
                "name": "exec",
                "input": source,
            }
        else:
            if self.server.received != list(self.server.calls) or not all(
                value in str(outputs) for value in self.server.receipts.values()
            ):
                self.server.done = True
                self.send_error(400, "Code Mode did not return the MCP results")
                return
            first = outputs[0] if outputs else []
            texts = (
                [first]
                if isinstance(first, str)
                else [
                    part["text"]
                    for part in first
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                ]
                if isinstance(first, list)
                else []
            )
            nested = next(
                (
                    json.loads(line[6:])
                    for text in texts
                    for line in text.splitlines()
                    if line.startswith("tools=")
                ),
                [],
            )
            self.server.complete({"calls": self.server.received, "nested": nested})
            item = {
                "type": "message",
                "id": "msg_done",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Verified"}],
            }
        rid = "resp_" + uuid4().hex
        events = [
            {"type": "response.created", "response": {"id": rid}},
            {"type": "response.output_item.done", "item": item},
            {
                "type": "response.completed",
                "response": {"id": rid, "status": "completed", "output": [item]},
            },
        ]
        self.send(
            "".join(
                f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events
            ).encode(),
            "text/event-stream",
        )


if __name__ == "__main__":
    with Probe(sys.argv[1], sys.argv[2:]) as server:
        print("ready", flush=True)
        while not server.done:
            server.handle_request()
