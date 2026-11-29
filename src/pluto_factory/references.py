"""Keep the advisor's local reference checkouts current (opt-in).

Triage and the advisor read ``advisor.reference_paths`` as the truth about
the framework. A checkout nobody pulls goes stale and the model reports
already-shipped features as missing. With ``advisor.refresh_references``
each clean checkout on its default branch is fast-forwarded from origin;
anything else (dirty, other branch, diverged) is left alone and reported.
"""

import os
import subprocess
import time
from pathlib import Path

SETTING = "references_refreshed_at"
INTERVAL = 600
TIMEOUT = 120


def _git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        check=False,
    )


def _default_branch(path):
    head = _git(path, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if head.returncode == 0:
        return head.stdout.strip().removeprefix("refs/remotes/origin/")
    for name in ("main", "master"):
        if (
            _git(path, "rev-parse", "--verify", f"origin/{name}").returncode
            == 0
        ):
            return name
    return ""


def refresh_one(path) -> str:
    """Fast-forward one checkout; returns an outcome word."""
    path = Path(path).expanduser()
    if not (path / ".git").exists():
        return "not_a_repository"
    if _git(path, "fetch", "--quiet", "origin").returncode != 0:
        return "fetch_failed"
    branch = _default_branch(path)
    current = _git(path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if not branch or current != branch:
        return "not_on_default_branch"
    if _git(path, "status", "--porcelain").stdout.strip():
        return "dirty"
    behind = _git(path, "rev-list", "--count", f"HEAD..origin/{branch}")
    if behind.stdout.strip() in {"", "0"}:
        return "current"
    merged = _git(path, "merge", "--quiet", "--ff-only", f"origin/{branch}")
    return "updated" if merged.returncode == 0 else "diverged"


def refresh_references(state, config, *, force=False, now=None):
    """Refresh at most every INTERVAL seconds; returns {path: outcome}."""
    if not config.advisor.refresh_references:
        return {}
    now = time.time() if now is None else now
    row = state.db.execute(
        "SELECT value FROM settings WHERE key=?", (SETTING,)
    ).fetchone()
    if not force and row and float(row["value"]) > now - INTERVAL:
        return {}
    with state.db:
        state.db.execute(
            "INSERT OR REPLACE INTO settings VALUES (?,?)", (SETTING, str(now))
        )
    outcomes = {}
    for raw in config.advisor.reference_paths:
        try:
            outcomes[raw] = refresh_one(raw)
        except (OSError, subprocess.SubprocessError):
            outcomes[raw] = "error"
    changed = {k: v for k, v in outcomes.items() if v != "current"}
    if changed:
        state.event("references.refreshed", "factory", changed)
    return outcomes
