"""Synthetic but realistic production incidents.

Each scenario is generated deterministically (seeded RNG) and contains:
  * logs    - background noise plus the incident's error signatures
  * metrics - one-minute series per service, with baselines and anomalies
  * deploys - change history, including deliberate red herrings
  * traces  - sampled distributed traces, healthy and failing

Every record gets a stable evidence ID (LOG-0042, MET-svc.metric, DEP-102,
TRC-1a2b3c). Agents must cite these IDs; the judge verifies that they exist.
The ground truth is stored separately and is only used by tests and the eval.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .schemas import Incident

T0 = datetime(2026, 12, 14, 14, 0, 0, tzinfo=timezone.utc)
WINDOW_MIN = 60
ONSET_MIN = 30

SERVICES = [
    "api-gateway",
    "checkout-service",
    "payments-gateway",
    "catalog-service",
    "search-service",
    "notification-service",
    "postgres-main",
    "redis-cache",
]


def ts(minute: float) -> str:
    return (T0 + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class GroundTruth:
    mechanism: str
    trigger: str
    red_herrings: list[str]


@dataclass
class Scenario:
    key: str
    incident: Incident
    logs: list[dict] = field(default_factory=list)
    metrics: dict[str, list[float]] = field(default_factory=dict)  # "svc.metric" -> 60 values
    deploys: list[dict] = field(default_factory=list)
    traces: list[dict] = field(default_factory=list)
    truth: GroundTruth | None = None

    # ------------------------------------------------------------------ evidence store
    def evidence_index(self) -> dict[str, dict]:
        idx: dict[str, dict] = {}
        for rec in self.logs:
            idx[rec["id"]] = {"source": "logs", **rec}
        for name, values in self.metrics.items():
            idx[f"MET-{name}"] = {"source": "metrics", "id": f"MET-{name}", "series": name, "values": values}
        for rec in self.deploys:
            idx[rec["id"]] = {"source": "deploys", **rec}
        for rec in self.traces:
            idx[rec["id"]] = {"source": "traces", **rec}
        return idx


# ---------------------------------------------------------------------------- builders


class _Builder:
    def __init__(self, key: str, seed: int):
        self.rng = random.Random(seed)
        self.key = key
        self._log_n = 0
        self.logs: list[dict] = []
        self.metrics: dict[str, list[float]] = {}
        self.deploys: list[dict] = []
        self.traces: list[dict] = []

    # logs ---------------------------------------------------------------
    def log(self, minute: float, service: str, level: str, msg: str) -> None:
        self._log_n += 1
        self.logs.append({"id": f"LOG-{self._log_n:04d}", "ts": ts(minute), "minute": minute,
                          "service": service, "level": level, "msg": msg})

    def background_logs(self, per_min: int = 3) -> None:
        templates = [
            ("api-gateway", "INFO", "GET /api/v1/products 200 in {n}ms"),
            ("checkout-service", "INFO", "order {id} created for customer c-{n}"),
            ("search-service", "INFO", "query served from index shard-{s} in {n}ms"),
            ("notification-service", "INFO", "email batch {id} dispatched ({s} recipients)"),
            ("catalog-service", "INFO", "product {id} served"),
            ("payments-gateway", "INFO", "charge {id} authorized"),
            ("search-service", "WARN", "index shard-{s} merge took {n}ms"),
        ]
        for minute in range(WINDOW_MIN):
            for _ in range(per_min):
                svc, lvl, tpl = self.rng.choice(templates)
                self.log(minute + self.rng.random(), svc, lvl, tpl.format(
                    n=self.rng.randint(5, 90), id=f"{self.rng.randint(10**5, 10**6):x}", s=self.rng.randint(1, 12)))

    def burst(self, start: float, end: float, per_min: float, service: str, level: str, tpl: str) -> None:
        minute = start
        while minute < end:
            count = int(per_min) + (1 if self.rng.random() < per_min % 1 else 0)
            for _ in range(count):
                self.log(minute + self.rng.random(), service, level, tpl.format(
                    n=self.rng.randint(1, 9999), id=f"{self.rng.randint(10**5, 10**6):x}",
                    ms=self.rng.randint(1500, 3100)))
            minute += 1

    # metrics ------------------------------------------------------------
    def series(self, name: str, base: float, noise: float, *, at: int | None = None, to: float | None = None,
               ramp: int = 2, clamp: tuple[float, float] | None = None) -> None:
        values = []
        for m in range(WINDOW_MIN):
            target = base
            if at is not None and to is not None and m >= at:
                frac = min(1.0, (m - at + 1) / ramp)
                target = base + (to - base) * frac
            v = target + self.rng.gauss(0, noise)
            if clamp:
                v = max(clamp[0], min(clamp[1], v))
            values.append(round(v, 3))
        self.metrics[name] = values

    def healthy_service_metrics(self, svc: str, p99: float = 120) -> None:
        self.series(f"{svc}.latency_p99_ms", p99, p99 * 0.06)
        self.series(f"{svc}.error_rate", 0.002, 0.0006, clamp=(0, 1))
        self.series(f"{svc}.cpu_util", 0.35, 0.03, clamp=(0, 1))

    # deploys ------------------------------------------------------------
    def deploy(self, did: str, minute: float, service: str, version: str, author: str, summary: str,
               kind: str = "deploy") -> None:
        self.deploys.append({"id": did, "ts": ts(minute), "minute": minute, "service": service, "version": version,
                             "author": author, "kind": kind, "summary": summary})

    # traces -------------------------------------------------------------
    def trace(self, minute: float, root: str, spans: list[dict]) -> None:
        tid = f"TRC-{self.rng.getrandbits(24):06x}"
        self.traces.append({"id": tid, "ts": ts(minute), "minute": minute, "root": root,
                            "duration_ms": round(sum(s["duration_ms"] for s in spans), 1),
                            "error": any(s.get("error") for s in spans), "spans": spans})

    def build(self, incident: Incident, truth: GroundTruth) -> Scenario:
        self.logs.sort(key=lambda r: r["minute"])
        for i, rec in enumerate(self.logs, 1):  # renumber so IDs follow time order
            rec["id"] = f"LOG-{i:04d}"
        return Scenario(self.key, incident, self.logs, self.metrics, self.deploys, self.traces, truth)


def _span(name: str, service: str, ms: float, error: str | None = None, **attrs) -> dict:
    span = {"name": name, "service": service, "duration_ms": round(ms, 1)}
    if error:
        span["error"] = error
    span.update(attrs)
    return span


# ---------------------------------------------------------------------------- scenario 1


def checkout_db_pool() -> Scenario:
    b = _Builder("checkout-db-pool", seed=7)
    b.background_logs()
    onset = ONSET_MIN - 2  # deploy at 27, pool saturates at 28
    b.deploy("DEP-101", 6, "notification-service", "v1.3.0", "m.okafor", "Switch email provider SDK to v4")
    b.deploy("DEP-102", 27, "checkout-service", "v2.14.0", "j.lindqvist",
             "Refactor OrderRepository; per-item inventory lookup in order validation; "
             "config: hikari.maximumPoolSize 20 -> 10")
    b.deploy("DEP-103", 45, "search-service", "v5.2.0", "p.ramos", "Tune BM25 boosts for brand queries")

    b.burst(onset, WINDOW_MIN, 9, "checkout-service", "ERROR",
            "HikariPool-1 - Connection is not available, request timed out after 3000ms")
    b.burst(onset, WINDOW_MIN, 3, "checkout-service", "WARN",
            "Slow request POST /checkout: inventory lookups=14 elapsed={ms}ms")
    b.burst(onset + 1, WINDOW_MIN, 5, "api-gateway", "ERROR", "upstream checkout-service returned 503 (request {id})")

    for svc in SERVICES:
        if svc not in ("checkout-service", "api-gateway"):
            b.healthy_service_metrics(svc)
    b.series("checkout-service.latency_p99_ms", 310, 20, at=onset, to=4200)
    b.series("checkout-service.error_rate", 0.002, 0.0006, at=onset, to=0.18, clamp=(0, 1))
    b.series("checkout-service.cpu_util", 0.42, 0.03, clamp=(0, 1))
    b.series("checkout-service.db_pool_in_use", 11, 1.2, at=27, to=10, clamp=(0, 20))
    b.series("checkout-service.db_pool_wait_ms", 2, 0.6, at=onset, to=2800, clamp=(0, 5000))
    b.series("api-gateway.latency_p99_ms", 180, 10, at=onset + 1, to=3400)
    b.series("api-gateway.error_rate", 0.001, 0.0004, at=onset + 1, to=0.09, clamp=(0, 1))
    b.series("api-gateway.cpu_util", 0.30, 0.02, clamp=(0, 1))
    b.series("postgres-main.active_connections", 52, 3, at=27, to=34)  # DB is *less* busy: a strong clue

    for m in range(WINDOW_MIN):
        for _ in range(2):
            if m >= onset:
                b.trace(m + b.rng.random(), "POST /checkout", [
                    _span("gateway.route", "api-gateway", 3),
                    _span("checkout.handler", "checkout-service", 15),
                    _span("checkout.db.acquire_connection", "checkout-service", b.rng.uniform(2400, 3000),
                          error="Connection is not available, request timed out after 3000ms"),
                    _span("postgres.query", "postgres-main", b.rng.uniform(4, 12)),
                ])
            else:
                b.trace(m + b.rng.random(), "POST /checkout", [
                    _span("gateway.route", "api-gateway", 3),
                    _span("checkout.handler", "checkout-service", 18),
                    _span("checkout.db.acquire_connection", "checkout-service", b.rng.uniform(0.5, 3)),
                    _span("postgres.query", "postgres-main", b.rng.uniform(4, 12)),
                ])

    incident = Incident(
        id="INC-4471", title="Checkout failing with 503s", severity="SEV1", started_at=ts(ONSET_MIN),
        alert="checkout-service error_rate > 5% for 2m; api-gateway p99 > 2s",
        affected_services=["checkout-service", "api-gateway"],
        customer_impact="~18% of checkout attempts failing; revenue impacting")
    return b.build(incident, GroundTruth("db_pool_exhaustion", "deploy:checkout-service@v2.14.0",
                                         ["deploy:notification-service@v1.3.0"]))


# ---------------------------------------------------------------------------- scenario 2


def catalog_cache_stampede() -> Scenario:
    b = _Builder("catalog-cache-stampede", seed=11)
    b.background_logs()
    onset = 27
    b.deploy("DEP-201", 12, "payments-gateway", "v3.1.4", "a.chen", "Retry idempotency keys on 409")
    b.deploy("DEP-202", 26, "catalog-service", "cfg-8812", "r.iyer",
             "config: redis TTL for product:* keys 3600s -> 30s; maxmemory-policy volatile-lru -> allkeys-lru",
             kind="config")

    b.burst(onset, WINDOW_MIN, 14, "catalog-service", "WARN", "cache miss for key product:{n}, loading from db")
    b.burst(onset + 2, WINDOW_MIN, 4, "postgres-main", "WARN",
            "LOG: duration: {ms} ms statement: SELECT * FROM products WHERE id = $1")
    b.burst(onset + 3, WINDOW_MIN, 3, "catalog-service", "ERROR", "query timeout after 2000ms (product {n})")
    b.burst(onset + 4, WINDOW_MIN, 2, "search-service", "ERROR", "catalog enrichment failed: upstream timeout")

    for svc in SERVICES:
        if svc not in ("catalog-service", "search-service", "postgres-main"):
            b.healthy_service_metrics(svc)
    b.series("catalog-service.latency_p99_ms", 120, 8, at=onset, to=2600)
    b.series("catalog-service.error_rate", 0.002, 0.0005, at=onset + 3, to=0.07, clamp=(0, 1))
    b.series("catalog-service.cpu_util", 0.40, 0.03, at=onset, to=0.55, clamp=(0, 1))
    b.series("search-service.latency_p99_ms", 210, 12, at=onset + 3, to=1900)
    b.series("search-service.error_rate", 0.001, 0.0004, at=onset + 4, to=0.04, clamp=(0, 1))
    b.series("search-service.cpu_util", 0.33, 0.03, clamp=(0, 1))
    b.series("redis-cache.cache_hit_ratio", 0.97, 0.004, at=onset, to=0.41, clamp=(0, 1))
    b.series("redis-cache.evictions_per_s", 5, 1.5, at=onset, to=900, clamp=(0, 5000))
    b.series("postgres-main.cpu_util", 0.35, 0.03, at=onset + 1, to=0.97, clamp=(0, 1))
    b.series("postgres-main.active_connections", 40, 3, at=onset + 1, to=190)
    b.series("postgres-main.latency_p99_ms", 8, 1, at=onset + 1, to=1850)
    b.series("postgres-main.error_rate", 0.0, 0.0002, clamp=(0, 1))

    for m in range(WINDOW_MIN):
        for _ in range(2):
            miss = m >= onset and b.rng.random() < 0.6
            b.trace(m + b.rng.random(), "GET /products/{id}", [
                _span("gateway.route", "api-gateway", 3),
                _span("catalog.cache.get", "redis-cache", 0.8, cache_hit=not miss),
                *([_span("catalog.db.query", "postgres-main", b.rng.uniform(900, 2000) if m >= onset + 1 else 40,
                         error="query timeout after 2000ms" if b.rng.random() < 0.15 else None)] if miss else []),
                _span("catalog.render", "catalog-service", 6),
            ])

    incident = Incident(
        id="INC-4502", title="Product pages and search slow", severity="SEV2", started_at=ts(onset + 1),
        alert="catalog-service p99 > 1s for 3m; search-service p99 > 1s",
        affected_services=["catalog-service", "search-service"],
        customer_impact="Product pages take 2-3s to load; search results degraded")
    return b.build(incident, GroundTruth("cache_stampede", "deploy:catalog-service@cfg-8812",
                                         ["deploy:payments-gateway@v3.1.4", "cpu_saturation"]))


# ---------------------------------------------------------------------------- scenario 3


def payments_tls_expiry() -> Scenario:
    b = _Builder("payments-tls-expiry", seed=23)
    b.background_logs()
    onset = ONSET_MIN
    b.deploy("DEP-301", 2, "checkout-service", "v2.13.9", "j.lindqvist", "Copy change on order confirmation page")
    b.deploy("DEP-302", 24, "search-service", "v5.2.1", "p.ramos", "Upgrade Lucene to 10.2; reindex warm-up job")

    b.log(1.5, "cert-manager", "WARN",
          "certificate payments-gateway/api-payments-internal expires in 28m (notAfter=2026-12-14T14:30:00Z)")
    b.log(10.2, "cert-manager", "ERROR",
          "renewal failed for payments-gateway/api-payments-internal: ACME DNS-01 challenge timed out")
    b.log(20.4, "cert-manager", "ERROR",
          "renewal failed for payments-gateway/api-payments-internal: ACME DNS-01 challenge timed out")
    b.burst(onset, WINDOW_MIN, 10, "payments-gateway", "ERROR",
            "tls handshake failed: x509: certificate has expired or is not yet valid (conn {id})")
    b.burst(onset, WINDOW_MIN, 6, "checkout-service", "ERROR", "payment authorization failed: upstream connect error (order {id})")
    b.burst(24, 29, 2, "search-service", "WARN", "reindex warm-up: shard-{n} cold, serving from replica")

    for svc in SERVICES:
        if svc not in ("payments-gateway", "checkout-service", "search-service"):
            b.healthy_service_metrics(svc)
    b.series("payments-gateway.tls_handshake_errors", 0, 0.3, at=onset, to=120, ramp=1, clamp=(0, 1000))
    b.series("payments-gateway.error_rate", 0.001, 0.0004, at=onset, to=0.64, ramp=1, clamp=(0, 1))
    b.series("payments-gateway.latency_p99_ms", 95, 6)
    b.series("payments-gateway.cpu_util", 0.28, 0.02, clamp=(0, 1))
    b.series("checkout-service.error_rate", 0.002, 0.0006, at=onset, to=0.41, ramp=1, clamp=(0, 1))
    b.series("checkout-service.latency_p99_ms", 300, 18)
    b.series("checkout-service.cpu_util", 0.40, 0.03, clamp=(0, 1))
    b.series("search-service.cpu_util", 0.33, 0.03, at=24, to=0.61, clamp=(0, 1))  # red herring
    b.series("search-service.latency_p99_ms", 210, 12, at=24, to=330)
    b.series("search-service.error_rate", 0.001, 0.0004, clamp=(0, 1))

    for m in range(WINDOW_MIN):
        for _ in range(2):
            failing = m >= onset
            b.trace(m + b.rng.random(), "POST /checkout", [
                _span("gateway.route", "api-gateway", 3),
                _span("checkout.handler", "checkout-service", 20),
                _span("payments.tls_handshake", "payments-gateway", b.rng.uniform(2, 6),
                      error="x509: certificate has expired or is not yet valid" if failing else None),
                *([] if failing else [_span("payments.authorize", "payments-gateway", b.rng.uniform(40, 90))]),
            ])

    incident = Incident(
        id="INC-4519", title="Payments failing at checkout", severity="SEV1", started_at=ts(onset + 1),
        alert="payments-gateway error_rate > 20%; checkout-service error_rate > 5%",
        affected_services=["payments-gateway", "checkout-service"],
        customer_impact="~40% of orders cannot be paid; card authorizations failing")
    return b.build(incident, GroundTruth("tls_cert_expired", "cert_expiry:payments-gateway",
                                         ["deploy:search-service@v5.2.1"]))


SCENARIOS = {
    "checkout-db-pool": checkout_db_pool,
    "catalog-cache-stampede": catalog_cache_stampede,
    "payments-tls-expiry": payments_tls_expiry,
}


def load(key: str) -> Scenario:
    try:
        return SCENARIOS[key]()
    except KeyError:
        raise SystemExit(f"unknown scenario '{key}'. choose from: {', '.join(SCENARIOS)}") from None
