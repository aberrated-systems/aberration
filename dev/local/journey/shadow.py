"""Launcher and independent checks for a closed observation window."""

from contextlib import contextmanager

import httpx
from aberration import ApiError, Client

from .fixture import MIN_COVERAGE, MIN_SECONDS, POLICY, millis, publish, score
from .operator import BASE, PORT, participant
from .participant import inspect_runs, launch_request


@contextmanager
def launcher_client(path):
    key = (path / "launcher").read_text().strip()
    if not key:
        raise SystemExit("Check the launcher key.")
    with (
        httpx.Client(timeout=60, trust_env=False) as http,
        Client(BASE, key, http=http, pause=0.5) as client,
    ):
        profile = client.get_agent()
        if (
            str(profile["id"]) != (path / "launcher.id").read_text().strip()
            or profile["starts"] != "shadow"
        ):
            raise SystemExit("Check the launcher identity and its shadow-only grant.")
        yield client


def validate(client, proposal, ids):
    if proposal["selected"] == proposal["baseline"]:
        raise ValueError("Choose two different frozen runs.")
    selected, baseline = [
        client.get_graph_run(proposal[key]) for key in ("selected", "baseline")
    ]
    return validate_pair(proposal, ids, selected, baseline)


def validate_pair(proposal, ids, selected, baseline):
    dataset_id = proposal.get("dataset")
    for key, run in (("selected", selected), ("baseline", baseline)):
        result = run["result"]
        if (
            run["id"] != proposal[key]
            or result["dataset_id"] != dataset_id
            or result["manifest"]["source"] != ("dataset" if dataset_id else "history")
        ):
            raise ValueError("Use the requested pair from original recorded telemetry.")
        eligibility = run.get("component_eligibility")
        if not eligibility:
            raise SystemExit("Update the local stack to check component eligibility.")
        if not eligibility["shadow_eligible"]:
            raise SystemExit(
                f"The {key} run needs a component check. Ask the designer to check "
                "component_eligibility and use replay_component for each draft."
            )
        elapsed = (millis(result["end"]) - millis(result["start"])) / 1000
        scored = result["alarms"]["evaluated_seconds"]
        if elapsed <= 0 or scored < MIN_SECONDS or scored < elapsed * MIN_COVERAGE:
            raise SystemExit(
                f"The {key} run needs {MIN_SECONDS} scored seconds and "
                f"{MIN_COVERAGE:.0%} elapsed coverage. Check the gaps before shadow."
            )
    try:
        inspect_runs(selected, baseline)
    except AssertionError:
        raise SystemExit(
            "Choose two passing runs on the same frozen inputs. Use replay_graph_run "
            "and keep the same bindings, runtime, fuel and scoring policy."
        ) from None
    body = launch_request(selected)
    bound = {v for lanes in body["bindings"].values() for v in lanes}
    if not set(ids[:2]) <= bound <= set(ids):
        raise SystemExit(
            "Bind at least flow and speed using only this trial's readings."
        )
    if body["max_stale_ms"] != 0 or selected["result"]["alarms"]["policy"] != POLICY:
        raise SystemExit("Use zero hold, zero warm-up ticks and a 1500 ms gap limit.")
    if selected["result"]["coverage"]["scored_ticks"] <= 0:
        raise SystemExit("Both replays need scored ticks. Check the bound readings.")
    return body


def launch(client, body):
    assert body["shadow"] is True
    started = client.create_component_graph_monitor(body)
    mid = started["monitor_id"]
    print("Shadow", mid, flush=True)

    def ready():
        monitor = client.get_monitor(mid)
        stage = monitor["operational_status"].get("stage")
        if stage in ("failed", "stopped"):
            raise RuntimeError(stage)
        return (
            monitor
            if stage in ("operational", "waiting_for_data", "running", "degraded")
            else None
        )

    monitor = client.wait_until(ready, bool, timeout=90, what="RADAR startup")
    assert monitor["active"] and monitor["shadow"] and started["shadow"]
    config = monitor["configuration"]["component_graph"]
    for field in ("graph", "fuel", "max_stale_ms"):
        assert config[field] == body[field]
    assert not config.get("held_seconds")
    bindings = {b["input_key"]: b["reading_id"] for b in config["bindings"]}
    assert {
        k: [bindings[lane] for lane in lanes]
        for k, lanes in config["input_lanes"].items()
    } == body["bindings"]
    return mid


def observe(client, ids, mid, window):
    rows = []
    cursor = {}

    def read():
        page = client.list_chart_evidence(
            reading_id=ids, monitor_id=mid, limit=200, **cursor
        )
        if page:
            rows.extend(page)
            last = page[-1]
            cursor.update(
                {
                    "after_" + key: last[key]
                    for key in ("created", "timestamp", "monitor_id", "sequence_number")
                }
            )
        return rows

    client.wait_until(
        read,
        lambda data: data and millis(data[-1]["timestamp"]) >= millis(window["end"]),
        timeout=60,
        what="Evidence cursor",
    )
    return [
        r
        for r in rows
        if millis(window["start"]) <= millis(r["timestamp"]) <= millis(window["end"])
    ]


def stream(path, topic, ids, plan, proposal):
    with launcher_client(path) as client:
        body = validate(client, proposal, ids)
        if proposal["proposal"] != body:
            raise ValueError(
                "The launch configuration differs from the confirmed proposal."
            )
        mid = launch(client, body)
        (path / "monitor").write_text(mid)
        window = publish(PORT, topic, plan, realtime=True)
        return mid, window


def evaluate(client, ids, mid, window, plan):
    rows = observe(client, ids, mid, window)
    report = client.get_monitor_alarms(mid, **window, **POLICY)
    assert report["complete"] and report["shadow"]
    assert report["ticks"] == len(rows)
    assert all(not row["alarm"] for row in rows)
    assert not client.query_alarms({"monitor_id": mid, "since": window["start"]})[
        "items"
    ]
    result = score(plan, rows, window["start"])
    assert report["evaluated_seconds"] == result["scored_seconds"]
    assert report["count"] == len(result["episode_offsets"])
    short = score(plan, rows[:10], window["start"], end=rows[:10][-1]["timestamp"])
    assert short["action"] == "request_data"
    return {"http": report, "metrics": result, "short_case": short, "raised": 0}


def handoff(path, proposal, mid, window, result):
    report = result["http"]
    assert (
        0 < report["firing_ticks"] == report["muted_ticks"] < report["evaluated_ticks"]
    )
    assert report["gap_seconds"] == 4
    assert result["metrics"]["by_mode"]["missing"]["scored"] == 0
    rid = participant(
        path,
        "designer",
        "save",
        proposal=proposal,
        monitor_id=mid,
        window=window,
        policy=POLICY,
    )
    print("Review", rid, flush=True)
    answer = participant(path, "reviewer", "review", review_id=rid)
    review = answer["review"]
    assert review["shadow"] == report and not review["decision"]
    refusals = {}
    for role in ["designer", "reviewer"]:
        with Client(BASE, (path / role).read_text()) as client:
            try:
                client.decide_monitor_review(
                    rid,
                    {
                        "expected_revision": review["revision"],
                        "version_digest": review["version_digest"],
                        "outcome": "decline",
                        "note": "Permission test",
                    },
                )
            except ApiError as e:
                assert e.status == 403
                refusals[role] = e.status
            else:
                raise AssertionError("Unexpected decision permission")
    return {
        "review": review,
        "mcp_calls": answer["calls"],
        "decision_refusals": refusals,
    }
