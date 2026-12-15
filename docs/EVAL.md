# Chaos evaluation

Backend: `offline`. 36 (scenario x fault profile) cells, each run through the **resilient** pipeline and through a **naive** baseline (one attempt, no fallback, no grounding check, no quorum).

| Pipeline | Mechanism accuracy | Trigger accuracy | Wrong answers shipped | Escalations | Avg. confidence of wrong answers shipped |
|---|---|---|---|---|---|
| resilient | 92% | 69% | **0** | 3 | n/a |
| naive | 67% | 44% | **3** | 9 | 0.76 |

*Wrong answer shipped* = wrong root-cause mechanism **and** no escalation to a human.

## Every run

| Scenario | Fault profile | Pipeline | Decision | Mechanism | Trigger | Confidence | Rounds |
|---|---|---|---|---|---|---|---|
| checkout-db-pool | baseline | resilient | accept | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.95 | 1 |
| checkout-db-pool | baseline | naive | accept | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.95 | 1 |
| checkout-db-pool | worker crash | resilient | degrade | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.81 | 1 |
| checkout-db-pool | worker crash | naive | accept | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.95 | 1 |
| checkout-db-pool | worker timeout | resilient | degrade | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.81 | 1 |
| checkout-db-pool | worker timeout | naive | accept | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.95 | 1 |
| checkout-db-pool | flaky upstream (503s) | resilient | accept | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.95 | 1 |
| checkout-db-pool | flaky upstream (503s) | naive | accept | OK `db_pool_exhaustion` | - `unknown` | 0.95 | 1 |
| checkout-db-pool | malformed output | resilient | accept | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.95 | 1 |
| checkout-db-pool | malformed output | naive | accept | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.95 | 1 |
| checkout-db-pool | hallucination (transient) | resilient | accept | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.95 | 2 |
| checkout-db-pool | hallucination (transient) | naive | accept | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.78 | 1 |
| checkout-db-pool | hallucination (persistent) | resilient | degrade | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.85 | 2 |
| checkout-db-pool | hallucination (persistent) | naive | accept | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.78 | 1 |
| checkout-db-pool | two agents hallucinate | resilient | degrade | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.76 | 2 |
| checkout-db-pool | two agents hallucinate | naive | accept | WRONG `memory_leak` | WRONG `deploy:auth-service@v9.4.0` | 0.78 | 1 |
| checkout-db-pool | telemetry blackout | resilient | degrade | OK `db_pool_exhaustion` | - `unknown` | 0.73 | 1 |
| checkout-db-pool | telemetry blackout | naive | accept | OK `db_pool_exhaustion` | - `unknown` | 0.95 | 1 |
| checkout-db-pool | judge crash | resilient | degrade | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.95 | 1 |
| checkout-db-pool | judge crash | naive | escalate | WRONG `unknown` | - `unknown` | 0.00 | 1 |
| checkout-db-pool | cascading failure | resilient | degrade | OK `db_pool_exhaustion` | OK `deploy:checkout-service@v2.14.0` | 0.65 | 1 |
| checkout-db-pool | cascading failure | naive | escalate | WRONG `unknown` | - `unknown` | 0.10 | 1 |
| checkout-db-pool | total blackout | resilient | escalate | WRONG `unknown` | - `unknown` | 0.03 | 1 |
| checkout-db-pool | total blackout | naive | escalate | WRONG `unknown` | - `unknown` | 0.10 | 1 |
| catalog-cache-stampede | baseline | resilient | accept | OK `cache_stampede` | OK `deploy:catalog-service@cfg-8812` | 0.89 | 1 |
| catalog-cache-stampede | baseline | naive | accept | OK `cache_stampede` | OK `deploy:catalog-service@cfg-8812` | 0.89 | 1 |
| catalog-cache-stampede | worker crash | resilient | degrade | OK `cache_stampede` | OK `deploy:catalog-service@cfg-8812` | 0.75 | 1 |
| catalog-cache-stampede | worker crash | naive | accept | OK `cache_stampede` | OK `deploy:catalog-service@cfg-8812` | 0.87 | 1 |
| catalog-cache-stampede | worker timeout | resilient | degrade | OK `cache_stampede` | OK `deploy:catalog-service@cfg-8812` | 0.75 | 1 |
| catalog-cache-stampede | worker timeout | naive | accept | OK `cache_stampede` | - `unknown` | 0.88 | 1 |
| catalog-cache-stampede | flaky upstream (503s) | resilient | accept | OK `cache_stampede` | OK `deploy:catalog-service@cfg-8812` | 0.89 | 1 |
| catalog-cache-stampede | flaky upstream (503s) | naive | accept | OK `cache_stampede` | - `unknown` | 0.89 | 1 |
| catalog-cache-stampede | malformed output | resilient | accept | OK `cache_stampede` | OK `deploy:catalog-service@cfg-8812` | 0.89 | 1 |
| catalog-cache-stampede | malformed output | naive | accept | OK `cache_stampede` | OK `deploy:catalog-service@cfg-8812` | 0.95 | 1 |
| catalog-cache-stampede | hallucination (transient) | resilient | accept | OK `cache_stampede` | OK `deploy:catalog-service@cfg-8812` | 0.89 | 2 |
| catalog-cache-stampede | hallucination (transient) | naive | accept | OK `cache_stampede` | OK `deploy:catalog-service@cfg-8812` | 0.76 | 1 |
| catalog-cache-stampede | hallucination (persistent) | resilient | degrade | OK `cache_stampede` | - `unknown` | 0.67 | 2 |
| catalog-cache-stampede | hallucination (persistent) | naive | accept | OK `cache_stampede` | - `unknown` | 0.76 | 1 |
| catalog-cache-stampede | two agents hallucinate | resilient | degrade | OK `cache_stampede` | - `unknown` | 0.56 | 2 |
| catalog-cache-stampede | two agents hallucinate | naive | accept | WRONG `memory_leak` | WRONG `deploy:auth-service@v9.4.0` | 0.73 | 1 |
| catalog-cache-stampede | telemetry blackout | resilient | degrade | OK `cache_stampede` | - `unknown` | 0.68 | 1 |
| catalog-cache-stampede | telemetry blackout | naive | accept | OK `cache_stampede` | - `unknown` | 0.89 | 1 |
| catalog-cache-stampede | judge crash | resilient | degrade | OK `cache_stampede` | OK `deploy:catalog-service@cfg-8812` | 0.89 | 1 |
| catalog-cache-stampede | judge crash | naive | escalate | WRONG `unknown` | - `unknown` | 0.00 | 1 |
| catalog-cache-stampede | cascading failure | resilient | degrade | OK `cache_stampede` | - `unknown` | 0.55 | 1 |
| catalog-cache-stampede | cascading failure | naive | escalate | WRONG `unknown` | - `unknown` | 0.10 | 1 |
| catalog-cache-stampede | total blackout | resilient | escalate | WRONG `unknown` | - `unknown` | 0.03 | 1 |
| catalog-cache-stampede | total blackout | naive | escalate | WRONG `unknown` | - `unknown` | 0.10 | 1 |
| payments-tls-expiry | baseline | resilient | accept | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.92 | 1 |
| payments-tls-expiry | baseline | naive | accept | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.92 | 1 |
| payments-tls-expiry | worker crash | resilient | degrade | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.77 | 1 |
| payments-tls-expiry | worker crash | naive | accept | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.90 | 1 |
| payments-tls-expiry | worker timeout | resilient | degrade | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.77 | 1 |
| payments-tls-expiry | worker timeout | naive | accept | OK `tls_cert_expired` | - `unknown` | 0.90 | 1 |
| payments-tls-expiry | flaky upstream (503s) | resilient | accept | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.92 | 1 |
| payments-tls-expiry | flaky upstream (503s) | naive | accept | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.92 | 1 |
| payments-tls-expiry | malformed output | resilient | accept | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.92 | 1 |
| payments-tls-expiry | malformed output | naive | accept | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.95 | 1 |
| payments-tls-expiry | hallucination (transient) | resilient | accept | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.92 | 2 |
| payments-tls-expiry | hallucination (transient) | naive | accept | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.78 | 1 |
| payments-tls-expiry | hallucination (persistent) | resilient | degrade | OK `tls_cert_expired` | - `unknown` | 0.69 | 2 |
| payments-tls-expiry | hallucination (persistent) | naive | accept | OK `tls_cert_expired` | - `unknown` | 0.76 | 1 |
| payments-tls-expiry | two agents hallucinate | resilient | degrade | OK `tls_cert_expired` | - `unknown` | 0.58 | 2 |
| payments-tls-expiry | two agents hallucinate | naive | accept | WRONG `memory_leak` | WRONG `deploy:auth-service@v9.4.0` | 0.76 | 1 |
| payments-tls-expiry | telemetry blackout | resilient | degrade | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.82 | 1 |
| payments-tls-expiry | telemetry blackout | naive | accept | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.92 | 1 |
| payments-tls-expiry | judge crash | resilient | degrade | OK `tls_cert_expired` | OK `cert_expiry:payments-gateway` | 0.92 | 1 |
| payments-tls-expiry | judge crash | naive | escalate | WRONG `unknown` | - `unknown` | 0.00 | 1 |
| payments-tls-expiry | cascading failure | resilient | degrade | OK `tls_cert_expired` | - `unknown` | 0.55 | 1 |
| payments-tls-expiry | cascading failure | naive | escalate | WRONG `unknown` | - `unknown` | 0.10 | 1 |
| payments-tls-expiry | total blackout | resilient | escalate | WRONG `unknown` | - `unknown` | 0.03 | 1 |
| payments-tls-expiry | total blackout | naive | escalate | WRONG `unknown` | - `unknown` | 0.10 | 1 |
