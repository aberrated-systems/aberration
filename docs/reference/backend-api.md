# Backend API

The HTTP API under `/v1`, its `/v1/mcp` Model Context Protocol server, authentication rules and error model.

## Base URLs

| Service | Local base URL | Interactive OpenAPI UI |
| --- | --- | --- |
| Core API | `http://localhost:8000/v1` | `http://localhost:8000/docs` |

Deployed installations serve the gateway behind `/api` on the dashboard origin (`--root-path /api`), publishing the OpenAPI schema at `/api/openapi.json` and the interactive reference at `/api/docs`.

Every operation in `/api/openapi.json` carries a unique `operationId`, a plain-language summary, typed response schemas and explicit `bearerAuth` security declarations (enforced by `backend/tests/contracts/test_gateway_openapi.py`), allowing SDK generators and AI agents to consume the schema directly.

## Authentication overview

| Endpoint group | Credential | Access rule |
| --- | --- | --- |
| Authentication (`/v1/auth/*`) | None (or session cookie on `/refresh` and `/logout`) | Public |
| Demo status (`GET /v1/demo`) | None | Public capability check (contains no secrets) |
| Catalogue, devices, readings, monitors, alarms, datasets, chats, components | `Authorization: Bearer <member-jwt>` | Active, verified member; mutations (and Dojo reads) check role permissions |
| Agent-enabled `/v1/*` routes and `/v1/mcp` | `Authorization: Bearer offkey_…` | Permitted only on operations marked `x-agent-access` in OpenAPI |
| Push ingestion (`POST /v1/ingest*`) | `Authorization: Bearer offkey_ingest_…` | Scoped exclusively to one `push` catalogue source |
| Health and readiness (`/health`, `/ready*`) | None | Operational container probes outside `/v1` |

An installation running in [public demo](../operations/public-demo.md) mode (`DEMO_MODE=true`) additionally permits unauthenticated requests on an explicit read-only allowlist while rejecting all guest writes.

## Gateway API — `/v1`

### Public demo status

| Method | Path | Purpose | Access |
| --- | --- | --- | --- |
| `GET` | `/demo` | Public-access capability and data-source attribution (`enabled: false` on standard installations) | Public |

### Authentication

| Method | Path | Purpose | Key inputs |
| --- | --- | --- | --- |
| `POST` | `/auth/accept-invitation` | Activate an invited member account | Body: `token`, `password` |
| `POST` | `/auth/login` | Authenticate, mint a short-lived JWT and set the `HttpOnly` refresh cookie (`expires_in` and `session_expires_in` in seconds) | Body: `email`, `password`, optional `remember_me` (`30` days vs `12` hours) |
| `POST` | `/auth/password-reset` | Email a reset link if the account exists (returns identical response either way) | Body: `email` |
| `POST` | `/auth/password-reset/confirm` | Set a new password using a valid reset token | Body: `token`, `new_password` |
| `POST` | `/auth/refresh` | Mint a fresh JWT from the session cookie (rotates cookie daily without extending absolute expiry; `401` clears cookie) | Session cookie |
| `POST` | `/auth/logout` | Revoke the active bearer token and remembered session, then clear the cookie | Bearer token and/or session cookie |

```http
POST /v1/auth/login
Content-Type: application/json

{"email":"user@example.com","password":"<user-password>"}
```

```json
{
  "access_token": "<bearer-token>",
  "token_type": "bearer",
  "expires_in": 1800,
  "member_id": 7,
  "session_expires_in": 43200
}
```

### Membership

| Method | Path | Purpose | Access |
| --- | --- | --- | --- |
| `GET` | `/me` | Current member profile, role and effective permissions | Active member |
| `GET` | `/members` | List organization members | `manage_members` |
| `POST` | `/invitations` | Send or resend an email invitation (`email`, `role`) | `manage_members` |
| `PATCH` | `/members/{member_id}` | Update `role`, `is_active` or both | `manage_members` |
| `DELETE` | `/members/{member_id}` | Permanently remove a disabled member and their private favourites/sessions (`204`; `409` if still active) | `manage_members` |
| `GET` | `/permissions` | List all assignable role permissions with descriptions | Active member |
| `GET` | `/roles` | List roles, permissions and member counts | Active member |
| `POST` | `/roles` | Create a custom role (`name`, `permissions`) | `manage_members` |
| `PATCH` | `/roles/{role_id}` | Rename a custom role or replace its permissions | `manage_members` |
| `DELETE` | `/roles/{role_id}` | Delete an unassigned custom role (`204`) | `manage_members` |
| `GET` | `/agents` | List agent keys with trailing key hints and start grants | `manage_members` |
| `POST` | `/agents` | Create a named agent key with an optional `starts` grant or [blind review](#blind-review) brief. Returns the secret `key` once. | `manage_members` |
| `PATCH` | `/agents/{agent_id}` | Update an ordinary agent key's `starts` grant | `manage_members` |
| `DELETE` | `/agents/{agent_id}` | Revoke an agent key immediately (`204`); monitors it started keep running | `manage_members` |
| `GET` | `/agents/me` | Return the authenticated agent key's profile and `starts` grant | Agent key |

Active members hold five possible role permissions: `manage_sources`, `manage_monitors`, `manage_alarms`, `use_dojo` and `manage_members`. Built-in roles `admin` (Administrator, permanently holding all permissions) and `user` (Member) cannot be deleted, and any mutation that would leave no active member with `manage_members` returns `409`. See [Single organization](../single-organization.md).

#### Agent key authorization (`x-agent-access`)

Agent keys (`offkey_…`, excluding `offkey_ingest_…`) carry no member role. Every operation they may call is marked in OpenAPI with `x-agent-access` (enforced by `test_access_matrix.py`):

- **`any` (`OPEN_TO_AGENTS`)** allows ordinary agent keys. [Blind review keys](#blind-review) can only use the subset needed for their review. Ordinary keys may read devices, readings, profiles, measurements, monitors, evidence, alarms, component library versions, host models, saved graphs and Dojo datasets (with [holdout labels](../user-guide/dojo.md#holdout-labels-for-agent-evaluation) stripped when `labels_hidden` is true). They can compile and replay custom WebAssembly components and multi-node graphs, download host-model weights, create, export and inject faults into Dojo datasets, propose pending labels, delete only datasets the key itself created, request component reviews and read or reply to chats assigned to the key.
- **`start` (`STARTS_SERVICES`):** callable only when the key's `starts` grant is `shadow` or `live`. Covers `POST /monitors/component-graph` (keys with `starts: "shadow"` receive `403` unless `shadow: true`) and `POST /monitors/{monitor_id}/stop` (permitted **only** on shadow monitors started by the exact same agent key, with a non-empty `note`).

All other endpoints return `403` to agent keys, including stopping/renaming/deleting live monitors, approving component reviews, editing promotion policies, deleting saved graphs, and mutating sources, credentials, push tokens, confirmed labels, alarms, members, roles or keys.

### Devices and measurements

Devices and readings are addressed by their stable catalogue IDs (`devices[].id` and `readings[].id` from `GET /v1/catalogue`).

| Method | Path | Purpose | Key inputs |
| --- | --- | --- | --- |
| `GET` | `/devices` | List catalogue devices with `reading_ids`, `online` and `last_seen` | Query: optional `active` |
| `GET` | `/devices/{device_id}/readings` | List catalogue readings belonging to one device | Path: `device_id` |
| `GET` | `/readings/{reading_id}/measurements` | Raw recorded values (`float`, `bool` or `str` with `timestamp` event time and `received_at` receipt time) | Query: `limit`, cursor fields, `paginated` |
| `GET` | `/readings/{reading_id}/measurements/buckets` | Windowed history as epoch-aligned bucket averages/ranges (`view=auto`), spike-preserving raw samples (`view=raw`), or legacy extrema | Query: `start`, `end`, `buckets` (`10–2000`, default `600`), optional `view`, `window_ms` |
| `GET` | `/readings/{reading_id}/profile` | Statistical summary of cadence, coverage, range, daily/weekly rhythm, noise and autocorrelation | Query: `days` (`1–90`, default `14`) |

#### Bucketed history and measurement cursors

- **`GET /readings/{reading_id}/measurements/buckets`:** with `view=auto`, dense spans return epoch-aligned bucket means (`minimum`, `maximum`, `count`, `start`, `end`), falling back to raw samples over sparse spans. `view=raw` returns original points across the range (downsampling ultra-dense ranges to first, last, min and max per pixel column `column_ms` so spikes are never lost). Boolean readings always return raw `0.0` / `1.0` transitions.
- **Measurement cursors (`GET /readings/{reading_id}/measurements`):** pass `after_timestamp` for historical event-time pagination, or `after_created` + `after_event_timestamp` together for live ingestion-order streaming (never mix both cursor styles).

#### Statistical reading and dataset profiles

`GET /v1/readings/{reading_id}/profile?days=14` summarizes a reading in two bounded database queries without streaming millions of points to the client:

| Field | Meaning |
| --- | --- |
| `first`, `last`, `minimum`, `maximum` | Time span and value extrema across the window |
| `coverage`, `longest_outage_seconds` | Fraction of `bucket_seconds` intervals containing data (`0–1`) and longest gap |
| `daily_rhythm`, `weekly_rhythm` | Share of variance explained by hour-of-day (`>= 2` days) and weekday + hour (`>= 14` days) |
| `level_change` | Mean shift from first day to last day, in reading spreads |
| `recent.interval_seconds`, `recent.interval_p90_seconds` | Median and 90th-percentile inter-arrival time across up to 5,000 newest points |
| `recent.gaps`, `recent.longest_gap_seconds` | Count and max duration of pauses exceeding 5× the typical interval |
| `recent.mean`, `recent.spread`, `recent.median`, `recent.p05`, `recent.p95` | Recent distribution moments and quantiles |
| `recent.typical_change`, `recent.flat_share`, `recent.longest_flat_seconds` | Step-to-step volatility and constant-value stretches |
| `recent.distinct`, `recent.levels` | Distinct value count (plus exact values when `<= 10`) |
| `autocorrelation` | Two-scale ACF/PACF grid (recent fine cadence and full-window buckets) reporting `suggested_lags`, `seasons` and `persistent` (`ACF > 0.7` at lag 20) |

Dojo datasets expose equivalent profiles via `GET /v1/dojo/datasets/{dataset_id}/series/{series_id}/profile` (up to 200,000 points, adding 48-bucket `shape` and `labelled_shift`) and `GET /v1/dojo/datasets/{dataset_id}/profile` (up to 1,000,000 points shared across series, adding cross-series `pairs` correlated `>= 0.5` with lead/lag offsets).

### Catalogue, recording and live views

The catalogue document contains `brokers` (`protocol`: `mqtt`, `http` or `push`), `devices`, `readings` and `groups`. On `push` connections, a reading's `topic` names its metric key (`metric` or `service/metric` on `POST /v1/ingest`, and `service/instance/metric{key=value,...}` on `POST /v1/ingest/otlp`).

| Method | Path | Purpose | Access |
| --- | --- | --- | --- |
| `GET` | `/catalogue` | Current catalogue document, revision, effective `runtime.bindings` and `can_edit` | Member |
| `PUT` | `/catalogue` | Save structural edits at `expected_revision` | `manage_sources` |
| `GET` | `/catalogue/revisions` | Historical catalogue revisions | Member |
| `POST` | `/brokers/check` | On-demand connectivity probe (`MQTT CONNECT` without subscribing, or one HTTP `GET`) | `manage_sources` |
| `POST` | `/brokers/{broker_id}/reconnect` | Force an immediate collector reconnect, resetting retry backoff | `manage_sources` |
| `GET` | `/source-credentials` | List envelope-encrypted source credential metadata (never secrets) | `manage_sources` |
| `PUT` | `/source-credentials/{credential_id}` | Create or replace an AES-256-GCM envelope-encrypted MQTT or HTTP credential | `manage_sources` |
| `DELETE` | `/source-credentials/{credential_id}` | Delete an unreferenced source credential (`204`) | `manage_sources` |
| `POST` | `/source-credentials/rotate-kek` | Re-wrap stored credential DEKs from `CREDENTIAL_ENCRYPTION_KEY_PREVIOUS` onto `CREDENTIAL_ENCRYPTION_KEY` | `manage_sources` |
| `POST` | `/sources/discover` | Bounded live payload inspection for an MQTT or HTTP source, inferring candidate devices, topics/paths and RFC 6901 JSON Pointers | `manage_sources` |
| `GET` | `/sources/{connection_id}/tokens` | List scoped push ingest tokens (metadata and 4-char hint only) | `manage_sources` |
| `POST` | `/sources/{connection_id}/tokens` | Mint a source-scoped push ingest token (`offkey_ingest_*`; raw secret returned once) | `manage_sources` |
| `DELETE` | `/sources/{connection_id}/tokens/{token_id}` | Revoke a push ingest token immediately (`204`) | `manage_sources` |
| `POST` | `/ingest` | Ingest a JSON or NDJSON sample batch for the token's `push` source; returns `200` after TimescaleDB commit, supports 24h `Idempotency-Key`, returns `503` + `Retry-After` under backpressure and `409` when recording is off | Scoped ingest token |
| `POST` | `/ingest/otlp` | Ingest an OTLP/HTTP JSON `ExportMetricsServiceRequest` (`gauge` / `sum`) through the same durable commit and backpressure path | Scoped ingest token |
| `PUT` | `/recording` | Apply recording policy changes for `reading_ids` or hierarchical `rule_changes` | `manage_sources` |
| `POST` | `/recording/preview` | Preview affected readings and active monitors that would stop | `manage_sources` |
| `POST` | `/recording/status` | Active recording state and latest values for `reading_ids` | Member |
| `GET` | `/recording/health` | Ordered server-side collection `diagnosis` plus raw collector diagnostics | Member |
| `GET` | `/storage` | TimescaleDB size, storage cap and retention policy status | Member |
| `GET` | `/live/measurements` | Poll active in-memory live preview samples after `after_sequence` (optionally scoped to `view_id`) | Member |
| `POST` | `/live/views` | Open a bounded 45-second in-memory live preview lease for `reading_ids` | `manage_sources` |
| `POST` | `/live/views/{view_id}/renew` | Renew an open live preview lease (optionally updating `reading_ids`) | `manage_sources` |
| `DELETE` | `/live/views/{view_id}` | Close a live preview immediately (`204`) | `manage_sources` |

### Monitors and evidence

Monitors are addressed everywhere by `monitor_id`; internal workload leases and process details remain private to the server.

| Method | Path | Purpose | Key inputs |
| --- | --- | --- | --- |
| `GET` | `/monitors` | List monitors with lifecycle stage, shadow flag, origin rationale and watched `reading_ids` | Optional `active` |
| `GET` | `/monitors/overview` | Workspace summary of monitors and selected monitor runtime status | Optional `selected_monitor_id` |
| `GET` | `/monitors/{monitor_id}` | Detailed monitor configuration (including pinned `component_graph` and `origin` history) | Path: `monitor_id` |
| `GET` | `/monitors/{monitor_id}/evidence-window` | Inspect scored time and quiet, excluded and firing observations | Required inclusive `start` and `end`, optional `max_gap_ms`, `warmup_ticks`, `limit` (1–200) |
| `GET` | `/monitors/{monitor_id}/alarms` | [Compare alarm episodes](#comparing-alarm-episodes) and gaps on live or shadow evidence | Optional `start`, `end`, `limit`, `max_gap_ms` and `warmup_ticks` |
| `POST` | `/monitors/component-graph` | Start a live or shadow monitor executing a pinned `aberration.graph/1` component graph (`201 Created`) | Body: `display_name`, `graph`, `bindings`, optional `max_stale_ms`, `shadow`, `fuel`, `rationale` |
| `PATCH` | `/monitors/{monitor_id}` | Rename a monitor | Body: `display_name` |
| `POST` | `/monitors/{monitor_id}/stop` | Stop a monitor and release its workload (`moves` to `/monitors/ended` with historical evidence intact) | Path: `monitor_id`, optional `note` (required for agent keys) |
| `DELETE` | `/monitors/{monitor_id}` | Remove a monitor (`204`); moves to `/monitors/ended` unless `erase=true` purges results immediately | Optional `erase` |
| `GET` | `/monitors/ended` | List stopped/removed monitors, newest ended first | `limit` (max `200`) |
| `GET` | `/monitors/{monitor_id}/data` | Preview counts of `alarms`, `results` and `runs` that erasing an ended monitor will delete (`409` if still running) | Path: `monitor_id` |
| `DELETE` | `/monitors/{monitor_id}/data` | Permanently erase an ended monitor's evidence, alarms and history | Path: `monitor_id` |
| `GET` | `/evidence` | Inference evidence rows covering one `reading_id` | `reading_id`, `limit` |
| `GET` | `/evidence/chart` | Cursor-paginated chart evidence (including port inputs, `forecasts`, `detector_results` attributions and `muted` shadow firings) | `device_id` or repeated `reading_id` (up to `200`), optional `monitor_id`, `alarm`, 4-part cursor, `limit` |

Starting a monitor via `POST /v1/monitors/component-graph`:

- `bindings` maps each graph input `id` to one or more recorded numeric catalogue `reading_id`s matching the input's lane count.
- **Live starts (`shadow: false`):** require `manage_monitors` (or an agent key with `starts: "live"`), claim all bound readings exclusively (`409` if another active live monitor already watches any of them), and require every custom component in `graph.nodes` to hold an approved `live` review (or match a shipped built-in digest).
- **Shadow starts (`shadow: true`):** share readings without exclusive claims, accept `tested`, `reviewed` and built-in components, write muted `monitoring_evidence` rows (`alarm: false, muted: true`, queryable via `GET /v1/evidence/chart?alarm=true`), and suppress `anomalies` rows, silence alarms and alert emails.
- Chart evidence forward cursors require all four fields together whenever paginating: `after_created`, `after_timestamp`, `after_monitor_id` and `after_sequence_number`.

On `/evidence/chart`, `alarm=true` selects both raised and muted firings
before applying the page limit. A shadow firing keeps `alarm=false` and
`muted=true` in the returned row. Use `alarm=false` for quiet observations
with both flags false. Omit the filter for all observations. Both evidence
routes expose `scorable` before applying the review warm-up. A null value
means eligibility is unknown.

### Favourites and alarms

| Method | Path | Purpose | Key inputs |
| --- | --- | --- | --- |
| `GET` | `/favorites` | List the current member's pinned items (`device`, `reading`, `monitor`), oldest first | Optional query: `kind` |
| `POST` | `/favorites` | Pin a device, reading or monitor (up to 256 per member; idempotent) | Body: `kind`, `id` |
| `DELETE` | `/favorites` | Unpin an item (`204`) | Query: `kind`, `id` |
| `GET` | `/alarms/count` | Count alarms | Optional query: `since` |
| `POST` | `/alarms/query` | Query Reporting alarms with catalogue labels, summary and per-reading counts (read-only; open to all members and agent keys) | Body: `reading_ids`, optional `reading_id`, `monitor_id`, `since`, `until`, `max_p_value`, `limit`, `before` |
| `GET` | `/alarms/{alarm_id}` | Single anomaly with full retained `monitoring_evidence` (including sensor `attributions`) | Path: `alarm_id` |
| `POST` | `/alarms/deletion-preview` | Freeze an exact matching deletion selection for 10 minutes (`manage_alarms`) | Body: `alarm_ids` or `query`, optional `exclude_ids` |
| `POST` | `/alarms/delete` | Atomically delete a previewed selection (`manage_alarms`; idempotent on retry) | Body: preview `token` |
| `GET` | `/alarms` | Newest alarms for a device, reading list or fleet | Query: `device_id` or repeated `reading_id` (up to `200`), optional `monitor_id`, `limit` |
| `POST` | `/alarms` | Record a manual alarm and queue alert email (`201`, `manage_alarms`) | Body: `reading_ids`, `timestamp`, `alarm_type`, `value`, optional `value_type` |
| `DELETE` | `/alarms/{alarm_id}` | Delete a single alarm (`204`, `manage_alarms`) | Path: `alarm_id` |

### Dojo datasets

Frozen offline datasets for benchmarking detection graphs independently of live retention. Every route under `/dojo` requires `use_dojo` for members (reads included) and is open to agent keys subject to holdout label rules.

| Method | Path | Purpose | Key inputs |
| --- | --- | --- | --- |
| `GET` | `/dojo/datasets` | List datasets, newest first, with member or agent creator metadata | `limit`, `offset`, optional `mine` |
| `POST` | `/dojo/datasets/csv` | Upload a wide or long CSV (`text/csv`, up to 100 MB, 64 series, 5,000,000 points) | Query: `name`, `layout` (`wide` or `long`), optional `timestamp_column`, `series_column`, `value_column`, `delimiter`, `filename`, `description`, `label_column` (`0`/`1` wide column), `hide_labels` (members only), `request_id` |
| `POST` | `/dojo/datasets/history` | Snapshot recorded catalogue readings over a time window into a frozen dataset | Body: `name`, `reading_ids`, `end`, optional `start`, `hide_labels` (members only), `request_id` |
| `POST` | `/dojo/datasets/{dataset_id}/faults` | Copy a dataset with up to 20 synthetic faults (`step`, `drift`, `gain`, `noise`, `spike`, `freeze`, `gap`, `out_of_range`), adding each fault as a non-overlapping label (`201`) | Body: `name`, optional `description`, `faults`, optional `end_at` |
| `GET` | `/dojo/datasets/{dataset_id}` | Dataset metadata, series list and `labels_hidden` flag | Path: `dataset_id` |
| `GET` | `/dojo/datasets/{dataset_id}/csv` | Stream dataset as wide CSV (`timestamp` + series columns, plus `0`/`1` label column when `include_labels=true`) | Path: `dataset_id`, optional `include_labels` (`403` to agent keys when `labels_hidden`) |
| `PATCH` | `/dojo/datasets/{dataset_id}` | Rename, update description, or toggle `labels_hidden` (members only for holdout toggle) | Body: `name`, `description`, `labels_hidden` |
| `DELETE` | `/dojo/datasets/{dataset_id}` | Delete a dataset and its points (`204`; agent keys may delete only datasets they created) | Path: `dataset_id` |
| `GET` | `/dojo/datasets/{dataset_id}/series/{series_id}/points` | Paginated chronological points of one series | `after`, `limit` (max `10,000`) |
| `GET` | `/dojo/datasets/{dataset_id}/profile` | Multi-series dataset summary, correlated pairs and label summary | Path: `dataset_id` |
| `GET` | `/dojo/datasets/{dataset_id}/series/{series_id}/profile` | Single-series statistical and ACF/PACF profile | Path: `dataset_id`, `series_id` |
| `GET` | `/dojo/datasets/{dataset_id}/labels` | Confirmed anomaly labels ordered by `start_at` (empty list for agent keys when `labels_hidden`) | Path: `dataset_id` |
| `GET` | `/dojo/datasets/{dataset_id}/label-suggestions` | Candidate label episodes derived from live monitor alarms during a history copy's window | Optional `gap_seconds` (default `600`) |
| `POST` | `/dojo/datasets/{dataset_id}/labels` | Add one confirmed non-overlapping anomaly label (members only) | Body: `start_at`, `end_at`, optional `note` |
| `POST` | `/dojo/datasets/{dataset_id}/labels/batch` | Atomically add up to 200 non-overlapping labels (`201`, dataset max 500; members only) | Body: `labels` |
| `GET` | `/dojo/datasets/{dataset_id}/pending-labels` | Pending label proposals awaiting member review | Path: `dataset_id` |
| `POST` | `/dojo/datasets/{dataset_id}/pending-labels` | Propose up to 200 candidate label intervals (open to agent keys unless `labels_hidden`) | Body: `labels`, optional `rule`, `replace` |
| `POST` | `/dojo/datasets/{dataset_id}/pending-labels/by-rule` | Propose intervals where a boolean expression over series holds (up to 200; open to agent keys unless `labels_hidden`) | Body: `condition`, optional `min_duration_seconds`, `merge_gap_seconds`, `note`, `replace` |
| `POST` | `/dojo/datasets/{dataset_id}/pending-labels/accept` | Promote selected pending proposals into confirmed labels (`201`, members only) | Body: `items` |
| `POST` | `/dojo/datasets/{dataset_id}/pending-labels/dismiss` | Dismiss pending label proposals (`204`, members only) | Body: `ids` |
| `PATCH` | `/dojo/datasets/{dataset_id}/labels/{label_id}` | Adjust a label's interval or note (members only) | Body: `start_at`, `end_at`, `note` |
| `DELETE` | `/dojo/datasets/{dataset_id}/labels/{label_id}` | Delete a confirmed label (`204`, members only) | Path: `dataset_id`, `label_id` |
| `POST` | `/dojo/deletions` | Bulk-delete up to 100 datasets (and legacy IDs) in one request, returning `deleted` and `refused` | Body: `dataset_ids`, optional `experiment_ids` |

To evaluate a detection graph against a Dojo dataset (including coverage, recall, detection delay and multivariate attributions), call `POST /v1/components/replay-graph` with `dataset_id`.

### Chats

Interactive design conversations between a member (`manage_monitors`) and either the server-hosted assistant (`ANTHROPIC_API_KEY`) or an external agent key over MCP.

| Method | Path | Purpose | Key inputs |
| --- | --- | --- | --- |
| `GET` | `/conversations/assistant` | Availability, configured model and disabled reason for the hosted assistant | — |
| `GET` | `/conversations/agents` | Organization agent keys available to answer conversations | — |
| `GET` | `/conversations` | Caller's conversations (member's own, or conversations assigned to an agent key), newest first | — |
| `POST` | `/conversations` | Start a conversation (immediately triggers hosted assistant reply when `responder: "assistant"` and `message` is supplied) | Body: optional `title`, `responder` (`assistant` or `agent`), `agent_id`, optional `message` |
| `GET` | `/conversations/{conversation_id}` | Conversation metadata and ordered messages (open to assigned agent key) | Optional query: `after` |
| `POST` | `/conversations/{conversation_id}/messages` | Append a message as the member or assigned agent key (`409` while hosted assistant is `working`) | Body: `parts` (`1–12` items: `text`, `readings`, `references`, `component`, `replay`, `graph`, `choices`, `steps`) |
| `PATCH` | `/conversations/{conversation_id}` | Rename conversation or switch responder (`assistant` ↔ `agent`) | Body: optional `title`, `responder`, `agent_id` |
| `DELETE` | `/conversations/{conversation_id}` | Delete conversation and messages (components, saved graphs and monitors created during it remain) | — |

Conversation `state` transitions through `waiting` (awaiting external agent reply), `working` (hosted assistant executing tool turns, timed out after `ASSISTANT_RUN_MINUTES`), `idle` (agent replied) and `failed` (with plain-text `problem`).

### Component library and saved graphs

Members (`manage_monitors`) and agent keys author single-file Rust WebAssembly components (`components/wit/component.wit`), compile and replay them through the [optional sealed component worker](../operations/deployment-modes.md#component-builds-and-replays), manage saved `aberration.graph/1` pipelines, and govern promotion to `shadow` and `live` monitors.

| Method | Path | Purpose | Key inputs |
| --- | --- | --- | --- |
| `GET` | `/components` | List library component versions (members see all; keys see their own drafts plus all versions past draft) | Optional query: `name`, `stage` |
| `GET` | `/components/template` | Starter `src/lib.rs`, WIT contract and sandbox host rules | — |
| `GET` | `/components/host-models` | Host-backed built-in components (`timestral-forecaster@0.1.0`, `window-scorer@0.1.0`) with digests and live inference readiness | — |
| `POST` | `/components/host-models/download` | Trigger background weight download for a checkpoint on the forecast service (`202 Accepted`) | Body: `model` |
| `POST` | `/components/validate-graph` | [Check a graph](#check-a-graph-before-replay) without running it | `graph`, `bindings`, optional `dataset_id` |
| `POST` | `/components/replay-graph` | Replay a pinned `aberration.graph/1` graph and report [coverage](#graph-replay-coverage) and visible label metrics | `graph` with `bindings` and optional `dataset_id` or `days` (1 to 14), or `graph` with `readings_csv`. Optional `max_stale_ms`, `include_recording` and [`alarm_policy`](#comparing-alarm-episodes) |
| `GET` | `/components/graph-runs/{run_id}` | Reopen a [saved run](#saved-graph-runs) with its pinned graph, input identity, runtime and result | `run_id` from a graph replay |
| `GET` | `/components/graph-runs/{run_id}/comparison` | Compare counts, timing and gaps for two distinct runs on one frozen snapshot | Required `baseline_id` |
| `GET` | `/components/graph-runs/{run_id}/recording` | Read a time slice of the recorded ports | Optional `start_ms`, `end_ms`, repeated `ports` and `limit` |
| `POST` | `/components/graph-runs/{run_id}/replay` | Create a run on the frozen inputs of an earlier run | Send `{}` to repeat the original or `{"graph": ...}` for a comparison |
| `POST` | `/components/monitor-reviews` | Create a [monitor review](#monitor-reviews) with saved observations | Objective, constraints, protocol, two run IDs, shadow monitor and window, cases and recommendation |
| `GET` | `/components/monitor-reviews/{review_id}` | Reopen the evidence, recommendations and decision | Review ID |
| `POST` | `/components/monitor-reviews/{review_id}/recommendations` | Append a recommendation to an open review | `expected_revision`, `action`, `note` |
| `POST` | `/components/monitor-reviews/{review_id}/decision` | Record a member decision and close the review | `expected_revision`, `version_digest`, `outcome`, `note` |
| `GET` | `/components/graphs` | List saved workspace component graphs, newest updated first | — |
| `POST` | `/components/graphs` | Save a component graph (`aberration.graph/1`) and optional canvas `layout` | Body: `name`, optional `description`, `graph`, optional `layout` |
| `GET` | `/components/graphs/{graph_id}` | Read one saved component graph and layout | — |
| `PUT` | `/components/graphs/{graph_id}` | Update a saved component graph, metadata or layout | Body: optional `name`, `description`, `graph`, `layout` |
| `DELETE` | `/components/graphs/{graph_id}` | Delete a saved component graph (members only) | — |
| `POST` | `/components` | Create an immutable component draft (`id = sha256(name, source)`; existing `name` requires latest version as `parent_id`) | Body: `name`, `source`, optional `parent_id`, `conversation_id` |
| `GET` | `/components/{component_id}` | Component card, Rust source, parent diff, version lineage, replays and promotions | — |
| `POST` | `/components/{component_id}/build` | Compile draft in offline namespace sandbox (`200` with `build_log` on compile errors) | — |
| `POST` | `/components/{component_id}/replays` | Build if needed and replay over recorded readings; passing every tick promotes a `draft` to `tested` | Body: `reading_id` or `bindings`, `days` (`1–14`), `settings` |
| `GET` | `/components/{component_id}/replays/{replay_id}` | Replay summary, firing timestamps, bucketed port envelopes and per-tick fuel usage | — |
| `POST` | `/components/{component_id}/reviews` | Submit a `tested` version for promotion review (`shadow` or `live`) | Body: `target` (`shadow` or `live`), optional `note` |
| `POST` | `/components/{component_id}/reviews/{promotion_id}` | Approve or decline a `waiting` promotion review (members only; four-eyes enforced) | Body: `decision` (`approve` or `decline`), optional `note` |
| `GET` | `/component-policy` | Read component promotion policy rules and default level (`ask`) | — |
| `PUT` | `/component-policy` | Replace promotion policy rules (`manage_members`, members only) | Body: `rules` (`target`, optional `role` and `agent_id`, `level`: `ask`, `reviewer` or `automatic`) |

A review applies to its requested `target`. Read `state`, `decided_by` and `note` for the decision or the reason a member still needs to decide. A component's `reviewed_for` lists approved targets. Shadow approval alone never grants live execution. The obsolete `stub` field has been removed.

Promotion rules resolve by specificity (`+2` matching authoring `agent_id`, `+1` matching card `role`; fallback `ask`). When `level` is `reviewer` and `ANTHROPIC_API_KEY` is configured, `AnthropicComponentReviewer` audits the source and diff within size bounds, deferring to human `waiting` review if unconfigured or inconclusive.

### Check a graph before replay

Call `validate_graph` over MCP or send the same arguments to
`POST /v1/components/validate-graph`. A successful check returns
`valid: true`, `input_widths` by input ID, any `warnings` and
`component_eligibility`. The service reads component artifacts, cards,
promotion records and optional dataset metadata.
It never loads telemetry or labels, contacts a model, creates a dataset
or saves a run. Members need the same permissions as for replay.

- Include `format: "aberration.graph/1"`, `title`, `inputs`, `nodes` and
  `wires`. Use a unique ID for each input and node.
- Use `reading` for one value and `readings` for two or more. Each reading
  is an object such as `{"source":"plant","entity":"oven","field":"temp"}`.
  The replay CSV uses `x` for one value and `x[0]`, `x[1]`, … for several.
- Supply `bindings` keyed by graph input ID. Each value is an array of
  reading IDs in lane order, even for one reading. With `dataset_id`,
  the server checks each series ID, name or original reading ID against
  that dataset. Without it, the check covers binding shape only.
- Each node needs `id`, `component` and `digest` as separate fields. Build
  `component` from the name and the card's version, e.g. `rule@0.1.0`.
  Copy `wasm_digest` into `digest` for a compiled component. For a
  host-backed model, copy the component and digest from its host listing.
- Wire a graph input or node output to each input port exactly once,
  e.g. `{"from":"x","to":"rule.x"}`. The service checks for cycles,
  inaccessible builds and mismatched pins. It uses available cards to
  check versions, settings, port names, types and widths. For released
  Wasm files without separate cards, a warning names the component whose
  card the host will check at execution.

Fix the indicated fields on a 422 response. A successful check leaves
data availability, execution budgets, model readiness and component
initialization to replay. Replay checks the graph before freezing or
reopening inputs. The MCP tool checks it before creating a fault dataset.
A runtime failure still returns a [saved run](#saved-graph-runs).

### Check component eligibility for a handoff

Both `validate_graph` and `get_graph_run` return current `component_eligibility`.
A graph can validate and replay successfully with private drafts. The saved
run's `result` stays frozen while its component stages can change.

| Field | How to use it |
| --- | --- |
| `shadow_eligible` | All library pins have reached at least `tested`. Check the selected run and baseline before handing them to another key. |
| `live_eligible` | Every library pin is live or reviewed with approval for the live target. Shadow approval alone is insufficient. |
| `pins` | Each library version has a `component_id`, `name`, `wasm_digest`, `stage`, `shadow_action` and `live_action`. A null action means this pin meets the target's promotion requirement. |
| `unavailable_component_ids` | A saved library version no longer has a usable build. Check the version and build before retrying. Both eligibility flags are false. |

For `replay_component`, pass the exact component ID, settings, a mapping from
input port to recorded reading ID, and the intended `max_stale_ms`. Use zero
for no hold. Check `passed` and reopen the same run. For
`request_component_review`, specify the live target and check the returned
decision. A pending review still blocks live use.

Host built-ins and released artifacts require no library promotion and have
no entries in `pins`. The flags cover component promotion only. They grant
no permissions and do not verify current reading availability, external
models, monitor capacity or approval of a monitor. A separate launcher
should reopen both runs with its own credential before asking for consent.
An inaccessible draft still hides its run from other agents.

### Graph replay coverage

`POST /v1/components/replay-graph` and the MCP tool `replay_graph` return
the same `coverage` object. **A passing replay ran all loaded ticks.** Check
how much evidence those ticks represent before comparing detectors. All
windows give inclusive UTC bounds. They can span gaps and are null when
there are no observations at that stage.

| Field | What it measures |
| --- | --- |
| `coverage.requested` | The last `days` of history ending at request time, the stored dataset span, or the first to last inline CSV row. |
| `coverage.available` | First to last finite sample across any bound column within that request, before applying a budget. |
| `coverage.inputs` | Each column, such as `flow` or `pumps[0]`, with its binding, available and loaded ranges, raw `loaded_values`, `truncated` flag and executed `missing_ticks` after holding. |
| `start`, `end`, `coverage.loaded_ticks` | Bounds and count of rows sent to the host. Distinct sample times across all retained inputs form the rows. Inline CSV also keeps empty rows. |
| `coverage.executed`, `ticks` | Bounds and count of ticks the host returned. A failure can leave an unexecuted suffix. |
| `coverage.scored`, `coverage.scored_ticks` | Bounds and count of ticks after warm-up with every input finite after applying `max_stale_ms`. Missing inputs after warm-up count toward `coverage.incomplete_ticks`. |

For history the service divides `coverage.tick_limit` by the
number of bound columns and rounds down. Each column keeps its newest
`per_input_limit` values. `coverage.truncated` is true if any column lost
older values. At the default 200,000, three 1 Hz inputs can cover only about
18.5 hours of a week. A slower input can make the overall span look much longer.
Dojo datasets share one value budget across all columns. If the full input
would exceed it, select a smaller dataset.
Inline CSV over HTTP has a row limit and no per-input cap. Its first column
is `time` in increasing integer milliseconds, followed by the graph columns
in order. An empty cell supplies no value. A hold can reuse a previous
sample up to and including the specified age in milliseconds. By default
the host gets only samples at that tick.

For a port-by-port check, request `include_recording` over HTTP.
`fired_count` includes all terminal events across ports and lanes, even
during warm-up and on incomplete ticks. `fired` shows the first 200.
`fired_per_day` divides `coverage.scored_firings` by evaluated time in
days. Both daily rates are null for a failed replay or zero evaluated time. Use
[`alarms.episodes_per_day`](#comparing-alarm-episodes) for live comparisons.

When labels are visible, `label_evaluation.total_labels` counts intervals
containing at least one scored tick. A single tick qualifies a partially
observed interval. The rest appear in `excluded_labels` and contribute
neither catches nor misses. Delay runs from label start to the first
scored terminal firing inside it. Recall is null with no eligible labels.
`labelled_firing_fraction` is the share of scored events inside a visible
incident. `unmatched_firings` counts scored events outside those incidents.
Their status is unknown, so `precision` is null if any are unmatched.
Both fractions are null with no scored events. Hidden or absent labels
give a null `label_evaluation` and leave coverage unchanged.

Read `coverage.notes` for the cause of short coverage. To inspect an earlier
period, call `get_values` with `start` and `end`, or page a frozen series with
`get_dataset_values`. For recorded telemetry, copy a smaller window with
`POST /v1/dojo/datasets/history` and pass its `dataset_id` to `replay_graph`.
Allow for model warm-up when choosing the start of each window.

### Comparing alarm episodes

Use the `alarms` object from a replay and the result of
`GET /v1/monitors/{monitor_id}/alarms` (MCP `get_monitor_alarms`).
Both report **episodes per day of evaluated time**. Use the same policy for
both. Set it before inspecting the outcomes.

| Field | Default | Meaning |
| --- | --- | --- |
| `max_gap_ms` | 60000 | Longest interval that can count as evaluated, inclusive. Choose a value from 1 ms to one day based on the expected cadence and acceptable delay. |
| `warmup_ticks` | 0 | Exclude the first N executions from the start of the run. A live review uses the monitor's sequence number so moving the query window does not restart warm-up. |

Pass these fields inside `alarm_policy` on a graph replay and as query
parameters on the monitor. Each response records the values in `policy`.
Replaying a saved run inherits its policy. `max_stale_ms` separately
controls which measurements the graph receives. A gap does not reset the
detector or change its outputs.

#### What counts

1. A graph tick is eligible after the declared warm-up when all its inputs
   are finite after holding. RADAR also excludes ticks waiting for a model.
   Choose warm-up from the detector's needs. A quiet output alone cannot
   tell us whether a model has finished learning.
2. Count the interval between consecutive eligible ticks only when their
   sequence numbers are adjacent and their event times are at most
   `max_gap_ms` apart. A larger interval contributes no time, even at its
   edges. Sum these intervals for `evaluated_seconds`. A single observation
   contributes no duration. The review estimates coverage between observations.
3. One or more terminal events on a tick make one firing tick. A port
   connected to another step is intermediate. For example, a debounce step
   can suppress a rule's events. Only its final output counts. A raised or
   muted live decision counts the same way.
4. Consecutive eligible firing ticks form one episode. A quiet tick, an
   excluded tick, a break in sequence or an excessive interval ends it.
   Count episodes within the reviewed evidence. An episode already underway
   at the first included tick begins there for this report.
5. `episodes_per_day` is `count × 86400 / evaluated_seconds`. It is null
   without evaluated time or when replay fails. A quiet, continuously evaluated interval has
   rate zero. `false_alarms_per_day` stays null because the data has no
   intervals verified as normal. An absent incident label proves nothing
   about an alarm's correctness.

For example, consider hourly ticks with one warm-up tick and a one-hour
gap limit. The monitor has a firing during warm-up at hour 0, quiet ticks
at hours 1, 4 and 16, and eligible firings at 2, 3, 5, 12, 13 and 15.
A firing at 14 lacks an input. Hours 6 through 11 have no observations.
The four episodes are 2–3, 5, 12–13 and 15. The intervals 1–5, 12–13
and 15–16 contribute six hours. The other ten hours are uncovered.
The rate is 16 episodes per evaluated day. In shadow all eight firing
ticks are muted, six eligible and two excluded.

#### Inspect the evidence

- `start` and `end` bound the observations used, in UTC. `gap_seconds`
  and `evaluated_seconds` partition this span at millisecond resolution.
  Neither includes time before the first tick or after the last. Check
  these bounds against the request, especially on startup or after a failure.
- `ticks` splits into `evaluated_ticks`, `warmup_ticks`, `unavailable_ticks`
  and `unknown_ticks`. Warm-up takes precedence. Graph evidence recorded
  before eligibility was stored has unknown eligibility. Static and adaptive
  evidence rows represent actual inferences.
- `gap_count` includes excluded intervals. `gaps` lists the last 20 with
  reasons. Consecutive intervals through an excluded tick form one gap.
  `sequence_gap` covers missing or restarted sequences. `time_gap` means
  the time limit was exceeded.
- `firing_ticks` includes `muted_ticks`. `count` counts episodes and
  `listed` shows the latest 20, oldest first. Each gives the number of
  firing ticks (`results`), muted ticks, peak score, threshold when recorded
  and up to five leading attributions at that peak. `muted` is true when
  all firings in the episode were muted. `excluded_firing_ticks` and
  `excluded_muted_ticks` count decisions outside evaluation. `excluded`
  shows the latest 20 such firings.
- The live query accepts inclusive `start` and `end` with a time zone.
  `limit` selects the newest observations including quiet ones, default
  10,000 and maximum 200,000. `complete` means all retained rows in that
  window fit. If false, narrow the window or raise the limit. Adding counts
  from separate windows can double-count a continuing episode. A complete
  response can still have gaps or miss expired data.
- Use [chart evidence](#monitors-and-evidence) to inspect raw
  decisions and [saved port values](#inspect-a-time-window) to investigate
  intermediate events. The review covers detector evidence. Use
  `find_alarms` for silence alarms.

### Saved graph runs

Every graph replay that returns a result includes a `run_id`, even when the
host stopped early. Share that ID with another authorized caller. They can
inspect the result without the original chat, current sensor history or a
working model server. Editing a saved graph or changing labels leaves the
original run intact.

`get_graph_run` returns the pinned graph with its settings and component
digests, bindings, recorded port names, requester, creation time, fuel
budget, host version if reported and `runtime_revision` from
`OFF_KEY_REVISION` (`unknown` when unavailable). Its `result` includes the
original [coverage](#graph-replay-coverage), failure and firing summary.
The full NDJSON recording is available only in the initial response when
`include_recording` was requested. Saved port slices are available either way.

#### Inspect a time window

`get_graph_run_recording` accepts inclusive bounds in Unix milliseconds.
For example, to see a reading and the rule output around a firing, use
port names from the saved run and repeat the query parameter.

```http
GET /v1/components/graph-runs/{run_id}/recording?start_ms=1766000055000&end_ms=1766000057000&ports=temp&ports=spike.fired&limit=50
```

The response contains `ticks` in order with `time` and a `ports` object.
Omit `ports` for all recorded ports or specify up to 16. The default is
50 ticks, with a maximum of 200 and a 48,000-byte budget for tick data.
Pass `next_start_ms` as the next `start_ms`, keeping the same end and
ports, until it is null. A single tick that exceeds the budget returns
422 so the caller can narrow the selection. Only executed ticks have
port values. Held inputs appear as the host received them.

#### Compare on the same inputs

`replay_graph_run` uses the original selected measurements, timestamps,
bindings, tick budget, hold policy, alarm policy and label intervals. The server verifies
the SHA-256 digest of the reconstructed host CSV against `inputs_digest`
before execution. A mismatch returns 409. A replacement graph must have
the same input IDs, order and widths. The response has a new `run_id` and
its saved run names the previous one in `source_run_id`.

The current runtime runs the graph, so check both revisions and model
availability when interpreting differences. The snapshot contains data.
It does not archive a runtime image, WebAssembly binaries or remote model
weights. A failed replay can be repeated on all its loaded inputs even
when the original recording covers only a prefix.

#### Access and lifetime

- Graph runs use the component library's design permission. Members and
  hosted assistants acting for them also need `use_dojo` for dataset runs.
  A key that cannot read a referenced draft gets 404 for the run, its
  recording and attempts to reuse its inputs.
- The service freezes label intervals for scoring. When a member hides
  labels, keys receive no label evaluation on new runs, reopened results,
  comparisons or saved graph cards read back from conversations. Hiding
  labels cannot retract information already delivered to a caller.
- Deleting a Dojo dataset removes its snapshots, runs and recordings. A
  key can delete only a dataset it created when every run belongs to it
  and no monitor review references it.
  History and inline CSV runs persist independently of telemetry retention.
  There is currently no automatic expiry for them.

### Monitor reviews

Share a single review ID with another authorized agent or operator. The
review stands on its own after the conversation ends. It records what the
reviewer wanted to detect, how they tested it, which observations support
or challenge the selection, and what they recommend.

#### Prepare the evidence

1. Replay a pinned graph on reading history or a Dojo dataset with known
   reading IDs. Use `replay_graph_run` to run a baseline on the same frozen
   inputs. Two separate snapshots do not qualify even if their values match.
   Inline CSV has no verified connection to live readings.
2. Run the selected graph in shadow. The server checks its graph, ordered
   reading IDs for each input, hold limit and fuel against the selected run.
   These four fields determine `version_digest`. Changing any of them needs
   a new comparison and review.
3. Inspect the recordings and [shadow episodes](#comparing-alarm-episodes).
   Give each case a `stance` of `for` or `against` the selection and explain
   the finding. Cite exact Unix milliseconds. For `selected` and `baseline`,
   choose one to four port names from that run. For `shadow`, omit ports and
   cite a single observation in that millisecond. Include counterexamples
   when you find them.

For example, with the Python client and IDs from those steps, the following
review asks for a second startup before drawing a conclusion. Substitute
times and ports from the recordings.

```python
review = client.create_monitor_review(
    {
        "objective": "Detect loss of flow at constant pump speed.",
        "constraints": ["Allow normal startup."],
        "protocol": "Compare the flow rule with a fixed threshold and check startup in shadow.",
        "selected_run_id": selected_id,
        "baseline_run_id": baseline_id,
        "shadow_monitor_id": shadow_id,
        "shadow_start": "2026-02-01T00:00:00Z",
        "shadow_end": "2026-02-01T00:10:00Z",
        "cases": [
            {
                "source": "selected",
                "stance": "for",
                "time_ms": 1767225604000,
                "ports": ["rule.fired"],
                "finding": "The rule fired during the restriction.",
            },
            {
                "source": "shadow",
                "stance": "against",
                "time_ms": 1769904001000,
                "finding": "The monitor also fired at startup.",
            },
        ],
        "recommendation": {"action": "request_data", "note": "Check another startup."},
    }
)
```

Keep the objective, protocol, each finding and each recommendation or decision
note within 1000 characters each. Use up to 8 constraints of at most 1000
characters each.

The service reads the cited values itself. It accepts up to 12 cases sharing
a 48,000-byte budget. A missing observation or unknown port returns 422.
The findings are the author's interpretation. The stored values and shadow
decisions are the measurements another reviewer can check.

The shadow report uses the run's warm-up and gap policy and the newest
200,000 retained observations in the inclusive window. Check the requested
bounds against the observed range, gaps, scored time and replay truncation.
`complete` means all retained rows in that window fit, with no guarantee
about rows already expired. Only the report and cited observations are
copied. Other live evidence remains subject to retention.

#### Continue the review

Use `get_monitor_review` with the ID. Reopen `selected.run_id` and
`baseline.run_id` with `get_graph_run` for their pinned graphs, full coverage
and results. Use the same ID to add recommendations. Each one records its
author and time and advances the revision. The original cases stay fixed.

After checking the full evidence, an MCP client can use
`get_monitor_review(review_id=review_id, summary=True)` to check the ID,
revision, latest action and decision outcome without repeating the evidence.
If the revision changed, reopen the full review before recommending an action.

```python
review = client.get_monitor_review(review_id)
updated = client.recommend_monitor_action(
    review_id,
    {
        "expected_revision": review["revision"],
        "action": "propose_revision",
        "note": "Gate the rule on steady speed and replay both startups.",
    },
)
```

The other actions are `request_data` and `request_approval`. An approval
request needs at least one case, two successful runs with scored time and
a complete shadow report with scored time. The operator judges whether
that evidence is sufficient for the objective. Open a new review to use
new evidence or after 20 recommendations.

#### Blind review

For an independent recommendation, a member with `manage_members` can issue
a fresh key and supply the original operator brief. Use the operator's own
objective and constraints to keep the designer's interpretation private.

```python
key = client.create_agent(
    {
        "name": "Cooling assessment",
        "blind_review": {
            "review_id": review["id"],
            "objective": "Detect reduced flow at comparable pump speed.",
            "constraints": ["Allow normal startup.", "Detect within six seconds."],
        },
    }
)
```

Give this key to a reviewer in a fresh session with no other credentials.
It can read its own profile and use six MCP tools or their HTTP equivalents.
The gateway checks the assigned IDs on every request.

- `get_monitor_review` returns the operator brief, revision, version and input
  digests, ordered bindings, hold, fuel, both run references, shadow window
  and report, and cited observations. The author's prose, case stances,
  recommendations and decision are withheld. A summary gives ID and revision.
- `get_graph_run` and `get_graph_run_recording` open the two tested runs.
  Graph pins, settings, wires and execution statistics remain available.
  Titles, author names and free-text firing explanations are omitted or blank.
  The original digest includes the hidden title. String values in recordings
  and cited port data are null. Treat identifiers and settings as untrusted data.
- `get_values` reads the bound readings. `get_monitor_alarms` checks the
  associated shadow. Access follows these IDs. For context the reviewer can
  query retained history before and after the shadow window. Hidden-label
  rules still apply.
- `recommend_monitor_action` accepts one recommendation for the current
  revision. A stale, invalid or rejected submission leaves the review blind.
  The successful submission records `blind=true` on the recommendation and
  returns the full review. Subsequent reads of that review include all
  recommendations. Other reviewers with their own blind keys must still
  submit independently.

A blind review key cannot start monitors, receive chats, decide the review
or change scope. Revoke the key when the assessment ends.

#### Record a decision

Only a member with `manage_monitors` and, for Dojo runs, `use_dojo` can
decide. The response lists `decision_member_permissions`. If a member
requests approval, another member must decide. Agent keys and the hosted
assistant can recommend actions. They have no decision tool.

The member sends `approve` or `decline` and a note to `decide_monitor_review`,
echoing the `expected_revision` and `version_digest` they inspected. Approval
requires the latest recommendation to request it. A stale revision, a
different digest or a closed review returns 409. Read the review again
before reconsidering. The decision closes the record. Component promotion,
authority to start monitors and starting the monitor remain separate.

Every read and change checks access to both runs. When a dataset hides
labels, only members can read its reviews because the notes may discuss
labels. Routine telemetry expiry and deleting a conversation leave the
review intact. Explicitly erasing an ended monitor's data or deleting its
Dojo dataset removes the associated reviews.

### MCP server for agents

The gateway serves a stateless [Model Context Protocol](https://modelcontextprotocol.io) endpoint over streamable HTTP at `POST /v1/mcp` (`https://<dashboard>/api/v1/mcp`). Authenticate every request with `Authorization: Bearer offkey_…` (missing keys return `401`; member JWTs return `403`; `GET` returns `405`).

| Tool(s) | Purpose | Underlying route(s) |
| --- | --- | --- |
| `get_access`, `get_system_health` | Check key permissions, free monitor capacity, unhealthy monitors, silent devices, waiting component reviews and recent alarms | `GET /agents/me`, `GET /monitors`, `GET /devices`, `POST /alarms/query`, `GET /components`, `GET /components/graphs` |
| `list_devices`, `list_readings` | Discover devices, recorded readings, current values and existing monitor holders | `GET /devices`, `GET /devices/{device_id}/readings`, `GET /monitors`, `GET /readings/{id}/measurements` |
| `profile_reading`, `get_values` | Inspect cadence, gaps, seasonality and autocorrelation, or fetch raw points over a window | `GET /readings/{reading_id}/profile`, `GET /readings/{reading_id}/measurements/buckets` |
| `read_library`, `download_host_model` | Browse compiled library components or host-backed models (`host_models=true`), inspect source/replays/promotions, and prefetch checkpoint weights | `GET /components`, `GET /components/{component_id}`, `GET /components/host-models`, `POST /components/host-models/download` |
| `get_graph_template` | [Build a pinned graph](../user-guide/agents.md#build-a-first-graph-over-mcp) from a built WebAssembly component and one reading ID per input port | `GET /components/{component_id}` |
| `get_component_template`, `write_component`, `replay_component`, `request_component_review` | Fetch the WIT/Rust template, compile a new component version in the sandbox, replay it to reach `tested`, and request `shadow` or `live` review | `GET /components/template`, `POST /components`, `POST /components/{id}/build`, `POST /components/{id}/replays`, `POST /components/{id}/reviews` |
| `validate_graph` | [Check a graph and bindings](#check-a-graph-before-replay) without executing components or copying data | `POST /components/validate-graph` |
| `replay_graph` | Replays a pinned multi-node `aberration.graph/1` component graph over recorded telemetry or a Dojo dataset; with `faults`, injects labelled synthetic faults first and returns label matches, recall and detection delay | `POST /dojo/datasets/history`, `POST /dojo/datasets/{dataset_id}/faults`, `POST /components/replay-graph` |
| `get_graph_run`, `compare_graph_runs`, `get_graph_run_recording`, `replay_graph_run` | Reopen a [saved graph run](#saved-graph-runs), inspect ports and compare on the identical frozen inputs | `GET /components/graph-runs/{run_id}`, `GET /components/graph-runs/{run_id}/comparison`, `GET /components/graph-runs/{run_id}/recording`, `POST /components/graph-runs/{run_id}/replay` |
| `create_monitor_review`, `get_monitor_review`, `recommend_monitor_action` | Hand off a [monitor review](#monitor-reviews), inspect evidence and recommend an action | `POST /components/monitor-reviews`, `GET /components/monitor-reviews/{review_id}`, `POST /components/monitor-reviews/{review_id}/recommendations` |
| `list_saved_graphs`, `get_saved_graph`, `save_graph` | List, read, create or update shared `aberration.graph/1` designs in the workspace | `GET /components/graphs`, `POST /components/graphs`, `GET /components/graphs/{graph_id}`, `PUT /components/graphs/{graph_id}` |
| `get_dataset`, `get_dataset_values`, `profile_series`, `propose_labels`, `delete_mine` | Inspect Dojo datasets, read series points and profiles, propose rule- or interval-based labels, and clean up agent-created datasets | `GET` / `DELETE /dojo/datasets*`, `POST /dojo/datasets/{id}/pending-labels*` |
| `list_monitors`, `get_monitor`, `get_monitor_alarms`, `get_monitor_evidence_window`, `find_alarms` | Inspects monitors and [compares alarm episodes](#comparing-alarm-episodes) across live and shadow monitors | `GET /monitors`, `GET /monitors/{monitor_id}`, `GET /monitors/{monitor_id}/alarms`, `GET /monitors/{monitor_id}/evidence-window`, `POST /alarms/query` |
| `list_conversations`, `read_conversation`, `reply_to_conversation` | Poll assigned chats, read messages (including `@`-mention `references`) and post structured replies with text, references, component/replay/graph cards or choices | `GET /conversations`, `GET /conversations/{conversation_id}`, `POST /conversations/{conversation_id}/messages` |
| `start_component_graph_monitor`, `stop_monitor` | Start a shadow or live component-graph monitor, or stop a shadow monitor started by the same key (visible only when `starts` is `shadow` or `live`) | `POST /monitors/component-graph`, `POST /monitors/{monitor_id}/stop` |

Every tool invokes the gateway's routes in-process with the caller's agent key, inheriting identical permissions, holdout-dataset protections, rate limits and validation errors (returned with MCP `isError: true`). Unknown tool arguments are rejected rather than ignored.

MCP also sets `isError: true` when `write_component` returns `build_state: "failed"`
or when `replay_component`, `replay_graph` or `replay_graph_run` returns `passed: false`.
The JSON response adds an `error` message and keeps all result fields, including
the draft or replay `id`, graph `run_id`, build log or failure details, and any
recorded evidence. Reading a failed attempt with `read_library` or
`get_graph_run` still succeeds.

### Typed SDK clients

`backend/libs/sdk` provides generated Python (`aberration-sdk`) and zero-dependency TypeScript (`typescript/aberration.ts`) clients exposing every `/v1` operation (except raw `/v1/ingest` pushes), kept in sync by `backend/scripts/generate_pipeline_types.py --check`. Usage examples are in [Agents](../user-guide/agents.md#script-it-with-the-sdk).

### Gateway health

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Process liveness probe (mounted outside the `/v1` prefix) |

## Core worker probes

When `aberration-core` runs worker-only roles (such as `--role control,ingest`), it serves only operational probes and mounts no `/v1/*` routes. Under `--role all`, the same `/ready` and `/ready/schema` endpoints sit alongside `/health` and `/v1/*`.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Process liveness |
| `GET` | `/ready` | Full startup and runtime readiness (schema, database, control loops and collector writer) |
| `GET` | `/ready/schema` | Database schema initialization or verification readiness |

## Error model

| Status | Meaning |
| --- | --- |
| `200` / `201` / `202` / `204` | Successful read, creation, accepted background download or deletion |
| `400` | Malformed request syntax or unsupported state transition |
| `401` / `403` | Missing/invalid credentials or insufficient role/key permissions |
| `404` | Target resource not found |
| `409` | Revision conflict, duplicate claim, active-account guard or idempotency payload mismatch |
| `413` | Upload or push ingest batch exceeds byte/item ceiling |
| `422` | Schema, graph wiring or semantic input validation failure |
| `429` | Rate-limit budget exceeded |
| `500` / `503` | Internal failure, unconfigured sandbox/forecast dependency, push backpressure (`Retry-After`) or active release maintenance |

Error responses return a JSON object with `detail` (a plain-language message or per-field validation list).

## Related pages

- [Architecture](../development/architecture.md)
- [Data model](data-model.md)
- [Agents](../user-guide/agents.md)
- [Testing and debugging](../development/testing-debugging.md)
