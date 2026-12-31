"""Use disposable local state and simulated Docker and API responses."""

import json
import subprocess
import sys
from contextlib import nullcontext
from unittest.mock import Mock
from uuid import uuid4

import pytest
from dev.local import run
from dev.local.journey import lifecycle


@pytest.fixture
def trial(monkeypatch, tmp_path):
    monkeypatch.setattr(run, "TRIAL", True)
    monkeypatch.setattr(run, "LOCAL", tmp_path)
    monkeypatch.setattr(run, "ENV_FILE", tmp_path / ".env.trial")
    project = run.default_project(run.ROOT)
    monkeypatch.setattr(subprocess, "check_output", Mock(return_value="revision"))
    settings = {
        "COMPOSE_PROJECT_NAME": project,
        "JOURNEY_REVISION": "revision",
        "FRONTEND_IMAGE": project + "-frontend:dev",
        "CORE_IMAGE": project + "-core:dev",
        "MQTT_RADAR_IMAGE": project + "-mqtt-radar:dev",
        "LOCAL_JOURNEY_ENABLED": "true",
        "FRONTEND_BASE_URL": f"http://127.0.0.1:{run.PORTS['LOCAL_FRONTEND_PORT']}",
        **run.PORTS,
    }
    run.private_write(
        run.ENV_FILE, "".join(f"{key}={value}\n" for key, value in settings.items())
    )
    from dev.local.journey import operator, trial

    root = tmp_path / "state" / project
    monkeypatch.setattr(run, "deployment_environment", dict)
    monkeypatch.setattr(run, "ensure_local_docker", Mock())
    monkeypatch.setattr(operator, "SETTINGS", settings)
    monkeypatch.setattr(operator, "ROOT", root)
    monkeypatch.setattr(operator, "PROJECT", project)
    monkeypatch.setattr(trial, "PROJECT", project)
    monkeypatch.setattr(trial, "PATH", root / "cooling-sol")
    return trial


def test_failed_health_check_does_not_create_state(trial, monkeypatch):
    from dev.local.journey import operator

    http = Mock()
    http.get.return_value.json.return_value = {"status": "unhealthy"}
    monkeypatch.setattr(operator.httpx, "Client", lambda **kwargs: nullcontext(http))
    with pytest.raises((AssertionError, RuntimeError)):
        trial.check_stack()
    assert not trial.PATH.parent.exists()


def test_recover_setup_after_invitation_was_accepted(trial, monkeypatch):
    from dev.local.journey import operator

    monkeypatch.setitem(operator.SETTINGS, "SUPERUSER_MAIL", "admin@example.com")
    monkeypatch.setattr(operator, "invitation", Mock(return_value="local-token"))
    http = Mock()
    login = Mock(status_code=200)
    login.json.return_value = {"access_token": "local"}
    http.post.side_effect = [KeyboardInterrupt, login]
    monkeypatch.setattr(operator.httpx, "Client", lambda **kwargs: nullcontext(http))
    with pytest.raises(KeyboardInterrupt), operator.account():
        pytest.fail("The invitation response was interrupted.")
    password = http.post.call_args.kwargs["json"]["password"]
    with operator.account():
        assert (trial.PATH.parent / "member").read_text() == password
    assert http.post.call_args.args[0] == "/v1/auth/login"
    assert http.post.call_args.kwargs["json"]["password"] == password
    operator.invitation.assert_called_once()


def test_login_reuses_verified_chatgpt_volume_without_device_code(trial, monkeypatch):
    trial.PATH.mkdir(parents=True)
    volume = f"{trial.PROJECT}-designer-{uuid4().hex}"
    run.private_write(trial.PATH / "designer.login", volume)
    monkeypatch.setattr(
        subprocess, "check_output", Mock(return_value=trial.PROJECT + "_signin")
    )
    docker = Mock(
        return_value=Mock(returncode=0, stdout="", stderr="Logged in using ChatGPT")
    )
    monkeypatch.setattr(subprocess, "run", docker)
    trial.login("designer")
    commands = [c.args[0] for c in docker.call_args_list]
    assert all("--device-auth" not in cmd for cmd in commands)
    [status] = [cmd for cmd in commands if cmd[-2:] == ["login", "status"]]
    assert "--network=none" in status
    assert any(f"source={volume}," in arg and "readonly" in arg for arg in status)


def test_login_rejects_another_projects_volume(trial, monkeypatch):
    trial.PATH.mkdir(parents=True)
    run.private_write(trial.PATH / "designer.login", "another-project")
    monkeypatch.setattr(subprocess, "check_output", Mock(return_value=""))
    docker = Mock()
    monkeypatch.setattr(subprocess, "run", docker)
    with pytest.raises(ValueError, match="volume"):
        trial.login("designer")
    docker.assert_not_called()


def invoke(monkeypatch, step):
    monkeypatch.setattr(sys, "argv", ["agent-trial", step])
    lifecycle.main()


def save_fixture(trial):
    path = trial.PATH
    path.mkdir(parents=True)
    if not (path.parent / "member").exists():
        run.private_write(path.parent / "member", "private-password")
    for role in (*trial.EXTRA, "launcher"):
        run.private_write(path / role, "private-key")
        run.private_write(path / (role + ".id"), role + "-id")
    trial.write(
        path,
        "fixture.json",
        {
            "project": trial.PROJECT,
            "url": f"http://127.0.0.1:{run.PORTS['LOCAL_FRONTEND_PORT']}/api",
            "source": path.name,
            "seed": trial.SEED,
        },
    )


@pytest.fixture
def stack(trial, monkeypatch):
    def tools():
        trial.write(
            trial.PATH, "tools.json", {"discovery": {}, "designer": {}, "reviewer": {}}
        )

    def docker(*args):
        if args[0] == "volume" and trial.PATH.parent.exists():
            return trial.PROJECT + "_postgres_data"
        return ""

    monkeypatch.setattr(lifecycle, "docker", docker)
    monkeypatch.setattr(lifecycle, "service_ports", Mock(return_value=(set(), True)))
    for method in ("prerequisites", "bring_up", "check_ports", "verify_agents"):
        monkeypatch.setattr(lifecycle, method, Mock())
    monkeypatch.setattr(run, "bootstrap_admin", Mock())
    monkeypatch.setattr(run, "execute", Mock())
    for method in ("session", "login", "main", "check_stack"):
        monkeypatch.setattr(trial, method, Mock())
    monkeypatch.setattr(
        trial, "prepare_trial", Mock(side_effect=lambda: save_fixture(trial))
    )
    monkeypatch.setattr(trial, "check_tools", Mock(side_effect=tools))
    return trial


def test_fresh_setup_and_repeated_start_stop_at_login(stack, monkeypatch, capsys):
    run.ENV_FILE.unlink()
    invoke(monkeypatch, "status")
    assert "ARGS=start" in capsys.readouterr().out
    assert not run.ENV_FILE.exists()
    invoke(monkeypatch, "start")
    assert run.ENV_FILE.stat().st_mode & 0o777 == 0o600
    before = run.ENV_FILE.read_bytes()
    invoke(monkeypatch, "start")
    assert run.ENV_FILE.read_bytes() == before
    output = capsys.readouterr().out
    assert output.count('ARGS="login designer"') == 2
    assert "private-password" not in output and "private-key" not in output
    run.bootstrap_admin.assert_called_once()
    stack.prepare_trial.assert_called_once()
    stack.check_tools.assert_called_once()
    stack.login.assert_not_called()
    stack.session.assert_not_called()
    stack.main.assert_not_called()


@pytest.mark.parametrize("saved_member", [False, True])
def test_resume_before_preparation_preserves_member(stack, saved_member, monkeypatch):
    root = stack.PATH.parent
    root.mkdir(parents=True)
    if saved_member:
        run.private_write(root / "member", "original")
    invoke(monkeypatch, "resume")
    assert run.bootstrap_admin.call_count == int(not saved_member)
    if saved_member:
        assert (root / "member").read_text() == "original"
    stack.prepare_trial.assert_called_once()
    stack.check_tools.assert_called_once()


def test_stopped_services_resume_without_a_second_fixture(stack, monkeypatch, capsys):
    save_fixture(stack)
    (stack.PATH / "tools.json").write_text("{")
    lifecycle.service_ports.side_effect = [
        (set(), False),
        (set(), False),
        (set(), True),
    ]
    invoke(monkeypatch, "status")
    assert "ARGS=resume" in capsys.readouterr().out
    lifecycle.bring_up.assert_not_called()
    stack.check_stack.assert_not_called()
    invoke(monkeypatch, "resume")
    lifecycle.bring_up.assert_called_once()
    stack.check_tools.assert_called_once()
    stack.prepare_trial.assert_not_called()
    run.bootstrap_admin.assert_not_called()


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("database", "database volume"),
        ("member", "member credential"),
        ("designer", "designer credentials"),
        ("interrupted", "before the fixture"),
        ("wrong-project", "different trial"),
    ],
)
def test_ambiguous_setup_never_creates_replacements(
    stack, problem, message, monkeypatch
):
    save_fixture(stack)
    fixture = stack.PATH / "fixture.json"
    if problem == "database":
        monkeypatch.setattr(
            lifecycle, "docker", Mock(return_value="other_postgres_data")
        )
    elif problem == "member":
        (stack.PATH.parent / "member").write_text("")
    elif problem == "designer":
        (stack.PATH / "designer").unlink()
    elif problem == "interrupted":
        fixture.unlink()
    elif problem == "wrong-project":
        fixture.write_text('{"project": "another-project"}')
    with pytest.raises(SystemExit, match=message):
        invoke(monkeypatch, "resume")
    lifecycle.bring_up.assert_not_called()
    run.bootstrap_admin.assert_not_called()
    stack.prepare_trial.assert_not_called()
    stack.session.assert_not_called()


def test_only_stop_the_exact_project_and_preserve_private_files(stack, monkeypatch):
    save_fixture(stack)
    invoke(monkeypatch, "stop")
    run.execute.assert_called_once_with(
        [*run.compose_command(all_profiles=True), "stop"]
    )
    assert (stack.PATH / "launcher").read_text() == "private-key"
    run.ENV_FILE.write_text("COMPOSE_PROJECT_NAME=foreign-trial\n")
    with pytest.raises(SystemExit, match=r"\.env\.trial"):
        invoke(monkeypatch, "stop")
    run.execute.assert_called_once()


def test_status_follows_saved_turns_without_invoking_participants(
    stack, monkeypatch, capsys
):
    save_fixture(stack)
    stack.check_tools()
    monkeypatch.setattr(stack, "signed_in", Mock(return_value=True))
    for marker, action in (
        (None, "designer"),
        ("designer.started", "metrics"),
        ("discovery.sent", "protocol"),
        ("protocol.sent", "shadow"),
        ("proposal.json", "status"),
        ("monitor", "status"),
        ("evaluation.json", "return-window"),
        ("return-window.sent", "reviewer"),
        ("reviewer.started", "metrics"),
        ("reviewer.sent", "score"),
        ("score.json", "close"),
        ("closed", "stop"),
    ):
        if marker:
            (stack.PATH / marker).touch()
        invoke(monkeypatch, "status")
        assert "ARGS=" + action in capsys.readouterr().out
    stack.login.assert_not_called()
    stack.session.assert_not_called()
    lifecycle.bring_up.assert_not_called()


def test_interrupted_model_turn_is_not_resubmitted(trial, monkeypatch):
    save_fixture(trial)
    monkeypatch.setattr(trial, "signed_in", Mock(return_value=True))
    monkeypatch.setattr(trial, "inspect", Mock())
    monkeypatch.setattr(trial, "command", Mock(return_value=["codex"]))
    submit = Mock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr(subprocess, "run", submit)
    with pytest.raises(KeyboardInterrupt):
        trial.session("designer", "prompt", stage="discovery")
    assert lifecycle.progress(trial.PATH)[1] == "metrics"
    with pytest.raises(ValueError, match="metrics"):
        trial.session("designer", "prompt", stage="protocol")
    submit.assert_called_once()


def test_verify_key_identity_and_grant_without_disclosing_keys(trial, monkeypatch):
    save_fixture(trial)
    client = Mock()
    client.get_agent.return_value = {
        "name": "designer cooling-sol",
        "id": "designer-id",
        "starts": "live",
    }
    monkeypatch.setattr(lifecycle, "Client", Mock(return_value=client))
    with pytest.raises(SystemExit, match="designer identity") as error:
        lifecycle.verify_agents(trial)
    assert "private-key" not in str(error.value)


@pytest.mark.parametrize(
    ("result", "message"),
    [
        ([FileNotFoundError()], "Docker Desktop"),
        (["other"], "arm64 or amd64"),
        (["arm64", "2.20.1", "buildx"], "Compose 2.24.4"),
    ],
)
def test_check_prerequisites_before_writing_configuration(
    trial, result, message, monkeypatch
):
    run.ENV_FILE.unlink()
    monkeypatch.setattr(lifecycle, "docker", Mock(side_effect=result))
    with pytest.raises(SystemExit, match=message):
        invoke(monkeypatch, "start")
    assert not run.ENV_FILE.exists()
    assert not trial.PATH.parent.exists()


def test_compose_uses_published_loopback_ports_and_waits_for_health(trial, monkeypatch):
    services = [
        {"Service": name, "State": "running", "Health": "healthy"}
        for name in (
            "frontend",
            "core",
            "mqtt-radar",
            "component-worker",
            "source-broker",
        )
    ]
    services[0]["Publishers"] = [
        {"URL": "127.0.0.1", "PublishedPort": port} for port in run.PORTS.values()
    ]
    monkeypatch.setattr(
        lifecycle,
        "docker",
        lambda *args, **kwargs: "\n".join(map(json.dumps, services)),
    )
    assert lifecycle.service_ports() == (set(run.PORTS.values()), True)
    services[1]["Health"] = "starting"
    assert not lifecycle.service_ports()[1]
    services[1]["Health"] = "healthy"
    services[0]["Publishers"][0]["URL"] = "0.0.0.0"
    assert not lifecycle.service_ports()[1]


@pytest.mark.parametrize("existing", [True, False])
def test_start_reuses_existing_images_and_containers(trial, existing, monkeypatch):
    monkeypatch.setattr(lifecycle, "image_exists", Mock(return_value=existing))
    monkeypatch.setattr(run, "public_image_environment", nullcontext)
    monkeypatch.setattr(run, "execute", Mock())
    monkeypatch.setattr(
        lifecycle,
        "docker",
        Mock(side_effect=["core\nradar", f"codex-cli {trial.VERSION}"]),
    )
    lifecycle.bring_up(trial, set(run.PORTS.values()))
    up, *builds = [call.args[0] for call in run.execute.call_args_list]
    assert trial.PROJECT in up and "--no-recreate" in up and "--wait" in up
    if existing:
        assert "--no-build" in up and not builds
    else:
        assert "--build" in up
        assert builds[0][-2:] == ["build", "participant"]
        assert (
            trial.IMAGE in builds[1] and f"CODEX_VERSION={trial.VERSION}" in builds[1]
        )


def test_recovery_checks_the_blind_review_assignment(trial, monkeypatch):
    save_fixture(trial)
    run.private_write(trial.PATH / "reviewer.blind", "one")
    client = Mock()
    monkeypatch.setattr(lifecycle, "Client", Mock(return_value=client))
    profiles = [
        {
            "id": role + "-id",
            "name": ("independent" if role == "reviewer" else role) + " cooling-sol",
            "starts": "shadow" if role == "launcher" else "nothing",
            "blind_review": {"review_id": "one"} if role == "reviewer" else None,
        }
        for role in (*trial.EXTRA, "launcher")
    ]
    client.get_agent.side_effect = profiles
    lifecycle.verify_agents(trial)
    client.get_agent.side_effect = profiles
    (trial.PATH / "reviewer.blind").write_text("different")
    with pytest.raises(SystemExit, match="reviewer identity"):
        lifecycle.verify_agents(trial)
