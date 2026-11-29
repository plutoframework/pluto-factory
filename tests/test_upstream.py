"""Upstream framework issues over GitHub, and external dependency polling."""

import json
import subprocess

from test_advisor import (
    FRAMEWORK,
    UPSTREAM_PAYLOAD,
    IssueGh,
    advice,
    make_work_with_issue,
)
from test_attention import build

from pluto_factory import attention
from pluto_factory.attention import answer_decision, list_decisions
from pluto_factory.models import FrameworkPolicy, Submission

UPSTREAM = "plutoframework/pluto-core"
UPSTREAM_ACCEPTANCE = UPSTREAM_PAYLOAD["acceptance"]
KEY = "github:plutoframework/pluto-core:7"


class UpstreamGh(IssueGh):
    def __init__(self):
        super().__init__()
        self.created = []
        self.remote = {}  # (slug, number) -> issue view JSON
        self.fail_create = 0
        self.prs = {}  # (slug, number) -> PR view JSON

    def __call__(self, argv, **kwargs):
        if argv[:3] == ["gh", "issue", "create"]:
            self.calls.append(list(argv))
            if self.fail_create:
                self.fail_create -= 1
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 502")
            slug = argv[argv.index("--repo") + 1]
            number = 7 + len(self.created)
            self.created.append(
                {
                    "slug": slug,
                    "number": number,
                    "title": argv[argv.index("--title") + 1],
                    "body": argv[argv.index("--body") + 1],
                    "label": argv[argv.index("--label") + 1],
                }
            )
            return subprocess.CompletedProcess(
                argv, 0, f"https://github.com/{slug}/issues/{number}\n", ""
            )
        if argv[:3] == ["gh", "issue", "list"]:
            self.calls.append(list(argv))
            slug = argv[argv.index("--repo") + 1]
            rows = [
                {
                    "number": i["number"],
                    "url": f"https://github.com/{slug}/issues/{i['number']}",
                    "body": i["body"],
                }
                for i in self.created
                if i["slug"] == slug
            ]
            return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
        if (
            argv[:3] == ["gh", "issue", "view"]
            and "state,stateReason,closedByPullRequestsReferences" in argv
        ):
            self.calls.append(list(argv))
            slug = argv[argv.index("--repo") + 1]
            view = self.remote.get((slug, int(argv[3])), {"state": "OPEN"})
            return subprocess.CompletedProcess(argv, 0, json.dumps(view), "")
        if argv[:3] == ["gh", "pr", "view"] and "headRefOid" in " ".join(argv):
            self.calls.append(list(argv))
            slug = argv[argv.index("--repo") + 1]
            pr = self.prs.get((slug, int(argv[3])))
            if pr is None:
                return subprocess.CompletedProcess(argv, 1, "", "not found")
            return subprocess.CompletedProcess(argv, 0, json.dumps(pr), "")
        return super().__call__(argv, **kwargs)


def setup(tmp_path, mode="on_decision", mapped=True, candidate_authors=()):
    framework = FrameworkPolicy(
        upstream={"pluto-rbac": UPSTREAM} if mapped else {},
        file_upstream=mode,
        candidate_authors=list(candidate_authors),
    )
    engine, _ = build(tmp_path, framework=framework)
    gh = UpstreamGh()
    engine.tracker.adapter.runner = gh
    work = make_work_with_issue(engine)
    engine.advisor.runner = lambda p, q: FRAMEWORK
    engine._defer(engine.state.get_work(work["id"]), "RBAC denies job grant")
    engine.advise_pending()
    return engine, gh, work


def choose_framework(engine):
    (decision,) = list_decisions(engine.state, {"open"})
    answer_decision(engine.state, decision["id"], "Fix pluto-rbac")
    engine.process_decisions()
    return decision


def test_owner_choice_files_one_upstream_issue_with_links(tmp_path):
    engine, gh, work = setup(tmp_path)
    assert not gh.created  # nothing filed until the owner picks the option
    decision = choose_framework(engine)
    assert engine.flush_upstream() == 1
    (issue,) = gh.created
    assert issue["slug"] == UPSTREAM and issue["label"] == "factory:proposed"
    # A foreign factory never marks work ready.
    assert "factory:ready" not in json.dumps(gh.calls)
    assert engine.config.github_issue_label not in issue["label"]
    body = issue["body"]
    assert attention.get_decision(engine.state, decision["id"])
    assert issue["title"] == "RBAC check cannot scope job grants"
    assert "pluto-factory:upstream:test" not in body
    assert decision["id"] not in body and "Evidence" not in body
    assert "owner/core" not in body and work["id"] not in body
    # Private back-link lives only on the private side.
    assert "Origin" not in body and "Factory" not in body
    assert "## Acceptance criteria" in body
    # Raw evidence is never copied.
    assert len(body) < 4000
    # Source issue comment + dependency on the upstream issue.
    engine.flush_issue_comments()
    assert any(
        f"https://github.com/{UPSTREAM}/issues/7" in c for c in gh.comments
    )
    stored = engine.state.get_work(work["id"])
    assert KEY in stored["payload"]["depends_on_sources"]
    assert not engine.state.dependency_status(work["id"])["ready"]


def test_filing_is_idempotent_and_adopts_after_a_crash(tmp_path):
    engine, gh, _work = setup(tmp_path)
    choose_framework(engine)
    engine.flush_upstream()
    engine.flush_upstream()
    assert len(gh.created) == 1
    # Crash after creating, before recording the number: the row is pending.
    engine.state.db.execute(
        "UPDATE upstream_issues SET state='pending',number=NULL,url=''"
    )
    engine.state.db.commit()
    assert engine.flush_upstream() == 0
    assert len(gh.created) == 1
    row = engine.state.db.execute("SELECT * FROM upstream_issues").fetchone()
    assert row["state"] == "filed" and row["number"] == 7
    # Answering again or re-requesting never duplicates the request.
    (decision,) = [
        d for d in list_decisions(engine.state) if d["state"] == "applied"
    ]
    option = next(o for o in decision["options"] if o["locus"] != "app")
    from pluto_factory.upstream import request_upstream

    assert not request_upstream(engine.state, engine.config, decision, option)


def test_failed_filing_retries_with_backoff(tmp_path):
    engine, gh, _ = setup(tmp_path)
    choose_framework(engine)
    gh.fail_create = 1
    assert engine.flush_upstream() == 0
    row = engine.state.db.execute("SELECT * FROM upstream_issues").fetchone()
    assert row["state"] == "pending" and row["attempts"] == 1
    engine.state.db.execute("UPDATE upstream_issues SET wake_at=0")
    engine.state.db.commit()
    assert engine.flush_upstream() == 1


def test_auto_mode_files_when_the_recommended_option_is_framework(tmp_path):
    engine, gh, work = setup(tmp_path, mode="auto")
    assert engine.flush_upstream() == 1  # before any owner answer
    assert len(gh.created) == 1
    stored = engine.state.get_work(work["id"])
    assert KEY in stored["payload"]["depends_on_sources"]


def test_auto_mode_ignores_app_locus_recommendations(tmp_path):
    engine, _ = build(
        tmp_path,
        framework=FrameworkPolicy(
            upstream={"pluto-rbac": UPSTREAM}, file_upstream="auto"
        ),
    )
    gh = UpstreamGh()
    engine.tracker.adapter.runner = gh
    work = make_work_with_issue(engine)
    engine.advisor.runner = lambda p, q: advice()
    engine._defer(engine.state.get_work(work["id"]), "x")
    engine.advise_pending()
    assert engine.flush_upstream() == 0 and not gh.created


def test_unmapped_library_files_nothing_but_asks_the_owner(tmp_path):
    engine, gh, work = setup(tmp_path, mapped=False)
    choose_framework(engine)
    assert engine.flush_upstream() == 0 and not gh.created
    kinds = [e["kind"] for e in engine.state.inspect()["events"]]
    assert "upstream.unmapped" in kinds
    (ask,) = [
        d
        for d in list_decisions(engine.state, {"open"})
        if (d["proposal"] or {}).get("upstream_repo_for")
    ]
    assert ask["question"] == "Upstream repo unknown for pluto-rbac."
    assert ask["options"][-1]["label"] == "Withdraw; handle in the app"
    # Withdrawing drops the gap and resumes the work with guidance.
    answer_decision(engine.state, ask["id"], "Withdraw; handle in the app")
    engine.process_decisions()
    assert engine.state.get_work(work["id"])["control"] == "ready"
    assert not [
        d
        for d in list_decisions(engine.state, {"open"})
        if d["kind"] == "framework_gap"
    ]


def test_owner_can_pick_a_mapped_repo_for_an_unmapped_library(tmp_path):
    engine, gh, work = setup(tmp_path, mapped=False)
    engine.config.framework.upstream = {"pluto-core": UPSTREAM}
    choose_framework(engine)
    (ask,) = [
        d
        for d in list_decisions(engine.state, {"open"})
        if (d["proposal"] or {}).get("upstream_repo_for")
    ]
    assert f"File in {UPSTREAM}" in [o["label"] for o in ask["options"]]
    answer_decision(engine.state, ask["id"], f"File in {UPSTREAM}")
    engine.process_decisions()
    assert engine.flush_upstream() == 1
    assert gh.created[0]["slug"] == UPSTREAM
    assert engine.state.get_work(work["id"])["control"] == "deferred"


def test_library_names_normalize_the_pluto_prefix():
    policy = FrameworkPolicy(upstream={"pluto-cli": "plutoframework/cli"})
    for name in ("cli", "pluto-cli", "CLI", "@plutoframework/cli"):
        assert policy.repository(name) == "plutoframework/cli"
    assert policy.repository("auth") == ""


def test_framework_config_validates_repositories():
    import pytest

    with pytest.raises(ValueError):
        FrameworkPolicy(upstream={"pluto-core": "not-a-repo"})
    policy = FrameworkPolicy()
    assert policy.proposed_label == "factory:proposed"
    assert policy.file_upstream == "on_decision"
    assert (
        FrameworkPolicy(upstream={"@plutoframework/sdk": "o/sdk"}).repository(
            "sdk"
        )
        == "o/sdk"
    )


# --- external dependencies ----------------------------------------------


def test_closed_completed_upstream_resumes_with_guidance(tmp_path):
    engine, gh, work = setup(tmp_path)
    choose_framework(engine)
    engine.flush_upstream()
    engine.attention(force=True)
    assert engine.state.get_work(work["id"])["control"] == "deferred"
    gh.remote[(UPSTREAM, 7)] = {
        "state": "CLOSED",
        "stateReason": "COMPLETED",
        "closedByPullRequestsReferences": [
            {"number": 9, "url": f"https://github.com/{UPSTREAM}/pull/9"}
        ],
    }
    engine.attention(force=True)
    resumed = engine.state.get_work(work["id"])
    assert resumed["control"] == "ready"
    assert engine.state.dependency_status(work["id"])["ready"]
    (guidance,) = engine.state.guidance(work["id"])
    assert guidance["text"] == (
        f"Upstream {UPSTREAM}#7 fixed (PR {UPSTREAM}#9); bump the pinned "
        "dependency to include it, then continue."
    )
    # The parked framework-gap decision is withdrawn; nothing repeats.
    assert not [
        d
        for d in list_decisions(engine.state, {"open"})
        if d["kind"] == "framework_gap"
    ]
    engine.attention(force=True)
    assert len(engine.state.guidance(work["id"])) == 1


def test_open_upstream_keeps_work_parked(tmp_path):
    engine, _gh, work = setup(tmp_path)
    choose_framework(engine)
    engine.flush_upstream()
    for _ in range(2):
        engine.attention(force=True)
    assert engine.state.get_work(work["id"])["control"] == "deferred"
    assert not engine.state.guidance(work["id"])


def test_plain_external_dependency_resolves_without_filing(tmp_path):
    engine, _ = build(tmp_path)
    gh = UpstreamGh()
    engine.tracker.adapter.runner = gh
    work = engine.state.submit(
        Submission(
            title="w", instruction="i", acceptance=["a"], repositories=["core"]
        )
    )
    engine.state.add_dependency_source(work["id"], KEY)
    assert not engine.state.dependency_status(work["id"])["ready"]
    gh.remote[(UPSTREAM, 7)] = {"state": "CLOSED", "stateReason": None}
    engine.attention(force=True)
    assert engine.state.dependency_status(work["id"])["ready"]
    (guidance,) = engine.state.guidance(work["id"])
    assert "closing PR unknown" in guidance["text"]


def test_not_planned_upstream_creates_a_decision(tmp_path):
    engine, gh, work = setup(tmp_path)
    choose_framework(engine)
    engine.flush_upstream()
    gh.remote[(UPSTREAM, 7)] = {"state": "CLOSED", "stateReason": "NOT_PLANNED"}
    engine.attention(force=True)
    (decision,) = [
        d
        for d in list_decisions(engine.state, {"open"})
        if (d["proposal"] or {}).get("external")
    ]
    assert "closed as not planned" in decision["question"]
    assert any(o["recommended"] for o in decision["options"])
    assert not engine.state.guidance(work["id"])  # not resumed on its own
    assert not engine.state.dependency_status(work["id"])["ready"]
    # Repeated polls do not duplicate the decision.
    engine.attention(force=True)
    assert (
        len(
            [
                d
                for d in list_decisions(engine.state, {"open"})
                if (d["proposal"] or {}).get("external")
            ]
        )
        == 1
    )
    answer_decision(
        engine.state, decision["id"], "Rework in the app within Pluto rules"
    )
    engine.process_decisions()
    assert engine.state.dependency_status(work["id"])["ready"]
    assert engine.state.get_work(work["id"])["control"] == "ready"


def test_upstream_dependency_does_not_break_issue_redelivery(tmp_path):
    engine, _gh, work = setup(tmp_path)
    choose_framework(engine)
    engine.flush_upstream()
    again = engine.state.submit(
        Submission(
            title="Issue work",
            instruction="i",
            acceptance=["a"],
            repositories=["core"],
            source="github:owner/core",
            delivery_key="12",
        )
    )
    assert again["id"] == work["id"]


def test_proposed_label_can_never_equal_the_ready_label():
    import pytest

    from pluto_factory.models import FactoryConfig, Repository

    with pytest.raises(ValueError):
        FactoryConfig(
            name="t",
            repositories=[Repository(name="a", path="/tmp")],
            framework={"proposed_label": "factory:ready"},
        )


# --- redaction ------------------------------------------------------------


def _filed(engine, gh):
    choose_framework(engine)
    engine.flush_upstream()
    return gh.created


def test_filed_issue_contains_no_private_tokens(tmp_path):
    engine, gh, work = setup(tmp_path)
    (issue,) = _filed(engine, gh)
    text = issue["title"] + "\n" + issue["body"]
    config = engine.config
    for token in (
        config.name,
        "owner/core",
        work["id"],
        "Issue work",
        "#12",
        str(tmp_path),
        "checkout",
    ):
        assert token.lower() not in text.lower(), token


def test_marker_is_opaque_and_stable(tmp_path):
    from pluto_factory.upstream import upstream_marker

    engine, gh, _ = setup(tmp_path)
    (issue,) = _filed(engine, gh)
    marker = upstream_marker(
        engine.state, attention.list_decisions(engine.state)[0]["id"]
    )
    assert marker in issue["body"]
    assert upstream_marker(engine.state, "decision-x") == upstream_marker(
        engine.state, "decision-x"
    )
    assert upstream_marker(engine.state, "decision-x") != upstream_marker(
        engine.state, "decision-y"
    )
    import re

    assert re.fullmatch(r"<!-- pluto-factory:upstream:[0-9a-f]{16} -->", marker)


def _leak(engine, **fields):
    """Rewrite the stored framework option's upstream payload."""
    import json as j

    (decision,) = list_decisions(engine.state, {"open"})
    options = decision["options"]
    options[0]["upstream"] = {**options[0]["upstream"], **fields}
    engine.state.db.execute(
        "UPDATE decisions SET options=? WHERE id=?",
        (j.dumps(options), decision["id"]),
    )
    engine.state.db.commit()


def commit_in(path):
    """A real commit in a throwaway repository; returns its SHA."""
    run = lambda *a: subprocess.run(
        ["git", "-C", str(path), *a],
        check=True,
        capture_output=True,
        text=True,
    )
    run("init", "-q")
    run(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "private work",
    )
    return run("rev-parse", "HEAD").stdout.strip()


def test_scrubber_blocks_filing_and_creates_a_hold_decision(tmp_path):
    engine, gh, work = setup(tmp_path)
    sha = commit_in(tmp_path / "checkout")[:12]
    _leak(
        engine,
        problem=f"Okta in test breaks, see owner/core#12 and #12, "
        f"{work['id']}, commit {sha} at {tmp_path}/checkout/x.",
    )
    assert not _filed(engine, gh)
    row = engine.state.db.execute("SELECT * FROM upstream_issues").fetchone()
    assert row["state"] == "held"
    (hold,) = [
        d
        for d in list_decisions(engine.state, {"open"})
        if (d["proposal"] or {}).get("upstream_hold")
    ]
    for hit in ("private term: test", "owner/core#12", "#12", sha):
        assert hit in hold["context"]
    assert [o["label"] for o in hold["options"]] == [
        "Edit and file",
        "Skip upstream filing",
    ]
    # Edit with a clean replacement: filed.
    answer_decision(
        engine.state,
        hold["id"],
        "Edit and file",
        "Per-tenant providers cannot be scoped by the grant check.",
    )
    engine.process_decisions()
    engine.flush_upstream()
    (issue,) = gh.created
    assert "Per-tenant providers" in issue["body"]


def test_hold_skip_never_files(tmp_path):
    engine, gh, _ = setup(tmp_path)
    _leak(engine, repro="see #99")
    assert not _filed(engine, gh)
    (hold,) = [
        d
        for d in list_decisions(engine.state, {"open"})
        if (d["proposal"] or {}).get("upstream_hold")
    ]
    answer_decision(engine.state, hold["id"], "Skip upstream filing")
    engine.process_decisions()
    engine.flush_upstream()
    assert not gh.created
    row = engine.state.db.execute("SELECT * FROM upstream_issues").fetchone()
    assert row["state"] == "skipped"


def test_redact_terms_are_enforced(tmp_path):
    engine, _ = build(
        tmp_path,
        framework=FrameworkPolicy(
            upstream={"pluto-rbac": UPSTREAM}, redact_terms=["Okta"]
        ),
    )
    gh = UpstreamGh()
    engine.tracker.adapter.runner = gh
    work = make_work_with_issue(engine)
    engine.advisor.runner = lambda p, q: FRAMEWORK
    engine._defer(engine.state.get_work(work["id"]), "x")
    engine.advise_pending()
    _leak(engine, problem="Okta needs per-tenant providers.")
    assert not _filed(engine, gh)


# --- framework gaps parked behind a tracked upstream issue -----------------


def _gap_view(engine):
    from pluto_factory.attention import read_attention
    from pluto_factory.dashboard_data import DashboardData, _work_waiting

    owner = read_attention(engine.state.db)
    needs = {"pull_requests": [], "decisions": [], "auto": []}
    DashboardData._owner_items(needs, "f", "test", owner)
    gaps = [d for d in owner["decisions"] if d["kind"] == "framework_gap"]
    return owner, needs, gaps, _work_waiting


def test_gap_is_not_owner_work_while_the_upstream_issue_is_tracked(tmp_path):
    engine, _gh, work = setup(tmp_path)
    choose_framework(engine)
    _owner, needs, gaps, _ = _gap_view(engine)
    assert gaps and not gaps[0]["waiting_on"]  # nothing filed yet: owner
    engine.flush_upstream()
    owner, needs, (gap,), waiting = _gap_view(engine)
    assert gap["waiting_on"]["number"] == 7
    assert all(d["kind"] != "framework_gap" for d in needs["decisions"])
    shown = waiting(owner, work["id"])
    assert shown["label"] == f"Waiting on {UPSTREAM}#7"
    # Closed as not planned: the owner is needed again.
    engine.state.db.execute(
        "UPDATE external_issues SET state='not_planned' WHERE key=?", (KEY,)
    )
    engine.state.db.commit()
    owner, needs, (gap,), waiting = _gap_view(engine)
    assert gap["waiting_on"] is None and waiting(owner, work["id"]) is None
    assert any(d["kind"] == "framework_gap" for d in needs["decisions"])


def test_gap_needs_the_owner_when_nothing_was_filed(tmp_path):
    engine, _gh, _work = setup(tmp_path, mapped=False)
    choose_framework(engine)
    engine.flush_upstream()
    _owner, needs, _gaps, _ = _gap_view(engine)
    kinds = {d["kind"] for d in needs["decisions"]}
    assert "framework_gap" in kinds


# --- gaps in this factory's own repositories ------------------------------


def _local_setup(tmp_path):
    """The advisor names 'pluto-core'; this factory owns a repo 'core'."""
    engine, gh, work = setup(tmp_path, mapped=False)
    return engine, gh, work


def test_gap_in_an_own_repository_becomes_local_work(tmp_path):
    engine, gh, work = _local_setup(tmp_path)
    # The advisor's library 'pluto-rbac' is not ours; use our repo 'core'.
    import json as j

    (decision,) = list_decisions(engine.state, {"open"})
    options = decision["options"]
    options[0]["locus"] = "framework:pluto-core"
    engine.state.db.execute(
        "UPDATE decisions SET options=? WHERE id=?",
        (j.dumps(options), decision["id"]),
    )
    engine.state.db.commit()
    answer_decision(engine.state, decision["id"], "Fix pluto-rbac")
    engine.process_decisions()
    (item,) = [
        w
        for w in engine.state.list_work()
        if w["payload"]["source"] == "framework_gap"
    ]
    assert item["payload"]["repositories"] == ["core"]
    assert "scoped job grants" in item["payload"]["instruction"]
    assert item["payload"]["acceptance"] == UPSTREAM_ACCEPTANCE
    # The blocked item waits on it; nothing goes upstream or to the owner.
    blocked = engine.state.get_work(work["id"])
    assert item["id"] in blocked["payload"]["depends_on"]
    assert blocked["control"] == "ready"
    assert not engine.state.dependency_status(work["id"])["ready"]
    assert not gh.created
    assert not [
        d
        for d in list_decisions(engine.state, {"open"})
        if d["kind"] == "framework_gap"
        or (d["proposal"] or {}).get("upstream_repo_for")
    ]
    # Idempotent per decision.
    engine.state.db.execute(
        "UPDATE decisions SET state='answered' WHERE id=?", (decision["id"],)
    )
    engine.state.db.commit()
    engine.process_decisions()
    assert (
        len(
            [
                w
                for w in engine.state.list_work()
                if w["payload"]["source"] == "framework_gap"
            ]
        )
        == 1
    )


def test_library_names_normalize_for_own_repositories(tmp_path):
    engine, _gh, _work = _local_setup(tmp_path)
    for name in ("core", "pluto-core", "Core", "@plutoframework/core"):
        assert engine._local_repository(name) == "core"
    assert engine._local_repository("pluto-rbac") == ""
    assert engine._local_repository("cli") == "t-plutoframework-cli"


# --- early consumption of green candidate fixes ----------------------------

HEAD = "a" * 40
GREEN = [{"name": "check", "status": "COMPLETED", "conclusion": "SUCCESS"}]


def candidate_pr(author="factory-bot", checks=GREEN, **values):
    return {
        "state": "OPEN",
        "isDraft": False,
        "author": {"login": author},
        "headRefOid": HEAD,
        "statusCheckRollup": checks,
        **values,
    }


def open_with_pr(gh, number=9):
    gh.remote[(UPSTREAM, 7)] = {
        "state": "OPEN",
        "closedByPullRequestsReferences": [
            {
                "number": number,
                "url": f"https://github.com/{UPSTREAM}/pull/{number}",
            }
        ],
    }


def parked(tmp_path, **kwargs):
    engine, gh, work = setup(tmp_path, **kwargs)
    choose_framework(engine)
    engine.flush_upstream()
    engine.attention(force=True)
    assert engine.state.get_work(work["id"])["control"] == "deferred"
    return engine, gh, work


def test_green_candidate_pr_resumes_on_provisional_pin(tmp_path):
    engine, gh, work = parked(tmp_path, candidate_authors=["Factory-Bot"])
    open_with_pr(gh)
    gh.prs[(UPSTREAM, 9)] = candidate_pr()
    engine.attention(force=True)
    resumed = engine.state.get_work(work["id"])
    assert resumed["control"] == "ready"
    assert engine.state.dependency_status(work["id"])["ready"]
    (guidance,) = engine.state.guidance(work["id"])
    assert f"PR {UPSTREAM}#9" in guidance["text"]
    assert f"@{HEAD[:12]}" in guidance["text"]
    assert "provisionally" in guidance["text"]
    # Polling again while still open does not repeat the resume.
    engine.attention(force=True)
    assert len(engine.state.guidance(work["id"])) == 1


def test_merge_after_candidate_asks_for_repin(tmp_path):
    engine, gh, work = parked(tmp_path, candidate_authors=["factory-bot"])
    open_with_pr(gh)
    gh.prs[(UPSTREAM, 9)] = candidate_pr()
    engine.attention(force=True)
    gh.remote[(UPSTREAM, 7)] = {
        "state": "CLOSED",
        "stateReason": "COMPLETED",
        "closedByPullRequestsReferences": [
            {"number": 9, "url": f"https://github.com/{UPSTREAM}/pull/9"}
        ],
    }
    engine.attention(force=True)
    texts = [g["text"] for g in engine.state.guidance(work["id"])]
    assert len(texts) == 2 and "Replace the provisional pin" in texts[-1]


def test_repin_for_finished_work_becomes_follow_up(tmp_path):
    engine, gh, work = parked(tmp_path, candidate_authors=["factory-bot"])
    open_with_pr(gh)
    gh.prs[(UPSTREAM, 9)] = candidate_pr()
    engine.attention(force=True)
    with engine.state.db:
        engine.state.db.execute(
            "UPDATE work SET phase='completed' WHERE id=?", (work["id"],)
        )
    engine._upstream_fixed(work["id"], UPSTREAM, 7, "PR x#9", repin=True)
    engine._upstream_fixed(work["id"], UPSTREAM, 7, "PR x#9", repin=True)
    follow = [
        w for w in engine.state.list_work() if w["title"].startswith("Re-pin")
    ]
    assert len(follow) == 1


def test_candidate_requires_allowlisted_author_and_green_checks(tmp_path):
    pending = [{"name": "check", "status": "IN_PROGRESS", "conclusion": ""}]
    failing = [
        {"name": "check", "status": "COMPLETED", "conclusion": "FAILURE"}
    ]
    for pr in (
        candidate_pr(author="stranger"),
        candidate_pr(checks=pending),
        candidate_pr(checks=failing),
        candidate_pr(checks=[]),
        candidate_pr(isDraft=True),
    ):
        engine, gh, work = parked(
            _dir(tmp_path, pr), candidate_authors=["factory-bot"]
        )
        open_with_pr(gh)
        gh.prs[(UPSTREAM, 9)] = pr
        engine.attention(force=True)
        assert engine.state.get_work(work["id"])["control"] == "deferred"
        assert not engine.state.guidance(work["id"])


def test_candidates_disabled_without_authors(tmp_path):
    engine, gh, work = parked(tmp_path)
    open_with_pr(gh)
    gh.prs[(UPSTREAM, 9)] = candidate_pr()
    engine.attention(force=True)
    assert engine.state.get_work(work["id"])["control"] == "deferred"
    assert not any(c[:3] == ["gh", "pr", "view"] for c in gh.calls)


def _dir(tmp_path, pr):
    path = tmp_path / str(id(pr))
    path.mkdir()
    return path


def test_hex_looking_words_are_not_private_shas(tmp_path):
    from pluto_factory.upstream import scrub

    engine, gh, _ = setup(tmp_path)
    real = commit_in(tmp_path / "checkout")
    text = "Use ed25519 keys; deadbeef and abcdef1 are just words."
    hits = scrub(engine.state, gh, engine.config, UPSTREAM, [text])
    assert not [h for h in hits if "commit SHA" in h]
    private = scrub(
        engine.state, gh, engine.config, UPSTREAM, [f"see {real[:10]}"]
    )
    assert f"commit SHA: {real[:10]}" in private
    # A real private commit also resolves in full form and is flagged.
    full = scrub(engine.state, gh, engine.config, UPSTREAM, [real])
    assert f"commit SHA: {real}" in full
