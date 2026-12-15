"""End-to-end behaviour of the graph, healthy and under every fault mode."""

import pytest
from conftest import outcome

from warroom import graph, scenarios
from warroom.report import execution_mermaid, postmortem_markdown, trace_json


@pytest.mark.parametrize("key", list(scenarios.SCENARIOS))
def test_healthy_run_finds_ground_truth(run, key):
    state, _ = run(key)
    v, truth = state["verdict"], scenarios.load(key).truth
    assert v.decision == "accept"
    assert v.assessment.mechanism_key == truth.mechanism
    assert v.assessment.trigger_key == truth.trigger
    assert v.confidence.final >= 0.7
    assert state["round"] == 1
    assert all(o.status == "ok" for o in state["outcomes"].values())


@pytest.mark.parametrize("key", list(scenarios.SCENARIOS))
def test_red_herrings_are_ruled_out(run, key):
    state, _ = run(key)
    truth = scenarios.load(key).truth
    for herring in truth.red_herrings:
        if herring.startswith("deploy:"):
            assert herring in state["verdict"].assessment.red_herrings


def test_crash_trips_breaker_and_falls_back(run):
    state, ctx = run("checkout-db-pool", "traces=crash")
    o = outcome(state, "traces")
    assert o.status == "degraded" and o.fallback_used
    assert o.attempts == 3  # 4th attempt short-circuited by the open breaker
    assert ctx.breakers["traces"].state == "open"
    v = state["verdict"]
    assert v.decision == "degrade"  # right answer, but honest about the degraded input
    assert v.assessment.mechanism_key == "db_pool_exhaustion"
    assert v.confidence.degradation_penalty < 1


def test_timeout_is_enforced(run):
    state, _ = run("catalog-cache-stampede", "logs=timeout")
    o = outcome(state, "logs")
    assert o.status == "degraded"
    assert all("timeout" in e for e in o.errors)
    assert state["verdict"].assessment.mechanism_key == "cache_stampede"


def test_flaky_upstream_recovers_with_backoff(run):
    state, _ = run("payments-tls-expiry", "deploys=flaky")
    o = outcome(state, "deploys")
    assert o.status == "ok" and o.attempts == 3 and len(o.errors) == 2
    assert state["verdict"].decision == "accept"


def test_malformed_output_is_rejected_by_schema_and_retried(run):
    state, _ = run("checkout-db-pool", "metrics=malformed")
    o = outcome(state, "metrics")
    assert o.status == "ok" and o.attempts == 2
    assert "invalid_output" in o.errors[0]


def test_transient_hallucination_is_caught_and_redispatched(run):
    state, _ = run("checkout-db-pool", "metrics=hallucinate")
    assert state["round"] == 2
    first = next(o for o in state["history"] if o.specialist == "metrics" and o.round == 1)
    assert first.report.hypotheses[0].key == "memory_leak"  # the fabricated claim
    v = state["verdict"]
    assert v.decision == "accept"
    assert v.assessment.mechanism_key == "db_pool_exhaustion"


def test_persistent_hallucination_is_quarantined(run):
    state, _ = run("payments-tls-expiry", "logs=hallucinate-persistent")
    v = state["verdict"]
    logs_review = next(r for r in v.reviews if r.specialist == "logs")
    assert not logs_review.accepted and logs_review.grounding_score == 0
    assert "logs" in v.missing_coverage
    assert v.decision == "degrade"
    assert v.assessment.mechanism_key == "tls_cert_expired"
    assert "memory_leak" not in v.assessment.root_cause


def test_blackout_cannot_fall_back(run):
    state, _ = run("checkout-db-pool", "deploys=blackout")
    o = outcome(state, "deploys")
    assert o.status == "failed" and not o.retryable
    v = state["verdict"]
    assert v.assessment.mechanism_key == "db_pool_exhaustion"
    assert v.assessment.trigger_key == "unknown"  # nobody can vouch for a trigger without change data
    assert v.decision == "degrade"


def test_quorum_loss_escalates_to_human(run):
    state, _ = run("checkout-db-pool", "logs=blackout", "metrics=blackout", "traces=blackout")
    v = state["verdict"]
    assert v.decision == "escalate"
    assert any("quorum" in n for n in v.notes)


def test_cascading_failure_still_meets_quorum(run):
    state, _ = run("payments-tls-expiry", "logs=blackout", "metrics=blackout", "traces=crash")
    v = state["verdict"]
    assert v.decision == "degrade"
    assert v.assessment.mechanism_key == "tls_cert_expired"
    assert v.confidence.final < 0.7


def test_judge_failure_uses_deterministic_vote(run):
    state, _ = run("payments-tls-expiry", "judge=crash")
    v = state["verdict"]
    assert "judge" in state["lead_fallbacks"]
    assert v.assessment.mechanism_key == "tls_cert_expired"
    assert v.decision == "degrade"


def test_planner_failure_uses_runbook_plan(run):
    state, _ = run("checkout-db-pool", "planner=crash")
    assert "planner" in state["lead_fallbacks"]
    assert len(state["plan"].tasks) == 4
    assert state["verdict"].assessment.mechanism_key == "db_pool_exhaustion"


def test_naive_pipeline_ships_confident_wrong_answer(run):
    """The ablation that motivates the whole design."""
    naive, _ = run("checkout-db-pool", "logs=hallucinate-persistent", "traces=hallucinate-persistent", naive=True)
    assert naive["verdict"].decision == "accept"
    assert naive["verdict"].assessment.mechanism_key == "memory_leak"
    assert naive["verdict"].confidence.final > 0.6

    resilient, _ = run("checkout-db-pool", "logs=hallucinate-persistent", "traces=hallucinate-persistent")
    assert resilient["verdict"].assessment.mechanism_key == "db_pool_exhaustion"
    assert resilient["verdict"].decision != "accept"


def test_reports_render(run):
    state, ctx = run("checkout-db-pool", "metrics=hallucinate", "traces=crash")
    md = postmortem_markdown(state, ctx, {"metrics": "hallucinate", "traces": "crash"})
    assert "```mermaid" in md and "Agent health" in md and "Failure log" in md
    assert ":::rejected" in execution_mermaid(state)
    assert '"verdict"' in trace_json(state, {})


def test_static_graph_topology():
    m = graph.mermaid()
    for node in ("planner", "worker", "aggregate", "judge"):
        assert node in m
