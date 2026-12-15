"""Reasoning backends.

Two interchangeable implementations of the same interface:

* ``ClaudeReasoner``  - calls Claude through the Anthropic SDK with structured
  outputs (``messages.parse`` into the Pydantic contracts in ``schemas.py``).
* ``OfflineReasoner`` - a deterministic, rule-based stand-in so the whole
  pipeline, the chaos scenarios, the tests and CI run without an API key.

The rest of the system (graph, resilience, judge policy) cannot tell them apart.
"""

from __future__ import annotations

import json
import time
from typing import Protocol, TypeVar

from pydantic import BaseModel

from .knowledge import CATALOG, catalog_prompt
from .schemas import (
    CauseHypothesis,
    Finding,
    Incident,
    JudgeAssessment,
    Plan,
    Task,
    WorkerAnalysis,
    WorkerReport,
)

T = TypeVar("T", bound=BaseModel)


class LLMRefusal(RuntimeError):
    """The model declined the request (not retryable)."""


class Reasoner(Protocol):
    name: str

    def plan(self, incident: Incident) -> Plan: ...

    def analyze(self, task: Task, incident: Incident, digest: dict, strict: bool = False) -> WorkerAnalysis: ...

    def judge(self, incident: Incident, reports: list[WorkerReport], context: dict) -> JudgeAssessment: ...


# =============================================================================== prompts

PLANNER_SYSTEM = """You are the incident commander for a production SRE team.
Decompose the incident into parallel investigations for these specialists:
- logs:    error clustering, new error signatures, certificate / infra warnings
- metrics: anomaly detection across service metrics, onset ordering
- deploys: change correlation (deploys and config changes before the incident)
- traces:  distributed-trace span attribution for slow and failing requests
Assign each specialist at most one task. Use 3-4 specialists for SEV1/SEV2.
Task ids look like 'T1-logs'. Hypotheses should reference the failure catalog:
{catalog}"""

WORKER_SYSTEM = """You are the {specialist} specialist in an incident war room.
You receive a digest produced by deterministic analysis tools. Every claim you
make MUST cite evidence IDs that appear verbatim in the digest (LOG-xxxx,
MET-<service>.<metric>, DEP-xxx, TRC-xxxxxx). Never invent IDs.
Hypotheses: use 'mechanism' keys from the failure catalog, or 'trigger' keys
exactly as they appear in the digest's candidates (e.g. deploy:svc@version,
cert_expiry:svc). Report what your data shows, including evidence that argues
AGAINST a hypothesis. Calibrate confidence to the strength of the evidence.
Failure catalog:
{catalog}"""

STRICT_ADDENDUM = """
A reviewer REJECTED your previous report because it cited evidence that does not
exist. Only cite IDs copied from the digest below. If the data is inconclusive,
say so and lower your confidence."""

JUDGE_SYSTEM = """You are the judge of a multi-agent root-cause analysis.
You receive specialist reports that already passed an evidence-grounding check.
Determine:
- mechanism_key: the failure mechanism (a catalog key)
- trigger_key: what started it, chosen from the trigger candidates in the reports,
  or 'unknown' if no trigger is supported. A change is only a trigger if it
  touched a service on the failure path and happened BEFORE onset; otherwise
  list it under red_herrings.
- remediation: concrete, ordered actions.
Weigh agreement between independent specialists. Missing or degraded specialists
reduce what you can claim: say what you could not verify.
Failure catalog:
{catalog}"""


# =============================================================================== Claude


class ClaudeReasoner:
    """Claude-backed reasoner using structured outputs."""

    def __init__(self, model: str = "claude-opus-5-5", worker_effort: str = "medium", lead_effort: str = "high",
                 client=None):
        import anthropic  # imported lazily so offline mode has no hard dependency

        # Credentials: ANTHROPIC_API_KEY, or a profile from `ant auth login`.
        self.client = client or anthropic.Anthropic(max_retries=1)  # our resilience layer owns retries
        self.model = model
        self.worker_effort = worker_effort
        self.lead_effort = lead_effort
        self.name = f"claude:{model}"

    def _call(self, system: str, user: str, schema: type[T], effort: str) -> T:
        kwargs = {
            "model": self.model,
            "max_tokens": 16000,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_format": schema,
            "output_config": {"effort": effort},
        }
        if self.model in {"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5"}:
            # Server-side refusal fallback: the API re-runs a declined request on a fallback model.
            response = self.client.beta.messages.parse(
                betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
        else:
            response = self.client.messages.parse(**kwargs)
        if response.stop_reason == "refusal":
            raise LLMRefusal(f"model declined: {getattr(response, 'stop_details', None)}")
        if response.parsed_output is None:
            raise ValueError(f"no structured output (stop_reason={response.stop_reason})")
        return response.parsed_output

    def plan(self, incident: Incident) -> Plan:
        return self._call(PLANNER_SYSTEM.format(catalog=catalog_prompt()),
                          f"Incident:\n{incident.model_dump_json(indent=2)}", Plan, self.lead_effort)

    def analyze(self, task: Task, incident: Incident, digest: dict, strict: bool = False) -> WorkerAnalysis:
        system = WORKER_SYSTEM.format(specialist=task.specialist, catalog=catalog_prompt())
        if strict:
            system += STRICT_ADDENDUM
        user = (f"Incident:\n{incident.model_dump_json(indent=2)}\n\nYour task:\n{task.model_dump_json(indent=2)}"
                f"\n\nTool digest:\n{json.dumps(digest, indent=1, default=str)}")
        return self._call(system, user, WorkerAnalysis, self.worker_effort)

    def judge(self, incident: Incident, reports: list[WorkerReport], context: dict) -> JudgeAssessment:
        user = (f"Incident:\n{incident.model_dump_json(indent=2)}\n\nPipeline context:\n{json.dumps(context, indent=1)}"
                "\n\nSpecialist reports:\n" + "\n\n".join(r.model_dump_json(indent=1) for r in reports))
        return self._call(JUDGE_SYSTEM.format(catalog=catalog_prompt()), user, JudgeAssessment, self.lead_effort)


# =============================================================================== offline


class OfflineReasoner:
    """Deterministic reasoner: same contracts, no network. Used by tests, CI and demos."""

    name = "offline"

    def __init__(self, latency_s: float = 0.0):
        self.latency_s = latency_s

    def _think(self, scale: float = 1.0) -> None:
        if self.latency_s:
            time.sleep(self.latency_s * scale)

    # ------------------------------------------------------------------ planner
    def plan(self, incident: Incident) -> Plan:
        self._think(0.5)
        svcs = incident.affected_services
        alert = incident.alert.lower()
        hyps = ["recent change to an affected service (deploy or config)"]
        if "error" in alert:
            hyps.append("dependency failing hard (db pool, TLS, upstream outage)")
        if "p99" in alert or "slow" in incident.title.lower():
            hyps.append("saturation of a shared resource (cache, database, connection pool)")
        tasks = [
            Task(id="T1-logs", specialist="logs", priority=1, focus_services=svcs,
                 objective=f"Find new error signatures on {', '.join(svcs)} and infra warnings preceding onset"),
            Task(id="T2-metrics", specialist="metrics", priority=1, focus_services=svcs,
                 objective="Detect anomalous series and establish which signal moved first"),
            Task(id="T3-deploys", specialist="deploys", priority=1, focus_services=svcs,
                 objective="Correlate deploys and config changes with onset; rule out unrelated changes"),
            Task(id="T4-traces", specialist="traces", priority=2, focus_services=svcs,
                 objective="Attribute latency and errors in failing requests to a specific span/dependency"),
        ]
        return Plan(hypotheses=hyps, tasks=tasks,
                    rationale=f"{incident.severity} with {len(svcs)} affected services: fan out to all four "
                              "specialists so that each hypothesis is checked by at least two independent signals.")

    # ------------------------------------------------------------------ workers
    def analyze(self, task: Task, incident: Incident, digest: dict, strict: bool = False) -> WorkerAnalysis:
        self._think()
        findings: list[Finding] = []
        sp = task.specialist
        if sp == "logs":
            for c in digest["new_error_clusters"][:4]:
                findings.append(Finding(
                    claim=f"New {c['level']} cluster on {c['service']}: '{c['template']}' "
                          f"({c['after']} events since {c['first_seen']}, {c['before']} before)",
                    evidence_ids=c["sample_ids"], severity="critical" if c["level"] == "ERROR" else "warning"))
            for t in digest["trigger_signals"]:
                findings.append(Finding(claim=f"Precursor signal for {t['key']}: {t['examples'][0]}",
                                        evidence_ids=t["evidence_ids"], severity="critical"))
        elif sp == "metrics":
            for a in digest["anomalies"][:6]:
                findings.append(Finding(
                    claim=f"{a['service']} {a['metric']} went {a['direction']} from {a['baseline']} to {a['peak']} "
                          f"(z={a['peak_z']}) starting minute {a['onset_minute']}",
                    evidence_ids=[a["id"]], severity="critical" if abs(a["peak_z"]) > 20 else "warning"))
        elif sp == "deploys":
            for d in digest["changes_before_incident"]:
                findings.append(Finding(
                    claim=f"{d['kind']} {d['service']} {d['version']} {d['minutes_before_incident']} min before "
                          f"incident: {d['summary']}", evidence_ids=[d["id"]], severity="warning"))
            for d in digest["changes_after_incident (cannot be the trigger)"]:
                findings.append(Finding(claim=f"{d['service']} {d['version']} shipped after onset; ruled out",
                                        evidence_ids=[d["id"]], severity="info"))
        elif sp == "traces":
            for s in digest["span_attribution"][:3]:
                findings.append(Finding(
                    claim=f"Span {s['span']} ({s['service']}) mean {s['baseline_mean_ms']}ms -> "
                          f"{s['incident_mean_ms']}ms, error rate {s['error_rate']:.0%}"
                          + (f", top error '{s['top_error']}'" if s["top_error"] else ""),
                    evidence_ids=digest["sample_trace_ids"], severity="critical" if s["error_rate"] > 0.2 else "warning"))
            if digest.get("cache_miss_rate"):
                m = digest["cache_miss_rate"]
                findings.append(Finding(claim=f"Cache miss rate {m['baseline']:.0%} -> {m['incident']:.0%}",
                                        evidence_ids=digest["sample_trace_ids"], severity="critical"))

        hyps = [CauseHypothesis(**c) for c in digest["candidates"]]
        top = max((h.strength for h in hyps), default=0.2)
        lead = max(hyps, key=lambda h: h.strength).key if hyps else "no clear cause"
        return WorkerAnalysis(
            summary=f"{sp}: {len(findings)} findings; strongest hypothesis '{lead}'",
            findings=findings, hypotheses=hyps, confidence=round(min(0.95, max(0.3, top)), 2))

    # ------------------------------------------------------------------ judge
    def judge(self, incident: Incident, reports: list[WorkerReport], context: dict) -> JudgeAssessment:
        self._think(0.5)
        weight = {r.task_id: r.confidence * context["grounding"].get(r.task_id, 1.0) for r in reports}
        mech_score: dict[str, float] = {}
        mech_services: dict[str, set[str]] = {}
        triggers: dict[str, tuple[float, str, str]] = {}
        for r in reports:
            for h in r.hypotheses:
                if h.kind == "mechanism":
                    mech_score[h.key] = mech_score.get(h.key, 0) + h.strength * weight[r.task_id]
                    mech_services.setdefault(h.key, set()).add(h.service)
                else:
                    best = triggers.get(h.key)
                    if not best or h.strength > best[0]:
                        triggers[h.key] = (h.strength, h.service, r.specialist)

        if not mech_score:
            return JudgeAssessment(mechanism_key="unknown", trigger_key="unknown",
                                   root_cause="Insufficient evidence to determine a failure mechanism.",
                                   contributing_factors=[], remediation=["Escalate to the owning team"],
                                   reasoning="No usable mechanism hypotheses.", raw_confidence=0.1)

        mech = max(mech_score, key=mech_score.get)
        total = sum(mech_score.values())
        implicated = mech_services[mech]
        on_path = {k: v for k, v in triggers.items() if v[1] in implicated}
        red = [k for k in triggers if k not in on_path]
        trigger = max(on_path, key=lambda k: on_path[k][0]) if on_path else "unknown"
        mode = CATALOG.get(mech)
        title = mode.title if mode else mech
        trig_txt = {"unknown": "an undetermined trigger"}.get(trigger, trigger)
        factors = [f"{h.key} on {h.service}" for r in reports for h in r.hypotheses
                   if h.kind == "mechanism" and h.key != mech][:3]
        return JudgeAssessment(
            mechanism_key=mech, trigger_key=trigger,
            root_cause=f"{title} on {', '.join(sorted(implicated))}, triggered by {trig_txt}.",
            contributing_factors=factors, red_herrings=red,
            remediation=list(mode.remediation) if mode else ["Escalate to the owning team"],
            reasoning=(f"'{mech}' carries {mech_score[mech] / total:.0%} of the weighted evidence across "
                       f"{len(reports)} reports. Trigger chosen from changes on the failure path "
                       f"({', '.join(sorted(implicated))}); {len(red)} off-path change(s) ruled out."),
            raw_confidence=round(min(0.97, 0.45 + 0.5 * mech_score[mech] / total), 3))


def make_reasoner(backend: str, model: str, latency_s: float = 0.0) -> Reasoner:
    if backend == "claude":
        return ClaudeReasoner(model=model)
    return OfflineReasoner(latency_s=latency_s)
