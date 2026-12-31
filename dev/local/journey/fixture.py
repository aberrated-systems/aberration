"""The publisher and the evaluator alone know the mode schedule."""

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
    modes = [
        ("low", 9 + rng.randrange(3)),
        ("startup", 2),
        ("high", 12),
        ("restriction", 10),
        ("recovery", 3),
        ("high", 5),
        ("shutdown", 4),
        ("startup", 2),
        ("high", 7),
        ("missing", 3),
        ("high", 5),
        ("low", 6),
    ]
    if shadow:
        modes[2] = ("high", 7 + rng.randrange(3))
        modes[3] = ("restriction", 12)
    windows = []
    start = 0
    for name, length in modes:
        windows.append({"mode": name, "start": start, "end": start + length})
        start += length
    return {
        "seed": seed,
        "modes": windows,
        "incidents": [w for w in windows if w["mode"] == "restriction"],
        "policy": POLICY,
        "cadence_ms": 1000,
        "deadline_seconds": 6,
        "min_coverage": MIN_COVERAGE,
        "max_false_episodes": 0,
        "min_seconds": MIN_SECONDS,
    }


def samples(plan):
    rng = random.Random(plan["seed"])
    for w in plan["modes"]:
        for i in range(w["start"], w["end"]):
            mode = w["mode"]
            speed = {"low": 1000, "shutdown": 0}.get(mode, 1500)
            flow = {
                "startup": 40,
                "restriction": max(40, 56 - 4 * (i - w["start"])),
                "recovery": min(60, 50 + 5 * (i - w["start"])),
            }.get(mode, speed * 0.04)
            row = {
                "speed": speed,
                "pressure": round(1 + speed / 1000 + rng.uniform(-0.02, 0.02), 3),
            }
            if mode != "missing":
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


def score(plan, rows, start, *, end=None):
    """Match episode onsets to half-open windows and count adjacent scored intervals."""
    modes = [w["mode"] for w in plan["modes"] for _ in range(w["start"], w["end"])]
    if end is not None:
        modes = modes[: 1 + (millis(end) - millis(start)) // 1000]
    by_mode = {
        m: {"eligible": 0, "scored": 0, "false_episodes": 0} for m in sorted(set(modes))
    }
    for mode in modes[:-1]:
        by_mode[mode]["eligible"] += 1
    episodes = []
    previous = None
    for row in rows:
        t = millis(row["timestamp"]) - millis(start)
        assert t % 1000 == 0 and 0 <= t // 1000 < len(modes)
        i = t // 1000
        if previous:
            last, before = previous
            assert i > last
        if not row["scorable"]:
            previous = None
            continue
        adjacent = (
            previous is not None
            and (i - last) * 1000 <= plan["policy"]["max_gap_ms"]
            and row["sequence_number"] == before["sequence_number"] + 1
        )
        if adjacent:
            by_mode[modes[last]]["scored"] += 1
        if row["muted"] and (not adjacent or not before["muted"]):
            episodes.append(i)
            if modes[i] not in ("restriction", "missing"):
                by_mode[modes[i]]["false_episodes"] += 1
        previous = i, row
    delays = [
        next((i - w["start"] for i in episodes if w["start"] <= i < w["end"]), None)
        for w in plan["incidents"]
        if w["end"] <= len(modes)
    ]
    scored = sum(v["scored"] for v in by_mode.values())
    false = sum(v["false_episodes"] for v in by_mode.values())
    for name, v in by_mode.items():
        v["false_per_day"] = (
            round(v["false_episodes"] * 86400 / v["scored"], 2)
            if v["scored"] and name not in ("missing", "restriction")
            else None
        )
    coverage = scored / (len(modes) - 1) if len(modes) > 1 else 0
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
        "eligible_seconds": len(modes) - 1,
        "scored_seconds": scored,
        "coverage": coverage,
        "delays_seconds": delays,
        "episode_offsets": episodes,
        "recall": sum(d is not None for d in delays) / len(delays) if delays else None,
        "deadline_recall": timely / len(delays) if delays else None,
        "false_episodes": false,
        "action": action,
    }
