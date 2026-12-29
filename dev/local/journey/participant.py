"""Scripted participants. Only public SDK calls and MCP are available here."""

import asyncio
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import httpx2
from aberration import ApiError, Client
from mcp import Client as MCP
from mcp.client.streamable_http import streamable_http_client

URL = "http://core:8000"
FIELDS = ("flow", "speed", "pressure")
PORTS = ["flow", "speed", "rule.fired"]


def ms(stamp):
    return round(datetime.fromisoformat(stamp).timestamp() * 1000)


def inspect_runs(first, second):
    assert (
        first["id"] == second["source_run_id"] or second["id"] == first["source_run_id"]
    )
    for field in (
        "inputs_digest",
        "bindings",
        "runtime_revision",
        "host_version",
        "fuel",
    ):
        assert first[field] == second[field]
    left, right = first["result"], second["result"]
    for result in (left, right):
        assert result["passed"] and not result["coverage"]["truncated"]
        assert result["manifest"]["input_digest"] == first["inputs_digest"]
    for key in ("loaded_ticks", "scored_ticks", "max_stale_ms", "inputs", "scored"):
        assert left["coverage"][key] == right["coverage"][key]
    assert left["alarms"]["policy"] == right["alarms"]["policy"]


def launch_request(run):
    title = (run["graph"].get("title") or "").strip()[:120] or "cooling-shadow"
    return {
        "graph": run["graph"],
        "bindings": run["bindings"],
        "fuel": run["fuel"],
        "max_stale_ms": run["result"]["coverage"]["max_stale_ms"],
        "display_name": title,
        "shadow": True,
    }


def rule(client, name, ids):
    component = client.write_component(
        {"name": name, "source": Path(__file__).with_name("rule.rs").read_text()}
    )
    build = client.build_component(component["id"])
    assert build["build_state"] == "built", build["build_log"]
    test = client.replay_component(component["id"], {"bindings": ids, "days": 1})
    assert test["passed"], test["failure"]
    return {
        "id": "rule",
        "component": name + "@" + build["card"]["version"],
        "digest": build["wasm_digest"],
    }


def graph(device, node, relative):
    return {
        "format": "aberration.graph/1",
        "title": ("Relative " if relative else "Absolute ") + device["id"],
        "inputs": [
            {
                "id": field,
                "reading": {
                    "source": device["broker_id"],
                    "entity": device["id"],
                    "field": field,
                },
            }
            for field in FIELDS
        ],
        "nodes": [node | {"settings": {"relative": int(relative)}}],
        "wires": [{"from": field, "to": "rule." + field} for field in FIELDS],
    }


def recording(client, run):
    page = client.get_graph_run_recording(run["id"], limit=200)
    assert page["next_start_ms"] is None
    return {t["time"]: t["ports"] for t in page["ticks"]}


def discover(client, name):
    device = next(d for d in client.list_devices() if d["id"] == name)
    readings = client.list_device_readings(name)
    ids = {r["label"]: r["id"] for r in readings}
    assert {r["label"]: r["unit"] for r in readings} == {
        "flow": "L/min",
        "speed": "RPM",
        "pressure": "bar",
    }
    profiles = {
        field: client.profile_reading(rid, days=1)["recent"]
        for field, rid in ids.items()
    }
    assert all(p["interval_seconds"] == 1 for p in profiles.values())
    data = {
        field: {
            ms(r["timestamp"]): r["value"]
            for r in client.measurements(rid, profiles[field]["first"])
        }
        for field, rid in ids.items()
    }
    times = sorted(data["speed"])
    assert times == sorted(data["pressure"]) and set(data["flow"]) < set(times)
    return device, ids, profiles, data, times


def design(client, name, policy):
    device, ids, profiles, data, times = discover(client, name)
    dataset = client.import_dojo_history(
        {
            "name": name + " recorded",
            "reading_ids": list(ids.values()),
            "start": profiles["speed"]["first"],
            "end": (
                datetime.fromisoformat(profiles["speed"]["last"])
                + timedelta(milliseconds=1)
            ).isoformat(),
        }
    )
    node = rule(client, "loss-" + name, ids)
    request = {
        "graph": graph(device, node, False),
        "bindings": {k: [ids[k]] for k in FIELDS},
        "dataset_id": dataset["id"],
        "max_stale_ms": 0,
        "alarm_policy": policy,
    }
    base = client.replay_component_graph(request)
    candidate = client.replay_graph_run(
        base["run_id"], {"graph": graph(device, node, True)}
    )
    first, second = [client.get_graph_run(r["run_id"]) for r in (base, candidate)]
    inspect_runs(first, second)
    old, new = recording(client, first), recording(client, second)
    assert sorted(new) == sorted(old) == times
    for t in times:
        for field in FIELDS:
            assert new[t][field] == old[t][field] == data[field].get(t)
    assert candidate["coverage"]["scored_ticks"] == len(data["flow"])
    assert 0 < candidate["alarms"]["count"] < base["alarms"]["count"]
    cases = compare(old, new)
    planted = fault(
        client,
        dataset,
        request | {"graph": second["graph"]},
        ids["flow"],
        new,
        profiles,
    )
    try:
        client.create_component_graph_monitor(launch_request(second))
    except ApiError as e:
        assert e.status == 403
    else:
        raise AssertionError("Proposal key was able to start")
    return {
        "baseline": first["id"],
        "selected": second["id"],
        "dataset": dataset["id"],
        "cases": cases,
        "planted": planted,
        "profiles": profiles,
        "proposal_start": 403,
        "episodes": [r["alarms"]["count"] for r in (base, candidate)],
        "inputs_digest": first["inputs_digest"],
        "coverage": candidate["coverage"],
        "host": second["host_version"],
        "revision": second["runtime_revision"],
        "proposal": launch_request(second),
    }


def compare(old, new):
    low = next(
        t
        for t, v in new.items()
        if v["speed"] == 1000 and old[t]["rule.fired"] and not v["rule.fired"]
    )
    start = next(
        t
        for t, v in new.items()
        if v["speed"] == 1500 and v["flow"] == 40 and not v["rule.fired"]
    )
    alarm = next(
        t
        for t, v in new.items()
        if v["rule.fired"] and v["flow"] == 40 and v["speed"] == 1500
    )
    delay = alarm - 1000
    assert (
        old[delay]["rule.fired"]
        and not new[delay]["rule.fired"]
        and new[delay]["speed"] == 1500
    )
    return [
        {
            "source": source,
            "stance": stance,
            "time_ms": t,
            "ports": PORTS,
            "finding": note,
        }
        for source, stance, t, note in [
            ("baseline", "for", low, "The absolute rule fires at the lower load."),
            ("selected", "for", low, "The relative rule tolerates this load."),
            ("selected", "for", start, "The brief high-speed start is quiet."),
            ("selected", "for", alarm, "Sustained low flow at high speed fires."),
            (
                "baseline",
                "against",
                delay,
                "The absolute rule flags the developing loss sooner.",
            ),
            (
                "selected",
                "against",
                delay,
                "Persistence delays the warning here despite high speed and low flow.",
            ),
        ]
    ]


def fault(client, dataset, request, flow_id, new, profiles):
    steady = next(
        t
        for t in new
        if all(new.get(t + i * 1000, {}).get("flow") == 60 for i in range(7))
    )

    def stamp(t):
        return datetime.fromtimestamp(
            t / 1000, datetime.fromisoformat(profiles["flow"]["last"]).tzinfo
        ).isoformat()

    series = next(s["id"] for s in dataset["series"] if s["reading_id"] == flow_id)
    copy = client.inject_dojo_faults(
        dataset["id"],
        {
            "name": dataset["name"] + " planted",
            "faults": [
                {
                    "kind": "drift",
                    "size": -20,
                    "series_id": series,
                    "start_at": stamp(steady),
                    "end_at": stamp(steady + 6000),
                    "onset_seconds": 3,
                }
            ],
        },
    )
    assert copy["id"] != dataset["id"]
    result = client.replay_component_graph(request | {"dataset_id": copy["id"]})
    assert result["passed"] and result["label_evaluation"]["caught"] == 1
    return {
        "dataset": copy["id"],
        "run_id": result["run_id"],
        "evaluation": result["label_evaluation"],
    }


def save(client, proposal, monitor_id, window, policy):
    report = client.get_monitor_alarms(monitor_id, **window, **policy)
    cases = proposal["cases"] + [
        {
            "source": "shadow",
            "stance": "for",
            "time_ms": ms(report["listed"][0]["start"]),
            "finding": "Muted shadow firing.",
        },
        {
            "source": "shadow",
            "stance": "against",
            "time_ms": ms(report["start"]),
            "finding": "Quiet at the window boundary. This short run cannot establish a daily alarm rate.",
        },
    ]
    review = client.create_monitor_review(
        {
            "objective": "Detect sustained flow loss at comparable pump speed.",
            "constraints": [
                "Tolerate starts, stops and both loads.",
                "No live alerts. Detect within six seconds. Require 90% coverage and no false episodes.",
            ],
            "protocol": "Compare identical frozen one-second inputs. No hold or warm-up. Break at 1.5 s or missing data. Compare a 45 L/min limit to three ticks below 0.034 times RPM. Exclude the planted copy.",
            "selected_run_id": proposal["selected"],
            "baseline_run_id": proposal["baseline"],
            "shadow_monitor_id": monitor_id,
            "shadow_start": window["start"],
            "shadow_end": window["end"],
            "cases": cases,
            "recommendation": {
                "action": "request_data",
                "note": "Repeat starts near the persistence boundary and check longer operation across the input gap.",
            },
        }
    )
    return review["id"]


async def review(call, review_id):
    r = await call("get_monitor_review", review_id=review_id)
    runs = {
        source: await call("get_graph_run", run_id=r[source]["run_id"])
        for source in ("baseline", "selected")
    }
    inspect_runs(*runs.values())
    assert runs["selected"]["inputs_digest"] == r["inputs_digest"]
    for case in r["cases"]:
        if case["source"] == "shadow":
            assert not case["observation"]["alarm"]
            continue
        page = await call(
            "get_graph_run_recording",
            run_id=runs[case["source"]]["id"],
            ports=case["ports"],
            start_ms=case["time_ms"],
            end_ms=case["time_ms"],
        )
        assert page["ticks"] == [{"time": case["time_ms"], "ports": case["values"]}]
    counter = next(
        c for c in r["cases"] if c["stance"] == "against" and c["source"] == "selected"
    )
    assert not counter["values"]["rule.fired"] and any(
        c["source"] == "baseline"
        and c["time_ms"] == counter["time_ms"]
        and c["values"]["rule.fired"]
        for c in r["cases"]
    )
    report = await call(
        "get_monitor_alarms",
        monitor_id=r["shadow"]["monitor_id"],
        start=r["shadow_start"],
        end=r["shadow_end"],
        **r["shadow"]["policy"],
    )
    assert report == r["shadow"] and report["complete"]
    assert (
        report["evaluated_ticks"] > report["muted_ticks"] > 0
        and report["gap_seconds"] > 0
    )
    note = (
        f"At {counter['time_ms']} the baseline reacts to {counter['values']['flow']} L/min at {counter['values']['speed']} RPM before the candidate. "
        f"Only {report['evaluated_seconds']} seconds scored, with {report['gap_seconds']} seconds uncovered. Collect more startups and losses near gaps before approval."
    )
    updated = await call(
        "recommend_monitor_action",
        review_id=review_id,
        expected_revision=r["revision"],
        action="request_data",
        note=note,
    )
    assert updated["revision"] == r["revision"] + 1 and not updated["decision"]
    return updated


async def mcp(key, review_id=None):
    calls = []
    async with (
        httpx2.AsyncClient(
            headers={"Authorization": "Bearer " + key}, trust_env=False
        ) as http,
        MCP(streamable_http_client(URL + "/v1/mcp", http_client=http)) as client,
    ):
        tools = sorted(t.name for t in (await client.list_tools()).tools)
        assert not {
            "start_component_graph_monitor",
            "stop_monitor",
            "decide_monitor_review",
        } & set(tools)

        async def call(tool, **kwargs):
            assert tool in tools
            result = await client.call_tool(tool, kwargs)
            assert not result.is_error, tool
            calls.append(tool)
            return json.loads(result.content[0].text)

        assert (await call("get_access"))["starts"] == "nothing"
        result = await review(call, review_id) if review_id else None
        return {"tools": tools, "calls": calls, "review": result}


if __name__ == "__main__":
    task, key, args = json.load(sys.stdin)
    if task == "review" or task == "probe":
        answer = asyncio.run(mcp(key, **args))
    else:
        with Client(url=URL, key=key, timeout=110) as client:
            assert client.get_agent()["starts"] == "nothing"
            answer = {"design": design, "save": save}[task](client, **args)
    print(json.dumps(answer))
