from datetime import datetime, timedelta, timezone

import pytest

from agent.contracts import CallEvent, IdentityType, Policy, PolicyStatus, Verdict
from agent.graph import IntentGraphStore
from agent.identity import IdentityRegistry
from agent.orchestrator import ZerraEngine
from agent.sequential.scorer_service import reset_for_tests
from agent.trust import TrustScoreStore


def _engine() -> ZerraEngine:
    reset_for_tests()
    return ZerraEngine(IdentityRegistry(), IntentGraphStore(), TrustScoreStore())


def _event(call_id: str, identity_id: str, endpoint: str, object_id: str | None = None, **updates) -> CallEvent:
    values = dict(id=call_id, identity_id=identity_id, identity_type=IdentityType.HUMAN,
                  timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc), endpoint=endpoint, method="GET",
                  object_id=object_id)
    values.update(updates)
    return CallEvent(**values)


def test_normal_human_access_is_allowed() -> None:
    decision = _engine().evaluate(_event("h1", "human-alice", "/invoices/inv-a-001", "inv-a-001", tenant_id="tenant-a"))
    assert decision.verdict is Verdict.ALLOW and decision.risk_card is None


def test_cross_tenant_access_steps_up_or_blocks_with_card() -> None:
    decision = _engine().evaluate(_event("h2", "human-alice", "/invoices/inv-b-001", "inv-b-001", tenant_id="tenant-b"))
    assert decision.verdict in {Verdict.STEP_UP, Verdict.BLOCK}
    assert decision.risk_card is not None


def test_agent_scope_violation_blocks() -> None:
    decision = _engine().evaluate(_event("s1", "finance-agent", "/admin/users"))
    assert decision.verdict is Verdict.BLOCK
    assert decision.risk_card.owasp_tag.startswith("OWASP API5")


def test_revoked_and_unknown_identities_block() -> None:
    engine = _engine()
    engine.registry.revoke("attacker-agent")
    assert engine.evaluate(_event("r1", "attacker-agent", "/invoices/inv-a-001")).verdict is Verdict.BLOCK
    assert engine.evaluate(_event("u1", "unknown", "/invoices/inv-a-001")).verdict is Verdict.BLOCK


def test_end_to_end_enumeration_is_eventually_non_allow_with_card() -> None:
    engine = _engine()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    normal = engine.evaluate(_event("n1", "human-alice", "/profile", timestamp=start))
    assert normal.verdict is Verdict.ALLOW
    result = None
    for index, offset in enumerate((0, 4, 7, 9, 10), start=1):
        result = engine.evaluate(_event(f"a{index}", "attacker-agent", f"/invoices/inv-a-{index:03d}",
                    f"inv-a-{index:03d}", timestamp=start + timedelta(seconds=offset), tenant_id="tenant-a",
                    sensitive_fields_touched=["ssn"] if index == 5 else []))
    assert result.verdict in {Verdict.STEP_UP, Verdict.BLOCK}
    assert result.risk_card is not None


def _read_ten_records(engine: ZerraEngine, gap: timedelta) -> list[Verdict]:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [engine.evaluate(_event(f"w{index}", "human-alice", f"/invoices/inv-a-{index:03d}", f"inv-a-{index:03d}",
                                   timestamp=start + gap * index, tenant_id="tenant-a")).verdict for index in range(10)]


def _rate_policy(policy_id: str = "novel-object-rate", **parameters) -> Policy:
    return Policy(id=policy_id, name="Rate", description="", rule_type="novel_object_rate", version=1,
                  status=PolicyStatus.ACTIVE, parameters={"max_distinct_novel_objects": 5, **parameters})


def test_ten_records_in_a_few_seconds_are_stopped() -> None:
    assert _read_ten_records(_engine(), timedelta(milliseconds=500))[-1] is Verdict.BLOCK


def test_ten_records_over_ten_weeks_are_allowed() -> None:
    assert set(_read_ten_records(_engine(), timedelta(weeks=1))) == {Verdict.ALLOW}


def test_window_seconds_of_the_built_in_policy_sets_the_window() -> None:
    # The gaps are longer than the sequence scorer remembers, so only the window decides.
    gap = timedelta(hours=1)
    assert set(_read_ten_records(_engine(), gap)) == {Verdict.ALLOW}
    engine = _engine()
    engine.policy_engine.add_policy(_rate_policy(window_seconds=86400))
    assert _read_ten_records(engine, gap)[-1] is Verdict.BLOCK


def test_each_rate_policy_counts_in_its_own_window() -> None:
    engine = _engine()
    engine.policy_engine.add_policy(_rate_policy("per-day", window_seconds=86400, action="step_up"))
    decision = None
    for index in range(7):
        decision = engine.evaluate(_event(f"d{index}", "human-alice", "/invoices", f"inv-{index}", tenant_id="tenant-a",
                                          timestamp=datetime(2026, 1, 1, index, tzinfo=timezone.utc)))
    assert decision.policy_ids_applied == ["per-day"]
    assert decision.verdict is Verdict.STEP_UP and decision.graph_risk_score == 0


@pytest.mark.parametrize("window", [None, "soon", 0, -5, float("nan"), float("inf"), [60]])
def test_an_unusable_window_falls_back_to_the_default(window) -> None:
    for gap, expected in ((timedelta(seconds=1), Verdict.BLOCK), (timedelta(hours=1), Verdict.ALLOW)):
        engine = _engine()
        engine.policy_engine.add_policy(_rate_policy(window_seconds=window))
        assert _read_ten_records(engine, gap)[-1] is expected
