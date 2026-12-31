"""Local installation and credential lifecycle. Never imported by participants."""

import json
import re
import secrets
import subprocess
from contextlib import contextmanager
from getpass import getpass
from pathlib import Path

import httpx
from aberration import ApiError, Client

from dev.local import run

SETTINGS = run.read_environment(run.ENV_FILE)
PROJECT = SETTINGS["COMPOSE_PROJECT_NAME"]
ROOT = run.LOCAL / "state" / PROJECT
BASE = "http://127.0.0.1:" + str(int(SETTINGS["LOCAL_FRONTEND_PORT"])) + "/api"
MAIL = "http://127.0.0.1:" + str(int(SETTINGS["LOCAL_MAILPIT_PORT"]))
PORT = int(SETTINGS["LOCAL_SOURCE_MQTT_PORT"])


def check_stack():
    if not __debug__ or SETTINGS.get("LOCAL_JOURNEY_ENABLED") != "true":
        raise RuntimeError("Use a journey installation with Python assertions enabled.")
    run.ensure_local_docker(run.deployment_environment())
    with httpx.Client(base_url=BASE, trust_env=False) as http:
        for endpoint, expected in (("/health", "healthy"), ("/ready", "ready")):
            response = http.get(endpoint)
            if response.status_code != 200 or response.json().get("status") != expected:
                raise RuntimeError(f"The local API failed its {endpoint} check.")
        schema = http.get("/openapi.json").raise_for_status().json()
    ops = {
        v["operationId"]
        for item in schema["paths"].values()
        for v in item.values()
        if "operationId" in v
    }
    required = {
        "accept_invitation",
        "create_invitation",
        "list_members",
        "login",
        "create_agent",
        "get_agent",
        "revoke_agent",
        "get_catalogue",
        "save_catalogue",
        "change_recording",
        "get_recording_health",
        "list_devices",
        "list_device_readings",
        "profile_reading",
        "list_measurements",
        "write_component",
        "build_component",
        "replay_component",
        "import_dojo_history",
        "inject_dojo_faults",
        "validate_graph",
        "replay_component_graph",
        "replay_graph_run",
        "get_graph_run",
        "get_graph_run_recording",
        "create_component_graph_monitor",
        "get_monitor",
        "list_chart_evidence",
        "get_monitor_alarms",
        "query_alarms",
        "create_monitor_review",
        "get_monitor_review",
        "recommend_monitor_action",
        "decide_monitor_review",
    }
    if required - ops:
        raise RuntimeError(sorted(required - ops))
    return {"api_version": schema["info"]["version"], "operations": len(ops)}


def invitation(email):
    with httpx.Client(base_url=MAIL, trust_env=False) as mail:
        for msg in mail.get("/api/v1/messages").json()["messages"]:
            if email in [to["Address"] for to in msg["To"]]:
                body = mail.get("/api/v1/message/" + msg["ID"]).json()["Text"]
                if link := re.search(r"/register#token=([A-Za-z0-9_-]+)", body):
                    return link[1]
    return None


def setup_login(http, email):
    private = ROOT / "member"
    pending = ROOT / "member.pending"

    def login(password):
        return http.post("/v1/auth/login", json={"email": email, "password": password})

    if private.exists():
        return login(private.read_text())
    if pending.exists():
        response = login(pending.read_text())
        if response.status_code != 401:
            response.raise_for_status()
            pending.rename(private)
            return response
    token = invitation(email)
    if not token:
        raise RuntimeError("Run local-bootstrap-admin on a fresh journey project.")
    if not pending.exists():
        ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        run.private_write(pending, secrets.token_urlsafe(34) + "Aa5!")
    password = pending.read_text()
    http.post(
        "/v1/auth/accept-invitation",
        json={"token": token, "password": password},
    ).raise_for_status()
    pending.rename(private)
    return login(password)


@contextmanager
def account(*, interactive=False):
    with httpx.Client(base_url=BASE, trust_env=False, timeout=30) as http:
        if interactive:
            email = input("Local member email: ").strip()
            password = getpass("Local member password: ")
            login = http.post(
                "/v1/auth/login", json={"email": email, "password": password}
            )
        else:
            login = setup_login(http, SETTINGS["SUPERUSER_MAIL"])
        login.raise_for_status()
        with Client(BASE, login.json()["access_token"], pause=0.4, http=http) as member:
            yield member


def provision(member, path):
    path.mkdir(mode=0o700)
    for role, starts in [
        ("designer", "nothing"),
        ("reviewer", "nothing"),
        ("launcher", "shadow"),
    ]:
        result = member.create_agent({"name": role + " " + path.name, "starts": starts})
        assert result["starts"] == starts
        run.private_write(path / (role + ".id"), str(result["id"]))
        run.private_write(path / role, result["key"])


def issue_reviewer(member, marker, issuing, request):
    """Reserve this review before asking for a single-use key response."""
    try:
        run.private_write(marker, request["blind_review"]["review_id"])
        run.private_write(issuing, json.dumps(request))
    except BaseException:
        issuing.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        raise
    try:
        return member.create_agent(request)
    except ApiError as exc:
        if 400 <= exc.status < 500:
            issuing.unlink()
            marker.unlink()
        raise


def pending_reviewer(member, path):
    """Find a replacement whose one-time key response was interrupted."""
    request = json.loads((path / "reviewer.issuing").read_text())
    for profile in member.list_agents():
        if (
            profile["name"] == request["name"]
            and profile.get("blind_review") == request["blind_review"]
        ):
            return str(profile["id"])
    return None


def revoke(member, path):
    errors = []
    issuing = path / "reviewer.issuing"
    for role in ["designer", "reviewer", "reviewer.pending", "launcher"]:
        key = path / role
        id_file = path / (role + ".id")
        try:
            agent_id = id_file.read_text().strip() if id_file.exists() else None
            if role == "reviewer.pending" and issuing.exists() and not agent_id:
                agent_id = pending_reviewer(member, path)
            if agent_id:
                try:
                    member.revoke_agent(agent_id)
                except ApiError as exc:
                    if exc.status != 404 or exc.detail != "Agent not found":
                        raise
            if role == "reviewer.pending":
                issuing.unlink(missing_ok=True)
            id_file.unlink(missing_ok=True)
            key.unlink(missing_ok=True)
        except (OSError, ApiError, httpx.HTTPError) as exc:
            errors.append((role, exc))
    if errors:
        raise errors[0][1]


def participant(path, role, task, **kwargs):
    assert role in ("designer", "reviewer")
    cmd = run.compose_command() + ["run", "--rm", "--no-deps", "-T", "participant"]
    result = subprocess.run(
        cmd,
        input=json.dumps([task, (path / role).read_text(), kwargs]),
        text=True,
        env=run.deployment_environment(),
        stdout=subprocess.PIPE,
        timeout=210,
        check=True,
    )
    return json.loads(result.stdout)


def probe(path):
    results = {}
    for role in ("designer", "reviewer"):
        result = participant(path, role, "probe")
        tools = result["tools"]
        assert {
            "get_access",
            "get_graph_run",
            "get_graph_run_recording",
            "replay_graph_run",
            "get_monitor_alarms",
            "create_monitor_review",
            "recommend_monitor_action",
            "get_monitor_review",
        } <= set(tools)
        results[role] = tools
    return results


def login_volume(path, role):
    marker = path / (role + ".login")
    if marker.is_symlink() or not marker.is_file():
        raise ValueError("No trial login volume")
    volume = marker.read_text()
    if not re.fullmatch(re.escape(f"{PROJECT}-{role}-") + "[0-9a-f]{32}", volume):
        raise ValueError("Unexpected trial volume")
    return volume


def session_metrics(path, role, environment):
    """Return only aggregates from the single rollout in this role's trial volume."""
    try:
        volume = login_volume(path, role)
    except ValueError:
        return {"available": False, "reason": "Missing or unexpected trial volume"}
    reader = """
import sys
from pathlib import Path
root = Path("/sessions")
files = [
    p for p in root.rglob("rollout-*.jsonl")
    if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(root)
]
if len(files) != 1:
    sys.exit(1)
sys.stdin = files[0].open(encoding="utf-8")
"""
    proc = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--log-driver=none",
            "--read-only",
            "--user=65534:65534",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--mount",
            f"type=volume,source={volume},target=/sessions,volume-subpath=sessions,readonly,volume-nocopy",
            "-i",
            "--entrypoint",
            "python",
            PROJECT + "-participant",
            "-I",
            "-B",
            "-",
        ],
        env=environment,
        input=reader + Path(__file__).with_name("metrics.py").read_text(),
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    if proc.returncode:
        return {"available": False, "reason": "Expected one readable trial session"}
    return json.loads(proc.stdout)
