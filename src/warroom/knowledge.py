"""Shared SRE domain knowledge: the failure-mode catalog and signal signatures.

The catalog gives every agent (LLM or offline) the same vocabulary for root
causes, so the judge can compare hypotheses across specialists and the eval can
score answers objectively.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class FailureMode:
    key: str
    title: str
    description: str
    remediation: tuple[str, ...]


CATALOG: dict[str, FailureMode] = {
    m.key: m
    for m in [
        FailureMode(
            "db_pool_exhaustion",
            "Database connection-pool exhaustion",
            "Application threads block waiting for a pooled DB connection; the database itself is healthy.",
            (
                "Roll back or hot-fix the change that shrank the pool / increased per-request queries",
                "Alert on pool wait time (p99 > 100 ms), not just DB CPU",
                "Load-test pool sizing in CI against production-like concurrency",
            ),
        ),
        FailureMode(
            "cache_stampede",
            "Cache stampede / thundering herd",
            "A sudden drop in cache hit ratio sends a flood of reads to the backing database.",
            (
                "Restore the previous cache TTL / eviction configuration",
                "Add request coalescing (single-flight) and jittered TTLs",
                "Gate cache configuration changes behind a canary",
            ),
        ),
        FailureMode(
            "tls_cert_expired",
            "Expired TLS certificate",
            "A certificate passed its notAfter time and every TLS handshake to the endpoint fails.",
            (
                "Issue and deploy a new certificate immediately",
                "Fix the automated renewal path and alert on renewal failures",
                "Alert when any certificate is within 14 days of expiry",
            ),
        ),
        FailureMode(
            "memory_leak",
            "Memory leak",
            "Heap grows without bound until GC thrash or OOM kills the process.",
            ("Roll back the leaking build", "Capture a heap dump before restarts"),
        ),
        FailureMode(
            "bad_query_plan",
            "Bad query plan",
            "A query regresses to a sequential scan or a poor join order.",
            ("Add the missing index / pin the plan", "Run EXPLAIN checks on migrations"),
        ),
        FailureMode(
            "cpu_saturation",
            "CPU saturation",
            "A host or container is CPU-bound, so every request queues.",
            ("Scale out", "Profile the hot path"),
        ),
        FailureMode(
            "upstream_dependency_outage",
            "Upstream dependency outage",
            "A third-party or internal dependency is unavailable.",
            ("Fail over or degrade gracefully", "Add circuit breakers on the client"),
        ),
    ]
}


# Log / span-error signatures -> (mechanism key, strength weight)
TEXT_SIGNATURES: list[tuple[re.Pattern[str], str, float]] = [
    (re.compile(r"connection is not available|pool .*exhaust|waiting for connection", re.IGNORECASE), "db_pool_exhaustion", 1.0),
    (re.compile(r"cache miss", re.IGNORECASE), "cache_stampede", 0.8),
    (re.compile(r"x509|certificate has expired|tls handshake", re.IGNORECASE), "tls_cert_expired", 1.0),
    (re.compile(r"outofmemory|java heap space", re.IGNORECASE), "memory_leak", 1.0),
    (re.compile(r"seq scan|missing index", re.IGNORECASE), "bad_query_plan", 0.8),
]

# Trigger signatures found in text (not deploys): regex -> trigger key template
TRIGGER_SIGNATURES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"expires in|renewal failed|notAfter", re.IGNORECASE), "cert_expiry:{service}"),
]

# Metric name -> (mechanism key, direction, weight)
METRIC_SIGNATURES: dict[str, tuple[str, str, float]] = {
    "db_pool_wait_ms": ("db_pool_exhaustion", "up", 1.0),
    "db_pool_in_use": ("db_pool_exhaustion", "up", 0.6),
    "cache_hit_ratio": ("cache_stampede", "down", 1.0),
    "evictions_per_s": ("cache_stampede", "up", 0.8),
    "tls_handshake_errors": ("tls_cert_expired", "up", 1.0),
    "heap_used_mb": ("memory_leak", "up", 0.9),
    "cpu_util": ("cpu_saturation", "up", 0.35),
}

# Span-name fragments that indicate a mechanism when they dominate slow/error traces
SPAN_SIGNATURES: list[tuple[str, str]] = [
    ("acquire_connection", "db_pool_exhaustion"),
    ("tls_handshake", "tls_cert_expired"),
    ("cache.get", "cache_stampede"),
]


def catalog_prompt() -> str:
    return "\n".join(f"- {m.key}: {m.title}. {m.description}" for m in CATALOG.values())
