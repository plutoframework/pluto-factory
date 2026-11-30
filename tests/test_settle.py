"""Owner stand-down and manual settle end an item instead of re-running it."""

from test_attention import build

from pluto_factory import attention
from pluto_factory.advisor import STOP_LABEL
from pluto_factory.attention import answer_decision, list_decisions
from pluto_factory.cli import main
from pluto_factory.models import Submission


def item(engine, **values):
    return engine.state.submit(
        Submission(
            title="w",
            instruction="i",
            acceptance=["a"],
            repositories=["core"],
            **values,
        )
    )


def parked(engine, options):
    work = item(engine)
    engine._defer(engine.state.get_work(work["id"]), "blocked")
    decision = attention.add_decision(
        engine.state,
        work_id=work["id"],
        kind="free_text",
        question="q",
        options=options,
    )
    return work, decision


def settled(engine, work_id):
    work = engine.state.get_work(work_id)
    return work["phase"] == "completed" and work["control"] == "settled"


def test_stop_option_settles_instead_of_resuming(tmp_path):
    engine, _ = build(tmp_path)
    work, decision = parked(
        engine,
        [{"label": "Retry as planned"}, {"label": STOP_LABEL}],
    )
    answer_decision(engine.state, decision["id"], STOP_LABEL)
    engine.process_decisions()
    assert settled(engine, work["id"])
    assert (
        "Owner stood down"
        in (engine.state.get_work(work["id"])["data"]["already_satisfied"])
    )
    assert attention.get_decision(engine.state, decision["id"])["state"] == (
        "applied"
    )


def test_owner_chosen_completing_option_settles_without_no_changes(tmp_path):
    engine, _ = build(tmp_path)
    work, decision = parked(
        engine,
        [{"label": "Mark as already satisfied", "completes": True}],
    )
    answer_decision(engine.state, decision["id"], "Mark as already satisfied")
    engine.process_decisions()
    assert settled(engine, work["id"])


def test_settle_withdraws_decisions_and_releases_dependents(tmp_path):
    engine, _ = build(tmp_path)
    work, decision = parked(engine, [{"label": "Retry as planned"}])
    follow = item(engine, depends_on=[work["id"]])
    assert not engine.state.dependency_status(follow["id"])["ready"]
    result = engine.settle(work["id"], "handled by hand")
    assert result["changed"] and settled(engine, work["id"])
    assert attention.get_decision(engine.state, decision["id"])["state"] == (
        "withdrawn"
    )
    assert not list_decisions(engine.state, {"open"})
    assert engine.state.dependency_status(follow["id"])["ready"]
    # Idempotent: a second settle is a no-op.
    assert not engine.settle(work["id"])["changed"]


def test_settle_cli(tmp_path, capsys):
    engine, _ = build(tmp_path)
    work = item(engine)
    home = str(engine.home)
    assert main(["--json", "settle", "--home", home, "--work", work["id"]]) == 0
    assert settled(engine, work["id"])
    assert '"settled": true' in capsys.readouterr().out


def test_settle_ends_a_paused_item_mid_review(tmp_path):
    engine, _ = build(tmp_path)
    work = item(engine)
    with engine.state.db:
        engine.state.db.execute(
            "UPDATE work SET phase='reviewing' WHERE id=?", (work["id"],)
        )
    engine.pause(work["id"])
    assert engine.settle(work["id"], "superseded")["changed"]
    assert settled(engine, work["id"])


def test_settle_works_while_the_factory_is_paused(tmp_path):
    engine, _ = build(tmp_path)
    work = item(engine)
    engine.pause()
    assert engine.settle(work["id"])["changed"]
    assert settled(engine, work["id"])


def test_settle_completes_an_item_with_untracked_pull_requests(tmp_path):
    import json

    engine, _ = build(tmp_path)
    work = item(engine)
    data = {"pull_requests": [{"url": "https://github.com/o/r/pull/85"}]}
    with engine.state.db:
        engine.state.db.execute(
            "UPDATE work SET phase='awaiting_merge',data=? WHERE id=?",
            (json.dumps(data), work["id"]),
        )
    engine.pause(work["id"])
    assert engine.settle(work["id"], "merged by hand")["changed"]
    assert settled(engine, work["id"])


def test_advisor_flagged_completes_on_a_real_option_does_not_settle(tmp_path):
    engine, _ = build(tmp_path)
    work, decision = parked(
        engine,
        [{"label": "Grant one scoped revision", "completes": True}],
    )
    answer_decision(engine.state, decision["id"], "Grant one scoped revision")
    engine.process_decisions()
    assert not settled(engine, work["id"])


def test_answer_on_exhausted_budget_grants_a_real_revision(tmp_path):
    engine, _ = build(tmp_path, max_revisions=1)
    work = item(engine)
    with engine.state.db:
        engine.state.db.execute(
            "UPDATE work SET phase='reviewing',revisions=1 WHERE id=?",
            (work["id"],),
        )
    engine._revise(engine.state.get_work(work["id"]), "script broken")
    (decision,) = list_decisions(engine.state, {"open"})
    answer_decision(engine.state, decision["id"], "Retry as planned")
    engine.process_decisions()
    after = engine.state.get_work(work["id"])
    assert after["phase"] == "implementing"  # not re-reviewing
    assert after["control"] == "ready"
    assert "script broken" in after["data"]["revision_reason"]
    assert "Retry as planned" in after["data"]["revision_reason"]
