"""Deterministic analysis tools, one per specialist.

Tools do the number crunching (clustering, z-scores, change correlation, span
attribution) and return compact, evidence-cited digests. The LLM then reasons
over the digest instead of raw telemetry, which keeps prompts small and makes
every claim traceable to an evidence ID.
"""

from __future__ import annotations

import math
import re
import statistics
from collections import defaultdict
from datetime import datetime

from .knowledge import METRIC_SIGNATURES, SPAN_SIGNATURES, TEXT_SIGNATURES, TRIGGER_SIGNATURES
from .scenarios import SERVICES, T0, Scenario


class DataSourceUnavailable(RuntimeError):
    """The telemetry backend for a specialist cannot be reached (not retryable)."""


def incident_minute(scenario: Scenario) -> float:
    started = datetime.fromisoformat(scenario.incident.started_at.replace("Z", "+00:00"))
    return (started - T0).total_seconds() / 60


def _baseline_cut(scenario: Scenario) -> float:
    return incident_minute(scenario) - 10


_NORMALIZE = [
    (re.compile(r"\b[0-9a-f]{5,}\b"), "<id>"),
    (re.compile(r"\d+(\.\d+)?"), "<n>"),
]


def _template(msg: str) -> str:
    for rx, repl in _NORMALIZE:
        msg = rx.sub(repl, msg)
    return msg


def _mentioned_service(text: str, default: str) -> str:
    for svc in SERVICES:
        if svc in text:
            return svc
    return default


# ---------------------------------------------------------------------------- logs


def analyze_logs(scenario: Scenario, focus: list[str] | None = None) -> dict:
    cut = _baseline_cut(scenario)
    clusters: dict[tuple, dict] = {}
    for rec in scenario.logs:
        if rec["level"] not in ("WARN", "ERROR"):
            continue
        key = (rec["service"], rec["level"], _template(rec["msg"]))
        c = clusters.setdefault(key, {"service": key[0], "level": key[1], "template": key[2], "before": 0,
                                      "after": 0, "first_seen": rec["ts"], "first_minute": rec["minute"],
                                      "ids": [], "example": rec["msg"]})
        c["before" if rec["minute"] < cut else "after"] += 1
        c["ids"].append(rec["id"])

    new_clusters = []
    for c in clusters.values():
        rate_before = c["before"] / max(cut, 1)
        rate_after = c["after"] / max(60 - cut, 1)
        c["is_new"] = c["before"] == 0 or rate_after > 5 * rate_before
        c["sample_ids"] = c["ids"][:3] + c["ids"][-1:] if len(c["ids"]) > 4 else c["ids"]
        if c["is_new"] and c["after"] > 0:
            new_clusters.append(c)
    new_clusters.sort(key=lambda c: (-c["after"], c["first_minute"]))

    candidates = []
    for c in new_clusters:
        for rx, mech, weight in TEXT_SIGNATURES:
            if rx.search(c["example"]):
                candidates.append({"key": mech, "kind": "mechanism", "service": c["service"],
                                   "strength": round(weight * min(1.0, c["after"] / 50), 3),
                                   "evidence_ids": c["sample_ids"]})

    triggers: dict[str, dict] = {}
    for rec in scenario.logs:
        for rx, tpl in TRIGGER_SIGNATURES:
            if rx.search(rec["msg"]):
                svc = _mentioned_service(rec["msg"], rec["service"])
                t = triggers.setdefault(tpl.format(service=svc), {"key": tpl.format(service=svc), "kind": "trigger",
                                                                   "service": svc, "strength": 0.0, "evidence_ids": []})
                t["strength"] = min(1.0, t["strength"] + 0.35)
                t["evidence_ids"].append(rec["id"])
    candidates.extend(triggers.values())

    return {
        "specialist": "logs",
        "total_records": len(scenario.logs),
        "baseline_cutoff": f"minute {cut:.0f}",
        "new_error_clusters": [
            {k: c[k] for k in ("service", "level", "template", "before", "after", "first_seen", "sample_ids")}
            for c in new_clusters[:8]
        ],
        "trigger_signals": [{"key": t["key"], "evidence_ids": t["evidence_ids"],
                             "examples": [_lookup_log(scenario, i) for i in t["evidence_ids"][:3]]}
                            for t in triggers.values()],
        "candidates": candidates,
    }


def _lookup_log(scenario: Scenario, log_id: str) -> str:
    for rec in scenario.logs:
        if rec["id"] == log_id:
            return f"{rec['ts']} {rec['service']} {rec['level']} {rec['msg']}"
    return ""


# ---------------------------------------------------------------------------- metrics


def analyze_metrics(scenario: Scenario, focus: list[str] | None = None) -> dict:
    cut = int(_baseline_cut(scenario))
    anomalies = []
    for name, values in scenario.metrics.items():
        base = values[:cut]
        mean = statistics.fmean(base)
        std = max(statistics.pstdev(base), abs(mean) * 0.05, 1e-3)
        zs = [(v - mean) / std for v in values]
        after = zs[cut:]
        peak_idx = max(range(len(after)), key=lambda i: abs(after[i]))
        peak_z = after[peak_idx]
        if abs(peak_z) < 6:
            continue
        onset = next((cut + i for i in range(len(after) - 1)
                      if abs(after[i]) > 4 and abs(after[i + 1]) > 4 and math.copysign(1, after[i]) == math.copysign(1, peak_z)),
                     cut + peak_idx)
        svc, metric = name.split(".", 1)
        anomalies.append({"id": f"MET-{name}", "service": svc, "metric": metric,
                          "direction": "up" if peak_z > 0 else "down", "baseline": round(mean, 3),
                          "peak": values[cut + peak_idx], "peak_z": round(peak_z, 1), "onset_minute": onset,
                          "onset_ts": f"{T0:%Y-%m-%d} {14 + onset // 60:02d}:{onset % 60:02d}Z"})
    anomalies.sort(key=lambda a: (a["onset_minute"], -abs(a["peak_z"])))

    candidates = []
    for a in anomalies:
        sig = METRIC_SIGNATURES.get(a["metric"])
        if sig and sig[1] == a["direction"]:
            candidates.append({"key": sig[0], "kind": "mechanism", "service": a["service"],
                               "strength": round(sig[2] * min(1.0, abs(a["peak_z"]) / 20), 3),
                               "evidence_ids": [a["id"]]})

    first = anomalies[0] if anomalies else None
    return {
        "specialist": "metrics",
        "series_scanned": len(scenario.metrics),
        "anomalies": anomalies[:12],
        "earliest_anomaly": first and {"id": first["id"], "onset_minute": first["onset_minute"]},
        "candidates": candidates,
    }


# ---------------------------------------------------------------------------- deploys


def analyze_deploys(scenario: Scenario, focus: list[str] | None = None) -> dict:
    start = incident_minute(scenario)
    affected = set(scenario.incident.affected_services)
    before, after = [], []
    for d in scenario.deploys:
        (before if d["minute"] <= start else after).append(d)

    candidates = []
    for d in before:
        gap = start - d["minute"]
        if gap > 90:
            continue
        strength = 0.25 + 0.75 * math.exp(-gap / 15)
        strength *= 1.0 if d["service"] in affected else 0.5
        if "config" in d["summary"].lower():
            strength = min(1.0, strength + 0.05)
        candidates.append({"key": f"deploy:{d['service']}@{d['version']}", "kind": "trigger", "service": d["service"],
                           "strength": round(strength, 3), "evidence_ids": [d["id"]]})
    candidates.sort(key=lambda c: -c["strength"])

    def fmt(d: dict) -> dict:
        return {"id": d["id"], "ts": d["ts"], "service": d["service"], "version": d["version"], "kind": d["kind"],
                "minutes_before_incident": round(start - d["minute"], 1), "summary": d["summary"]}

    return {
        "specialist": "deploys",
        "incident_start": scenario.incident.started_at,
        "changes_before_incident": [fmt(d) for d in before],
        "changes_after_incident (cannot be the trigger)": [fmt(d) for d in after],
        "candidates": candidates,
    }


# ---------------------------------------------------------------------------- traces


def analyze_traces(scenario: Scenario, focus: list[str] | None = None) -> dict:
    cut = _baseline_cut(scenario)
    base = [t for t in scenario.traces if t["minute"] < cut]
    p50 = statistics.median(t["duration_ms"] for t in base) if base else 0
    bad = [t for t in scenario.traces if t["minute"] >= cut and (t["error"] or t["duration_ms"] > 3 * p50)]

    def span_stats(traces):
        agg = defaultdict(lambda: {"total": 0.0, "n": 0, "errors": 0, "messages": defaultdict(int)})
        for t in traces:
            for s in t["spans"]:
                a = agg[(s["service"], s["name"])]
                a["total"] += s["duration_ms"]
                a["n"] += 1
                if s.get("error"):
                    a["errors"] += 1
                    a["messages"][s["error"]] += 1
        return agg

    b_stats, x_stats = span_stats(base), span_stats(bad)
    spans = []
    for (svc, name), a in x_stats.items():
        b = b_stats.get((svc, name))
        b_mean = b["total"] / b["n"] if b else 0.0
        mean = a["total"] / a["n"]
        spans.append({"service": svc, "span": name, "baseline_mean_ms": round(b_mean, 1), "incident_mean_ms": round(mean, 1),
                      "delta_ms": round(mean - b_mean, 1), "error_rate": round(a["errors"] / a["n"], 3),
                      "top_error": max(a["messages"], key=a["messages"].get) if a["messages"] else None})
    spans.sort(key=lambda s: (-(s["delta_ms"] + 1000 * s["error_rate"])))
    sample_ids = [t["id"] for t in bad[:3]] + [t["id"] for t in bad[-1:]]

    def miss_rate(traces):
        hits = [s["cache_hit"] for t in traces for s in t["spans"] if "cache_hit" in s]
        return (hits.count(False) / len(hits)) if hits else None

    candidates = []
    for s in spans[:3]:
        for frag, mech in SPAN_SIGNATURES:
            if frag in s["span"] and (s["delta_ms"] > 100 or s["error_rate"] > 0.2):
                candidates.append({"key": mech, "kind": "mechanism", "service": s["service"],
                                   "strength": round(min(1.0, 0.5 + s["error_rate"] + s["delta_ms"] / 5000), 3),
                                   "evidence_ids": sample_ids})
        if s["top_error"]:
            for rx, mech, weight in TEXT_SIGNATURES:
                if rx.search(s["top_error"]) and not any(c["key"] == mech for c in candidates):
                    candidates.append({"key": mech, "kind": "mechanism", "service": s["service"],
                                       "strength": round(weight * min(1.0, s["error_rate"] + 0.3), 3),
                                       "evidence_ids": sample_ids})
    mb, mx = miss_rate(base), miss_rate(bad)
    if mb is not None and mx is not None and mx - mb > 0.3:
        svc = next(s["service"] for t in bad for s in t["spans"] if "cache_hit" in s)
        candidates.append({"key": "cache_stampede", "kind": "mechanism", "service": svc,
                           "strength": round(min(1.0, (mx - mb) * 1.5), 3), "evidence_ids": sample_ids})

    return {
        "specialist": "traces",
        "traces_total": len(scenario.traces),
        "baseline_p50_ms": round(p50, 1),
        "slow_or_failed_traces": len(bad),
        "sample_trace_ids": sample_ids,
        "span_attribution": spans[:6],
        "cache_miss_rate": {"baseline": mb, "incident": mx} if mb is not None else None,
        "candidates": candidates,
    }


TOOLS = {
    "logs": analyze_logs,
    "metrics": analyze_metrics,
    "deploys": analyze_deploys,
    "traces": analyze_traces,
}
