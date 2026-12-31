"""Start or recover a dedicated local trial without invoking either participant."""

import argparse
import fcntl
import json
import os
import re
import socket
import subprocess
import sys

import httpx
from aberration import ApiError, Client, TimedOut

from dev.local import run

SETUP = {"start", "resume"}
RESUME = "Run make agent-trial ARGS=resume."
STOP = "Keep the records and run make agent-trial ARGS=stop."


def docker(*args, environment=None):
    return subprocess.check_output(
        ["docker", *args],
        env=environment,
        text=True,
        stderr=subprocess.PIPE,
        timeout=30,
    ).strip()


def prerequisites():
    try:
        run.ensure_local_docker(dict(os.environ))
        architecture = docker("version", "--format", "{{.Server.Arch}}")
    except (OSError, subprocess.SubprocessError):
        raise SystemExit(
            "Open Docker Desktop and wait for Engine running. "
            "Check docker context show and docker version."
        ) from None
    if architecture not in {"arm64", "amd64"}:
        raise SystemExit("Select a local arm64 or amd64 Docker engine.")
    try:
        compose = docker("compose", "version", "--short")
        version = re.match(r"v?(\d+)\.(\d+)\.(\d+)", compose)
        docker("buildx", "version")
    except (OSError, subprocess.SubprocessError):
        raise SystemExit("Install Docker Desktop with Compose and Buildx.") from None
    if not version or tuple(map(int, version.groups())) < (2, 24, 4):
        raise SystemExit("Update Docker Desktop to include Compose 2.24.4 or newer.")


def check_ports(owned):
    for port in set(run.PORTS.values()) - owned:
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                raise SystemExit(
                    f"Loopback port {port} is busy. Check which project owns it. "
                    "Stop an earlier trial from its own checkout before continuing."
                ) from None


def initialize(project):
    label = "label=com.docker.compose.project=" + project
    if (run.LOCAL / "state" / project).exists() or any(
        docker(*cmd, "--filter", label)
        for cmd in (["ps", "-aq"], ["volume", "ls", "-q"], ["network", "ls", "-q"])
    ):
        raise SystemExit(
            "Trial records exist without .env.trial. Restore this checkout's "
            "original configuration or use a fresh checkout."
        )
    check_ports(set())
    run.initialize(
        argparse.Namespace(
            project=project,
            frontend_port=run.PORTS["LOCAL_FRONTEND_PORT"],
            api_port=run.PORTS["LOCAL_API_PORT"],
            admin_email="admin@example.com",
        )
    )


def check_configuration(project, step):
    settings = run.read_environment(run.ENV_FILE)
    if settings.get("COMPOSE_PROJECT_NAME") != project:
        raise SystemExit("Restore the private .env.trial for this checkout.")
    if step in {"stop", "metrics"}:
        return
    expected = {key: str(port) for key, port in run.PORTS.items()}
    expected.update(
        LOCAL_JOURNEY_ENABLED="true",
        FRONTEND_IMAGE=f"{project}-frontend:dev",
        CORE_IMAGE=f"{project}-core:dev",
        MQTT_RADAR_IMAGE=f"{project}-mqtt-radar:dev",
        FRONTEND_BASE_URL=f"http://127.0.0.1:{run.PORTS['LOCAL_FRONTEND_PORT']}",
        JOURNEY_REVISION=subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=run.ROOT, text=True
        ).strip(),
    )
    if any(settings.get(k) != v for k, v in expected.items()):
        raise SystemExit(
            "The trial configuration changed. Restore this checkout's original "
            ".env.trial and revision, or start in a fresh checkout."
        )


def service_ports():
    output = docker(
        *run.compose_command()[1:],
        "ps",
        "--format",
        "json",
        environment=run.deployment_environment(),
    )
    running = set()
    ports = set()
    for line in output.splitlines():
        service = json.loads(line)
        if service["State"] != "running":
            continue
        ports.update(
            p["PublishedPort"]
            for p in service.get("Publishers") or []
            if p.get("URL") == "127.0.0.1"
        )
        if service.get("Health") in {"", "healthy", None}:
            running.add(service["Service"])
    required = {"frontend", "core", "mqtt-radar", "component-worker", "source-broker"}
    return ports, required <= running and set(run.PORTS.values()) <= ports


def image_exists(*images):
    return (
        subprocess.run(
            ["docker", "image", "inspect", *images],
            capture_output=True,
            timeout=30,
            check=False,
        ).returncode
        == 0
    )


def bring_up(trial, ports):
    check_ports(ports)
    environment = run.deployment_environment()
    compose = run.compose_command()
    images = docker(*compose[1:], "config", "--images", environment=environment)
    if not images:
        raise SystemExit("Check the trial Compose configuration.")
    up = [
        *compose,
        "up",
        "--detach",
        "--no-recreate",
        "--wait",
        "--wait-timeout",
        "300",
    ]
    print("Starting the trial services. The first build can take several minutes.")
    with run.public_image_environment(environment) as scoped:
        if image_exists(*images.splitlines()):
            run.execute([*up, "--no-build", "--pull", "never"], scoped)
        else:
            run.execute([*up, "--build"], scoped)
        if not image_exists(trial.PROJECT + "-participant"):
            run.execute([*compose, "build", "participant"], scoped)
        if not image_exists(trial.IMAGE):
            folder = run.LOCAL / "journey"
            run.execute(
                [
                    "docker",
                    "build",
                    "--build-arg",
                    f"CODEX_VERSION={trial.VERSION}",
                    "-t",
                    trial.IMAGE,
                    "-f",
                    str(folder / "Sol.Dockerfile"),
                    str(folder),
                ],
                scoped,
            )
    version = docker(
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--tmpfs=/tmp",
        "--volume=/home/participant/.codex",
        trial.IMAGE,
        "--version",
    )
    if version != f"codex-cli {trial.VERSION}":
        raise SystemExit("Check the pinned Codex image before signing in.")


def saved(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise SystemExit("Unexpected trial file. Restore the original private state.")
    return path.is_file() and bool(path.read_text().strip())


def check_state(trial, *, closing=False):
    path = trial.PATH
    for directory in (path.parent.parent, path.parent, path):
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise SystemExit("Restore the original private trial directories.")
    if member_saved(path):
        volumes = docker(
            "volume",
            "ls",
            "-q",
            "--filter",
            "label=com.docker.compose.project=" + trial.PROJECT,
        )
        if trial.PROJECT + "_postgres_data" not in volumes.splitlines():
            raise SystemExit(
                "The saved trial's database volume is missing. Check docker context "
                "show and restore the original engine. No database was created."
            )
    if path.exists() and not closing:
        check_fixture(trial)


def member_saved(path):
    root = path.parent
    if not root.exists():
        return False
    if not path.exists():
        names = {p.name for p in root.iterdir()}
        if names - {"member", "member.pending", ".DS_Store"}:
            raise SystemExit("Unexpected records in this trial. " + STOP)
    private = root / "member"
    pending = root / "member.pending"
    if saved(pending) and not private.exists() and not path.exists():
        return True
    if not pending.exists() and saved(private):
        return True
    if private.exists() or pending.exists() or path.exists():
        raise SystemExit("Restore the original private member credential. " + STOP)
    return False


def check_fixture(trial):
    path = trial.PATH
    fixture = path / "fixture.json"
    if not saved(fixture):
        raise SystemExit("Preparation stopped before the fixture was saved. " + STOP)
    record = json.loads(fixture.read_text())
    expected = {
        "project": trial.PROJECT,
        "source": path.name,
        "seed": trial.SEED,
        "url": f"http://127.0.0.1:{run.PORTS['LOCAL_FRONTEND_PORT']}/api",
    }
    if not isinstance(record, dict) or any(
        record.get(k) != v for k, v in expected.items()
    ):
        raise SystemExit("The fixture belongs to a different trial. " + STOP)
    for role in (*trial.EXTRA, "launcher"):
        if not saved(path / role) or not saved(path / (role + ".id")):
            raise SystemExit(f"Restore the original {role} credentials. " + STOP)


def tools_ready(path):
    tools = path / "tools.json"
    if not saved(tools):
        return False
    try:
        reports = json.loads(tools.read_text())
    except json.JSONDecodeError:
        return False
    return (
        isinstance(reports, dict)
        and {"discovery", "designer", "reviewer"} <= reports.keys()
    )


def verify_agents(trial):
    from .operator import BASE

    with httpx.Client(trust_env=False, timeout=10) as http:
        for role in (*trial.EXTRA, "launcher"):
            key = (trial.PATH / role).read_text()
            expected = (trial.PATH / (role + ".id")).read_text().strip()
            profile = Client(BASE, key, http=http).get_agent()
            starts = "shadow" if role == "launcher" else "nothing"
            marker = trial.PATH / "reviewer.blind"
            blind = role == "reviewer" and marker.exists()
            name = "independent" if blind else role
            brief = profile.get("blind_review")
            if (
                str(profile["id"]) != expected
                or profile["starts"] != starts
                or profile["name"] != f"{name} {trial.PATH.name}"
                or (brief is not None) != blind
                or (blind and brief["review_id"] != marker.read_text())
            ):
                raise SystemExit(f"Check the {role} identity and its start permission.")


def progress(path):
    """Report the next explicit action using the records of completed commands."""
    for marker, description, action in (
        ("closed", "Trial closed", "stop"),
        ("turn.pending", "A turn is running or was interrupted. Inspect it", "metrics"),
        ("score.json", "Score saved. Inspect the result before closing", "close"),
        ("reviewer.sent", "Review the recommendation and session counts", "score"),
        (
            "reviewer.started",
            "Reviewer already started. Inspect the session",
            "metrics",
        ),
        ("return-window.sent", "Window sent. Have the review ID ready", "reviewer"),
        ("evaluation.json", "Shadow window evaluated", "return-window"),
        ("monitor", "Shadow started. Check Monitoring before continuing", "status"),
        ("proposal.json", "Shadow confirmed. Check Monitoring", "status"),
        (
            "protocol.sent",
            "Protocol sent. Check the request before confirming",
            "shadow",
        ),
        ("discovery.sent", "Discovery finished", "protocol"),
        (
            "designer.started",
            "Designer already started. Inspect the session",
            "metrics",
        ),
    ):
        if (path / marker).is_file():
            return description, action
    if tools_ready(path):
        return "Offline tool checks complete", "designer"
    if (path / "fixture.json").is_file():
        return "Fixture saved", "resume"
    return "Setup incomplete", "resume"


def show_next(trial):
    description, action = progress(trial.PATH)
    print(trial.PROJECT, "·", description)
    if action in {"designer", "protocol", "return-window", "reviewer"}:
        role = "reviewer" if action == "reviewer" else "designer"
        if trial.signed_in(role):
            print(f"{role.title()} signed in. This turn uses your ChatGPT allowance.")
            if action == "reviewer" and (trial.PATH / "reviewer.blind").exists():
                action = '"reviewer --blind"'
        else:
            print("Sign in privately. Keep the device code to yourself.")
            action = f'"login {role}"'
    print("Next  make agent-trial ARGS=" + action)


def check_services(trial, step):
    check_state(trial, closing=step == "close")
    ports, ready = service_ports()
    if step in SETUP:
        bring_up(trial, ports)
        _, ready = service_ports()
    if not ready:
        print(trial.PROJECT, "·", progress(trial.PATH)[0])
        if step == "status":
            print("Trial services are stopped or starting. " + RESUME)
            return False
        raise SystemExit("Trial services are unavailable. " + RESUME)
    return True


def setup(trial, step):
    trial.check_stack()
    if step in SETUP and not trial.PATH.exists():
        if not member_saved(trial.PATH):
            run.bootstrap_admin(run.compose_command())
        print("Preparing the cooling circuit and recorded history.")
        trial.prepare_trial()
    if trial.PATH.exists():
        verify_agents(trial)
        if step in SETUP and not tools_ready(trial.PATH):
            trial.check_tools()
    url = run.read_environment(run.ENV_FILE)["FRONTEND_BASE_URL"]
    print("Trial API healthy and ready on", url)
    show_next(trial)


def dispatch(step, project):
    check_configuration(project, step)
    if step == "stop":
        run.execute([*run.compose_command(all_profiles=True), "stop"])
        print("Trial services stopped. Data and sign-ins preserved.")
        return
    from . import trial

    if step == "metrics":
        trial.main()
        return
    if (trial.PATH / "closed").exists():
        if step == "status":
            show_next(trial)
            return
        raise SystemExit("This trial is closed. " + STOP)
    if not check_services(trial, step):
        return
    if step in SETUP | {"status"}:
        setup(trial, step)
        return
    if step not in {"prepare", "close"}:
        if not (trial.PATH / "fixture.json").exists():
            raise SystemExit("Finish setup first. " + RESUME)
        verify_agents(trial)
    trial.main()


def configure(step, project):
    if run.ENV_FILE.is_symlink():
        raise SystemExit("Restore the original private .env.trial.")
    fresh = not run.ENV_FILE.exists()
    if fresh and step != "start":
        print("No trial configuration. Run make agent-trial ARGS=start.")
        if step == "status":
            return False
        raise SystemExit(1)
    if step not in {"stop", "metrics"}:
        try:
            prerequisites()
        except SystemExit:
            if step == "status":
                print(
                    project,
                    "·",
                    progress(run.LOCAL / "state" / project / "cooling-sol")[0],
                )
            raise
    if fresh:
        initialize(project)
    return True


def main():
    if not run.TRIAL or not __debug__:
        raise SystemExit("Use make agent-trial with Python assertions enabled.")
    step = sys.argv[1] if len(sys.argv) > 1 else "status"
    if step == "compare":
        from .repeats import compare_files

        compare_files(sys.argv[2:])
        return
    if step in SETUP | {"stop", "status"} and len(sys.argv) > 2:
        raise SystemExit(f"Use make agent-trial ARGS={step} on its own.")
    project = run.default_project(run.ROOT)
    if not configure(step, project):
        return
    with run.ENV_FILE.open() as config:
        if step not in {"status", "metrics"}:
            try:
                fcntl.flock(config, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit(
                    "Another trial step is running. Use ARGS=status."
                ) from None
        dispatch(step, project)


if __name__ == "__main__":
    try:
        main()
    except (ApiError, httpx.HTTPError, TimedOut, AssertionError):
        raise SystemExit(
            "Check trial API health and the original local credentials. " + RESUME
        ) from None
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt):
        raise SystemExit(
            "Check Docker Desktop and run make agent-trial ARGS=status."
        ) from None
    except (KeyError, json.JSONDecodeError, UnicodeError):
        raise SystemExit("Check the saved trial files. " + STOP) from None
    except (RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
