"""Command-line interface.

    warroom run --scenario checkout-db-pool --chaos traces=crash --chaos metrics=hallucinate
    warroom eval
    warroom scenarios
    warroom graph
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from . import graph, scenarios
from .agents import RunContext, Settings
from .chaos import MODES, ChaosMonkey, parse_specs
from .evaluation import FAULT_PROFILES, run_matrix, summarize, to_markdown
from .knowledge import CATALOG
from .llm import make_reasoner
from .report import DECISION_LABEL, _agent_rows, postmortem_markdown, trace_json

console = Console(highlight=False)

STYLE = {"info": "dim", "success": "green", "warning": "yellow", "error": "red", "decision": "bold magenta"}
ACTOR_STYLE = {"planner": "cyan", "logs": "blue", "metrics": "blue", "deploys": "blue", "traces": "blue",
               "aggregator": "white", "judge": "magenta"}
STATUS_STYLE = {"ok": "green", "degraded": "yellow", "failed": "red", "quarantined": "magenta"}


def _backend(args) -> str:
    if args.backend != "auto":
        return args.backend
    return "claude" if os.environ.get("ANTHROPIC_API_KEY") else "offline"


def cmd_run(args) -> int:
    chaos = parse_specs(args.chaos)
    backend = _backend(args)
    timeout = args.timeout or (180.0 if backend == "claude" else 1.0)
    settings = Settings.naive(timeout_s=timeout) if args.naive else Settings(timeout_s=timeout)
    reasoner = make_reasoner(backend, args.model, latency_s=0.0 if args.fast else 0.25)
    sc = scenarios.load(args.scenario)
    ctx = RunContext(scenario=sc, reasoner=reasoner, settings=settings, chaos=ChaosMonkey(chaos))

    inc = sc.incident
    console.print(Panel.fit(
        f"[bold]{inc.id}[/] [{inc.severity}] {inc.title}\n[dim]alert:[/] {inc.alert}\n"
        f"[dim]impact:[/] {inc.customer_impact}\n[dim]backend:[/] {reasoner.name}   [dim]pipeline:[/] "
        f"{'naive (ablation)' if args.naive else 'resilient'}   [dim]chaos:[/] "
        f"{', '.join(f'{k}={v}' for k, v in chaos.items()) or 'none'}",
        title="WarRoom - multi-agent incident RCA", border_style="cyan"))

    def on_update(node, update):
        for e in update.get("events", []):
            a = ACTOR_STYLE.get(e.actor, "white")
            console.print(f"[dim]{e.t_ms:>6}ms[/] [{a}]{e.actor:<10}[/] [{STYLE[e.kind]}]{e.message}[/]")

    state = graph.run(ctx, on_update)
    v = state["verdict"]

    table = Table(title="Agent health", show_lines=False)
    for col in ("agent", "status", "rounds", "attempts", "ms", "fallback", "breaker", "grounding", "issues"):
        table.add_column(col)
    for r in _agent_rows(state):
        table.add_row(r["specialist"], f"[{STATUS_STYLE[r['final']]}]{r['final']}[/]", str(r["rounds"]),
                      str(r["attempts"]), str(r["latency_ms"]), "yes" if r["fallback"] else "",
                      r["breaker"], f"{r['grounding']:.0%}" if r["grounding"] is not None else "-",
                      r["issues"][:60])
    console.print()
    console.print(table)

    color = {"accept": "green", "degrade": "yellow", "escalate": "red"}[v.decision]
    body = [f"[bold {color}]{DECISION_LABEL[v.decision]}[/]"]
    if v.assessment:
        a, c = v.assessment, v.confidence
        mech = CATALOG.get(a.mechanism_key)
        body += [f"[bold]mechanism:[/] {a.mechanism_key}" + (f" ({mech.title})" if mech else ""),
                 f"[bold]trigger:[/]   {a.trigger_key}",
                 (f"[bold]confidence:[/] {c.final:.2f}  [dim](raw {c.raw:.2f} x coverage {c.coverage:.0%} "
                 f"x agreement {c.agreement:.0%} x penalty {c.degradation_penalty:.2f})[/]"),
                 "", a.root_cause]
        if a.red_herrings:
            body.append(f"[dim]ruled out: {', '.join(a.red_herrings)}[/]")
    body += [f"[yellow]! {n}[/]" for n in v.notes]
    if sc.truth and args.show_truth:
        ok = v.assessment and v.assessment.mechanism_key == sc.truth.mechanism
        body.append(f"\n[dim]ground truth: {sc.truth.mechanism} / {sc.truth.trigger} -> "
                    f"{'[green]correct[/]' if ok else '[red]incorrect[/]'}[/]")
    console.print(Panel("\n".join(body), title="Judge verdict", border_style=color))

    out = Path(args.out) / f"{inc.id}-{datetime.now():%Y%m%d-%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "postmortem.md").write_text(postmortem_markdown(state, ctx, chaos), encoding="utf-8")
    (out / "trace.json").write_text(trace_json(state, chaos), encoding="utf-8")
    console.print(f"[dim]postmortem -> {out / 'postmortem.md'}\ntrace      -> {out / 'trace.json'}[/]")
    return 0


def cmd_eval(args) -> int:
    backend = _backend(args)
    if backend == "claude" and not args.yes:
        n = len(scenarios.SCENARIOS) * len(FAULT_PROFILES) * 2
        console.print(f"[yellow]This runs {n} pipelines against the Claude API and will incur cost. "
                      "Re-run with --yes to proceed.[/]")
        return 1
    timeout = args.timeout or (180.0 if backend == "claude" else 0.4)
    table = Table(title=f"Chaos evaluation ({backend})")
    for col in ("scenario", "fault profile", "pipeline", "decision", "mechanism", "trigger", "conf"):
        table.add_column(col)

    def on_row(r):
        console.print(f"[dim]{r.scenario:<24} {r.profile:<28} {r.pipeline:<9}[/] {r.decision:<9} "
                      f"{'[green]OK[/]' if r.mechanism_ok else '[red]WRONG[/]'} {r.mechanism:<20} "
                      f"conf {r.confidence:.2f}")

    rows = run_matrix(backend, args.model, timeout, on_row=on_row)
    summary = summarize(rows)
    t = Table(title="Summary")
    for col in ("pipeline", "mechanism acc.", "trigger acc.", "wrong answers shipped", "escalations"):
        t.add_column(col)
    for p, m in summary.items():
        t.add_row(p, f"{m['mechanism_accuracy']:.0%}", f"{m['trigger_accuracy']:.0%}",
                  f"[bold]{m['wrong_answers_shipped']}[/]", str(m["escalations"]))
    console.print(t)
    if args.write:
        Path(args.write).parent.mkdir(parents=True, exist_ok=True)
        Path(args.write).write_text(to_markdown(rows, backend), encoding="utf-8")
        console.print(f"[dim]wrote {args.write}[/]")
    return 0


def cmd_scenarios(args) -> int:
    t = Table(title="Scenarios")
    for col in ("key", "incident", "severity", "alert", "logs", "series", "deploys", "traces"):
        t.add_column(col)
    for key in scenarios.SCENARIOS:
        s = scenarios.load(key)
        t.add_row(key, f"{s.incident.id} {s.incident.title}", s.incident.severity, s.incident.alert,
                  str(len(s.logs)), str(len(s.metrics)), str(len(s.deploys)), str(len(s.traces)))
    console.print(t)
    console.print(f"[dim]chaos modes: {', '.join(MODES)}[/]")
    return 0


def cmd_graph(args) -> int:
    print(graph.mermaid())
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="warroom", description="Resilient multi-agent incident RCA on LangGraph")
    p.add_argument("--backend", choices=["auto", "offline", "claude"], default="auto",
                   help="auto = claude if ANTHROPIC_API_KEY is set, else offline")
    p.add_argument("--model", default=os.environ.get("WARROOM_MODEL", "claude-opus-5-5"))
    p.add_argument("--timeout", type=float, default=None, help="per-call deadline in seconds")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="investigate one incident")
    r.add_argument("--scenario", default="checkout-db-pool", choices=list(scenarios.SCENARIOS))
    r.add_argument("--chaos", action="append", metavar="AGENT=MODE",
                   help=f"inject a fault (repeatable). modes: {', '.join(MODES)}")
    r.add_argument("--naive", action="store_true", help="ablation: disable retries, fallback, grounding, quorum")
    r.add_argument("--fast", action="store_true", help="no simulated reasoning latency in offline mode")
    r.add_argument("--show-truth", action="store_true", help="compare the verdict with the scenario ground truth")
    r.add_argument("--out", default="runs")
    r.set_defaults(func=cmd_run)

    e = sub.add_parser("eval", help="run the chaos evaluation matrix")
    e.add_argument("--write", default=None, help="write a Markdown report here")
    e.add_argument("--yes", action="store_true", help="confirm cost when using the claude backend")
    e.set_defaults(func=cmd_eval)

    sub.add_parser("scenarios", help="list incidents").set_defaults(func=cmd_scenarios)
    sub.add_parser("graph", help="print the LangGraph topology as Mermaid").set_defaults(func=cmd_graph)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        return 2


if __name__ == "__main__":
    sys.exit(main())
