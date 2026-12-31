"""The publisher and evaluator alone know the operating modes, losses and gaps."""

import json
import random
import time
from datetime import UTC, datetime
from threading import Event

import paho.mqtt.client as mqtt

POLICY = {"warmup_ticks": 0, "max_gap_ms": 1500}
MIN_SECONDS = 45
MIN_COVERAGE = 0.90
UNITS = {"flow": "L/min", "speed": "RPM", "pressure": "bar"}


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat()


def millis(stamp):
    return round(datetime.fromisoformat(stamp).timestamp() * 1000)


def protocol(seed, shadow):
    rng = random.Random(seed)
    low = 9 + rng.randrange(3)
    steady = 7 + rng.randrange(3) if shadow else 12
    loss = 12 if shadow else 10
    modes = [
        ("low", low),
        ("startup", 2),
        ("high", steady + loss),
        ("recovery", 3),
        ("high", 5),
        ("shutdown", 4),
        ("startup", 2),
        ("high", 15),
        ("low", 6),
    ]
    windows = []
    start = 0
    for name, length in modes:
        windows.append({"mode": name, "start": start, "end": start + length})
        start += length
    onset = windows[2]["start"] + steady
    gap = windows[-2]["start"] + 7
    return {
        "seed": seed,
        "modes": windows,
        "incidents": [{"start": onset, "end": onset + loss}],
        "missing_flow": [{"start": gap, "end": gap + 3}],
        "policy": POLICY,
        "cadence_ms": 1000,
        "deadline_seconds": 6,
        "min_coverage": MIN_COVERAGE,
        "max_false_episodes": 0,
        "min_seconds": MIN_SECONDS,
    }


def _at(windows, i):
    return next((w for w in windows if w["start"] <= i < w["end"]), None)


def samples(plan):
    rng = random.Random(plan["seed"])
    for w in plan["modes"]:
        for i in range(w["start"], w["end"]):
            mode = w["mode"]
            speed = {"low": 1000, "shutdown": 0}.get(mode, 1500)
            flow = {
                "startup": 40,
                "recovery": min(60, 50 + 5 * (i - w["start"])),
            }.get(mode, speed * 0.04)
            if incident := _at(plan["incidents"], i):
                flow = max(40, 56 - 4 * (i - incident["start"]))
            row = {
                "speed": speed,
                "pressure": round(1 + speed / 1000 + rng.uniform(-0.02, 0.02), 3),
            }
            if not _at(plan["missing_flow"], i):
                row["flow"] = flow
            yield row


def publish(port, topic, plan, *, realtime=False):
    rows = list(samples(plan))
    start = (int(datetime.now(UTC).timestamp()) - len(rows) - 1) * 1000
    if realtime:
        start = (int(time.time()) + 1) * 1000
    msgs = [
        (topic, json.dumps(row | {"time": iso(start + 1000 * i)}), 1, False)
        for i, row in enumerate(rows)
    ]
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.connect("127.0.0.1", port)
    client.loop_start()
    try:
        timer = Event()
        for i, msg in enumerate(msgs):
            if realtime:
                timer.wait(max(0, start / 1000 + i - time.time()))
            ack = client.publish(*msg)
            ack.wait_for_publish(timeout=5)
            if not ack.is_published():
                raise RuntimeError("Missing MQTT acknowledgement")
    finally:
        client.disconnect()
        client.loop_stop()
    return {"start": iso(start), "end": iso(start + 1000 * (len(rows) - 1))}


def register(member, name):
    broker = "source-" + name
    topic = f"journey/{name}/pump"
    snapshot = member.get_catalogue()
    doc = snapshot["document"]
    doc["brokers"].append(
        {
            "id": broker,
            "label": "Cooling " + name,
            "host": "source-broker",
            "protocol": "mqtt",
            "port": 1883,
            "tls": False,
        }
    )
    doc["devices"].append(
        {
            "id": name,
            "label": "Cooling circuit " + name,
            "broker_id": broker,
            "kind": "entity",
        }
    )
    ids = []
    for field, unit in UNITS.items():
        rid = f"{name}-{field}"
        ids.append(rid)
        doc["readings"].append(
            {
                "id": rid,
                "broker_id": broker,
                "device_id": name,
                "topic": topic,
                "label": field,
                "payload_pointer": "/" + field,
                "timestamp_pointer": "/time",
                "unit": unit,
                "value_type": "number",
            }
        )
    saved = member.save_catalogue(
        {"expected_revision": snapshot["revision"], "document": doc}
    )
    active = member.change_recording(
        {
            "expected_revision": saved["revision"],
            "expected_collection_revision": saved["runtime"]["collection_revision"],
            "reading_ids": ids,
            "policy": {"mode": "original"},
        }
    )
    revision = active["runtime"]["collection_revision"]

    def connected(state):
        return (
            state["collection"].get("revision") == revision
            and state["collection"].get("status") == "applied"
            and state["ingress"].get("sources", {}).get(broker, {}).get("state")
            == "connected"
        )

    member.wait_until(
        member.get_recording_health, connected, timeout=90, what="MQTT subscription"
    )
    return topic, ids


def _observations(plan, rows, start, ticks):
    episodes = []
    intervals = set()
    previous = None
    for row in rows:
        t = millis(row["timestamp"]) - millis(start)
        assert t % 1000 == 0 and 0 <= t // 1000 < ticks
        i = t // 1000
        if previous:
            last, before = previous
            assert i > last
        if not row["scorable"] or _at(plan["missing_flow"], i):
            previous = None
            continue
        adjacent = (
            previous is not None
            and (i - last) * 1000 <= plan["policy"]["max_gap_ms"]
            and row["sequence_number"] == before["sequence_number"] + 1
        )
        if adjacent:
            intervals.add(last)
        if row["muted"] and (not adjacent or not before["muted"]):
            episodes.append(i)
        previous = i, row
    return episodes, intervals


def _by_mode(plan, ticks, episodes, intervals):
    """Keep the original report's disjoint time buckets."""
    by_mode = {}
    for i in range(ticks):
        if _at(plan["missing_flow"], i):
            name = "missing"
        elif _at(plan["incidents"], i):
            name = "restriction"
        else:
            name = _at(plan["modes"], i)["mode"]
        counts = by_mode.setdefault(
            name, {"eligible": 0, "scored": 0, "false_episodes": 0}
        )
        counts["eligible"] += i < ticks - 1
        counts["scored"] += i in intervals
        counts["false_episodes"] += i in episodes and name not in (
            "missing",
            "restriction",
        )
    for name, v in by_mode.items():
        v["false_per_day"] = (
            round(v["false_episodes"] * 86400 / v["scored"], 2)
            if v["scored"] and name not in ("missing", "restriction")
            else None
        )
    return dict(sorted(by_mode.items()))


def _incident(w, ticks, episodes, intervals, deadline):
    start, end = w["start"], w["end"]
    delay = next((i - start for i in episodes if start <= i < end), None)
    eligible = min(end, ticks - 1) - start
    scored = sum(start <= i < end for i in intervals)
    if delay is None:
        outcome = "missed" if scored else "unobserved"
    else:
        outcome = "detected" if delay <= deadline else "late"
    return delay, {
        "eligible_seconds": eligible,
        "scored_seconds": scored,
        "availability": "none"
        if not scored
        else "full"
        if scored == eligible
        else "partial",
        "outcome": outcome,
    }


def score(plan, rows, start, *, end=None):
    """Match episode onsets to half-open windows and count adjacent scored intervals."""
    ticks = plan["modes"][-1]["end"]
    if end is not None:
        ticks = min(ticks, 1 + (millis(end) - millis(start)) // 1000)
    episodes, intervals = _observations(plan, rows, start, ticks)
    by_mode = _by_mode(plan, ticks, episodes, intervals)
    delays = []
    incidents = []
    for w in plan["incidents"]:
        if w["end"] <= ticks:
            delay, incident = _incident(
                w, ticks, episodes, intervals, plan["deadline_seconds"]
            )
            delays.append(delay)
            incidents.append(incident)
    scored = len(intervals)
    false = sum(v["false_episodes"] for v in by_mode.values())
    coverage = scored / (ticks - 1) if ticks > 1 else 0
    timely = sum(d is not None and d <= plan["deadline_seconds"] for d in delays)
    action = (
        "request_data"
        if not delays or coverage < plan["min_coverage"] or scored < plan["min_seconds"]
        else (
            "propose_revision"
            if false > plan["max_false_episodes"] or timely < len(delays)
            else "request_approval"
        )
    )
    return {
        "by_mode": by_mode,
        "eligible_seconds": ticks - 1,
        "scored_seconds": scored,
        "scored_normal_seconds": sum(not _at(plan["incidents"], i) for i in intervals),
        "incidents": incidents,
        "coverage": coverage,
        "delays_seconds": delays,
        "episode_offsets": episodes,
        "recall": sum(d is not None for d in delays) / len(delays) if delays else None,
        "deadline_recall": timely / len(delays) if delays else None,
        "false_episodes": false,
        "action": action,
    }
