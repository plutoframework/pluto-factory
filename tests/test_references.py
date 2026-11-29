"""Opt-in fast-forward of the advisor's reference checkouts."""

import subprocess

from test_attention import build

from pluto_factory.models import AdvisorPolicy
from pluto_factory.references import refresh_one, refresh_references


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(path, name):
    (path / name).write_text(name)
    git(path, "add", name)
    git(
        path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", name
    )


def upstream_and_clone(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    commit(origin, "a")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    commit(origin, "b")
    return origin, clone


def test_clean_default_branch_fast_forwards(tmp_path):
    origin, clone = upstream_and_clone(tmp_path)
    assert refresh_one(clone) == "updated"
    assert git(clone, "rev-parse", "HEAD") == git(origin, "rev-parse", "HEAD")
    assert refresh_one(clone) == "current"


def test_dirty_or_other_branch_is_left_alone(tmp_path):
    _origin, clone = upstream_and_clone(tmp_path)
    before = git(clone, "rev-parse", "HEAD")
    (clone / "a").write_text("local edit")
    assert refresh_one(clone) == "dirty"
    git(clone, "checkout", "-q", "--", "a")
    git(clone, "checkout", "-q", "-b", "feature")
    assert refresh_one(clone) == "not_on_default_branch"
    assert git(clone, "rev-parse", "main") == before
    assert refresh_one(tmp_path / "missing") == "not_a_repository"


def test_refresh_is_opt_in_and_throttled(tmp_path):
    origin, clone = upstream_and_clone(tmp_path)
    for name in ("off", "on"):
        (tmp_path / name).mkdir()
    off, _ = build(
        tmp_path / "off", advisor=AdvisorPolicy(reference_paths=[str(clone)])
    )
    assert refresh_references(off.state, off.config, force=True) == {}
    engine, _ = build(
        tmp_path / "on",
        advisor=AdvisorPolicy(
            reference_paths=[str(clone)], refresh_references=True
        ),
    )
    assert refresh_references(engine.state, engine.config) == {
        str(clone): "updated"
    }
    commit(origin, "c")
    assert refresh_references(engine.state, engine.config) == {}  # throttled
    assert refresh_references(engine.state, engine.config, force=True) == {
        str(clone): "updated"
    }
