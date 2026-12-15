"""Typed contracts between agents.

Every message that crosses an agent boundary is a validated Pydantic model. A
worker that returns something that does not parse has *failed*, and the
resilience layer treats it exactly like a crash or a timeout.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Specialist = Literal["logs", "metrics", "deploys", "traces"]
HypothesisKind = Literal["mechanism", "trigger"]
OutcomeStatus = Literal["ok", "degraded", "failed"]
Decision = Literal["accept", "retry", "degrade", "escalate"]


# --------------------------------------------------------------------------- incident


class Incident(BaseModel):
    id: str
    title: str
    alert: str
    severity: Literal["SEV1", "SEV2", "SEV3"]
    started_at: str = Field(description="ISO timestamp the alert fired")
    affected_services: list[str]
    customer_impact: str


# --------------------------------------------------------------------------- planner


class Task(BaseModel):
    id: str = Field(description="Short unique id, e.g. 'T1-logs'")
    specialist: Specialist
    objective: str = Field(description="What this specialist must find out")
    focus_services: list[str] = Field(default_factory=list)
    priority: int = Field(ge=1, le=3, description="1 = most important")


class Plan(BaseModel):
    hypotheses: list[str] = Field(description="Initial hypotheses worth testing")
    tasks: list[Task] = Field(min_length=1)
    rationale: str


# --------------------------------------------------------------------------- workers


class Finding(BaseModel):
    claim: str
    evidence_ids: list[str] = Field(description="IDs from the evidence store that support the claim")
    severity: Literal["info", "warning", "critical"]


class CauseHypothesis(BaseModel):
    key: str = Field(description="Mechanism key from the catalog, or a trigger key from the candidates")
    kind: HypothesisKind
    service: str
    strength: float = Field(ge=0.0, le=1.0)
    evidence_ids: list[str]


class WorkerAnalysis(BaseModel):
    """What the LLM (or the offline reasoner) returns for one task."""

    summary: str
    findings: list[Finding]
    hypotheses: list[CauseHypothesis]
    confidence: float = Field(ge=0.0, le=1.0)


class WorkerReport(WorkerAnalysis):
    task_id: str
    specialist: Specialist


class AgentOutcome(BaseModel):
    task_id: str
    specialist: Specialist
    round: int
    status: OutcomeStatus
    report: WorkerReport | None = None
    attempts: int = 0
    errors: list[str] = Field(default_factory=list)
    latency_ms: int = 0
    fallback_used: bool = False
    breaker_state: str = "closed"
    retryable: bool = True


# --------------------------------------------------------------------------- judge


class AgentReview(BaseModel):
    task_id: str
    specialist: Specialist
    status: OutcomeStatus
    accepted: bool
    grounding_score: float
    issues: list[str] = Field(default_factory=list)


class JudgeAssessment(BaseModel):
    """What the LLM judge (or the offline judge) proposes. Policy code decides."""

    mechanism_key: str
    trigger_key: str = Field(description="A trigger key, or 'unknown'")
    root_cause: str = Field(description="One or two sentence root-cause statement")
    contributing_factors: list[str]
    red_herrings: list[str] = Field(default_factory=list)
    remediation: list[str]
    reasoning: str
    raw_confidence: float = Field(ge=0.0, le=1.0)


class ConfidenceBreakdown(BaseModel):
    raw: float
    coverage: float
    agreement: float
    degradation_penalty: float
    final: float


class Verdict(BaseModel):
    decision: Decision
    assessment: JudgeAssessment | None = None
    confidence: ConfidenceBreakdown | None = None
    reviews: list[AgentReview]
    missing_coverage: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class Event(BaseModel):
    t_ms: int
    actor: str
    kind: Literal["info", "success", "warning", "error", "decision"]
    message: str
