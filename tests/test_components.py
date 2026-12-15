"""Unit tests for tools, grounding, and resilience primitives."""

import threading
import time

import pytest
from pydantic import ValidationError

from warroom import scenarios
from warroom.agents import grounding_check
from warroom.chaos import TransientUpstreamError, WorkerCrash, _fabricate, parse_specs
from warroom.llm import LLMRefusal, OfflineReasoner
from warroom.resilience import AgentTimeout, CircuitBreaker, call_with_timeout, classify
from warroom.schemas import Task, WorkerReport
from warroom.tools import TOOLS, DataSourceUnavailable


@pytest.mark.parametrize("key", list(scenarios.SCENARIOS))
def test_every_tool_cites_only_real_evidence(key):
    sc = scenarios.load(key)
    idx = sc.evidence_index()
    for name, tool in TOOLS.items():
        for c in tool(sc)["candidates"]:
            assert c["evidence_ids"], (name, c)
            assert all(e in idx for e in c["evidence_ids"]), (name, c)


@pytest.mark.parametrize("key", list(scenarios.SCENARIOS))
def test_true_mechanism_is_detected_by_multiple_specialists(key):
    sc = scenarios.load(key)
    hits = [n for n, tool in TOOLS.items() if any(c["key"] == sc.truth.mechanism for c in tool(sc)["candidates"])]
    assert len(hits) >= 2, hits


def test_scenarios_are_deterministic():
    a, b = scenarios.load("checkout-db-pool"), scenarios.load("checkout-db-pool")
    assert a.logs == b.logs and a.metrics == b.metrics and a.traces == b.traces


def _report(analysis, specialist="metrics"):
    return WorkerReport(task_id="T", specialist=specialist, **analysis.model_dump())


def test_grounding_rejects_fabrication():
    idx = scenarios.load("checkout-db-pool").evidence_index()
    score, issues = grounding_check(_report(_fabricate("metrics")), idx)
    assert score == 0.0
    assert any("non-existent" in i for i in issues)
    assert any("auth-service" in i for i in issues)


def test_grounding_accepts_real_analysis():
    sc = scenarios.load("checkout-db-pool")
    task = Task(id="T", specialist="metrics", objective="x", priority=1)
    analysis = OfflineReasoner().analyze(task, sc.incident, TOOLS["metrics"](sc))
    score, issues = grounding_check(_report(analysis), sc.evidence_index())
    assert score == 1.0 and not issues


def test_error_taxonomy():
    try:
        Task.model_validate_json("{bad")
    except ValidationError as exc:
        assert classify(exc).label == "invalid_output" and classify(exc).retryable
    assert classify(AgentTimeout()).retryable
    assert classify(TransientUpstreamError()).retryable
    assert classify(WorkerCrash()).retryable
    assert not classify(DataSourceUnavailable()).retryable
    assert not classify(LLMRefusal()).retryable


def test_circuit_breaker_lifecycle():
    b = CircuitBreaker("x", threshold=2, cooldown_s=0.05)
    assert b.state == "closed"
    assert not b.record_failure()
    assert b.record_failure()          # trips
    assert b.state == "open" and not b.allow()
    time.sleep(0.06)
    assert b.state == "half_open" and b.allow()
    assert b.record_failure()          # failed probe re-opens
    assert b.state == "open"
    time.sleep(0.06)
    b.record_success()                 # successful probe closes
    assert b.state == "closed" and b.failures == 0


def test_call_with_timeout_cancels():
    seen = threading.Event()

    def slow(cancel):
        cancel.wait(5)
        seen.set()
        return 1

    t0 = time.monotonic()
    with pytest.raises(AgentTimeout):
        call_with_timeout(slow, 0.05)
    assert time.monotonic() - t0 < 1
    assert seen.wait(1)  # the worker was told to stop and did


def test_chaos_spec_validation():
    assert parse_specs(["logs=crash", "judge=timeout"]) == {"logs": "crash", "judge": "timeout"}
    with pytest.raises(ValueError):
        parse_specs(["logs=explode"])
    with pytest.raises(ValueError):
        parse_specs(["judge=hallucinate"])
    with pytest.raises(ValueError):
        parse_specs(["nobody=crash"])
