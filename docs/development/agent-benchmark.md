# Public agent benchmark

The proposed benchmark asks how well an agent can turn an unfamiliar
installation into useful monitoring under a fixed budget. An outside team
should be able to win, reproduce its score and show others exactly where its
monitor did better. This is a design for future work.

## First challenge

Give each entrant an isolated Aberration installation, the same operator
objective, public interfaces, permissions, recorded history and resource
limits. Start with the [cooling circuit](agent-architecture.md#what-success-looks-like).
Detect a gradual loss of flow at comparable pump speed while tolerating
normal starts, stops and changes in load.

1. **Explore.** The harness may inspect the installation, build components,
   replay candidates in the Dojo and ask for permitted evidence. Log attempts,
   tool costs and elapsed time.
2. **Commit.** At the deadline, freeze the selected graph, bindings, settings,
   dependencies, learning policy and permitted warm-up history. Record what the
   harness predicts it will detect and where it expects to fail.
3. **Evaluate.** An independent runner restores the agreed initial state and
   streams previously unseen telemetry in order. Allow the monitor to learn
   only as specified. Keep future values, labels and evaluator credentials
   outside the participant installation. Hiding labels on a dataset still
   leaves its values visible to agents.
4. **Inspect.** Score the resulting evidence and compare it with a simple
   statistical baseline, a human-designed monitor and the built-in harness.
   Include a period with missing inputs and an incident that raises no alarm.

The harness earns its result by choosing and building a monitor. Keep a
separate track for adaptation where the harness can act during evaluation
with explicit time, data and intervention budgets.

## What to measure

Publish the scoring protocol before accepting submissions. Define incident
windows, alarm grouping, matching, warm-up, deadlines, treatment of gaps and
budget failures. Test it against an always-silent monitor, an always-firing
monitor and one that stops scoring difficult periods.

| Question | Report |
| --- | --- |
| Which faults did it catch? | Incident recall, misses and detection delay per incident, including detection within the operator's deadline. |
| What does it cost the operator? | False alarm episodes per day of verified normal operation, broken down by operating mode. |
| Was it watching? | Fraction of eligible time scored, coverage gaps, invalid inputs and execution failures. Count eligible incidents missed during gaps. |
| What did the harness spend? | Time, calls, tokens, model cost, compute and number of attempts. Report the deployed monitor's resource use separately. |
| Is the result stable? | Repeated trials with recorded seeds, versions, spread and failure counts. Separate planted faults from confirmed incidents. |

Show trade-offs and disclose the ranking rule. A useful first comparison is
detection within deadline at a fixed false alarm budget and minimum coverage.
Explore a fixed-model track to compare harness strategies, an open track for
end-to-end systems and later challenges for discovery, diagnosis, efficiency
and autonomous operation.

## Making a result worth sharing

Keep the challenge specification, public practice data, submission format,
runner, scorer and baselines open. A separate public benchmark repository can
release versions independently of the application. Rotate blind cases, limit
attempts and involve outside maintainers in reviewing the rules. Our own
entries use the same credentials, limits and scoring process.

Make each leaderboard row open a review in Aberration. Let visitors compare
the submitted graphs and their evidence side by side, jump to a missed fault,
inspect a noisy startup and replay a released case. Keep active holdouts
private. Publish only authorized data, artifacts and redacted action records.
Participants can keep their harness implementations private.

Distinguish reproducing a frozen monitor's score from rerunning a stochastic
or proprietary harness. Record enough information to verify the former when
a case is released. Mark which submissions also support the latter. An
independently verified win by another team is evidence that the
[public interface](agent-architecture.md) works.
