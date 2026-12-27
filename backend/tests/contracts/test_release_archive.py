"""Rebuilding a built-in must keep only the bytes approved for release."""

import hashlib
import re
import sys
from pathlib import Path

import pytest
from components.fixtures import composer


def pin(content):
    return f"rule.{hashlib.sha256(content).hexdigest()}.wasm"


def approve(root, *versions):
    (root / "released-builtins.txt").write_text(
        "".join(f"{pin(version)}\n" for version in versions)
    )


@pytest.fixture
def rebuild(tmp_path, monkeypatch):
    monkeypatch.setattr(composer, "COMPONENTS", tmp_path)
    monkeypatch.setattr(composer, "COMPOSER", tmp_path)
    (tmp_path / "release").mkdir()
    (tmp_path / "release/rule.wasm").write_bytes(b"first")
    approve(tmp_path, b"first")

    def build(content, *, check=False):
        def generate(release, builds, fixtures):
            release.mkdir()
            (release / "rule.wasm").write_bytes(content)
            builds.mkdir()
            fixtures.mkdir()

        monkeypatch.setattr(composer, "generate", generate)
        monkeypatch.setattr(
            sys, "argv", ["composer.py", "--check"] if check else ["composer.py"]
        )
        composer.main()

    return build


def test_rebuild_never_archives_an_intermediate_build(tmp_path, rebuild):
    rebuild(b"draft")
    rebuild(b"final")

    assert composer.files(tmp_path / "release") == {
        Path(pin(b"first")): b"first",
        Path("rule.wasm"): b"final",
    }
    with pytest.raises(SystemExit, match=r"released-builtins\.txt"):
        rebuild(b"final", check=True)


def test_check_rejects_an_extra_archive_even_with_the_right_digest(tmp_path, rebuild):
    (tmp_path / "release" / pin(b"draft")).write_bytes(b"draft")

    with pytest.raises(SystemExit, match="out of date"):
        rebuild(b"first", check=True)


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_check_and_rebuild_require_every_prior_release(tmp_path, rebuild, damage):
    rebuild(b"second")
    approve(tmp_path, b"first", b"second")
    rebuild(b"second", check=True)
    release = tmp_path / "release"
    first = release / pin(b"first")
    if damage == "missing":
        first.unlink()
    else:
        first.write_bytes(b"tampered")

    before = composer.files(release)
    with pytest.raises(SystemExit, match=re.escape(first.name)):
        rebuild(b"second", check=True)
    with pytest.raises(SystemExit, match=re.escape(first.name)):
        rebuild(b"third")
    assert composer.files(release) == before


def test_retiring_one_build_keeps_other_releases(tmp_path, rebuild):
    rebuild(b"second")
    approve(tmp_path, b"first", b"second")
    rebuild(b"third")
    approve(tmp_path, b"first", b"second", b"third")
    rebuild(b"third", check=True)

    approve(tmp_path, b"second", b"third")
    rebuild(b"third")
    rebuild(b"third", check=True)
    assert composer.files(tmp_path / "release") == {
        Path(pin(b"second")): b"second",
        Path("rule.wasm"): b"third",
    }
