"""Autopilot: the recommendation applies itself unless it must not."""

import time

from test_advisor import advice, make_work_with_issue
from test_attention import build
from test_triage import SPEC, advice_block, poll, setup

from pluto_factory.attention import apply_due_autos, list_decisions
from pluto_factory.models import AutonomyPolicy

PILOT = AutonomyPolicy(mode="autopilot", grace_seconds=0)


def later():
    return time.time() + 10


def advised(tmp_path, reply, autonomy=PILOT):
    engine, _ = build(tmp_path, autonomy=autonomy)
    work = make_work_with_issue(engine)
    engine.advisor.runner = lambda p, q: reply
    engine._defer(engine.state.get_work(work["id"]), "blocked")
    engine.advise_pending()
    return engine, work


def states(engine):
    return [d["state"] for d in list_decisions(engine.state)]


def test_owner_category_low_confidence_advice_applies_itself(tmp_path):
    engine, work = advised(tmp_path, advice(category="acceptance_scope"))
    assert states(engine) == ["auto_pending"]
    apply_due_autos(engine.state, later())
    engine.process_decisions()
    assert states(engine) == ["applied"]
    assert engine.state.get_work(work["id"])["control"] == "ready"


def test_always_ask_categories_still_ask(tmp_path):
    engine, _ = advised(tmp_path, advice(category="credentials_spend"))
    assert states(engine) == ["open"]


def test_auto_obvious_mode_is_unchanged(tmp_path):
    engine, _ = advised(
        tmp_path, advice(category="acceptance_scope"), AutonomyPolicy()
    )
    assert states(engine) == ["open"]


def test_fallback_advice_retries_itself(tmp_path):
    engine, _ = advised(tmp_path, "not json")
    (decision,) = list_decisions(engine.state)
    assert decision["state"] == "auto_pending"
    assert decision["auto"]["answer"] == "Retry as planned"


def test_limit_hands_a_looping_item_back_to_the_owner(tmp_path):
    engine, work = advised(
        tmp_path,
        advice(),
        AutonomyPolicy(mode="autopilot", grace_seconds=0, autopilot_limit=2),
    )
    for _ in range(2):
        apply_due_autos(engine.state, later())
        engine.process_decisions()
        engine._defer(engine.state.get_work(work["id"]), "blocked again")
        engine.advise_pending()
    assert states(engine).count("open") == 1


def test_trusted_triage_question_applies_itself(tmp_path):
    replies = [{"outcome": "NEEDS_HUMAN", "advice": advice_block()}, SPEC]
    engine, gh, seen = setup(tmp_path, lambda: replies.pop(0))
    engine.config = engine.config.model_copy(update={"autonomy": PILOT})
    engine.triage.config = engine.config
    gh.add(author="owner-acct")
    poll(engine)
    (decision,) = list_decisions(engine.state)
    assert decision["state"] == "auto_pending"
    apply_due_autos(engine.state, later())
    engine.process_decisions()
    poll(engine)
    assert "Narrow scope" in seen[1][1]["human_guidance"]
    assert gh.labels[1] == ["factory:ready"]


def test_untrusted_triage_never_applies_itself(tmp_path):
    replies = [{"outcome": "NEEDS_HUMAN", "advice": advice_block()}]
    engine, gh, _ = setup(tmp_path, lambda: replies.pop(0))
    engine.config = engine.config.model_copy(update={"autonomy": PILOT})
    engine.triage.config = engine.config
    gh.add(author="stranger")
    gh.permissions["stranger"] = "read"
    poll(engine)
    assert states(engine) == ["open"]


def test_untrusted_capped_accept_never_applies_itself(tmp_path):
    engine, gh, _ = setup(tmp_path, SPEC)
    engine.config = engine.config.model_copy(update={"autonomy": PILOT})
    engine.triage.config = engine.config
    gh.add(author="stranger")
    gh.permissions["stranger"] = "read"
    poll(engine)
    assert states(engine) == ["open"]
    assert not gh.labels


def test_declined_autopilot_records_why(tmp_path):
    engine, _ = advised(tmp_path, advice(category="credentials_spend"))
    (event,) = [
        e
        for e in engine.state.inspect()["events"]
        if e["kind"] == "decision.auto_declined"
    ]
    assert "always asks" in event["data"]["reason"]
    assert event["data"]["category"] == "credentials_spend"


def test_resume_after_fix_applies_when_nothing_is_pending(tmp_path):
    engine, _ = advised(tmp_path, advice(category="resume_after_fix"))
    assert states(engine) == ["auto_pending"]


def test_resume_after_fix_waits_for_an_open_upstream_issue(tmp_path):
    engine, _ = build(tmp_path, autonomy=PILOT)
    work = make_work_with_issue(engine)
    with engine.state.db:
        engine.state.db.execute(
            "UPDATE work SET payload=json_set(payload,'$.depends_on_sources',"
            "json(?)) WHERE id=?",
            ('["github:o/r:9"]', work["id"]),
        )
    engine.advisor.runner = lambda p, q: advice(category="resume_after_fix")
    engine._defer(engine.state.get_work(work["id"]), "blocked")
    engine.advise_pending()
    assert states(engine) == ["open"]
