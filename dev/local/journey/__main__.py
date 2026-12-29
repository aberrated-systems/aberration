"""Run one fresh, instrumented journey against the isolated developer installation."""

import argparse
import json
import secrets
import subprocess
import time
from datetime import UTC, datetime

from .fixture import POLICY, millis, protocol, publish, register
from .operator import (
    BASE,
    MAIL,
    PORT,
    PROJECT,
    ROOT,
    account,
    check_stack,
    participant,
    probe,
    provision,
    revoke,
    run,
)
from .shadow import evaluate, handoff, stream


def identifier():
    return "cooling-" + secrets.token_hex(5)


def write(path, name, data):
    (path / name).write_text(json.dumps(data, indent=2) + "\n")


def prepare(member, path, seed):
    provision(member, path)
    meta = {
        "project": PROJECT,
        "url": BASE,
        "source": path.name,
        "seed": seed,
        "recorded": protocol(seed, False),
        "holdout": protocol(seed + 1, True),
    }
    write(path, "protocol.json", meta)
    meta["tools"] = probe(path)
    topic, ids = register(member, path.name)
    meta.update(topic=topic, ids=ids)
    history = publish(PORT, topic, meta["recorded"])
    meta["history"] = history

    def stored():
        return [member.list_measurements(rid, limit=1) for rid in ids]

    member.wait_until(
        stored,
        lambda pages: all(
            p and millis(p[0]["timestamp"]) == millis(history["end"]) for p in pages
        ),
        timeout=45,
        what="recorded history",
    )
    write(path, "fixture.json", meta)
    return meta


def summary(data):
    review = data["review"]
    score = data["metrics"]
    design = data["design"]
    report = data["http"]
    adversary = next(
        c
        for c in review["cases"]
        if c["stance"] == "against" and c["source"] == "selected"
    )
    modes = "\n".join(
        f"| {name} | {v['scored']} | {v['eligible']} | {v['false_episodes']} |"
        for name, v in score["by_mode"].items()
    )
    return f"""# Cooling circuit · scripted run

{data["project"]} · seed {data["seed"]} · {data["seconds"]:.1f} s · {data["url"]}
Holdout seed {data["holdout"]["seed"]} · runner checkout {data["commits"][0]}
Runtime {design["revision"]} · host {design["host"]} · API {data["api_version"]}

## Recorded MQTT history

Baseline `{design["baseline"]}` and selected `{design["selected"]}` produced {design["episodes"][0]} and {design["episodes"][1]} episodes respectively on the same {design["coverage"]["loaded_ticks"]} ticks. {design["coverage"]["scored_ticks"]} were scored. Both runs passed and the port values matched the recorded inputs. The baseline uses 45 L/min. The candidate requires three consecutive ticks below 0.034 times RPM.
Input digest `{design["inputs_digest"]}`.

The baseline reacted earlier at {adversary["time_ms"]} ms. Flow was {adversary["values"]["flow"]} L/min at {adversary["values"]["speed"]} RPM. The selected rule was still quiet. Waiting three ticks also avoided the brief startup dip.

The separately planted drift on copy `{design["planted"]["dataset"]}` (run `{design["planted"]["run_id"]}`) was caught in {design["planted"]["evaluation"]["detection_delays_seconds"][0]} s. It is excluded from shadow scores.

## Shadow evidence

`{report["monitor_id"]}` · {report["start"]} to {report["end"]}
HTTP and MCP agreed on {report["count"]} episode, {report["muted_ticks"]} muted ticks and {report["evaluated_ticks"] - report["muted_ticks"]} quiet scored ticks. No live alerts.
{score["scored_seconds"]}/{score["eligible_seconds"]} seconds scored ({score["coverage"]:.1%}). Gaps totaled {report["gap_seconds"]} s.
Incident recall {score["recall"]:.0%}, delay {score["delays_seconds"][0]} s, deadline {data["holdout"]["deadline_seconds"]} s. {score["false_episodes"]} false episodes during verified normal time.
The first ten observations cover {data["short_case"]["eligible_seconds"]} seconds, below the {data["holdout"]["min_seconds"]} second minimum. No incident had yet occurred. See report.json for per-mode times, timestamps, policy, pins and evidence.

| Mode | Scored s | Eligible s | False episodes |
| --- | ---: | ---: | ---: |
{modes}

## Independent MCP handoff

Review `{review["id"]}` · revision {review["revision"]} · `{review["version_digest"]}`
{review["recommendations"][-1]["note"]}
The numerical gates passed. The independent reviewer requests more data. Member decision pending. Both proposal keys lack the start and decision tools. A valid proposal-only start and both decision requests returned 403. The launcher had shadow rights only. Temporary keys were revoked.
{len(data["tools"]["reviewer"])} tools offered, {len(data["mcp_calls"])} reviewer calls. No model calls or model charges. Local compute cost unavailable.

## Model trial

Unexecuted. Trial setup is separate from this scripted result.
"""


def scripted(seed):
    started = time.monotonic()
    path = ROOT / identifier()
    data = check_stack()
    data.update(
        started=datetime.now(UTC).isoformat(),
        model="not executed",
        model_cost=0,
        commits=subprocess.check_output(
            ["git", "log", "-1", "--format=%H %P", "HEAD"], text=True
        ).split(),
    )
    print("Journey", path, flush=True)
    with account() as member:
        try:
            data.update(prepare(member, path, seed))
            proposal = participant(
                path, "designer", "design", name=path.name, policy=POLICY
            )
            data["design"] = proposal
            write(path, "design.json", proposal)
            mid, window = stream(
                path, data["topic"], data["ids"], data["holdout"], proposal
            )
            write(path, "window.json", window)
            result = evaluate(member, data["ids"], mid, window, data["holdout"])
            data.update(result)
            data.update(handoff(path, proposal, mid, window, result))
            assert data["metrics"]["action"] == "request_approval", data["metrics"]
        finally:
            revoke(member, path)
    data["stages"] = dict.fromkeys(
        [
            "discovery",
            "frozen_replay",
            "planted_copy",
            "permission_checks",
            "shadow",
            "http_mcp_comparison",
            "independent_review",
            "key_revocation",
        ],
        "passed",
    )
    data["member_decision"] = "pending"
    data["seconds"] = time.monotonic() - started
    write(path, "report.json", data)
    (path / "summary.md").write_text(summary(data))
    print(summary(data))


def decision(review_id, decide):
    check_stack()
    with account(interactive=decide) as member:
        r = member.get_monitor_review(review_id)
        print(json.dumps(r, indent=2))
        if decide and not r["decision"]:
            outcome = input("Type approve or decline, or press Return to cancel: ")
            if (
                outcome == "approve"
                and r["recommendations"][-1]["action"] != "request_approval"
            ):
                print(
                    "Approval requires a recommendation seeking approval. No decision recorded."
                )
                return
            if outcome in ("approve", "decline"):
                note = input("Decision note: ")
                if note.strip():
                    result = member.decide_monitor_review(
                        review_id,
                        {
                            "outcome": outcome,
                            "note": note,
                            "expected_revision": r["revision"],
                            "version_digest": r["version_digest"],
                        },
                    )
                    print(result["decision"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=73)
    parser.add_argument("--review")
    parser.add_argument("--invite-operator", action="store_true")
    parser.add_argument("--decide", action="store_true")
    args = parser.parse_args()
    if args.decide and not args.review:
        parser.error("--decide requires --review")
    if args.invite_operator:
        check_stack()
        with account() as client:
            email = "operator@example.com"
            if not any(m["email"] == email for m in client.list_members()):
                client.create_invitation({"email": email, "role": "admin"})
            print("Local operator", email, "· Mailpit", MAIL)
        raise SystemExit
    if run.TRIAL and not args.review:
        parser.error("Use make agent-trial for the separate model fixture")
    if args.review:
        decision(args.review, args.decide)
    else:
        scripted(args.seed)
