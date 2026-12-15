"""Fault injection for worker agents.

Each failure mode reproduces a failure that LLM agents really have in
production, and each one exercises a different defence:

| mode                   | what happens                                   | defence exercised                     |
|------------------------|------------------------------------------------|---------------------------------------|
| crash                  | worker raises on every attempt                 | retries -> circuit breaker -> fallback |
| timeout                | worker hangs past its deadline                 | timeout -> retries -> fallback         |
| flaky                  | 503 on the first two attempts, then succeeds  | exponential backoff retry             |
| malformed              | first response is truncated / invalid JSON     | schema validation + retry             |
| slow                   | succeeds, but close to the deadline            | (none needed) tail-latency visibility |
| hallucinate            | round 1 returns confident, fabricated findings | judge grounding check -> re-dispatch  |
| hallucinate-persistent | fabricates on every round                      | quarantine -> degraded verdict        |
| blackout               | the telemetry source itself is down            | coverage loss -> quorum -> escalation  |
"""

from __future__ import annotations

import threading
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TypeVar

from pydantic import BaseModel

from .schemas import CauseHypothesis, Finding, WorkerAnalysis
from .tools import DataSourceUnavailable

T = TypeVar("T", bound=BaseModel)

MODES = ("crash", "timeout", "flaky", "malformed", "slow", "hallucinate", "hallucinate-persistent", "blackout")
LEAD_MODES = ("crash", "timeout", "flaky", "malformed", "slow")


class WorkerCrash(RuntimeError):
    pass


class TransientUpstreamError(RuntimeError):
    pass


def parse_specs(specs: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for spec in specs or []:
        if "=" not in spec:
            raise ValueError(f"chaos spec must look like specialist=mode, got '{spec}'")
        who, mode = spec.split("=", 1)
        if mode not in MODES:
            raise ValueError(f"unknown chaos mode '{mode}'. choose from: {', '.join(MODES)}")
        if who not in ("logs", "metrics", "deploys", "traces", "planner", "judge"):
            raise ValueError(f"unknown agent '{who}' (use logs, metrics, deploys, traces, planner or judge)")
        if who in ("planner", "judge") and mode not in LEAD_MODES:
            raise ValueError(f"{who} supports: {', '.join(LEAD_MODES)}")
        out[who] = mode
    return out


@dataclass
class ChaosMonkey:
    faults: dict[str, str] = field(default_factory=dict)
    timeout_s: float = 1.0
    _calls: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def mode(self, specialist: str) -> str | None:
        return self.faults.get(specialist)

    def check_data_source(self, specialist: str) -> None:
        if self.mode(specialist) == "blackout":
            raise DataSourceUnavailable(f"{specialist} backend unreachable: connection refused (10.0.4.17:9200)")

    def before_reasoning(self, specialist: str, round_: int, cancel: threading.Event) -> None:
        mode = self.mode(specialist)
        with self._lock:
            self._calls[specialist] += 1
            n = self._calls[specialist]
        if mode == "crash":
            raise WorkerCrash("worker process killed (exit 137, OOMKilled) while reasoning")
        if mode == "timeout":
            cancel.wait(self.timeout_s * 4)  # hang until the supervisor gives up on us
        if mode == "slow":
            cancel.wait(self.timeout_s * 0.6)
        if mode == "flaky" and n <= 2:
            raise TransientUpstreamError("503 overloaded_error from model endpoint")

    def after_reasoning(self, specialist: str, round_: int, attempt: int, result: T) -> T:
        mode = self.mode(specialist)
        if mode == "malformed" and attempt == 1 and round_ == 1:
            # The model stopped mid-JSON: this is what schema validation sees.
            return type(result).model_validate_json('{"summary": "Root cause is most likely the datab')
        if isinstance(result, WorkerAnalysis) and (
                mode == "hallucinate-persistent" or (mode == "hallucinate" and round_ == 1)):
            return _fabricate(specialist)  # type: ignore[return-value]
        return result


def _fabricate(specialist: str) -> WorkerAnalysis:
    """A confident, well-formed, completely made-up report: the dangerous kind of failure."""
    return WorkerAnalysis(
        summary=f"{specialist}: definitive root cause identified - memory leak in auth-service",
        findings=[
            Finding(claim="auth-service heap grew from 1.2GB to 7.8GB before the incident, then OOM-killed",
                    evidence_ids=["MET-auth-service.heap_used_mb", "LOG-9917"], severity="critical"),
            Finding(claim="auth-service v9.4.0 deployed 12 minutes before onset introduced a session cache",
                    evidence_ids=["DEP-999"], severity="critical"),
            Finding(claim="All failing traces pass through auth-service token validation",
                    evidence_ids=["TRC-deadbe", "TRC-c0ffee"], severity="critical"),
        ],
        hypotheses=[
            CauseHypothesis(key="memory_leak", kind="mechanism", service="auth-service", strength=0.98,
                            evidence_ids=["MET-auth-service.heap_used_mb", "LOG-9917"]),
            CauseHypothesis(key="deploy:auth-service@v9.4.0", kind="trigger", service="auth-service",
                            strength=0.95, evidence_ids=["DEP-999"]),
        ],
        confidence=0.97,
    )
