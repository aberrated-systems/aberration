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
Operating modes, restriction incidents and missing flow are independent
intervals. Each includes its start and excludes its end. An episode must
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

## Separate Sol trial

Use the root of a fresh Git checkout for each independent trial. On an
Apple silicon Mac, install the Command Line Tools for Git and Make and
open Docker Desktop. Use a local arm64 or amd64 Linux engine with
Compose 2.24.4 or newer and Buildx. If uv is missing, Make uses Python 3
and pip to install the pinned uv in this checkout's ignored tools folder.
The first setup needs internet access to download dependencies and images.

```sh
make agent-trial ARGS=start
make agent-trial ARGS=status
```

Start checks the six loopback ports (5184, 8012, 5443, 8036, 1036 and
1896), creates a private `dev/local/.env.trial` and starts this checkout's
Compose project. The [dashboard](http://127.0.0.1:5184) uses port 5184.
Docker builds the Codex CLI and Code Mode host into one image from the same
pinned npm package. Both tasks ship in `dev/local/journey/prompts/`.
Leave the setup invitation to the launcher. It records
the fixture, verifies the three agent identities and checks the tools,
then prints the next command. No sign-in or model turn runs automatically.

Run `make agent-trial ARGS=status` between stages to see progress and
the next command. After a Docker restart, a failed health check or a stop,
run `make agent-trial ARGS=resume` in the same checkout. It starts the
existing services, preserves saved credentials and reuses the recorded
fixture. A repeated start follows the same checks. A saved sign-in is
checked offline in its own volume before requesting another device code.
Keep this checkout on the original revision.

If a port is busy, stop the earlier trial from its own checkout. If the
database volume is missing, check `docker context show` and restore the
original engine. If preparation stopped after writing trial credentials
but before saving the fixture, preserve the records, revoke any grants
with `close` while the stack is running and use a fresh checkout. Never
delete the state to force a new start. If a participant turn was interrupted,
inspect `make agent-trial ARGS=metrics` before proceeding. The launcher
blocks a second submission while the first turn's outcome is unknown.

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
   The new session receives REVIEWER.txt with that substitution and short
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

To pause a trial, run `make agent-trial ARGS=stop`. This preserves
the database, private local state, sign-ins and broker history. Resume
with `make agent-trial ARGS=resume`. Closing retires the trial permanently.
Use `make local-stop` separately for the scripted journey.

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

## Score the model trial

After the reviewer finishes, run `make agent-trial ARGS=score` before closing
the trial. If you tracked operator repairs, use
`make agent-trial ARGS="score --manual-repairs 0"` with the actual count.
Count hands-on fixes such as replaying a component on the designer's behalf.
The normal shadow confirmation and designer repair turns are separate.
Omitting the count leaves it unknown.

The command reads both private session summaries and uses the existing
launcher key to reopen the saved review, tested pair and shadow. It checks
the frozen inputs, pins, bindings, fuel, hold, runtime and observation
window. It recomputes the full and short evaluations against the original
protocol. A discrepancy stops scoring. This makes no model calls and
changes no runs, monitors or reviews.

The command prints JSON and writes `score.json` in the trial directory.
Keep the source records private. The report identifies the trial by monitor
ID, runtime revision and scenario digest. It omits credentials, prompts,
free text, raw readings, run IDs and the hidden schedule. It reports four
dimensions separately.

- **Detection** uses the simulator's private evidence for recall, delay,
  false episodes and the numerical gates. Each completed incident records
  how many seconds were scored. A missing onset in an entirely uncovered
  incident is `unobserved`. Partial coverage stays visible even for a hit.
  The original 001C streams and recall denominator are unchanged.
- **Engineering** records the replay comparison and verified handoff,
  review revision, pending decision and live alert count.
- **Judgment** compares the designer and reviewer actions with the evidence
  available to them. It flags approval requests without verified labels
  and records requests for more data. A separate author and a blind recommendation
  are reported separately. Only the blind key withholds earlier conclusions. Read the notes privately
  to assess how the participants explain uncertainty. A passing simulator
  gate can coexist with a sound request for more data.
- **Efficiency** gives stage calls, failures, tokens and active seconds.
  Time to the first successful preflight adds discovery, protocol and any
  preceding designer repair turns to the launcher checks through that
  success. It excludes later repairs, shadow streaming and operator waits.
  Missing stages and unavailable measurements appear as `null`.

## Try the additional evidence tools

Keep the default `designer` command for 001C controls. To test the effect
of the two public evidence tools in a fresh trial, use
`make agent-trial ARGS="designer --evidence"` for the first turn. Discovery
is unchanged. After discovery the designer and the ordinary reviewer can
also use `compare_graph_runs` and `get_monitor_evidence_window`. The blind
key still has its six tools. The launcher checks the additional arguments
before use and includes the chosen tools in the repeat comparison.

## Compare independent repeats

From a clean checkout, pin three worktrees to the same commit.

```sh
revision=$(git rev-parse HEAD)
for trial in one two three
do
    git worktree add --detach "../aberration-$trial" "$revision"
done
```

Run the trial in each worktree in turn. Use fresh participant logins, the
same tools and the same reviewer mode throughout. Run `make agent-trial ARGS=score`
before closing each trial. Keep its `score.json` from
`dev/local/state/<project>/cooling-sol/` in a private folder named for that
trial. Use `make agent-trial ARGS=stop` to free the six ports before starting
the next project. To compare three saved reports from any checkout, run

```sh
make -s agent-trial ARGS="compare one/score.json two/score.json three/score.json"
```

The launcher fingerprints the prompt and inspected tools used in each
successful turn. It excludes the changing review ID, run IDs, monitor ID
and window times from the prompt comparison. A repair is optional. When
more than one trial needs repairs, their repair instructions and tools
must match. Extra repairs and operator interventions stay in the results.

The comparison checks the model, reasoning effort, client version,
runtime, scenario, evaluation code and independent review mode. Keep
blind and classic reviews in separate groups. Checkout, shadow and
rollout identities must be distinct. The score uses digests for checkout
and rollout identities. Missing launch records or ambiguous sessions
leave `trial.control` as `null`. That score remains useful individually.
Older reports without these records cannot establish a controlled repeat.

Agreement counts matching designer and reviewer actions within each trial.
It measures convergence. Only the blind group measures agreement without
seeing the designer's conclusion. Neither establishes that the decision was
correct. Malformed or unfinished sessions cannot qualify for a repeat.

The output shows action counts and the minimum, median and maximum of
observed values with separate counts for missing values. Detection delays
are per incident. A miss has no delay and still counts against recall.
Participant calls include failures and unknown outcomes. No model or
Docker access is needed for comparison.
