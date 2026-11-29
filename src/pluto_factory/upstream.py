"""Cross-factory work through GitHub issues only (no factory-to-factory RPC).

A chosen framework option files an issue in the mapped upstream repository
(the label its factory's intake watches), links it on the source issue, and
makes the blocked work wait on it. External dependencies are then polled on
the GitHub cadence: closed-as-completed resumes the work, not-planned asks
the owner. With ``framework.candidate_authors`` set, an open fix PR by a
listed author with all checks green resumes the work early on a provisional
pin of the PR head; the merge later asks for a re-pin.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import time

from . import attention
from .github import GitHubFailure
from .github_checks import merge_check_status
from .propagation import fix_status

SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ISSUE_URL = re.compile(r"https://github\.com/([^/]+/[^/]+)/issues/(\d+)")
SECRET_KEY = "upstream_secret"
HOLD_SKIP = "Skip upstream filing"
HOLD_EDIT = "Edit and file"
SLUG_REF = re.compile(r"(?<![\w/.-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)")
BARE_REF = re.compile(r"(?<![\w/.#&-])#(\d+)\b")
SHA = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{7,40}(?![0-9A-Za-z])")


def factory_secret(state):
    """Random per-factory secret, created once and kept in state."""
    with state.db:
        state.db.execute(
            "INSERT OR IGNORE INTO settings VALUES (?,?)",
            (SECRET_KEY, secrets.token_hex(32)),
        )
    return state.db.execute(
        "SELECT value FROM settings WHERE key=?", (SECRET_KEY,)
    ).fetchone()["value"]


def upstream_marker(state, decision_id):
    """Opaque, stable, idempotent: reveals neither factory nor decision."""
    digest = hmac.new(
        factory_secret(state).encode(), decision_id.encode(), hashlib.sha256
    ).hexdigest()[:16]
    return f"<!-- pluto-factory:upstream:{digest} -->"


REPO_FILE = "File in "
REPO_WITHDRAW = "Withdraw; handle in the app"


def _ask_repo(state, config, decision, library):
    """Never park silently: the owner picks a repository or withdraws."""
    mapped = sorted(set(config.framework.upstream.values()))
    attention.add_decision(
        state,
        work_id=decision["work_id"],
        kind="free_text",
        question=f"Upstream repo unknown for {library}.",
        context=(
            f"The advisor chose a framework fix in '{library}' but "
            "[framework].upstream has no repository for it. Pick where to "
            "file it, type an owner/name repository, or withdraw. "
            f"Mapped: {', '.join(mapped) or 'none'}."
        ),
        options=[
            *[
                {
                    "label": f"{REPO_FILE}{repo}",
                    "effect": f"File the upstream issue in {repo}.",
                    "recommended": index == 0,
                }
                for index, repo in enumerate(mapped)
            ],
            {
                "label": REPO_WITHDRAW,
                "effect": "Drop the framework fix; resume the work.",
                "recommended": not mapped,
            },
        ],
        proposal={"upstream_repo_for": decision["id"], "library": library},
        block_key=f"upstream-repo:{decision['id']}:{library}",
        notify=True,
    )


def apply_repo_answer(state, config, decision):
    """Owner chose a repository (or withdrew) for an unmapped library.

    Returns the withdraw flag; filing keeps the work parked on the gap.
    """
    proposal = decision["proposal"]
    origin = attention.get_decision(state, proposal["upstream_repo_for"])
    answer = decision["answer"].strip()
    slug = answer.removeprefix(REPO_FILE).strip()
    if answer == REPO_WITHDRAW or not SLUG.fullmatch(slug):
        return True
    option = next(
        (
            o
            for o in origin["options"]
            if attention.framework_library(o).lower()
            == proposal["library"].lower()
        ),
        None,
    )
    if option is None:
        return True
    request_upstream(state, config, origin, option, repo=slug)
    return False


def request_upstream(state, config, decision, option, repo=None):
    """Queue (idempotently) an upstream issue for a framework option."""
    library = attention.framework_library(option)
    repo = repo or config.framework.repository(library)
    if not repo:
        state.event(
            "upstream.unmapped",
            decision["work_id"] or "factory",
            {"library": library, "hint": "add [framework].upstream"},
            f"upstream-unmapped:{decision['id']}:{library}",
        )
        _ask_repo(state, config, decision, library)
        return False
    with state.db:
        cursor = state.db.execute(
            "INSERT OR IGNORE INTO upstream_issues "
            "(decision_id,library,slug,created) VALUES (?,?,?,?)",
            (decision["id"], library, repo, time.time()),
        )
    return bool(cursor.rowcount)


# -- public payload and scrubber --------------------------------------------


def payload_for(state, decision, option):
    """The generic payload, with an owner edit (if any) as the problem."""
    payload = dict(option.get("upstream") or {})
    edit = state.db.execute(
        "SELECT value FROM settings WHERE key=?",
        (f"upstream_edit:{decision['id']}",),
    ).fetchone()
    if edit and payload:
        payload["problem"] = edit["value"]
    return payload


def render_title(payload):
    return " ".join(str(payload.get("title") or "").split())[:80]


def render_body(state, decision, payload):
    lines = [
        upstream_marker(state, decision["id"]),
        "## Problem",
        payload["problem"],
        "",
        "## Minimal repro",
        payload["repro"],
        "",
        "## Proposed fix",
        payload["fix"],
        "",
        "## Acceptance criteria",
        *[f"- [ ] {item}" for item in payload["acceptance"]],
    ]
    return "\n".join(lines)


def _fields(payload):
    return [
        str(payload.get("title") or ""),
        str(payload.get("problem") or ""),
        str(payload.get("repro") or ""),
        str(payload.get("fix") or ""),
        *[str(item) for item in payload.get("acceptance") or []],
    ]


def denylist(state, config):
    """Private terms and paths that must never reach a public issue."""
    terms = {config.name}
    paths = {os.path.expanduser("~"), os.environ.get("HOME", "")}
    for repo in config.repositories:
        terms.update({repo.name, repo.github or ""})
        paths.add(repo.path)
    for tracked in config.tracked_repositories:
        terms.update({tracked.repo})
        paths.add(tracked.local_path)
    terms.update(config.framework.redact_terms)
    for work in state.list_work():
        terms.update({work["id"], work["title"]})
    terms = {t.strip() for t in terms if t and len(t.strip()) >= 2}
    paths = {
        os.path.normpath(p) for p in paths if p and len(os.path.normpath(p)) > 1
    }
    return terms, paths


_COMMITS = {}


def private_checkouts(config):
    paths = [r.path for r in config.repositories]
    paths += [t.local_path for t in config.tracked_repositories]
    return [p for p in dict.fromkeys(paths) if p]


def is_private_commit(paths, token):
    """True if ``token`` names a commit in any configured local repository.

    Results are cached per (path, token): a commit never stops existing, and
    a miss is cheap to recompute only once per scrub.
    """
    for path in paths:
        key = (path, token.lower())
        if key not in _COMMITS:
            try:
                result = subprocess.run(
                    [
                        "git",
                        "-C",
                        path,
                        "cat-file",
                        "-e",
                        f"{token}^{{commit}}",
                    ],
                    capture_output=True,
                    timeout=20,
                    check=False,
                )
                _COMMITS[key] = result.returncode == 0
            except (OSError, subprocess.SubprocessError):
                _COMMITS[key] = False
        if _COMMITS[key]:
            return True
    return False


def _exists(adapter, argv, key, prefix):
    try:
        data = adapter._json(argv)
    except Exception:  # noqa: BLE001 - unverifiable means suspect
        return False
    return str(data.get(key, "")).lower().startswith(prefix.lower())


def scrub(state, adapter, config, upstream_slug, fields):
    """Hits found in any field; empty means clean. Fails closed."""
    terms, paths = denylist(state, config)
    hits = []
    text = "\n".join(fields)
    for term in sorted(terms):
        pattern = rf"(?<![A-Za-z0-9_-]){re.escape(term)}(?![A-Za-z0-9_-])"
        if re.search(pattern, text, re.IGNORECASE):
            hits.append(f"private term: {term}")
    for path in sorted(paths):
        if path in text:
            hits.append(f"private path: {path}")
    for slug, number in SLUG_REF.findall(text):
        if slug.lower() != upstream_slug.lower():
            hits.append(f"issue reference: {slug}#{number}")
    for number in sorted(set(BARE_REF.findall(text)), key=int):
        if not _exists(
            adapter,
            [
                "gh",
                "issue",
                "view",
                number,
                "--repo",
                upstream_slug,
                "--json",
                "number",
            ],
            "number",
            number,
        ):
            hits.append(f"issue reference: #{number}")
    checkouts = private_checkouts(config)
    for sha in sorted(set(SHA.findall(text))):
        # Only a token that really is a commit in one of this factory's
        # private repositories can leak one: ed25519 or deadbeef are words.
        if not is_private_commit(checkouts, sha):
            continue
        if not _exists(
            adapter,
            ["gh", "api", f"repos/{upstream_slug}/commits/{sha}"],
            "sha",
            sha,
        ):
            hits.append(f"commit SHA: {sha}")
    return list(dict.fromkeys(hits))


def _hold(state, decision, row, hits, payload):
    """Park the filing and ask the owner; never file with hits present."""
    with state.db:
        state.db.execute(
            "UPDATE upstream_issues SET state='held',last_error=? WHERE id=?",
            ("upstream.redaction", row["id"]),
        )
    attention.add_decision(
        state,
        work_id=decision["work_id"],
        kind="choice",
        question=(
            f"Upstream issue for {row['library']} blocked: private details "
            f"found ({len(hits)})."
        )[:500],
        context=(
            "Not filed. Private details found in the public issue text:\n"
            + "\n".join(f"- {hit}" for hit in hits)
            + f"\n\nTitle: {render_title(payload)}"
        ),
        options=[
            {
                "label": HOLD_EDIT,
                "effect": (
                    "Answer with replacement problem text (no private "
                    "details); filing is retried."
                ),
                "recommended": True,
            },
            {
                "label": HOLD_SKIP,
                "effect": "Never file upstream; work stays parked.",
            },
        ],
        proposal={
            "upstream_hold": decision["id"],
            "library": row["library"],
        },
        block_key="upstream-hold:"
        + hashlib.sha256(
            json.dumps([decision["id"], hits, payload], sort_keys=True).encode()
        ).hexdigest()[:20],
        notify=True,
    )
    state.event(
        "upstream.held",
        decision["work_id"] or "factory",
        {"decision": decision["id"], "hits": len(hits)},
    )


def apply_hold_answer(state, decision):
    """Owner answered a redaction hold: skip, or retry with edited text."""
    proposal = decision["proposal"]
    origin, library = proposal["upstream_hold"], proposal["library"]
    if not decision["custom"] and decision["answer"] == HOLD_SKIP:
        new_state = "skipped"
    else:
        edit = (
            decision["answer"]
            if decision["custom"]
            else (decision.get("note") or "")
        ).strip()
        if edit:
            with state.db:
                state.db.execute(
                    "INSERT OR REPLACE INTO settings VALUES (?,?)",
                    (f"upstream_edit:{origin}", edit),
                )
        new_state = "pending"
    with state.db:
        state.db.execute(
            "UPDATE upstream_issues SET state=?,wake_at=0,attempts=0,"
            "last_error=NULL WHERE decision_id=? AND library=? "
            "AND state='held'",
            (new_state, origin, library),
        )


def _find_existing(adapter, repo, label, tag):
    """Adopt an issue created just before a crash (marker in its body)."""
    rows = adapter._json(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "all",
            "--label",
            label,
            "--limit",
            "100",
            "--json",
            "number,url,body",
        ]
    )
    for row in rows:
        if tag in (row.get("body") or ""):
            return row["number"], row["url"]
    return None


def flush_upstream(state, adapter, config):
    """File queued upstream issues; link them and park the work on them."""
    filed = 0
    rows = state.db.execute(
        "SELECT * FROM upstream_issues WHERE state='pending' AND wake_at<=? "
        "ORDER BY id",
        (time.time(),),
    ).fetchall()
    for row in rows:
        decision = attention.get_decision(state, row["decision_id"])
        option = next(
            (
                o
                for o in decision["options"]
                if attention.framework_library(o).lower()
                == row["library"].lower()
            ),
            None,
        )
        try:
            if option is None:
                raise ValueError("framework option no longer present")
            tag = upstream_marker(state, decision["id"])
            payload = payload_for(state, decision, option)
            if not payload:
                hits = ["no upstream payload recorded for this option"]
            else:
                hits = scrub(
                    state,
                    adapter,
                    config,
                    row["slug"],
                    _fields(payload),
                )
            if hits:
                _hold(state, decision, row, hits, payload)
                continue
            label = config.framework.proposed_label
            found = _find_existing(adapter, row["slug"], label, tag)
            if found is None:
                adapter._run(
                    [
                        "gh",
                        "label",
                        "create",
                        label,
                        "--repo",
                        row["slug"],
                        "--description",
                        "Proposed by a factory; the owner decides if ready",
                        "--force",
                    ],
                    mutating=True,
                    acceptable=(0, 1),
                )
                result = adapter._run(
                    [
                        "gh",
                        "issue",
                        "create",
                        "--repo",
                        row["slug"],
                        "--title",
                        render_title(payload),
                        "--body",
                        render_body(state, decision, payload),
                        "--label",
                        label,
                    ],
                    mutating=True,
                )
                match = ISSUE_URL.search(result.stdout or "")
                if not match:
                    raise GitHubFailure(
                        "github.invalid_response",
                        "issue creation output unreadable",
                        True,
                    )
                found = (int(match[2]), match[0])
                filed += 1
            number, url = found
        except (GitHubFailure, ValueError) as error:
            code = getattr(error, "code", "upstream.invalid")
            with state.db:
                state.db.execute(
                    "UPDATE upstream_issues SET attempts=attempts+1,"
                    "last_error=?,wake_at=? WHERE id=?",
                    (
                        code,
                        time.time() + min(5 * 2 ** row["attempts"], 300),
                        row["id"],
                    ),
                )
            continue
        key = f"github:{row['slug'].lower()}:{number}"
        with state.db:
            state.db.execute(
                "UPDATE upstream_issues SET number=?,url=?,state='filed' "
                "WHERE id=?",
                (number, url, row["id"]),
            )
            state.db.execute(
                "INSERT OR IGNORE INTO external_issues (key,slug,number) "
                "VALUES (?,?,?)",
                (key, row["slug"].lower(), number),
            )
            state._event(
                "upstream.filed",
                decision["work_id"] or "factory",
                {"decision": decision["id"], "issue": key, "url": url},
            )
        if decision["work_id"]:
            state.add_dependency_source(decision["work_id"], key)
            attention.enqueue_issue_comment(state, decision, "upstream")
    return filed


# -- external dependency resolution ---------------------------------------


def _external_keys(state):
    """Dependency source keys no local work item owns."""
    owned = {
        attention_key
        for (attention_key,) in (
            (_canonical(row["source_key"]),)
            for row in state.db.execute(
                "SELECT source_key FROM work WHERE source_key IS NOT NULL"
            )
        )
    }
    wanted = {}
    for work in state.list_work():
        if work["phase"] == "completed":
            continue
        for key in work["payload"].get("depends_on_sources", []):
            key = _canonical(key)
            if key not in owned:
                wanted.setdefault(key, []).append(work["id"])
    return wanted


def _canonical(value):
    from .dependencies import canonical_existing

    return canonical_existing(value)


def closing_reference(view):
    for item in view.get("closedByPullRequestsReferences") or []:
        url = item.get("url") or ""
        match = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", url)
        if match:
            return f"PR {match[1]}#{match[2]}"
        if item.get("number"):
            return f"PR #{item['number']}"
    return "closing PR unknown"


def poll_external(state, adapter, config, resume, *, force=False):
    """Check external dependency issues; returns keys that changed state."""
    row = state.db.execute(
        "SELECT value FROM settings WHERE key='external_poll_at'"
    ).fetchone()
    if not force and row and float(row["value"]) > time.time():
        return []
    with state.db:
        state.db.execute(
            "INSERT OR REPLACE INTO settings VALUES ('external_poll_at',?)",
            (str(time.time() + config.github_poll_seconds),),
        )
    changed = []
    for key, work_ids in _external_keys(state).items():
        match = re.fullmatch(r"github:([^:]+):(\d+)", key or "")
        if not match:
            continue
        slug, number = match[1], int(match[2])
        known = state.db.execute(
            "SELECT state FROM external_issues WHERE key=?", (key,)
        ).fetchone()
        if known and known["state"] in {"completed", "not_planned", "waived"}:
            continue
        try:
            view = adapter._json(
                [
                    "gh",
                    "issue",
                    "view",
                    str(number),
                    "--repo",
                    slug,
                    "--json",
                    "state,stateReason,closedByPullRequestsReferences",
                ]
            )
        except GitHubFailure as error:
            state.event(
                "external.poll_failed",
                "factory",
                {"issue": key, "code": error.code},
                f"external-poll-failed:{key}:{int(time.time() // 3600)}",
            )
            continue
        if str(view.get("state", "")).upper() != "CLOSED":
            with state.db:
                state.db.execute(
                    "INSERT OR IGNORE INTO external_issues "
                    "(key,slug,number) VALUES (?,?,?)",
                    (key, slug, number),
                )
            if known and known["state"] == "candidate":
                continue
            candidate = green_candidate(adapter, config, slug, view)
            if candidate is None:
                continue
            closing = f"PR {candidate['slug']}#{candidate['number']}"
            with state.db:
                state.db.execute(
                    "UPDATE external_issues SET state='candidate',closing=?,"
                    "checked=? WHERE key=?",
                    (f"{closing} at {candidate['head']}", time.time(), key),
                )
            state.event(
                "external.candidate",
                "factory",
                {"issue": key, "closing": closing, "head": candidate["head"]},
                f"external-candidate:{key}:{candidate['head']}",
            )
            changed.append(key)
            for work_id in work_ids:
                resume(
                    work_id, slug, number, closing, candidate=candidate["head"]
                )
            continue
        was_candidate = bool(known) and known["state"] == "candidate"
        reason = str(view.get("stateReason") or "COMPLETED").upper()
        outcome = "not_planned" if reason == "NOT_PLANNED" else "completed"
        closing = closing_reference(view)
        cli_revision = ""
        if outcome == "completed":
            ready, pending, cli_revision = fix_status(
                adapter, config, slug, number, view
            )
            if not ready:
                with state.db:
                    state.db.execute(
                        "INSERT INTO external_issues (key,slug,number,state,"
                        "closing,checked) VALUES (?,?,?,'awaiting_fix',?,?) "
                        "ON CONFLICT(key) DO UPDATE SET state='awaiting_fix',"
                        "closing=excluded.closing,checked=excluded.checked",
                        (key, slug, number, f"waiting: {pending}", time.time()),
                    )
                state.event(
                    "external.pending",
                    "factory",
                    {"issue": key, "waiting_on": pending},
                    f"external-pending:{key}:{pending}",
                )
                continue
        with state.db:
            state.db.execute(
                "INSERT INTO external_issues (key,slug,number,state,closing,"
                "checked) VALUES (?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE "
                "SET state=excluded.state,closing=excluded.closing,"
                "checked=excluded.checked",
                (key, slug, number, outcome, closing, time.time()),
            )
            state._event(
                "external.closed",
                "factory",
                {"issue": key, "outcome": outcome, "closing": closing},
            )
        changed.append(key)
        for work_id in work_ids:
            if outcome == "completed":
                extra = {"cli_revision": cli_revision} if cli_revision else {}
                if was_candidate:
                    extra["repin"] = True
                resume(work_id, slug, number, closing, **extra)
            else:
                _ask_not_planned(state, work_id, key, slug, number)
    return changed


def green_candidate(adapter, config, slug, view):
    """An open, non-draft fix PR by a candidate author with all checks green.

    Only PRs in the issue's own repository count; the author allowlist is
    what makes an unmerged head trustworthy enough to pin provisionally.
    """
    authors = {a.lower() for a in config.framework.candidate_authors}
    if not authors:
        return None
    for item in view.get("closedByPullRequestsReferences") or []:
        match = re.search(
            r"github\.com/([^/]+/[^/]+)/pull/(\d+)", item.get("url") or ""
        )
        if not match or match[1].lower() != slug.lower():
            continue
        try:
            pr = adapter._json(
                [
                    "gh",
                    "pr",
                    "view",
                    match[2],
                    "--repo",
                    match[1],
                    "--json",
                    "state,isDraft,author,headRefOid,statusCheckRollup",
                ]
            )
        except (GitHubFailure, ValueError, json.JSONDecodeError):
            continue
        login = str((pr.get("author") or {}).get("login") or "").lower()
        head = pr.get("headRefOid") or ""
        if (
            str(pr.get("state") or "").upper() != "OPEN"
            or pr.get("isDraft")
            or login not in authors
            or not head
        ):
            continue
        checks = merge_check_status(
            {
                "head": head,
                "observed_head": head,
                "checks": pr.get("statusCheckRollup") or [],
            },
            [],
        )
        if checks["ready"] and checks["successful"]:
            return {"slug": match[1], "number": int(match[2]), "head": head}
    return None


def fixed_guidance(
    slug, number, closing, cli_revision="", candidate="", repin=False
):
    if candidate:
        return (
            f"Upstream {slug}#{number} has an unmerged fix ({closing}) with "
            f"all checks green at commit {candidate}. Pin the affected "
            f"{slug} module(s) to that commit provisionally (for Go: "
            f"`go get <module>@{candidate[:12]}`), then continue. Report "
            f"on {slug}#{number} if the fix does not resolve the problem. "
            "The factory asks for a re-pin once it merges."
        )
    if repin:
        return (
            f"Upstream {slug}#{number} merged ({closing}). Replace the "
            "provisional pin of the unmerged fix with the merged revision "
            "(or a CLI revision that includes it), then continue."
        )
    if cli_revision:
        return (
            f"Upstream {slug}#{number} fixed ({closing}) and consumable "
            f"through CLI revision {cli_revision}. Pin that CLI revision in "
            "CI, run `pluto generate`, adopt the change if needed, then "
            "continue."
        )
    return (
        f"Upstream {slug}#{number} fixed ({closing}); bump the pinned "
        "dependency to include it, then continue."
    )


def _ask_not_planned(state, work_id, key, slug, number):
    attention.add_decision(
        state,
        work_id=work_id,
        kind="free_text",
        question=f"Upstream {slug}#{number} closed as not planned.",
        context=(
            f"Work waits on {key}, which upstream declined. "
            "Choose how to proceed."
        ),
        options=[
            {
                "label": "Rework in the app within Pluto rules",
                "effect": "Resume; implement without the upstream fix.",
                "tradeoff": "May cost more; must not bypass Pluto rules.",
                "recommended": True,
            },
            {
                "label": "Escalate upstream",
                "effect": "Resume after you reopen or re-file upstream.",
                "tradeoff": "Blocked until upstream agrees.",
            },
            {
                "label": "Drop this work",
                "effect": "Resume with guidance to stop.",
                "tradeoff": "Feature not delivered.",
            },
        ],
        proposal={"external": key},
        block_key=f"ext:{key}:{work_id}",
    )
