# Agent implementation roadmap

The first milestone is a repeatable, browser-free answer to “Should this shadow
monitor go live?” Build the evidence path first, then use it to improve the
built-in harness and compare it with others. See the
[architecture decisions](agent-architecture.md) and
[benchmark design](agent-benchmark.md).

## What exists today

| Area | Starting point | Gap to check |
| --- | --- | --- |
| Access | Agent keys, per-route grants, generated Python and TypeScript clients, and [MCP tools](../reference/backend-api.md#mcp-server-for-agents). | Can each authorized task be completed without browser state or a member token? |
| Conversation | The gateway's `api/assistant.py` runs the hosted model. It shares `api/mcp_tools.py` with external agents. A member can switch responders. | Replies run in process. A chat summary cannot reconstruct all the work behind it. |
| Data | Devices, reading profiles, historical points, measurement and evidence cursors, monitor status and alarm tools. | One reading at a time gives little context about relationships, operating modes or periods when scoring stopped. |
| Experiments | Dojo datasets, faults and hidden labels. Pinned `aberration.graph/1` graphs can be saved, replayed and started. Rust components run as sandboxed WebAssembly. | [Saved graph runs](../reference/backend-api.md#saved-graph-runs) expose coverage, frozen inputs for comparisons and recorded ports. [Episode reviews](../reference/backend-api.md#comparing-alarm-episodes) use the same policy for replay and live evidence. [Monitor reviews](../reference/backend-api.md#monitor-reviews) preserve cited observations and a version-specific member decision. Exercise the full path with a scripted client. |

Use the running OpenAPI schema and MCP tool list to check availability. See
the [Dojo design](dojo.md) for the offline evaluation workflow.
For component graphs, start with `POST /v1/components/replay-graph` and
`POST /v1/monitors/component-graph`.

## First journey

Use the [cooling circuit](agent-architecture.md#what-success-looks-like) as
a small, reproducible fixture. Keep the fixture, expected facts and checks
independent of model output. Each step below can ship independently.

| Step | Work | Evidence of completion |
| --- | --- | --- |
| 1. Shadow firings | Reconcile RADAR's stored flags with the chart query and `get_monitor_alarms`. | A muted firing is visible to an agent, quiet rows stay out of the alarm view and no notification is raised. |
| 2. Replay coverage | Expose requested, available and evaluated ranges, limits, missing inputs and scored counts. | A short replay cannot support a claim about a whole week. The report explains why and how to inspect the uncovered period. |
| 3. Reproducible runs | Persist a graph run with immutable inputs, bindings, staleness policy, component digests, runtime revision and results. Expose bounded slices of its port recording. | A second key with appropriate access can reopen a run, inspect a step at a chosen time and compare the baseline on the same data. Hidden labels stay hidden. |
| 4. Comparable decisions | Give replay and live review a common definition of an episode and a common denominator for rates. Show gaps, muted firings and time actually scored. | A burst of repeated firings, a gap and a later firing yield explainable counts on both paths. Unlabelled periods have an alarm rate, with false alarm status unknown. |
| 5. Handoff | Link the objective, protocol, cases for and against, selected graph, shadow monitor and operator decision. | A second agent can review the first agent's work after the chat is gone. It can ask for more data, propose a revision or seek approval for the tested version. |

### Start here

Run `make test-agent-journey` in a dedicated local installation initialized with
`make local-init LOCAL_ARGS=--journey`. See [the local journey](agent-journey.md) for
setup and the separate model trial. The [cooling circuit](#test-the-whole-journey)
checks the handoff from recorded readings to a shadow monitor and a member
decision through public interfaces.

Step 5 is complete. A [monitor review](../reference/backend-api.md#monitor-reviews)
links the objective, constraints, protocol, baseline, selected run, cited cases,
shadow report and member decision. The server verifies the tested version and
captures the observations. A recommendation can ask for more data, suggest a
revision or request approval. A decision closes that review without starting a
monitor. See `test_monitor_reviews.py` for the HTTP and MCP handoff after chat
and evidence deletion, concurrent reviewers and changes to access.

Step 4 is complete. [Replay and monitor reviews](../reference/backend-api.md#comparing-alarm-episodes)
count terminal firing episodes, include muted decisions and divide by
evaluated time. The caller specifies warm-up and a maximum interval.
Unlabelled firings remain unclassified. See
`test_saved_replay_and_shadow_agree_on_episodes_and_scored_time` for the
same four episodes and six evaluated hours through both public interfaces.
`test_alarm_review.py` covers partial labels, missing evidence, mixed
muting, sequence resets and zero exposure.

Step 3 is complete. [Saved graph runs](../reference/backend-api.md#saved-graph-runs)
can be reopened, inspected and replayed on the same inputs through HTTP
and MCP. Start with `test_graph_run_reopens_after_source_changes_and_replays_identical_inputs`,
`test_recording_seeks_across_chunks_and_keeps_hold_policy` and
`test_graph_coverage_and_holdouts_over_http_and_mcp`. The current runtime
executes a comparison. The stored revision and original recording let an
investigator check what ran before.

Step 2 is complete. [Graph replay coverage](../reference/backend-api.md#graph-replay-coverage)
separates the request, available data, loaded inputs, executed ticks and
ticks eligible for label scoring. See
`test_graph_coverage_and_holdouts_over_http_and_mcp` and
`test_unobserved_incidents_are_not_misses_or_false_firings`.

Step 1 is complete. The [chart evidence query](../reference/backend-api.md#monitors-and-evidence)
includes muted firings without changing their flags. The database regression
is `test_chart_filters_raised_and_muted_firings_before_paging`. The MCP check
is `test_an_agent_reads_values_and_a_monitors_alarms`. As each step lands,
update this section with the proving test and next open question.

### Regression case for replay coverage

The default `COMPONENT_REPLAY_TICKS` budget is 200,000. The graph loader divides
it among bound columns. Three complete readings sampled once a second can
therefore supply only 66,666 recent values each, about 18.5 hours of a
requested week. Different rates can produce different start times per input.

The regression gives two inputs a budget of six values. One retains seconds
3, 4 and 5, the other 0, 2 and 4. A passing run executes five ticks but
only second 4 has both inputs. A label at seconds 0–1 is excluded and one
at 4–5 is caught. A one-second hold makes seconds 3, 4 and 5 eligible.
Hiding labels leaves identical coverage and removes the entire evaluation.

### Test the whole journey

Give a scripted client an ordinary key and a clean installation with recorded
readings. Have it discover the inputs, profile them, freeze a window, replay
two pinned graphs and inspect the results. Test faults on a separate copy.
Verify that a key restricted to proposals cannot start a monitor. Let an
authorized caller start the chosen graph in shadow. Feed a known event and
a quiet period. Check the resulting evidence through HTTP and MCP, then hand
the review to a different authorized client. A member decides what goes live.

Use public interfaces for the participant. Keep fixture setup and independent
assertions outside its credentials. This same journey gives the benchmark a
deterministic baseline before any model is involved.

## After the first journey

| Milestone | First delivery | Acceptance test |
| --- | --- | --- |
| Understand the installation | Batch profiles, synchronized windows and comparisons by mode or lag. Add chart references and exact values for selected points. | Distinguish delayed flow response from a restriction and flag stale input instead of inferring a fault. |
| Preserve knowledge | Versioned operator knowledge, measured facts, hypotheses and their evidence. | Correct a sensor description and identify which conclusions need review without erasing the original record. |
| Ship the reference harness | Separate the model adapter, context selection and investigation workflow from the gateway. Start with one bounded agent and add an example domain extension. | The bundled assistant and an external instance use the same public operations to complete the journey with the same grants. |
| Observe continuously | Scheduled reviews and event triggers backed by cursors, durable jobs, cancellation, limits and duplicate suppression. | Survive a restart, investigate an unusual quiet period once and keep RADAR operating through an assistant outage. |
| Compare independent harnesses | Run the reference harness and an outside implementation against the same versioned challenge. | Reproduce the scores and inspect each submitted monitor's successes and failures. |

## Decisions still open

- How long should recordings remain available? Weigh storage cost against
  reproducibility, tenant retention rules and the ability to regenerate a slice.
- Which operator approvals and data scopes are needed for unattended or remote
  work? Exercise revocation, provider egress and stale approvals before rollout.
- When should the reference harness move to its own repository? Try an
  independent client first and use actual release and extension needs to decide.
- Which incident costs, deadlines and minimum coverage should the first public
  challenge use? Validate the scoring rules with operators and baseline runs.
