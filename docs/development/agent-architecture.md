# Agent-first architecture

Aberration should let an agent understand an unfamiliar installation, build a
monitor and come back later to judge whether it works. An independent team
should be able to outperform the built-in assistant using only public interfaces.

This page records the design decisions. The [implementation roadmap](agent-roadmap.md)
tracks what works and what to build next. The [agent guide](../user-guide/agents.md)
explains how to connect today.

## What success looks like

> Alert me if flow drops for the same pump speed. Normal changes in load are fine.

The assistant finds the flow, pump speed and pressure readings. It checks their
units, timing and gaps. It compares steady operation with startup and shutdown,
measures how long flow takes to respond, and asks the operator which losses
matter and how quickly to detect them.

It compares a simple baseline with a candidate on the same recorded windows.
It tests a gradual restriction on a separate copy and shows the operator the
most convincing counterexample to its recommendation. The operator can inspect
the graph, replay and readings, then authorize a shadow run.

A different agent can later answer **Should we take this monitor live?** It
recovers the objective and tested version, checks how much of each operating
mode was actually scored, and inspects quiet periods as well as muted firings.
If every firing occurred at startup, it can recommend another experiment. If
the pump barely ran, it can explain why the evidence is insufficient.

This is the reference journey for both the application and the
[public benchmark](agent-benchmark.md).

## Where decisions belong

A harness is the software that runs an agent. It decides which context and
tools to give a model, executes work and decides when to verify a result,
ask a person or stop. Switching models and switching harnesses are independent
choices.

| Layer | Responsibility |
| --- | --- |
| Domain services and RADAR | Define readings, alignment, graph execution, evidence, evaluation, permissions and the effects of commands. RADAR handles time-critical detection even when every assistant is offline. |
| Public HTTP API under `/v1` | Give authorized callers stable identities, structured results, validation errors and access to the full lifecycle of their work. |
| MCP and generated SDKs | Expose the same operations through discoverable tools and typed code. A tool can combine calls and summarize large results. The API enforces access on every call. |
| Harness | Select data, manage context, choose models, form hypotheses, design experiments, search for counterexamples and explain recommendations. |
| Operator interface | Let people supply objectives, inspect the same evidence, correct assumptions, authorize changes and intervene. |

**Keep shared meanings in the platform and competing strategies in harnesses.**
For example, the platform defines how to replay a pinned graph and count
alarm episodes. A harness can implement a private tool that proposes 30 graphs,
chooses test windows, runs replays through the SDK and returns three candidates.
Another harness can use a different search method. Both can cite the same
underlying runs. Neither needs database access.

### One installation, several harnesses

- **Built in.** Ship a useful open-source harness with the application. Keep it
  in this repository initially, with a separable runtime, model adapter and
  public client interface. It should also run independently with an agent key.
  Separate its repository when independent releases or contributors warrant it.
- **Extended by the operator.** Support authored equipment descriptions,
  units, operating modes, maintenance history, acceptable alarm rates and
  detection deadlines. Teams can add analytical tools or components, or replace
  the entire harness. Each level should work without requiring the next.
- **Independent or commercial.** A more sophisticated harness can live in a
  private repository and run alongside the installation or as a managed
  service. It can compete on evaluation, optimization and continuous review.
  It gets the same public capabilities and limits as any equally authorized
  third party. A missing capability becomes a public interface design question.

## How an agent sees data

Start with the objective and references the operator supplied. Progress from
an installation overview to a device, related readings, comparable periods
and exact observations. Do expensive calculations close to the data. Keep
compact results and retrievable references in the model's context.

| Question | Evidence the agent needs |
| --- | --- |
| What can I trust? | Physical meaning and units, measured cadence, missing or frozen values, delivery delay, coverage and gaps. |
| What is normal here? | Distributions, periodicity, changes, operating modes and representative windows in each mode. |
| Which readings move together? | Aligned series, lag, relationship by operating mode, sample count and examples that contradict the pattern. |
| Why did the monitor act or stay quiet? | Inputs and their timestamps, selected step outputs, forecasts, scores, decisions, muted firings, skipped observations and monitor health where available. |
| Can someone check this? | A shareable window with the same readings, graph version, numerical results and synchronized plots available to a human or multimodal model. |

Every bounded result should distinguish the **requested window** from the
**observed and scored windows**. Include resolution, counts, freshness,
alignment and hold policy, limits and a way to narrow or continue the query.
Preserve event time and arrival time. A historical calculation must respect
what would have been known at the decision time. A plot can suggest a pattern.
Verify it against the underlying values before making a numerical claim.

For unusual analyses, a harness can run code over authorized snapshots in an
isolated environment with resource and data access limits. Deployable steps
still pass the component contract, replay and review policy. An analytical
script has no authority to become a running detector.

## What survives a conversation

An investigation should be addressable by ID. Chat, scripts and the UI are
ways to work on it. Preserve the objective, hypotheses, data references,
protocol, attempted graphs, replay results, contradictory cases, recommendation,
decision and subsequent monitor evidence. A handoff should work with the chat
history removed and with a different model provider.

| Knowledge | How it changes |
| --- | --- |
| Operator statements, equipment relationships and objectives | Record author, scope, revision and corrections. Ask when a decision depends on an unknown cost or constraint. |
| Measured facts and incidents | Cite the source, time window, method and evidence. Keep confirmed incidents distinct from planted faults. |
| Hypotheses about behaviour | Record support, counterexamples and when to recheck. Correlation alone cannot establish physical cause. |
| Work in progress | Keep the current question, completed steps, outstanding approvals, budget and next action so another authorized worker can resume. |

Start with structured records and links. Apply access controls and retention
to the records and their references. Mark expired evidence as unavailable.
Treat imported text and telemetry as data. They cannot grant permissions or
override instructions. An investigation needs a record of actions and outcomes,
without requiring a model's private reasoning.

## Authority and continuous operation

Separate the ability to prepare a change from authority to execute it. A
proposal can contain the exact graph, bindings, settings, expected impact,
evidence and limits. Bind approval to that version. A material change requires
a fresh decision. Recheck permissions before execution and record who proposed,
approved and applied it. Limit which data a remote harness may read or send
to a provider. Preserve the operator's ability to stop work.

Support three ways to begin work. A person asks a question, a scheduled review
comes due, or a measurable change warrants investigation. Use incremental
reads and inexpensive summaries to spot stalled scoring, broken relationships,
bursts of alarms or unusual periods with no alarm. Group related triggers and
budget investigations. Model latency and outages must never block collection,
scoring or notifications.

## How to review a new feature

1. Can an authorized client discover, validate, execute and verify it with the
   frontend closed? Can it tell a refusal from missing data or partial success?
2. Can it recover from a timeout without duplicating effects? For long jobs,
   can it inspect progress, costs and limits, cancel, and resume or restart
   safely? Can it batch or page large reads and follow changes incrementally?
3. Can a second harness recover the relevant state and reproduce the claim?
   Can an operator inspect the same evidence and decide what happens next?
4. Can a deterministic client test the journey using ordinary credentials?
   Would an outside competitor have everything our own harness used?
