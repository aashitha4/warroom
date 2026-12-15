"""Chaos evaluation: every scenario x every fault profile, resilient vs naive pipeline.

The headline metric is **wrong answers shipped**: runs where the pipeline named
the wrong root-cause mechanism *and* did not escalate to a human. A resilient
system may be less certain under failure, but it must not be confidently wrong.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from . import graph, scenarios
from .agents import RunContext, Settings
from .chaos import ChaosMonkey, parse_specs
from .llm import Reasoner, make_reasoner

FAULT_PROFILES: dict[str, list[str]] = {
    "baseline": [],
    "worker crash": ["traces=crash"],
    "worker timeout": ["logs=timeout"],
    "flaky upstream (503s)": ["deploys=flaky"],
    "malformed output": ["metrics=malformed"],
    "hallucination (transient)": ["metrics=hallucinate"],
    "hallucination (persistent)": ["logs=hallucinate-persistent"],
    "two agents hallucinate": ["logs=hallucinate-persistent", "traces=hallucinate-persistent"],
    "telemetry blackout": ["deploys=blackout"],
    "judge crash": ["judge=crash"],
    "cascading failure": ["logs=blackout", "metrics=blackout", "traces=crash"],
    "total blackout": ["logs=blackout", "metrics=blackout", "traces=blackout"],
}


@dataclass
class EvalRow:
    scenario: str
    profile: str
    pipeline: str
    decision: str
    mechanism: str
    trigger: str
    mechanism_ok: bool
    trigger_ok: bool
    confidence: float
    rounds: int
    seconds: float

    @property
    def shipped_wrong(self) -> bool:
        return not self.mechanism_ok and self.decision != "escalate"


def run_one(scenario_key: str, specs: list[str], pipeline: str, reasoner: Reasoner, timeout_s: float) -> EvalRow:
    sc = scenarios.load(scenario_key)
    settings = Settings(timeout_s=timeout_s) if pipeline == "resilient" else Settings.naive(timeout_s=timeout_s)
    ctx = RunContext(scenario=sc, reasoner=reasoner, settings=settings, chaos=ChaosMonkey(parse_specs(specs)))
    t0 = time.monotonic()
    state = graph.run(ctx)
    v = state["verdict"]
    a = v.assessment
    mech = a.mechanism_key if a else "unknown"
    trig = a.trigger_key if a else "unknown"
    return EvalRow(scenario_key, "", pipeline, v.decision, mech, trig, mech == sc.truth.mechanism,
                   trig == sc.truth.trigger, v.confidence.final if v.confidence else 0.0, state.get("round", 1),
                   round(time.monotonic() - t0, 2))


def run_matrix(backend: str = "offline", model: str = "claude-opus-5-5", timeout_s: float = 0.4,
               profiles: list[str] | None = None, on_row=None) -> list[EvalRow]:
    reasoner = make_reasoner(backend, model)
    rows = []
    for key in scenarios.SCENARIOS:
        for name in profiles or FAULT_PROFILES:
            for pipeline in ("resilient", "naive"):
                row = run_one(key, FAULT_PROFILES[name], pipeline, reasoner, timeout_s)
                row.profile = name
                rows.append(row)
                if on_row:
                    on_row(row)
    return rows


def summarize(rows: list[EvalRow]) -> dict[str, dict[str, float]]:
    out = {}
    for pipeline in ("resilient", "naive"):
        rs = [r for r in rows if r.pipeline == pipeline]
        n = len(rs) or 1
        out[pipeline] = {
            "runs": len(rs),
            "mechanism_accuracy": sum(r.mechanism_ok for r in rs) / n,
            "trigger_accuracy": sum(r.trigger_ok for r in rs) / n,
            "wrong_answers_shipped": sum(r.shipped_wrong for r in rs),
            "escalations": sum(r.decision == "escalate" for r in rs),
            "confidence_of_shipped_wrong": (
                sum(r.confidence for r in rs if r.shipped_wrong) / max(1, sum(r.shipped_wrong for r in rs))),
        }
    return out


def to_markdown(rows: list[EvalRow], backend: str) -> str:
    s = summarize(rows)
    lines = ["# Chaos evaluation", "",
             (f"Backend: `{backend}`. {len(rows) // 2} (scenario x fault profile) cells, each run through the "
             "**resilient** pipeline and through a **naive** baseline (one attempt, no fallback, no grounding "
             "check, no quorum)."), "",
             ("| Pipeline | Mechanism accuracy | Trigger accuracy | Wrong answers shipped | Escalations | "
             "Avg. confidence of wrong answers shipped |"), "|---|---|---|---|---|---|"]
    for p, m in s.items():
        lines.append(f"| {p} | {m['mechanism_accuracy']:.0%} | {m['trigger_accuracy']:.0%} | "
                     f"**{m['wrong_answers_shipped']}** | {m['escalations']} | {m['confidence_of_shipped_wrong']:.2f} |"
                     if m['wrong_answers_shipped'] else f"| {p} | {m['mechanism_accuracy']:.0%} | {m['trigger_accuracy']:.0%} | "
                     f"**0** | {m['escalations']} | n/a |")
    lines += ["", "*Wrong answer shipped* = wrong root-cause mechanism **and** no escalation to a human.", "",
              "## Every run", "",
              "| Scenario | Fault profile | Pipeline | Decision | Mechanism | Trigger | Confidence | Rounds |",
              "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        m = ("OK " if r.mechanism_ok else "WRONG ") + f"`{r.mechanism}`"
        t = ("OK " if r.trigger_ok else ("- " if r.trigger == "unknown" else "WRONG ")) + f"`{r.trigger}`"
        lines.append(f"| {r.scenario} | {r.profile} | {r.pipeline} | {r.decision} | {m} | {t} | "
                     f"{r.confidence:.2f} | {r.rounds} |")
    return "\n".join(lines) + "\n"
