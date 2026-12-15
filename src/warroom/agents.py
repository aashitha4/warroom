"""LangGraph nodes: planner, specialist workers, aggregator, judge, reporter."""

from __future__ import annotations

import operator
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, TypedDict, TypeVar

from langgraph.graph import END
from langgraph.runtime import Runtime

from .chaos import ChaosMonkey
from .knowledge import CATALOG
from .llm import OfflineReasoner, Reasoner
from .resilience import CircuitBreaker, backoff_delay, call_with_timeout, classify
from .scenarios import SERVICES, Scenario
from .schemas import (
    AgentOutcome,
    AgentReview,
    ConfidenceBreakdown,
    Event,
    Incident,
    Plan,
    Task,
    Verdict,
    WorkerAnalysis,
    WorkerReport,
)
from .tools import TOOLS, DataSourceUnavailable

R = TypeVar("R")


# ============================================================================ settings & context


@dataclass
class Settings:
    max_attempts: int = 4            # per agent, per round
    timeout_s: float = 1.0           # per reasoning call
    backoff_base_s: float = 0.05
    breaker_threshold: int = 3
    breaker_cooldown_s: float = 30.0
    max_rounds: int = 2              # judge may re-dispatch rejected work once
    quorum: float = 0.5              # share of planned specialists that must produce usable reports
    accept_threshold: float = 0.70   # final confidence needed for a clean ACCEPT
    grounding_threshold: float = 0.8
    fallback_confidence_scale: float = 0.6
    # ablation switches (see `warroom eval`): turn the safety net off to compare
    grounding_check: bool = True
    enable_fallback: bool = True
    calibrate_confidence: bool = True

    @classmethod
    def naive(cls, **kw) -> Settings:
        """A typical first-draft multi-agent pipeline: one try, no fallback, trust every report."""
        return cls(max_attempts=1, max_rounds=1, quorum=0.0, grounding_check=False, enable_fallback=False,
                   calibrate_confidence=False, **kw)


@dataclass
class RunContext:
    scenario: Scenario
    reasoner: Reasoner
    settings: Settings = field(default_factory=Settings)
    chaos: ChaosMonkey = field(default_factory=ChaosMonkey)
    fallback: OfflineReasoner = field(default_factory=OfflineReasoner)
    breakers: dict[str, CircuitBreaker] = field(default_factory=dict)
    started: float = field(default_factory=time.monotonic)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        self.evidence = self.scenario.evidence_index()
        self.chaos.timeout_s = self.settings.timeout_s

    def breaker(self, actor: str) -> CircuitBreaker:
        with self._lock:
            if actor not in self.breakers:
                self.breakers[actor] = CircuitBreaker(actor, self.settings.breaker_threshold,
                                                      self.settings.breaker_cooldown_s)
            return self.breakers[actor]

    def event(self, actor: str, kind: str, message: str) -> Event:
        return Event(t_ms=int((time.monotonic() - self.started) * 1000), actor=actor, kind=kind, message=message)


# ============================================================================ state


def _merge(a: dict | None, b: dict | None) -> dict:
    return {**(a or {}), **(b or {})}


class PipelineState(TypedDict, total=False):
    incident: Incident
    plan: Plan
    round: int
    dispatch: list[dict]                                    # work for the next fan-out
    outcomes: Annotated[dict[str, AgentOutcome], _merge]    # latest outcome per task
    history: Annotated[list[AgentOutcome], operator.add]    # every outcome, every round
    reviews: dict[str, AgentReview]
    verdict: Verdict
    lead_fallbacks: Annotated[list[str], operator.add]      # planner/judge degraded paths taken
    events: Annotated[list[Event], operator.add]


class WorkerInput(TypedDict):
    incident: Incident
    task: Task
    round: int
    strict: bool


# ============================================================================ resilient call


@dataclass
class CallResult:
    value: Any = None
    attempts: int = 0
    errors: list[str] = field(default_factory=list)
    retryable: bool = True
    breaker_skipped: bool = False


def resilient_call(ctx: RunContext, actor: str, round_: int, fn: Callable[[threading.Event], R],
                   events: list[Event]) -> CallResult:
    """Retry ``fn`` with timeout, backoff and a per-agent circuit breaker."""
    s = ctx.settings
    breaker = ctx.breaker(actor)
    res = CallResult()
    for attempt in range(1, s.max_attempts + 1):
        if not breaker.allow():
            res.breaker_skipped = True
            events.append(ctx.event(actor, "warning", "circuit breaker OPEN - failing fast to fallback"))
            break
        res.attempts = attempt

        def run(cancel: threading.Event, _attempt=attempt):
            ctx.chaos.before_reasoning(actor, round_, cancel)
            if cancel.is_set():
                raise RuntimeError("cancelled")
            return ctx.chaos.after_reasoning(actor, round_, _attempt, fn(cancel))

        try:
            res.value = call_with_timeout(run, s.timeout_s)
            breaker.record_success()
            if attempt > 1:
                events.append(ctx.event(actor, "success", f"recovered on attempt {attempt}"))
            return res
        except Exception as exc:  # noqa: BLE001 - every failure is classified below
            ec = classify(exc)
            msg = f"{ec.label}: {str(exc).splitlines()[0][:110]}"
            res.errors.append(f"attempt {attempt} {msg}")
            tripped = breaker.record_failure()
            events.append(ctx.event(actor, "error", f"attempt {attempt}/{s.max_attempts} failed - {msg}"))
            if tripped:
                events.append(ctx.event(actor, "warning",
                                        f"circuit breaker tripped after {breaker.failures} consecutive failures"))
            if not ec.retryable:
                res.retryable = False
                break
            if attempt < s.max_attempts and breaker.allow():
                delay = backoff_delay(attempt, s.backoff_base_s)
                events.append(ctx.event(actor, "info", f"retrying in {delay * 1000:.0f} ms (exp. backoff + jitter)"))
                time.sleep(delay)
    return res


# ============================================================================ planner


def planner_node(state: PipelineState, runtime: Runtime[RunContext]) -> dict:
    ctx = runtime.context
    incident = state["incident"]
    events = [ctx.event("planner", "info", f"received {incident.id} [{incident.severity}] {incident.title}")]
    res = resilient_call(ctx, "planner", 1, lambda cancel: ctx.reasoner.plan(incident), events)
    fallbacks: list[str] = []
    plan: Plan | None = res.value
    if plan is None:
        plan = ctx.fallback.plan(incident)
        fallbacks.append("planner")
        events.append(ctx.event("planner", "warning", "planner unavailable - using the default runbook plan"))

    # policy: one task per specialist, known specialists only
    seen, tasks = set(), []
    for t in sorted(plan.tasks, key=lambda t: t.priority):
        if t.specialist in TOOLS and t.specialist not in seen:
            seen.add(t.specialist)
            tasks.append(t)
    plan = plan.model_copy(update={"tasks": tasks})
    events.append(ctx.event("planner", "success",
                            f"plan: {len(tasks)} parallel tasks -> {', '.join(t.specialist for t in tasks)}"))
    for h in plan.hypotheses:
        events.append(ctx.event("planner", "info", f"hypothesis: {h}"))
    return {"plan": plan, "round": 1, "dispatch": [{"task": t, "strict": False} for t in tasks],
            "events": events, "lead_fallbacks": fallbacks}


# ============================================================================ workers


def worker_node(inp: WorkerInput, runtime: Runtime[RunContext]) -> dict:
    ctx = runtime.context
    task, round_, incident = inp["task"], inp["round"], inp["incident"]
    actor = task.specialist
    t0 = time.monotonic()
    events = [ctx.event(actor, "info", f"round {round_}: started {task.id}" + (" (strict re-run)" if inp["strict"] else ""))]

    def outcome(status: str, analysis: WorkerAnalysis | None, **kw) -> dict:
        report = WorkerReport(task_id=task.id, specialist=actor, **analysis.model_dump()) if analysis else None
        o = AgentOutcome(task_id=task.id, specialist=actor, round=round_, status=status, report=report,
                         latency_ms=int((time.monotonic() - t0) * 1000), breaker_state=ctx.breaker(actor).state, **kw)
        return {"outcomes": {task.id: o}, "history": [o], "events": events}

    # 1) tools: pull and crunch telemetry
    try:
        ctx.chaos.check_data_source(actor)
        digest = TOOLS[actor](ctx.scenario, task.focus_services)
    except DataSourceUnavailable as exc:
        events.append(ctx.event(actor, "error", f"data source down - {exc}"))
        events.append(ctx.event(actor, "error", "no telemetry -> no fallback possible; reporting FAILED"))
        return outcome("failed", None, attempts=0, errors=[f"data_source_unavailable: {exc}"], retryable=False)

    # 2) reasoning, with retries / timeout / breaker
    res = resilient_call(ctx, actor, round_,
                         lambda cancel: ctx.reasoner.analyze(task, incident, digest, strict=inp["strict"]), events)
    if res.value is not None:
        a: WorkerAnalysis = res.value
        events.append(ctx.event(actor, "success", f"report ready: {len(a.findings)} findings, "
                                                  f"confidence {a.confidence:.2f}"))
        return outcome("ok", a, attempts=res.attempts, errors=res.errors)

    if not ctx.settings.enable_fallback:
        events.append(ctx.event(actor, "error", "reasoning failed and fallback disabled -> FAILED"))
        return outcome("failed", None, attempts=res.attempts, errors=res.errors, retryable=res.retryable)

    # 3) graceful degradation: heuristic analyst on the tool digest, no LLM
    a = ctx.fallback.analyze(task, incident, digest)
    a = a.model_copy(update={
        "summary": "[heuristic fallback] " + a.summary,
        "confidence": round(a.confidence * ctx.settings.fallback_confidence_scale, 2)})
    events.append(ctx.event(actor, "warning", f"primary reasoning exhausted -> heuristic fallback "
                                              f"(confidence scaled to {a.confidence:.2f})"))
    return outcome("degraded", a, attempts=res.attempts, errors=res.errors, fallback_used=True,
                   retryable=res.retryable)


def fan_out(state: PipelineState):
    from langgraph.types import Send

    return [Send("worker", {"incident": state["incident"], "task": d["task"], "round": state["round"],
                            "strict": d["strict"]}) for d in state["dispatch"]]


# ============================================================================ aggregate


def aggregate_node(state: PipelineState, runtime: Runtime[RunContext]) -> dict:
    ctx = runtime.context
    latest = state["outcomes"]
    counts = {s: sum(1 for o in latest.values() if o.status == s) for s in ("ok", "degraded", "failed")}
    return {"events": [ctx.event("aggregator", "info",
                                 f"fan-in round {state['round']}: {counts['ok']} ok, {counts['degraded']} degraded, "
                                 f"{counts['failed']} failed of {len(state['plan'].tasks)} planned")]}


# ============================================================================ judge


def grounding_check(report: WorkerReport, evidence: dict[str, dict]) -> tuple[float, list[str]]:
    cited = [e for f in report.findings for e in f.evidence_ids] + [e for h in report.hypotheses for e in h.evidence_ids]
    issues = []
    if not cited:
        return 0.0, ["no evidence cited"]
    missing = sorted({e for e in cited if e not in evidence})
    score = 1 - sum(1 for e in cited if e not in evidence) / len(cited)
    if missing:
        issues.append(f"cites {len(missing)} non-existent evidence IDs: {', '.join(missing[:4])}")
    unknown_svcs = sorted({h.service for h in report.hypotheses if h.service not in SERVICES})
    if unknown_svcs:
        issues.append(f"references services not in the topology: {', '.join(unknown_svcs)}")
        score = min(score, 0.5)
    bad_keys = sorted({h.key for h in report.hypotheses if h.kind == "mechanism" and h.key not in CATALOG})
    if bad_keys:
        issues.append(f"unknown mechanism keys: {', '.join(bad_keys)}")
    return round(score, 3), issues


def judge_node(state: PipelineState, runtime: Runtime[RunContext]) -> dict:
    ctx = runtime.context
    s = ctx.settings
    plan, round_, latest = state["plan"], state["round"], state["outcomes"]
    events: list[Event] = []

    # ---- 1. review every specialist's latest output
    reviews: dict[str, AgentReview] = {}
    for tid, o in latest.items():
        if o.status == "failed" or o.report is None:
            reviews[tid] = AgentReview(task_id=tid, specialist=o.specialist, status=o.status, accepted=False,
                                       grounding_score=0.0, issues=o.errors[-1:] or ["no report"])
            continue
        score, issues = grounding_check(o.report, ctx.evidence) if s.grounding_check else (1.0, [])
        ok = score >= s.grounding_threshold and not issues
        reviews[tid] = AgentReview(task_id=tid, specialist=o.specialist, status=o.status, accepted=ok,
                                   grounding_score=score, issues=issues)
        if ok and not s.grounding_check:
            events.append(ctx.event("judge", "warning", f"{o.specialist}: accepted WITHOUT verification (ablation)"))
        elif ok:
            events.append(ctx.event("judge", "success", f"{o.specialist}: grounded ({score:.0%} of citations verified)"))
        else:
            events.append(ctx.event("judge", "error",
                                    f"{o.specialist}: REJECTED, grounding {score:.0%} - {'; '.join(issues)}"))

    # ---- 2. re-dispatch rejected work if it can help and we have budget
    if round_ < s.max_rounds:
        redo = [latest[tid] for tid, rv in reviews.items()
                if not rv.accepted and latest[tid].status != "failed" and latest[tid].round == round_]
        if redo:
            tasks = {t.id: t for t in plan.tasks}
            events.append(ctx.event("judge", "decision",
                                    f"RETRY: re-dispatching {', '.join(o.specialist for o in redo)} in strict mode "
                                    f"(round {round_ + 1}/{s.max_rounds})"))
            return {"reviews": reviews, "round": round_ + 1, "events": events,
                    "dispatch": [{"task": tasks[o.task_id], "strict": True} for o in redo],
                    "verdict": Verdict(decision="retry", reviews=list(reviews.values()))}

    # ---- 3. synthesize from what survived
    accepted = [latest[tid] for tid, rv in reviews.items() if rv.accepted]
    usable = [o.report for o in accepted]
    planned = {t.specialist for t in plan.tasks}
    missing = sorted(planned - {o.specialist for o in accepted})
    degraded = [o.specialist for o in accepted if o.status == "degraded"]
    coverage = len(accepted) / max(1, len(plan.tasks))
    notes: list[str] = []
    for tid, rv in reviews.items():
        if not rv.accepted and latest[tid].status != "failed":
            notes.append(f"{rv.specialist} quarantined after {latest[tid].round} round(s) of ungrounded output")

    fallbacks: list[str] = []
    assessment = None
    if usable:
        context = {"grounding": {tid: rv.grounding_score for tid, rv in reviews.items() if rv.accepted},
                   "missing_specialists": missing, "degraded_specialists": degraded}
        res = resilient_call(ctx, "judge", round_, lambda cancel: ctx.reasoner.judge(state["incident"], usable, context),
                             events)
        assessment = res.value
        if assessment is None and s.enable_fallback:
            assessment = ctx.fallback.judge(state["incident"], usable, context)
            fallbacks.append("judge")
            notes.append("LLM judge unavailable: verdict produced by deterministic evidence-weighted vote")
            events.append(ctx.event("judge", "warning", "judge reasoning failed -> deterministic weighted-vote fallback"))

    if assessment:
        # policy guards: the judge may not invent causes the evidence does not support
        offered_triggers = {h.key for r in usable for h in r.hypotheses if h.kind == "trigger"}
        if assessment.mechanism_key not in CATALOG:
            if assessment.mechanism_key != "unknown":
                notes.append(f"judge proposed unknown mechanism '{assessment.mechanism_key}' - discarded")
            assessment = assessment.model_copy(update={"mechanism_key": "unknown"})
        if assessment.trigger_key != "unknown" and assessment.trigger_key not in offered_triggers:
            notes.append(f"judge trigger '{assessment.trigger_key}' not supported by any report - set to unknown")
            assessment = assessment.model_copy(update={"trigger_key": "unknown"})

    # ---- 4. confidence policy: LLM proposes, code disposes
    conf = None
    if assessment:
        with_mech = [r for r in usable if any(h.kind == "mechanism" for h in r.hypotheses)]
        agree = [r for r in with_mech if any(h.key == assessment.mechanism_key for h in r.hypotheses)]
        agreement = len(agree) / len(with_mech) if with_mech else 0.0
        penalty = 0.85 ** len(degraded)
        cov_factor = 0.6 + 0.4 * coverage
        trig_factor = 1.0 if assessment.trigger_key != "unknown" else 0.85
        final = assessment.raw_confidence * cov_factor * (0.5 + 0.5 * agreement) * penalty * trig_factor
        if not s.calibrate_confidence:  # naive ablation: take the judge's word for it
            final = assessment.raw_confidence
        conf = ConfidenceBreakdown(raw=assessment.raw_confidence, coverage=round(coverage, 3),
                                   agreement=round(agreement, 3), degradation_penalty=round(penalty, 3),
                                   final=round(final, 3))

    if not assessment or assessment.mechanism_key == "unknown" or coverage < s.quorum:
        decision = "escalate"
        notes.append(f"quorum not met: {len(accepted)}/{len(plan.tasks)} usable reports (need {s.quorum:.0%})"
                     if coverage < s.quorum else "no supported root-cause mechanism")
    elif not s.calibrate_confidence or conf.final >= s.accept_threshold and not missing and not degraded and "judge" not in fallbacks:
        decision = "accept"
    else:
        decision = "degrade"
    if missing:
        notes.append(f"unverified dimensions: {', '.join(missing)}")

    verdict = Verdict(decision=decision, assessment=assessment, confidence=conf, reviews=list(reviews.values()),
                      missing_coverage=missing, notes=notes)
    label = {"accept": "ACCEPT", "degrade": "ACCEPT WITH DEGRADED CONFIDENCE", "escalate": "ESCALATE TO HUMAN"}[decision]
    msg = f"{label}" + (f" - {assessment.mechanism_key} / {assessment.trigger_key}, confidence {conf.final:.2f}"
                        if assessment and conf else "")
    events.append(ctx.event("judge", "decision", msg))
    return {"reviews": reviews, "verdict": verdict, "events": events, "lead_fallbacks": fallbacks}


def route_after_judge(state: PipelineState):
    if state["verdict"].decision == "retry":
        return fan_out(state)
    return END
