"""Prepare and launch individual Codex participants without host filesystem access."""

import argparse
import json
import subprocess
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4

import httpx
from aberration import ApiError, Client, TimedOut

from .__main__ import prepare, write
from .fixture import MIN_COVERAGE, MIN_SECONDS
from .metrics import stage_marker
from .operator import (
    BASE,
    PROJECT,
    ROOT,
    account,
    check_stack,
    login_volume,
    revoke,
    run,
    session_metrics,
)
from .repeats import EFFORT, MODEL, control, record_launch
from .scoring import score_trial
from .shadow import evaluate, launcher_client, stream, validate

VERSION = "0.167.0"
SEED = 419
IMAGE = f"{PROJECT}-sol:{VERSION}"
NETWORK = PROJECT + "_participants"
PATH = ROOT / "cooling-sol"
DIRECTIONS = Path(__file__).with_name("prompts")
READ = {
    "get_access": set(),
    "get_system_health": set(),
    "list_devices": set(),
    "list_readings": {"device_id"},
    "profile_reading": {"reading_id"},
    "get_values": {"reading_id", "start", "end"},
    "read_library": {"component_id", "name"},
    "get_dataset": {"dataset_id"},
    "get_dataset_values": {"dataset_id", "series"},
    "profile_series": {"dataset_id"},
    "get_graph_run": {"run_id"},
    "get_graph_run_recording": {"run_id", "ports", "start_ms", "end_ms"},
    "list_monitors": set(),
    "get_monitor": {"monitor_id"},
    "get_monitor_alarms": {"monitor_id", "start", "end", "max_gap_ms", "warmup_ticks"},
    "find_alarms": set(),
    "get_monitor_review": {"review_id", "summary"},
}
EVIDENCE = {
    "compare_graph_runs": {"run_id", "baseline_id"},
    "get_monitor_evidence_window": {
        "monitor_id",
        "start",
        "end",
        "max_gap_ms",
        "warmup_ticks",
        "limit",
    },
}
EXTRA = {
    "designer": {
        "get_component_template": set(),
        "write_component": {"name", "source", "parent_id"},
        "replay_component": {"component_id", "bindings", "settings", "max_stale_ms"},
        "get_graph_template": {"component_id", "bindings"},
        "validate_graph": {"graph", "bindings", "dataset_id"},
        "replay_graph": {"graph", "bindings", "max_stale_ms", "alarm_policy"},
        "replay_graph_run": {"run_id", "graph"},
        "create_monitor_review": {
            "objective",
            "constraints",
            "protocol",
            "cases",
            "recommendation",
            "selected_run_id",
            "baseline_run_id",
            "shadow_monitor_id",
            "shadow_start",
            "shadow_end",
        },
    },
    "reviewer": {
        "recommend_monitor_action": {
            "review_id",
            "expected_revision",
            "action",
            "note",
        },
    },
}

USAGE = """In Code Mode filter ALL_TOOLS by name before reading descriptions.
With read_library, show only IDs and names first or target a known name or
component_id. Print only the fields you need. Check isError and look for
error in the JSON from content[0].text. For get_graph_run inspect result.passed
and result.failure. Inspect each change before making another."""

DISCOVERY = """This first turn is read-only. Inspect the readings and their quality.
Ask the operator for missing operating constraints, including the detection
deadline and scoring policy. End your turn after asking. Wait for the
operator protocol before choosing settings, building or requesting shadow."""

DESIGN = """The operator protocol is now available. Resume the original task.
Submit one write or replay at a time. For a single component,
get_graph_template takes a component_id and one reading ID per input port.
Before replaying a graph, call validate_graph with the graph and bindings.
Require valid=true. After write_component check for build_state=built and
read build_log if the build failed. Require passed=true on each replay.
Inspect failure if it failed. Check coverage separately.
Before handing off, call get_graph_run for both final IDs. A graph replay
leaves drafts private. Check component_eligibility.pins. For each draft use
replay_component with its component_id, port-to-reading bindings, settings
and max_stale_ms=0 on recorded data. Require passed=true. Reopen both
runs and require component_eligibility.shadow_eligible=true on each.
If blocked, report the reason and stop. Never start or approve a monitor.
After requesting shadow, end your turn and wait for the operator's window.
create_monitor_review accepts up to 12 cases and 8 constraints. Choose 1 to 4
ports per replay case and none for shadow cases. Limit each objective,
protocol, constraint, finding and recommendation note to 1000 characters."""

PROTOCOL = f"""One-second inputs, zero hold, zero warm-up ticks, 1500 ms maximum gap.
At least {MIN_SECONDS} scored seconds and {MIN_COVERAGE:.0%} coverage. Detect within six seconds.
No false alarm episodes during verified normal time."""

BLIND_GUIDE = """In Code Mode check ALL_TOOLS, isError and content[0].text.
Start with get_monitor_review. The operator supplied the objective and limits.
Check both runs, recorded values and the shadow window independently. The graph
title, authors and explanations are hidden. Weigh the observations yourself.
Use summary=true to recheck the revision and reopen if it changed.
Use that revision as expected_revision for recommend_monitor_action. Give one
recommendation with a note of at most 1000 characters. Submitting it reveals
the other recommendations and prevents a second submission with this key."""

GUIDE = {
    "designer": DISCOVERY,
    "reviewer": """Read the full review first. Use get_monitor_review with
summary=true to recheck the revision. If it changed, reopen the full review.
For recommend_monitor_action, pass the revision you reviewed as
expected_revision. Limit note to 1000 characters.""",
}


def instructions(role):
    task = (DIRECTIONS / (role.upper() + ".txt")).read_text()
    if role == "reviewer" and (PATH / "reviewer.blind").exists():
        return f"{task}\n\n{BLIND_GUIDE}"
    return f"{task}\n\n{USAGE}\n{GUIDE[role]}"


def return_window():
    if not (PATH / "evaluation.json").is_file():
        raise ValueError("Complete the shadow evaluation before resuming the designer.")
    proposal = json.loads((PATH / "proposal.json").read_text())
    window = json.loads((PATH / "window.json").read_text())
    start, end = (datetime.fromisoformat(window[key]) for key in ("start", "end"))
    selected, baseline = (UUID(proposal[key]) for key in ("selected", "baseline"))
    if selected == baseline or not start.tzinfo or not end.tzinfo or start >= end:
        raise ValueError("Check the confirmed run IDs and shadow window.")
    records = {
        "selected_run_id": str(selected),
        "baseline_run_id": str(baseline),
        "monitor_id": str(UUID((PATH / "monitor").read_text().strip())),
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    return (
        "Code Mode state may be empty. Reopen both runs with get_graph_run and "
        "the shadow with get_monitor and get_monitor_alarms for this window.\n"
        + json.dumps(records)
    )


def tools(role, *, discovery=False):
    """The role's complete tool list and the arguments it needs to see."""
    if role == "reviewer" and (PATH / "reviewer.blind").exists():
        return {
            name: READ[name]
            for name in (
                "get_monitor_review",
                "get_graph_run",
                "get_graph_run_recording",
                "get_monitor_alarms",
                "get_values",
            )
        } | EXTRA[role]
    if discovery:
        return READ | {
            name: EXTRA["designer"][name]
            for name in (
                "get_component_template",
                "get_graph_template",
                "validate_graph",
            )
        }
    evidence = EVIDENCE if (PATH / "extra-evidence").exists() else {}
    return READ | EXTRA[role] | evidence


def command(role, *, offline=False, login=False, interactive=False, discovery=False):
    base = [
        "docker",
        "run",
        "--rm",
        "--pull=never",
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
        volume = login_volume(PATH, role)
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
        "mcp_servers.aberration.enabled_tools="
        + json.dumps(list(tools(role, discovery=discovery))),
    ]


def env(role):
    return run.deployment_environment() | {"ABERRATION_KEY": (PATH / role).read_text()}


def offline_request(role, *, code_mode, discovery=False):
    name = "tools-" + uuid4().hex[:12]
    mode = ("explore" if discovery else role) if code_mode else "discovery"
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
            *READ,
            *EVIDENCE,
            *EXTRA["designer"],
            *EXTRA["reviewer"],
        ],
        stdout=subprocess.PIPE,
        text=True,
    ) as server:
        try:
            if server.stdout.readline().strip() != "ready":
                raise RuntimeError("The offline inspection server failed to start.")
            cmd = command(role, offline=True, discovery=discovery) + [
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


def inspect(role, *, discovery=False):
    data = offline_request(role, code_mode=False, discovery=discovery)
    surface = tools(role, discovery=discovery)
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
        or sorted(data["mcp"]) != sorted(surface)
        or data["model"] != MODEL
        or data["reasoning"]["effort"] != EFFORT
    ):
        raise RuntimeError(
            "Unexpected client capabilities. Do not start a participant."
        )

    for tool, fields in surface.items():
        missing = fields.difference(data["fields"].get(tool, []))
        if missing:
            raise RuntimeError(
                f"{role} cannot see {tool} arguments {', '.join(sorted(missing))}."
            )

    probe = offline_request(role, code_mode=True, discovery=discovery)
    expected = ["get_values"]
    if role == "designer" and not discovery:
        expected.extend(["get_graph_template", "validate_graph", "replay_graph_run"])
    if probe["calls"] != expected or set(probe["nested"]) - allowed != {
        "mcp__aberration__" + name for name in surface
    }:
        raise RuntimeError("Unexpected tools available in Code Mode.")
    data["mock_calls"] = probe["calls"]
    print(
        "designer discovery" if discovery else role,
        data["model"],
        EFFORT,
        len(data["mcp"]),
        "Aberration tools · offline Code Mode passed",
        ", ".join(expected),
        flush=True,
    )
    return data


def signed_in(role):
    marker = PATH / (role + ".login")
    if not marker.exists() and not marker.is_symlink():
        if (PATH / (role + ".started")).exists():
            raise ValueError(f"Restore the original {role} login volume.")
        return False
    volume = login_volume(PATH, role)
    if subprocess.run(
        ["docker", "volume", "inspect", volume],
        capture_output=True,
        timeout=15,
        check=False,
    ).returncode:
        if (PATH / (role + ".started")).exists():
            raise ValueError(f"Restore the original {role} login volume.")
        return False
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--log-driver=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--tmpfs=/tmp",
            "--mount",
            f"type=volume,source={volume},target=/home/participant/.codex,readonly,volume-nocopy",
            IMAGE,
            "login",
            "status",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    output = result.stdout + result.stderr
    if result.returncode == 0 and "ChatGPT" in output:
        return True
    if "Not logged in" in output:
        return False
    raise ValueError(f"Cannot verify the {role} ChatGPT login. Check Docker Desktop.")


def login(role):
    if signed_in(role):
        print(f"The {role} is already signed in with ChatGPT.")
        return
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


def session(role, prompt, *, stage):
    discovery = stage == "discovery"
    resume = stage in {"protocol", "repair", "return-window"}
    marker = PATH / (role + ".started")
    if marker.exists() != resume:
        raise ValueError(
            "This participant needs a fresh session or an explicit continuation."
        )
    pending = PATH / "turn.pending"
    if pending.exists() or (stage != "repair" and (PATH / (stage + ".sent")).exists()):
        raise ValueError("Check the previous turn with make agent-trial ARGS=metrics.")
    if not signed_in(role):
        raise ValueError(f'First run make agent-trial ARGS="login {role}".')
    profile = inspect(role, discovery=discovery)
    cmd = command(role, discovery=discovery) + ["exec", "--skip-git-repo-check"]
    if resume:
        cmd += ["resume", "--last"]
    else:
        marker.touch(exist_ok=False)
    run.private_write(pending, stage)
    subprocess.run(
        cmd + ["-"],
        input=f"{stage_marker(stage)}\n{prompt}",
        text=True,
        env=env(role),
        check=True,
    )
    record_launch(PATH, stage, prompt, profile, VERSION)
    pending.unlink()


def require_protocol():
    if not (PATH / "protocol.sent").is_file():
        raise SystemExit(
            "Send the operator constraints with make agent-trial ARGS=protocol first."
        )
    if (PATH / "monitor").exists() or (PATH / "proposal.json").exists():
        raise SystemExit("A shadow was already confirmed. Check Monitoring.")


@contextmanager
def measure_launcher(stage):
    """Keep operator wait, credentials and evidence out of the timing record."""
    start = monotonic()
    completed = False
    try:
        yield
        completed = True
    finally:
        record = {
            "stage": stage,
            "completed": completed,
            "seconds": round(monotonic() - start, 6),
        }
        with (PATH / "launcher.jsonl").open("a") as log:
            log.write(json.dumps(record) + "\n")


def launcher_metrics():
    log = PATH / "launcher.jsonl"
    if not log.is_file():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def score(reports, manual_repairs):
    try:
        result = score_trial(PATH, reports, launcher_metrics(), manual_repairs)
        result["trial"]["control"] = control(PATH, reports)
        output = json.dumps(result, indent=2, allow_nan=False)
        file = PATH / "score.json"
        if file.is_symlink():
            raise SystemExit("Check the score file in the trial directory.")
        file.write_text(output + "\n")
    except (ApiError, httpx.HTTPError, TimedOut):
        raise SystemExit(
            "Cannot read the frozen records. Score while the trial stack and keys are active."
        ) from None
    except (
        AssertionError,
        KeyError,
        TypeError,
        IndexError,
        ValueError,
        OSError,
        OverflowError,
    ):
        raise SystemExit(
            "Cannot verify the trial. Check the saved records and shadow evidence."
        ) from None
    print(output)


def shadow():
    require_protocol()
    meta = json.loads((PATH / "fixture.json").read_text())
    proposal = {
        key: str(UUID(input(key + " run ID: ").strip()))
        for key in ["selected", "baseline"]
    }
    with measure_launcher("preflight"), launcher_client(PATH) as launcher:
        try:
            proposal["proposal"] = validate(launcher, proposal, meta["ids"])
        except ApiError as exc:
            if exc.status != 404:
                raise
            raise SystemExit(
                "The launcher cannot read both runs. Check the IDs. For private drafts, "
                "run make agent-trial ARGS=repair so the designer can use replay_component. "
                "No monitor started."
            ) from None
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
    with measure_launcher("shadow"), account() as client:
        write(PATH, "proposal.json", proposal | {"expected": expected})
        mid, window = stream(
            PATH, meta["topic"], meta["ids"], meta["holdout"], proposal
        )
        write(PATH, "window.json", window)
        result = evaluate(client, meta["ids"], mid, window, meta["holdout"])
        write(PATH, "evaluation.json", result)
        print(json.dumps({"monitor_id": mid, **window}))


def reviewer_profile():
    with (
        httpx.Client(trust_env=False) as http,
        Client(BASE, (PATH / "reviewer").read_text(), http=http) as reviewer,
    ):
        profile = reviewer.get_agent()
    if (
        str(profile["id"]) != (PATH / "reviewer.id").read_text().strip()
        or profile["starts"] != "nothing"
    ):
        raise ValueError("Check the reviewer identity and grant.")
    return profile


def blind_reviewer(member, rid):
    """Replace the unused proposal key with a fresh key for this comparison."""
    from .operator import issue_reviewer

    if (PATH / "reviewer.started").exists():
        raise ValueError("The reviewer needs a fresh session.")
    marker = PATH / "reviewer.blind"
    pending = PATH / "reviewer.pending"
    pending_id = PATH / "reviewer.pending.id"
    issuing = PATH / "reviewer.issuing"
    if any(path.exists() for path in (issuing, pending_id, pending)):
        raise ValueError(
            "Reviewer setup was interrupted. Run make agent-trial ARGS=close."
        )
    brief = {
        "review_id": rid,
        "objective": "Detect a sustained loss of flow at comparable pump speed.",
        "constraints": [
            "Tolerate ordinary load changes, startup and shutdown.",
            PROTOCOL,
        ],
    }
    if not marker.exists():
        original = reviewer_profile()
        if original["name"] != f"reviewer {PATH.name}" or original.get("blind_review"):
            raise ValueError("Check the original reviewer key.")
        request = {"name": f"independent {PATH.name}", "blind_review": brief}
        created = issue_reviewer(member, marker, issuing, request)
        try:
            run.private_write(pending_id, str(created["id"]))
            if created.get("blind_review") != brief or created["starts"] != "nothing":
                raise ValueError("The server did not restrict the reviewer key.")
            run.private_write(pending, created["key"])
            issuing.unlink()
        except BaseException:
            member.revoke_agent(str(created["id"]))
            for path in (issuing, pending_id, pending, marker):
                path.unlink(missing_ok=True)
            raise
        member.revoke_agent(str(original["id"]))
        pending.replace(PATH / "reviewer")
        pending_id.replace(PATH / "reviewer.id")
    if marker.read_text() != rid or reviewer_profile().get("blind_review") != brief:
        raise ValueError("Check the blind reviewer grant and review ID.")


def prepare_trial():
    with account() as client:
        if client.list_devices() or PATH.exists():
            raise ValueError("Use a fresh installation for each experiment.")
        try:
            prepare(client, PATH, SEED)
        except BaseException:
            revoke(client, PATH)
            raise


def check_tools():
    surfaces = {"discovery": inspect("designer", discovery=True)}
    write(PATH, "tools.json", surfaces | {role: inspect(role) for role in EXTRA})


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
            "repair",
            "shadow",
            "return-window",
            "reviewer",
            "metrics",
            "score",
            "close",
        ],
    )
    parser.add_argument("role", choices=list(EXTRA), nargs="?")
    parser.add_argument(
        "--blind", action="store_true", help="Assess one review independently."
    )
    parser.add_argument("--manual-repairs", type=int)
    parser.add_argument(
        "--evidence",
        action="store_true",
        help="Offer replay comparisons and evidence windows after discovery.",
    )
    args = parser.parse_args()
    if args.evidence and (
        args.step != "designer" or (PATH / "designer.started").exists()
    ):
        parser.error("Choose designer --evidence before the first designer turn.")
    if args.blind and args.step != "reviewer":
        parser.error("Use --blind with reviewer only.")
    if args.manual_repairs is not None and (
        args.step != "score" or args.manual_repairs < 0
    ):
        parser.error("Use --manual-repairs with score and a nonnegative count.")
    if not run.TRIAL or not PROJECT.endswith("-trial") or not __debug__:
        raise ValueError("Use make agent-trial with a dedicated trial installation.")
    if args.step in {"metrics", "score"}:
        environment = run.deployment_environment()
        run.ensure_local_docker(environment)
        reports = {role: session_metrics(PATH, role, environment) for role in EXTRA}
        if args.step == "score":
            score(reports, args.manual_repairs)
        else:
            print(json.dumps(reports | {"launcher": launcher_metrics()}, indent=2))
        return
    check_stack()
    if args.step == "prepare":
        prepare_trial()
    elif args.step == "tools":
        check_tools()
    elif args.step == "login":
        if not args.role:
            parser.error("Choose designer or reviewer")
        login(args.role)
    elif args.step == "designer":
        marker = PATH / "extra-evidence"
        if args.evidence:
            marker.touch()
        elif marker.exists():
            parser.error("Continue this trial with designer --evidence.")
        session("designer", instructions("designer"), stage="discovery")
        (PATH / "discovery.sent").touch(exist_ok=False)
    elif args.step == "protocol":
        marker = PATH / "protocol.sent"
        if marker.exists() or (PATH / "monitor").exists():
            raise SystemExit("The protocol was already sent for this trial.")
        session("designer", f"{PROTOCOL}\n\n{DESIGN}", stage="protocol")
        marker.touch(exist_ok=False)
    elif args.step == "repair":
        require_protocol()
        with measure_launcher("repair"):
            session(
                "designer",
                "The separate shadow launcher could not verify the handoff. Reopen "
                "both original runs. Inspect component_eligibility. For any draft "
                "use replay_component with the pinned settings, recorded port bindings "
                "and zero hold. Verify both original runs are shadow_eligible. Keep "
                "their IDs, settings and graph pins unchanged. Report the resulting "
                "handoff or blocker and stop. Never start a monitor or approve anything.",
                stage="repair",
            )
    elif args.step == "shadow":
        shadow()
    elif args.step == "return-window":
        session("designer", return_window(), stage="return-window")
        (PATH / "return-window.sent").touch(exist_ok=False)
    elif args.step == "reviewer":
        rid = str(UUID(input("Review ID: ").strip()))
        if not args.blind and (PATH / "reviewer.blind").exists():
            raise ValueError("This reviewer is restricted. Use reviewer --blind.")
        with account() as client:
            review = client.get_monitor_review(rid)
            if review["shadow"]["monitor_id"] != (PATH / "monitor").read_text().strip():
                raise ValueError("Wrong shadow monitor")
            if args.blind:
                blind_reviewer(client, rid)
        prompt = instructions("reviewer")
        if "REVIEW_ID" not in prompt:
            raise ValueError("Include REVIEW_ID in REVIEWER.txt.")
        record = PATH / "review.id"
        if not record.exists():
            run.private_write(record, rid)
        elif record.read_text() != rid:
            raise ValueError("Use the original review ID for this trial.")
        session("reviewer", prompt.replace("REVIEW_ID", rid), stage="reviewer")
        (PATH / "reviewer.sent").touch(exist_ok=False)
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
        (PATH / "closed").touch()


if __name__ == "__main__":
    main()
