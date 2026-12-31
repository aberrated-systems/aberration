# Agents

An agent is a program—such as the built-in server assistant, an external coding agent over MCP, or an automation script using the SDK—that inspects telemetry, builds and replays WebAssembly detection graphs, answers member questions and manages monitors through the API.

## Create an agent key

Under **Settings → Account → Agents** (requires **Manage members**), create a named key and choose its monitor-start permission:

- The secret (`offkey_…`) is displayed **once** upon creation. Only a cryptographic digest is stored, so lost keys are revoked and replaced rather than recovered.
- Clicking **Revoke** invalidates the key immediately on its next request while leaving any monitors it already started running.

## Permissions and guardrails

Agent keys hold no member role. A key created in Settings can inspect catalogue devices, readings, statistical profiles, measurements, monitors, evidence, alarms, component library items, saved graphs and Dojo datasets (except [hidden holdout labels](dojo.md#holdout-labels-for-agent-evaluation)). It can write, compile and replay components and multi-node graphs, propose dataset labels, request component reviews and reply to chats assigned to it.

For an independent assessment, issue a [blind review key](../reference/backend-api.md#blind-review) through the API. It can inspect one comparison and record one recommendation before seeing the designer's conclusions. Its scope is fixed.

For ordinary keys, members can change the monitor startup grant at any time.

| Grant | API value | Permitted monitor actions |
| --- | --- | --- |
| **Proposes only** | `nothing` | Cannot start or stop monitors. Shares tested graphs in Chat or saves them to **Saved graphs** for a member to review and start. |
| **Starts in shadow** | `shadow` | May start **shadow** monitors (`shadow: true`) and stop shadow monitors started by the same key (with a mandatory explanation note). |
| **Starts live** | `live` | May start **shadow** or **live** monitors (subject to component `live` review gates and exclusive reading claims), and may stop shadow monitors started by the same key. |

| Hard boundaries enforced on every agent key |
| --- |
| Cannot stop, rename, replace or delete **live** monitors, or stop shadow monitors started by another key or member. |
| Cannot approve or decline component promotion reviews, delete saved graphs, or alter promotion policy rules. |
| Cannot modify sources, credentials, push tokens, recording policies, confirmed dataset labels, alarms, members, roles or agent keys. |
| Cannot read labels or label-scored metrics on datasets where a member enabled **Hide labels from agents**. |
| Cannot call newly added API endpoints unless those endpoints are explicitly marked open to agent keys. |

Key creation, permission changes, revocations and agent-initiated monitor starts and stops are recorded in audit and monitor history.

## Chat with an agent

Click **New chat** in the sidebar (`/chat`, requires **Manage monitors**)—or click **Ask about this** / **Ask in chat** on any source, monitor, dataset, saved graph or device page—to collaborate with an agent directly in the web app.

### Referencing workspace items with `@`

Type `@` in the message box to attach live context from anywhere in the installation (filterable with prefixes such as `@reading:`, `@monitor:`, `@dataset:`, `@component:`, `@graph:`, `@device:`, `@group:`, `@broker:` or `@health` for an overall system health snapshot). Attached items travel as structured references so the agent inspects the exact entities you mean without ambiguity.

### Choosing who answers

Use the responder selector beneath the message box (**Answered by …**) to pick between two execution modes (switchable mid-conversation):

- **Assistant (on the server):** runs directly inside `core` using the operator's `ANTHROPIC_API_KEY` and `ASSISTANT_MODEL`. It inspects data, writes and compiles Rust components, replays graphs and presents tested monitor cards in chat, acting with propose-only safety so you choose whether to launch in shadow or live. (Disabled automatically when `ANTHROPIC_API_KEY` is unset.)
- **Your own agent (over MCP):** routes the conversation to any organization agent key you select—for example Claude Code or Codex running on your workstation. Your external agent polls or checks `list_conversations`, reads structured messages via `read_conversation` and posts rich replies via `reply_to_conversation`.

Consumer chat subscriptions (Claude.ai or ChatGPT web logins) cannot be used directly by third-party servers; connect a local CLI agent such as Claude Code or Codex via an MCP key instead, or configure `ANTHROPIC_API_KEY` on the server.

### Interactive cards in replies

Agent replies can embed rich, actionable artifacts alongside plain text:

- **Steps:** a collapsible trace of every tool call the agent executed.
- **Component cards:** newly written Rust components with build logs, port definitions, expandable `src/lib.rs` source and inline **Request / Approve review** controls.
- **Replay cards:** input/output envelope plots, firing timestamps and reasons, and per-tick WebAssembly instruction fuel charts.
- **Graph cards:** an inline SVG preview of a complete `aberration.graph/1` pipeline with component approval status and replay metrics (ticks, firings/day, precision, recall and median detection delay). Click **Inspect** or **Start monitor** to open a full-screen graph inspector where you can approve waiting components and start the monitor in shadow or live mode without leaving the chat, or **Edit in Designs** to open it in the [Composer](composer.md).
- **Choices:** structured multiple-choice prompts you can answer with a single click.

Each member sees only their own conversations; an external agent key sees only conversations assigned to it. Deleting a conversation leaves any components, saved graphs or monitors created during it intact.

## Connect over MCP

External MCP clients connect over stateless streamable HTTP using an agent key as a bearer token:

```json
{
  "mcpServers": {
    "aberration": {
      "type": "http",
      "url": "https://<dashboard>/api/v1/mcp",
      "headers": { "Authorization": "Bearer offkey_…" }
    }
  }
}
```

In a typical autonomous workflow, an MCP agent:

1. Calls `get_access` and `get_system_health` (or `list_devices`, `list_readings`, `profile_reading` and `get_values`) to understand cadence, seasonality, noise and capacity.
2. Calls `read_library` (including `host_models=true`, and `download_host_model` if weights are uncached) to inspect built-in WebAssembly and remote inference components.
3. Optionally reads `get_component_template`, calls `write_component` to compile custom Rust detection logic in the server sandbox in ~1 second, and runs `replay_component` to promote the draft to `tested`.
4. Assembles an `aberration.graph/1` pipeline and calls `replay_graph`—optionally passing synthetic `faults` to evaluate recall and detection delay on recorded history. Check input coverage and inspect per-sensor `attributions`.
5. Saves the graph (`save_graph`), requests promotion review (`request_component_review`), replies in Chat (`reply_to_conversation`), or starts a shadow/live monitor (`start_component_graph_monitor`).

Every MCP tool and its underlying REST route are listed under [MCP server for agents](../reference/backend-api.md#mcp-server-for-agents).

### Build a first graph over MCP

Choose a built WebAssembly component from `read_library` or compile one with
`write_component`. For a rule, use `Role::Rule` with `PortType::Event`. A terminal
event counts as a firing. Use `Role::PostProcessing` to emit a
`PortType::Alarm` with evidence bounds.

Read the input names from `card.inputs`. For a component with two inputs named
`flow` and `speed`, call `get_graph_template` with the component's `id` and the
reading IDs from `list_readings`. Replace the example IDs with yours.

```json
{
  "component_id": "<component id>",
  "bindings": {"flow": "pump-flow", "speed": "pump-speed"}
}
```

Pass the result to [`validate_graph`](../reference/backend-api.md#check-a-graph-before-replay).
Read any warnings, then pass the same arguments to `replay_graph`.
The template includes a pinned graph with
default settings and a list of reading IDs for each input in `bindings`.
The graph's `reading` fields label each input. The separate `bindings` select
the recorded values. The template connects one reading to each `value` or
`features` port. For other port types, wire an upstream output of the same type.

To add another step, copy its `graph_pin` from `read_library` or
`write_component` into a node with a unique `id`. Its `component` combines
the name and `card.version` (for example `pump-rule@0.3.0`), and its `digest`
is the compiled `wasm_digest`. The library `id` identifies the source version
for API calls and for `parent_id` when writing a revision.

Before handing off a comparison, open both runs with `get_graph_run`.
Check [component eligibility](../reference/backend-api.md#check-component-eligibility-for-a-handoff).
For a private draft, use `replay_component` on recorded readings with the
intended settings and hold. After it passes, reopen the same run IDs and
check `component_eligibility.shadow_eligible` on both. The launcher must
also be able to open them with its own key.

## Script it with the SDK

Agents and engineers with code execution can run multi-step evaluations in a single Python or TypeScript script—looping across readings, sweeping component parameters or comparing candidate graphs—so only concise summary tables return to the model context.

Install the Python SDK (Python 3.12+, `httpx`):

```bash
pip install "aberration-sdk @ git+https://github.com/aberrated-systems/aberration#subdirectory=backend/libs/sdk"
export ABERRATION_URL=https://<dashboard>/api ABERRATION_KEY=offkey_…
```
For a saved graph with one input named `flow`, replace the graph and reading
IDs below with yours. Inspect [coverage](../reference/backend-api.md#graph-replay-coverage)
before treating a successful replay as evidence for the whole week.

```python
from aberration import Client

with Client() as client:
    graph = client.get_saved_graph("cooling-circuit")["graph"]
    run = client.replay_graph(graph, {"flow": ["pump/flow"]}, days=7)
    print(run["run_id"])
    coverage = run["coverage"]
    print(coverage["requested"], coverage["scored"])
    print(coverage["scored_ticks"], "of", run["ticks"], "executed ticks")
    for note in coverage["notes"]:
        print(note)
```

- **Full OpenAPI coverage:** every `/v1` operation (except raw `/v1/ingest` pushes) is a typed method on `Client` matching its OpenAPI `operationId`—such as `list_devices`, `profile_reading`, `list_components`, `create_component`, `build_component`, `replay_component`, `replay_component_graph`, `create_component_graph_monitor` and `query_alarms`. Return payloads are typed as `TypedDict` definitions in `aberration.api`, and HTTP errors raise `ApiError` with the server's message in `detail`.
- **Multi-call helpers:** `client.measurements(reading_id, start, end)` fetches all raw points across paginated cursors in chronological order; `client.replay_graph(graph, bindings, days=7, dataset_id=...)` wraps multi-node graph replay; and `client.wait_until(read, done, timeout=600)` polls asynchronous state cleanly.
- **Worked example:** [`compare_starters.py`](https://github.com/aberrated-systems/aberration/blob/main/backend/libs/sdk/examples/compare_starters.py) profiles a reading and benchmarks every built univariate library component over the same recorded week.
- **Zero-dependency TypeScript client:** [`aberration.ts`](https://github.com/aberrated-systems/aberration/blob/main/backend/libs/sdk/typescript/aberration.ts) provides the exact same generated methods and types in a single standalone file runnable directly on Node 22.6+ (`new Client({ url, key })`).

Both clients are generated directly from the gateway's OpenAPI schema and verified in CI on every API change.

## Review another agent’s replay

Keep the `run_id` from `replay_graph`. Another authorized agent can call
`get_graph_run` to see the graph, bindings, input digest, coverage and
results. To check a firing, ask for a few seconds of one or more ports.
The following example uses the Python client and a run ID from the first
agent. It inspects the firing port and the graph input named `flow`.

```python
with Client() as client:
    saved = client.get_graph_run(run_id)
    firings = saved["result"]["fired"]
    if firings:
        first = firings[0]
        page = client.get_graph_run_recording(
            run_id,
            start_ms=first["time"] - 2000,
            end_ms=first["time"] + 2000,
            ports=["flow", first["port"]],
        )
        print(page["ticks"])

    baseline = client.get_saved_graph("baseline")["graph"]
    comparison = client.replay_graph_run(run_id, {"graph": baseline})
    pair = client.compare_graph_runs(run_id, baseline_id=comparison["run_id"])
    print(pair["differences"], pair["episode_delta"])
```

`compare_graph_runs` checks access to both runs and requires the same frozen
snapshot. A matching CSV digest alone cannot verify the bindings. The episode
delta is selected minus baseline. A failed or truncated run, no scored time,
unknown model revisions, or different execution conditions leave it null. Inspect `differences` and
the two alarm summaries, then use `get_graph_run_recording` for exact ports.
The counts include unlabelled episodes. They cannot establish a false alarm rate.

The baseline needs the same input IDs, order and widths. Send an empty
object to repeat the original. Check [the saved run](../reference/backend-api.md#saved-graph-runs)
for the runtime revision and current label access before making a claim.

## Compare a replay with a shadow monitor

Use `get_monitor_evidence_window` with a monitor ID, inclusive `start` and
`end` times with UTC offsets and the replay alarm policy. The newest 50
observations are shown in order by default. Choose up to 200. Narrow the
window if `review.complete` is false. The scored fraction divides evaluated
seconds on this page by the full requested duration, both rounded to the
scoring clock in milliseconds. It is null for a point
query. A quiet tick only counts as evidence of silence when `evaluated` is
true. Check each observation's measurement times against its event and
storage times, then use `get_values` to inspect the readings.

First check the graph version, settings, bindings and hold policy on
`get_monitor` against the saved run. Then pass the replay's alarm policy
to `get_monitor_alarms`. Use the monitor's own observation window. For
example, after starting a shadow monitor and collecting evidence, use
the saved `run_id` and the shadow `monitor_id`.

```python
with Client() as client:
    replay = client.get_graph_run(run_id)["result"]
    trial = replay["alarms"]
    shadow = client.get_monitor_alarms(monitor_id, **trial["policy"])
    for report in (trial, shadow):
        print(report["start"], report["end"])
        print(report["count"], "episodes in", report["evaluated_seconds"], "seconds")
        print(report["episodes_per_day"], report["gap_seconds"], report["gaps"])
    print(shadow["muted_ticks"], "muted ticks in the evaluation")
    if not shadow["complete"]:
        print("Only the newest observations fit. Review a shorter window.")
```

Choose `alarm_policy` when you call `replay_graph`. For one-second
readings, a policy of `{"max_gap_ms": 1500, "warmup_ticks": 30}` excludes
the first 30 ticks and breaks an episode if the interval exceeds 1.5
seconds. Choose these values from the expected cadence and how long the
detector takes to learn. A quiet tick ends an episode. Check the
[episode rules](../reference/backend-api.md#comparing-alarm-episodes) and
the actual time covered before comparing rates. A null rate means there
was no measurable evaluation time. Unlabelled firings need investigation
before you can describe them as false alarms.

## Hand a monitor review to another agent

Use [`create_monitor_review`](../reference/backend-api.md#monitor-reviews) to
save the objective, constraints, how you compared the two runs, and the
shadow window. Cite exact times that support the rule and any that cast
doubt on it. The server checks the version and saves the observations
alongside your findings. Give the next reviewer the returned `id`. They
can work without your chat, even after the live observations expire.

For example, a second reviewer can check a reported startup alarm before
asking the operator for more data.

```python
with Client() as client:
    review = client.get_monitor_review(review_id)
    print(review["objective"], review["constraints"], review["protocol"])
    for case in review["cases"]:
        print(case["source"], case["stance"], case["finding"])
        print(case["observation"] if case["source"] == "shadow" else case["values"])
    print(review["recommendations"][-1], review["decision"])
```

Use `recommend_monitor_action` with the revision you read. Ask for more
data, propose a revision or request approval of the tested version. A
member records the decision. Starting a live monitor is a separate action.
