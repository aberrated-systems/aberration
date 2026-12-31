"""Exercise an interrupted switch to an independent reviewer with local files."""

from pathlib import Path
from unittest.mock import Mock, call
from uuid import uuid4

import pytest
from aberration import ApiError
from dev.local import run


@pytest.fixture
def rotation(monkeypatch, tmp_path):
    settings = {"COMPOSE_PROJECT_NAME": "test-trial", **run.PORTS}
    monkeypatch.setattr(run, "read_environment", lambda path: settings)
    from dev.local.journey import trial

    monkeypatch.setattr(trial, "PATH", tmp_path)
    run.private_write(tmp_path / "reviewer", "original")
    run.private_write(tmp_path / "reviewer.id", "17")
    member = Mock()
    member.create_agent.side_effect = lambda data: (
        data | {"id": 18, "key": "scoped", "starts": "nothing"}
    )

    def profile():
        if (tmp_path / "reviewer").read_text() == "original":
            return {"id": 17, "name": f"reviewer {tmp_path.name}", "starts": "nothing"}
        return member.create_agent.call_args.args[0] | {"id": 18, "starts": "nothing"}

    monkeypatch.setattr(trial, "reviewer_profile", profile)
    return trial, member, str(uuid4())


@pytest.mark.parametrize(
    "filename",
    ["reviewer.blind", "reviewer.issuing", "reviewer.pending.id", "reviewer.pending"],
)
def test_staging_failure_keeps_the_original_key(rotation, monkeypatch, filename):
    trial, member, rid = rotation
    write = run.private_write

    def interrupted(path, content):
        write(path, content)
        if path.name == filename:
            raise OSError("disk full")

    monkeypatch.setattr(run, "private_write", interrupted)
    with pytest.raises(OSError, match="disk full"):
        trial.blind_reviewer(member, rid)
    if filename.startswith("reviewer.pending"):
        member.revoke_agent.assert_called_once_with("18")
    else:
        member.create_agent.assert_not_called()
        member.revoke_agent.assert_not_called()
    assert {p.name: p.read_text() for p in trial.PATH.iterdir()} == {
        "reviewer": "original",
        "reviewer.id": "17",
    }


def test_switch_waits_for_private_credentials_and_reuses_the_scoped_key(rotation):
    trial, member, rid = rotation

    def check_staged(agent_id):
        assert agent_id == "17"
        for name, value in {
            "reviewer": "original",
            "reviewer.id": "17",
            "reviewer.pending": "scoped",
            "reviewer.pending.id": "18",
            "reviewer.blind": rid,
        }.items():
            path = trial.PATH / name
            assert path.read_text() == value
            assert path.stat().st_mode & 0o777 == 0o600

    member.revoke_agent.side_effect = check_staged
    trial.blind_reviewer(member, rid)
    trial.blind_reviewer(member, rid)
    member.create_agent.assert_called_once()
    member.revoke_agent.assert_called_once_with("17")
    assert (trial.PATH / "reviewer").read_text() == "scoped"
    assert (trial.PATH / "reviewer.id").read_text() == "18"
    assert not list(trial.PATH.glob("*.pending*"))


@pytest.mark.parametrize("interrupted", ["revoke", "promote"])
def test_close_recovers_pending_key_after_interruption(
    rotation, monkeypatch, interrupted
):
    trial, member, rid = rotation
    if interrupted == "revoke":
        member.revoke_agent.side_effect = KeyboardInterrupt
    else:
        replace = Path.replace

        def partial(path, target):
            if target == trial.PATH / "reviewer.id":
                raise KeyboardInterrupt
            return replace(path, target)

        monkeypatch.setattr(Path, "replace", partial)
    with pytest.raises(KeyboardInterrupt):
        trial.blind_reviewer(member, rid)
    assert (trial.PATH / "reviewer.blind").read_text() == rid
    with pytest.raises(ValueError, match="close"):
        trial.blind_reviewer(member, rid)
    member.create_agent.assert_called_once()
    member.revoke_agent.reset_mock()
    gone = ApiError(404, "Agent not found", "revoke_agent")
    member.revoke_agent.side_effect = [gone if interrupted == "promote" else None, None]
    trial.revoke(member, trial.PATH)
    assert member.revoke_agent.call_args_list == [call("17"), call("18")]
    assert {p.name for p in trial.PATH.iterdir()} == {"reviewer.blind"}


def test_close_identifies_only_the_exact_grant_after_a_lost_reply(rotation):
    trial, member, rid = rotation
    member.create_agent.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        trial.blind_reviewer(member, rid)
    with pytest.raises(ValueError, match="close"):
        trial.blind_reviewer(member, rid)
    member.create_agent.assert_called_once()
    request = member.create_agent.call_args.args[0]
    member.list_agents.return_value = [
        request | {"id": 18},
        request | {"id": 19, "name": "another reviewer"},
        request | {"id": 20, "blind_review": None},
    ]
    trial.revoke(member, trial.PATH)
    assert member.revoke_agent.call_args_list == [call("17"), call("18")]
    assert {p.name for p in trial.PATH.iterdir()} == {"reviewer.blind"}


def test_name_conflict_leaves_the_existing_key_alone(rotation):
    trial, member, rid = rotation
    member.create_agent.side_effect = ApiError(409, "Name taken", "create_agent")
    with pytest.raises(ApiError, match="Name taken"):
        trial.blind_reviewer(member, rid)
    assert not (trial.PATH / "reviewer.blind").exists()
    trial.revoke(member, trial.PATH)
    member.revoke_agent.assert_called_once_with("17")
    member.list_agents.assert_not_called()
