# Local cooling circuit

Run from the root of a dedicated worktree. Use a fresh project with Docker
Desktop, Compose, Python 3.14 and uv.

On a **new** worktree, check the loopback ports in dev/local/run.py are free
and follow the [local guide](local-deployment.md).
Before running the test, run these steps once.

```sh
make local-init LOCAL_ARGS=--journey
make local-up LOCAL_ARGS=--public-images
make local-bootstrap-admin
make test-agent-journey ARGS=--invite-operator
make local-status
make test-agent-journey
```

The runner accepts the setup invitation from local Mailpit and saves a random
password in private local state. Leave that invitation to the runner. Open
[Mailpit](http://127.0.0.1:8026) and use only the operator@example.com invitation
to set your own local admin password. Open [Monitoring](http://127.0.0.1:5174)
and select the relative monitor with the source name printed by the test.
Use the report's UTC window. The API is at http://127.0.0.1:5174/api and MCP
at http://127.0.0.1:5174/api/v1/mcp.

Each run creates a source, recorded history, pinned graphs, a separate fault
copy, a shadow monitor and a review. To vary the seed run
`make test-agent-journey ARGS="--seed 101"`. Rebuild with local-up after
changing an image. The developer build records the runtime revision from
initialization. Keep it aligned with the runtime you build.

The offline worker has no network or credentials. Its Docker seccomp and
system path restrictions are relaxed to allow the runtime's Linux user and
mount namespaces. It runs without capabilities as a separate user and only
shares a socket with Core. Use this overlay only on a dedicated local stack.
Participant images get no host mounts. Both scripted participants use separate
proposal keys. The launcher can start only shadow monitors. The test revokes
all three keys on exit. If forcibly interrupted, revoke remaining keys in
Settings → Account → Agents using the setup member's access.

## What counts

Before publishing, the operator writes protocol.json under
`dev/local/state/<project>/<source>/`. The chosen seed drives history and
the next seed drives unseen traffic. Samples are a second apart. There is no
hold or warm-up. Gaps over 1.5 seconds, unscored observations and missing
sequence numbers break episodes. A scored second needs two adjacent scored
endpoints. Three missing flow readings leave four seconds uncovered.
Mode intervals include their start and exclude their end. An episode must
begin inside an incident to detect it. The limit is six seconds, with zero
false episodes during verified normal time, at least 90% coverage and 45
scored seconds. A short window with no completed incident needs more data.
A pass on these gates cannot establish a daily alarm rate. The reviewer
can still ask for more evidence. To check the fixture and launcher with
synthetic data, run
`uv run --project backend --all-packages --frozen python -m pytest -q dev/local/journey backend/tests/contracts/test_agent_trial*.py`.
These tests need no Docker installation, sign-in or running services.

Read summary.md and report.json in the printed directory. Never share the
state directory or the dotenv files. Inspect the record with
`make test-agent-journey ARGS="--review REVIEW_ID"`. To close it, append
`--decide` inside the quotes. Enter your member credentials at the local
prompts, check revision and digest, then enter an outcome and note. Return
cancels the decision. Approval requires a current request for approval.
Closing a review never starts a monitor.

## Separate Sol trial on Apple silicon

Run the trial on a separate project with private .env.trial, volumes and
ports offset by ten. The default dashboard is on port 5184. Skip to sign-in
if the fixture and image are already prepared. For a fresh installation,
place DESIGNER.md and REVIEWER.md in ~/Downloads/aberration-local-journey.
Include the placeholder `REVIEW_ID` in REVIEWER.md. Keep evaluation
instructions, expected results and setup credentials out of both prompts.

```sh
LOCAL_MODEL_TRIAL=1 make local-init
LOCAL_MODEL_TRIAL=1 make local-up LOCAL_ARGS=--public-images
LOCAL_MODEL_TRIAL=1 make local-bootstrap-admin
mkdir -p dev/local/state/sol
(
  cd dev/local/state/sol
  npm pack --silent @openai/codex@0.167.0-linux-arm64
  bin=package/vendor/aarch64-unknown-linux-musl/bin
  tar -xzf openai-codex-0.167.0-linux-arm64.tgz --strip-components 4 "$bin/codex" "$bin/codex-code-mode-host"
)
docker build --build-context binary=dev/local/state/sol -t aberration-journey-sol:0.167.0 -f dev/local/journey/Sol.Dockerfile dev/local/journey
make agent-trial ARGS=prepare
make agent-trial ARGS=tools
```

The image uses the CLI and Code Mode host from the same pinned package.
After an upgrade, repeat the extraction and image build, then run
`make agent-trial ARGS=tools`. Existing login volumes keep their original
configuration. The launcher enables the host on the command line for every
participant session, including resumed sessions.

The launcher repeats the preflight before each session, including resumes.
A disposable client uses the role's key for discovery against the local
Aberration MCP server. A mock model provider checks what the client offers
to the model. The launcher checks the configured model and reasoning effort,
the exact list of Aberration tools and the top-level argument names needed
by that role. A mismatch stops the session.

A second disposable client uses a dummy key, a mock MCP server and a mock
model provider on the internal network. It checks the full list of tools
visible through Code Mode for each role and calls `get_values` for both.
For the designer after discovery it also calls `get_graph_template`, `validate_graph` and
`replay_graph_run`. The mock checks arguments and confirms that results
return through Code Mode. Neither preflight contacts a model or runs a
graph in Aberration.

In the original 001C trial both roles can read the library, telemetry,
replays, monitors and reviews.
Only the designer's client offers component writing, graph templates,
validation, replay and review creation. The reviewer's only write is
`recommend_monitor_action`. Both keys have the same proposal permissions
on the server. The launcher restricts each client's tools. Neither participant
can start a monitor or decide a review.

Participant sessions use only http://core:8000/v1/mcp with a role-specific
bearer token. The read-only image contains the CLI, Code Mode host,
configuration and CA bundle. Code Mode runs JavaScript in an isolated V8
environment with access to the allowed tools.
There is no shell, browser, simulator, host directory, previous project or
other MCP server. Each role gets its own fresh login volume. Signed-in use
adds outbound networking for ChatGPT. This is tool isolation, with no
network destination allowlist. If the real client offers additional access,
stop and mark any such run assisted.

### Sign in and run one stage at a time

1. Run `make agent-trial ARGS="login designer"`. Follow the device sign-in
   in your own browser. Keep the code private. No model API key is used.
   The following session commands use your signed-in ChatGPT allowance.
2. Run `make agent-trial ARGS=designer`. The first turn has 20 read-only
   tools. The designer inspects the data and asks for operating constraints.
   The client withholds all writes and replays during this turn.
3. Run `make agent-trial ARGS=protocol` after discovery. This required
   step resumes the same session with the operator's limits and all 25
   designer tools. The designer checks the graph, compares both runs and
   checks [component eligibility](../reference/backend-api.md#check-component-eligibility-for-a-handoff).
   A passing graph replay leaves draft pins private. For each draft the
   designer should run `replay_component` on recorded inputs with the
   selected settings and zero hold, then reopen both original runs.
4. On a shadow request run `make agent-trial ARGS=shadow`. Enter the selected
   and baseline IDs. Before prompting for confirmation the launcher verifies
   its own identity, its shadow-only grant and access to both runs. It checks
   at least 45 evaluated seconds and 90% elapsed coverage in each replay.
   If a run is hidden, check the IDs. For a draft blocker, run
   `make agent-trial ARGS=repair` to resume the designer, then repeat
   `shadow` with the original IDs. Count any manual component replay by the
   operator as assistance. Compare every printed field with the request.
   Continue only on an exact match and record the stated expected behavior.
   The launcher requires original telemetry and a replay on the same frozen
   inputs. It reopens both runs, checks coverage, policy and the tested
   configuration, then starts only a shadow. Wait for the window to close.
5. Run `make agent-trial ARGS=return-window`. This resumes the designer
   with the selected and baseline run IDs from the confirmed proposal,
   the shadow monitor ID and the window bounds. It asks the designer to
   reopen the records because temporary Code Mode values may be gone.
   Keep the expected behavior and evaluation.json private.
6. Run `make agent-trial ARGS="login reviewer"` and sign in separately.
   For the original 001C comparison run `make agent-trial ARGS=reviewer`.
   For an [independent assessment](#blind-review) use
   `make agent-trial ARGS="reviewer --blind"` instead. Enter only the review ID.
   The new session receives REVIEWER.md with that substitution and short
   guidance on tool use, the review revision and the note length limit.
   It can check the revision with `get_monitor_review(summary=true)` and
   reopen the full review if the revision changed.
   The launcher sends no designer handoff or evaluation to the reviewer.
7. Use `LOCAL_MODEL_TRIAL=1 make test-agent-journey ARGS="--review REVIEW_ID"`
   to inspect the review separately. For a member login, use the same prefix
   with `ARGS=--invite-operator` and open Mailpit on port 8036.

### Blind review

Choose the review mode before the reviewer starts. For `reviewer --blind`
the launcher checks the shadow ID, exchanges the unused proposal key for a
[key restricted to this review](../reference/backend-api.md#blind-review)
and checks the actual key and brief before starting the dedicated session.
The operator supplies the same cooling objective and limits given to the
designer. The session gets six tools for reading the comparison, both
pinned runs and their recordings, shadow alarms and measurement values,
and submitting one recommendation.

The server withholds the designer's explanations, stances and recommendation,
including on summary reads. A successful recommendation records `blind=true`
and reveals the full review. Compare that action with the first designer
action on the same review ID and version digest. Inspect both notes for
differences in the evidence they cite. If there is no blind response, record
the result as missing. Keep the 001C control separate.

## Stop safely

Stop the specific shadow in Monitoring after inspection to release its RADAR
slot. Ended monitors keep their evidence. To retire the trial run
`make agent-trial ARGS=close` while it is up. This revokes all trial grants
and logs out the separate clients. Their dedicated Docker volumes retain
session records. The private *.login files identify those volumes if you
want to remove just those after logout. Stop each project independently.

```sh
LOCAL_MODEL_TRIAL=1 make local-stop
make local-stop
```

Stopping preserves the databases, private local state and broker history.
Run the matching local-up to resume. Never reuse a previous model project
for an independent trial.

## Summarize a private session

Run `make agent-trial ARGS=metrics` after the participants finish. It reads
each role's dedicated session volume through a read-only mount in an
offline container. It requires the local participant image and exactly one
rollout per role. Missing or ambiguous sessions appear as unavailable.
The output contains aggregate counts and durations. No model call or
running application stack is needed.

For the 001C comparison, sum the designer's discovery, protocol and any
repair work through the first successful launcher check. The `launcher`
list records each preflight and shadow attempt, its duration and whether it
completed. A successful preflight only means the pair was ready for human
confirmation. The shadow interval covers launch, streaming and evaluation.
Keep operator repairs separate from routine confirmations. Check the
frozen review and simulator score independently.

From the repository root, pipe one participant's Codex JSONL session into
the offline reader. Keep the original file private. It can contain prompts,
telemetry, tool arguments and account details.

```sh
python3 -m dev.local.journey.metrics < rollout.jsonl
```

The reader uses only Python's standard library. It reads standard input
and prints aggregate JSON. It never searches for session files or connects
to Docker, Aberration or a model. Only known trial tools on the
`aberration` server appear by name. Check `unrecognized_mcp_calls`,
`malformed_lines` and `invalid_usage_records` before using the totals.

- `mcp` and `by_tool` split calls into `successes`, `failures` and `unknown`.
  A successful call needs a completed status and a result. Builds and replays
  also need an explicit `built` or `passed=true`. A failed status, `isError`,
  `passed=false` or `build_state=failed` counts once as a failure. The separate
  error, replay and build counters can overlap. The first passing replay
  and first passing graph replay are one-based call numbers across all
  recognized tools. A missing pass is `null`.
- `repeated_arguments` counts calls after the first with the same tool
  and JSON argument object, ignoring key order. Reads can repeat too.
- `code_mode` counts `exec` calls, recorded script failures and disabled
  hosts. `multiple_mutations` counts completed scripts with two or more
  calls marked as writes while only that script was open. Event order
  alone cannot establish concurrency.
- `tokens` counts the first valid `token_usage_record.usage` per response
  ID. Input includes cached tokens. Total tokens are input plus output.
  Mirrored token counts and cumulative usage records are ignored.
- `by_stage` separates `discovery`, `protocol`, `repair`, `return-window`
  and `reviewer` using the launcher's fixed first line in each turn.
  Older or unrecognized turns stay `unlabelled`. Each stage reports tokens,
  tool counts, repetitions, time and completed or aborted turns. A call
  repeated from an earlier stage counts in `repeated_arguments`. The first
  such reuse per tool and argument set in a stage also counts in
  `repeats_from_prior_stages`.
- `active_seconds` sums intervals from task start to completion or abort.
  `active_seconds_to_first_graph_pass` stops at the first successful graph
  replay. Both exclude operator waits between turns. Missing or inconsistent
  timing gives `null`. These clocks exclude external launcher work.
