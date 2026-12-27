"""Rebuilding a built-in must keep the bytes named by existing graph pins."""

import hashlib
from pathlib import Path
from runpy import run_path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "components/fixtures/composer.py"


def test_rebuild_keeps_multiple_versions_and_checks_their_content(tmp_path):
    retain = run_path(str(SCRIPT))["retain_previous_releases"]
    current = tmp_path / "release"
    current.mkdir()
    (current / "rule.wasm").write_bytes(b"first")
    for number, content in enumerate([b"second", b"third"]):
        fresh = tmp_path / str(number)
        fresh.mkdir()
        (fresh / "rule.wasm").write_bytes(content)
        retain(current, fresh)
        current = fresh

    for version in (b"first", b"second"):
        path = current / f"rule.{hashlib.sha256(version).hexdigest()}.wasm"
        assert path.read_bytes() == version
    assert (current / "rule.wasm").read_bytes() == b"third"
    path.write_bytes(b"tampered")
    (tmp_path / "invalid").mkdir()
    with pytest.raises(ValueError, match="digest"):
        retain(current, tmp_path / "invalid")
