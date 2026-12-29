"""Prepare and launch individual Codex participants without host filesystem access."""

import argparse
import json
import subprocess
from pathlib import Path
from uuid import UUID, uuid4

from .__main__ import prepare, write
from .operator import PROJECT, ROOT, account, check_stack, revoke, run
from .participant import launch_request
from .shadow import evaluate, stream, validate

IMAGE = "aberration-journey-sol:0.167.0"
NETWORK = PROJECT + "_participants"
PATH = ROOT / "cooling-sol"
DIRECTIONS = Path.home() / "Downloads" / "aberration-local-journey"
READ = [
    "get_access",
    "get_system_health",
    "list_devices",
    "list_readings",
    "profile_reading",
    "get_values",
    "read_library",
    "get_dataset",
    "get_dataset_values",
    "profile_series",
    "get_graph_run",
    "get_graph_run_recording",
    "list_monitors",
    "get_monitor",
    "get_monitor_alarms",
    "find_alarms",
    "get_monitor_review",
]
EXTRA = {
    "designer": [
        "get_component_template",
        "write_component",
        "replay_component",
        "replay_graph",
        "replay_graph_run",
        "create_monitor_review",
    ],
    "reviewer": ["recommend_monitor_action"],
}


def tools(role):
    return READ + EXTRA[role]


def command(role, *, offline=False, login=False, interactive=False):
    base = [
        "docker",
        "run",
        "--rm",
        "--log-driver=none",
        "--network",
        NETWORK,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev",
    ]
    if not login:
        base += ["--env", "ABERRATION_KEY"]
    if offline:
        base += ["--volume", "/home/participant/.codex"]
    else:
        volume = (PATH / (role + ".login")).read_text()
        base += [
            "--network",
            PROJECT + "_signin",
            "-it" if interactive else "-i",
            "--mount",
            f"type=volume,source={volume},target=/home/participant/.codex",
        ]
    if login:
        return base + [IMAGE]
    return base + [
        IMAGE,
        "--strict-config",
        "-c",
        "features.code_mode_host=true",
        "-c",
        "mcp_servers.aberration.enabled_tools=" + json.dumps(tools(role)),
    ]


def env(role):
    return run.deployment_environment() | {"ABERRATION_KEY": (PATH / role).read_text()}


def offline_request(role, *, code_mode):
    name = "tools-" + uuid4().hex[:12]
    mode = role if code_mode else "discovery"
    with subprocess.Popen(
        [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--network",
            NETWORK,
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--read-only",
            "--user",
            "65534",
            "--entrypoint",
            "python",
            PROJECT + "-participant",
            "-c",
            Path(__file__).with_name("code_mode_probe.py").read_text(),
            mode,
        ],
        stdout=subprocess.PIPE,
        text=True,
    ) as server:
        try:
            if server.stdout.readline().strip() != "ready":
                raise RuntimeError("The offline inspection server failed to start.")
            cmd = command(role, offline=True) + [
                "-c",
                'model_provider="inspection"',
                "-c",
                f'model_providers.inspection={{ name="Inspection", base_url="http://{name}:8099/v1", wire_api="responses", request_max_retries=0, stream_max_retries=0 }}',
            ]
            if code_mode:
                cmd += [
                    "-c",
                    "features.code_mode=true",
                    "-c",
                    "features.code_mode_only=true",
                    "-c",
                    f'mcp_servers.aberration.url="http://{name}:8099/mcp"',
                ]
                environment = run.deployment_environment() | {
                    "ABERRATION_KEY": "offline-test"
                }
            else:
                environment = env(role)
            result = subprocess.run(
                cmd
                + [
                    "exec",
                    "--ephemeral",
                    "--skip-git-repo-check",
                    "Offline tool check",
                ],
                check=False,
                capture_output=True,
                env=environment,
                text=True,
                timeout=35,
            )
            if code_mode:
                if result.returncode or result.stdout.strip() != "Verified":
                    raise RuntimeError(
                        "Offline Code Mode calls failed. Rebuild the Sol image with the pinned Code Mode host."
                    )
            elif "End of local tool inspection" not in result.stderr:
                raise RuntimeError(
                    "The offline inspection endpoint did not confirm the request."
                )
            line = server.stdout.readline()
            if not line.strip():
                raise RuntimeError(
                    "The offline inspection probe closed without a report."
                )
            return json.loads(line)
        finally:
            subprocess.run(
                ["docker", "rm", "-f", name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )


def inspect(role):
    data = offline_request(role, code_mode=False)
    allowed = {
        "list_mcp_resources",
        "list_mcp_resource_templates",
        "read_mcp_resource",
        "request_user_input",
        "get_goal",
        "create_goal",
        "update_goal",
    }
    if (
        set(data["tools"]) - allowed - {"mcp__aberration"}
        or sorted(data["mcp"]) != sorted(tools(role))
        or data["model"] != "gpt-6.2-sol"
        or data["reasoning"]["effort"] != "high"
    ):
        raise RuntimeError(
            "Unexpected client capabilities. Do not start a participant."
        )

    probe = offline_request(role, code_mode=True)
    expected = (
        ["get_values", "replay_graph_run"] if role == "designer" else ["get_values"]
    )
    if probe["calls"] != expected or set(probe["nested"]) - allowed != {
        "mcp__aberration__" + name for name in expected
    }:
        raise RuntimeError("Unexpected tools available in Code Mode.")
    data["mock_calls"] = probe["calls"]
    print(
        role,
        data["model"],
        "high",
        len(data["mcp"]),
        "Aberration tools · offline Code Mode passed",
        ", ".join(expected),
        flush=True,
    )
    return data


def login(role):
    network = PROJECT + "_signin"
    nets = subprocess.check_output(
        ["docker", "network", "ls", "--format", "{{.Name}}"], text=True
    )
    if network not in nets.splitlines():
        subprocess.run(["docker", "network", "create", network], check=True)
    marker = PATH / (role + ".login")
    if not marker.exists():
        run.private_write(marker, PROJECT + "-" + role + "-" + uuid4().hex)
    subprocess.run(
        command(role, login=True, interactive=True) + ["login", "--device-auth"],
        check=True,
    )


def session(role, prompt, resume=False):
    marker = PATH / (role + ".started")
    if marker.exists() != resume:
        raise ValueError(
            "This participant needs a fresh session or an explicit continuation."
        )
    status = subprocess.run(
        command(role, login=True) + ["login", "status"],
        check=False,
        text=True,
        capture_output=True,
    )
    if status.returncode or "ChatGPT" not in status.stdout + status.stderr:
        raise ValueError("Sign in with ChatGPT in the dedicated login volume first.")
    inspect(role)
    cmd = command(role) + ["exec", "--skip-git-repo-check"]
    if resume:
        cmd += ["resume", "--last"]
    else:
        marker.touch(exist_ok=False)
    subprocess.run(cmd + ["-"], input=prompt, text=True, env=env(role), check=True)


def shadow():
    if (PATH / "monitor").exists():
        raise ValueError("This fixture already has a shadow.")
    meta = json.loads((PATH / "fixture.json").read_text())
    proposal = {
        key: str(UUID(input(key + " run ID: ").strip()))
        for key in ["selected", "baseline"]
    }
    with account() as client:
        selected = client.get_graph_run(proposal["selected"])
        if selected["result"]["dataset_id"] is not None:
            raise ValueError(
                "Use the original recorded telemetry replay, without planted faults."
            )
        proposal["proposal"] = launch_request(selected)
        validate(client, proposal, meta["ids"])
        print(json.dumps(proposal, indent=2))
        if (
            input(
                "Type shadow only if every pin, lane, hold, fuel and ID matches the request: "
            )
            != "shadow"
        ):
            return
        expected = input("Expected behavior from the designer: ").strip()
        if not expected:
            return
        write(PATH, "proposal.json", proposal | {"expected": expected})
        mid, window = stream(
            PATH, meta["topic"], meta["ids"], meta["holdout"], proposal
        )
        write(PATH, "window.json", window)
        result = evaluate(client, meta["ids"], mid, window, meta["holdout"])
        write(PATH, "evaluation.json", result)
        print(json.dumps({"monitor_id": mid, **window}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "step",
        choices=[
            "prepare",
            "tools",
            "login",
            "designer",
            "protocol",
            "shadow",
            "return-window",
            "reviewer",
            "close",
        ],
    )
    parser.add_argument("role", choices=list(EXTRA), nargs="?")
    args = parser.parse_args()
    if not run.TRIAL or not PROJECT.endswith("-trial") or not __debug__:
        raise ValueError("Use make agent-trial with a dedicated trial installation.")
    check_stack()
    if args.step == "prepare":
        with account() as client:
            if client.list_devices() or PATH.exists():
                raise ValueError("Use a fresh installation for each experiment.")
            try:
                prepare(client, PATH, 419)
            except BaseException:
                revoke(client, PATH)
                raise
    elif args.step == "tools":
        write(PATH, "tools.json", {role: inspect(role) for role in EXTRA})
    elif args.step == "login":
        if not args.role:
            parser.error("Choose designer or reviewer")
        login(args.role)
    elif args.step == "designer":
        session("designer", (DIRECTIONS / "DESIGNER.md").read_text())
    elif args.step == "protocol":
        session(
            "designer",
            "One-second inputs, zero hold, zero warm-up ticks, 1500 ms maximum gap. At least 45 scored seconds and 90% coverage. Detect within six seconds. No false alarm episodes during verified normal time.",
            resume=True,
        )
    elif args.step == "shadow":
        shadow()
    elif args.step == "return-window":
        window = json.loads((PATH / "window.json").read_text())
        mid = (PATH / "monitor").read_text()
        session("designer", json.dumps({"monitor_id": mid, **window}), resume=True)
    elif args.step == "reviewer":
        rid = str(UUID(input("Review ID: ").strip()))
        with account() as client:
            review = client.get_monitor_review(rid)
            if review["shadow"]["monitor_id"] != (PATH / "monitor").read_text():
                raise ValueError("Wrong shadow monitor")
        session(
            "reviewer",
            (DIRECTIONS / "REVIEWER.md").read_text().replace("REVIEW_ID", rid),
        )
    elif args.step == "close":
        logout_errors = []
        try:
            with account() as client:
                revoke(client, PATH)
        finally:
            for role in EXTRA:
                marker = PATH / (role + ".login")
                if marker.exists():
                    try:
                        subprocess.run(
                            command(role, login=True) + ["logout"], check=True
                        )
                    except (OSError, subprocess.CalledProcessError) as exc:
                        logout_errors.append(exc)
            subprocess.run(
                ["docker", "network", "rm", PROJECT + "_signin"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        if logout_errors:
            raise logout_errors[0]


if __name__ == "__main__":
    main()
