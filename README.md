# WarRoom

**A multi-agent incident root-cause analysis pipeline on LangGraph that stays correct when its own agents fail.**

A planner agent breaks a production incident into investigations. Four specialist agents (logs, metrics, deploys,
traces) run **in parallel**. A judge agent checks every report against the raw evidence, re-dispatches work it does
not trust, and issues a verdict with calibrated confidence. Then the project breaks its own agents on purpose: crashes,
timeouts, 503s, malformed JSON, confident hallucinations and telemetry blackouts. It shows how each failure is
contained.

[![CI](https://github.com/aashitha4/warroom/actions/workflows/ci.yml/badge.svg)](https://github.com/aashitha4/warroom/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.10%2B-blue) ![langgraph](https://img.shields.io/badge/LangGraph-1.x-purple)
![claude](https://img.shields.io/badge/LLM-Claude%20Opus%205.5-orange)

```
warroom run --scenario checkout-db-pool --chaos metrics=hallucinate --chaos traces=crash
```

```
   150ms planner    plan: 4 parallel tasks -> logs, metrics, deploys, traces
   164ms traces     attempt 1/4 failed - crash: worker process killed (exit 137, OOMKilled) while reasoning
   164ms traces     retrying in 6 ms (exp. backoff + jitter)
   170ms traces     attempt 2/4 failed - crash: worker process killed (exit 137, OOMKilled) while reasoning
   256ms traces     attempt 3/4 failed - crash: worker process killed (exit 137, OOMKilled) while reasoning
   256ms traces     circuit breaker tripped after 3 consecutive failures
   256ms traces     circuit breaker OPEN - failing fast to fallback
   256ms traces     primary reasoning exhausted -> heuristic fallback (confidence scaled to 0.57)
   412ms logs       report ready: 3 findings, confidence 0.95
   414ms metrics    report ready: 3 findings, confidence 0.97
   415ms deploys    report ready: 3 findings, confidence 0.91
   417ms judge      metrics: REJECTED, grounding 0% - cites 5 non-existent evidence IDs: DEP-999, LOG-9917,
                    MET-auth-service.heap_used_mb, TRC-c0ffee; references services not in the topology: auth-service
   417ms judge      RETRY: re-dispatching metrics in strict mode (round 2/2)
   672ms metrics    report ready: 6 findings, confidence 0.95
   674ms judge      metrics: grounded (100% of citations verified)
   801ms judge      ACCEPT WITH DEGRADED CONFIDENCE - db_pool_exhaustion / deploy:checkout-service@v2.14.0, confidence 0.81
```

The metrics agent confidently blamed a memory leak in a service that does not exist, citing evidence that does not
exist, at 0.97 confidence. The judge caught it, threw it out, and re-ran the agent. The traces agent crashed three
times, so its circuit breaker opened and a heuristic fallback took over. The final answer is correct, and it is
marked as *degraded* because part of it came from a fallback.

---

## Why incident RCA?

Root-cause analysis for production incidents is a natural fit for multi-agent systems, and failure handling matters
more here than in most domains:

* **The work really is parallel.** Logs, metrics, change history and traces are separate data sources with separate
  analysis techniques. On-call engineers already split the work this way in a real war room.
* **Agreement between specialists is evidence.** One signal is a hunch. Three independent signals pointing to the
  same mechanism is a diagnosis. The judge can measure that.
* **Being wrong is expensive.** A confident wrong root cause sends responders to roll back the wrong service while
  customers are still affected. Escalating to a human with "I'm not sure" is a *correct* output.
* **Failures are realistic.** Telemetry backends go down during incidents (often *because of* the incident), LLM
  endpoints return 503s under load, and models hallucinate plausible service names.

## Architecture

```mermaid
flowchart LR
    S([incident]) --> P[Planner<br/><i>decomposes into tasks</i>]
    P -- "Send x N (parallel)" --> L[logs agent]
    P --> M[metrics agent]
    P --> D[deploys agent]
    P --> T[traces agent]
    L & M & D & T --> A[aggregate<br/><i>fan-in</i>]
    A --> J{Judge<br/><i>grounding check<br/>+ synthesis<br/>+ confidence policy</i>}
    J -- "RETRY: Send only rejected work, strict mode" --> M
    J -- accept / degrade / escalate --> R([postmortem + trace])
```

| Component | What it does | Where |
|---|---|---|
| **Planner** | Turns the alert into one task per specialist, with objectives and initial hypotheses | `agents.planner_node` |
| **Specialists** | Each runs a deterministic analysis **tool** (log clustering, z-score anomaly detection with onset ordering, change correlation, span attribution), then an LLM reasons over the compact, evidence-cited digest | `tools.py`, `agents.worker_node` |
| **Fan-out / fan-in** | LangGraph `Send` API for dynamic parallelism; a reducer merges per-task outcomes | `agents.fan_out`, `PipelineState` |
| **Judge** | Verifies every citation against the evidence store, re-dispatches rejected work, synthesizes the root cause, and runs the confidence policy | `agents.judge_node` |
| **Reasoner** | `ClaudeReasoner` (Anthropic SDK, structured outputs into Pydantic contracts) or `OfflineReasoner` (deterministic, no key needed); both implement the same interface | `llm.py` |
| **Resilience layer** | Error taxonomy, hard timeouts with cooperative cancellation, exponential backoff with jitter, per-agent circuit breakers | `resilience.py` |
| **Chaos monkey** | Injects 8 failure modes into any agent | `chaos.py` |

## What happens when an agent fails

Each failure mode is a real failure of LLM agents in production, and each one exercises a different defence:

| Fault (`--chaos agent=mode`) | What the agent does | How WarRoom handles it | Outcome |
|---|---|---|---|
| `crash` | Raises on every attempt | Retry with backoff, then the **circuit breaker** opens and fails fast, then a **heuristic fallback** runs on the tool digest | Correct, marked `degrade` |
| `timeout` | Hangs | A **hard deadline** with a cancel signal; the hung call is abandoned, then retry, breaker and fallback | Correct, marked `degrade` |
| `flaky` | 503 twice, then succeeds | Classified as **transient**; exponential backoff with full jitter | Correct, `accept` |
| `malformed` | Returns truncated JSON | **Pydantic schema validation** rejects it as `invalid_output`; retried | Correct, `accept` |
| `hallucinate` | Well-formed, confident (0.97) report citing invented evidence and a non-existent service | The judge's **grounding check** finds the citations are fabricated, rejects the report, and **re-dispatches only that agent** in strict mode | Correct, `accept` |
| `hallucinate-persistent` | Fabricates on every round | Rejected twice, then **quarantined**; the verdict is built without it and confidence drops for missing coverage | Correct, marked `degrade` |
| `blackout` | Its telemetry source is down | Classified **non-retryable** (retrying wastes time during an incident); no fallback is possible without data; recorded as **missing coverage** | Correct mechanism, trigger reported as `unknown` instead of guessed |
| `judge=crash` | The judge itself fails | A deterministic **evidence-weighted vote** produces the verdict | Correct, marked `degrade` |
| `planner=crash` | The planner itself fails | Falls back to the default **runbook plan** | Correct |
| 3 of 4 agents down | | **Quorum** check (default 50%) fails | `escalate` to a human |

The rule behind all of this: **the LLM proposes, code decides.** The judge LLM proposes a root cause and a raw
confidence. Deterministic policy then:

* refuses mechanisms that are not in the failure catalog and triggers that no surviving report supports,
* discounts confidence for coverage (missing specialists), agreement (how many independent specialists support the
  mechanism), degradation (reports that came from a fallback) and an unknown trigger,
* chooses `accept`, `degrade` (right answer, reduced trust) or `escalate`.

## Evaluation: resilient vs naive

`warroom eval` runs **3 incidents x 12 fault profiles**. Each run goes through the resilient pipeline and through a
*naive* baseline that is typical of a first-draft multi-agent system (one attempt, no fallback, trusts every report,
no quorum, reports the judge's raw confidence).

| Pipeline | Mechanism accuracy | Trigger accuracy | **Wrong answers shipped** | Escalations | Avg. confidence of wrong answers shipped |
|---|---|---|---|---|---|
| resilient | 92% | 69% | **0** | 3 | n/a |
| naive | 67% | 44% | **3** | 9 | 0.76 |

*Wrong answer shipped* = wrong root-cause mechanism **and** no escalation to a human.

| Fault profile | Resilient | Naive |
|---|---|---|
| baseline | 3/3 correct, accept | 3/3 correct, accept |
| worker crash / timeout | 3/3 correct, **degrade** | 3/3 correct, accept *(cannot tell it lost an agent)* |
| hallucination (persistent, 1 agent) | 3/3 correct, degrade | 3/3 correct, accept |
| **two agents hallucinate** | **3/3 correct**, degrade | **0/3**: accepts "memory leak in auth-service" |
| judge crash | 3/3 correct, degrade | 0/3, no verdict |
| cascading failure (2 blackouts + crash) | 3/3 correct, degrade | 0/3, no verdict |
| total blackout | escalate | escalate |

Things worth noticing:

* With **one** bad agent, the naive pipeline still gets the right answer because the other agents outvote it. It
  just does not *know* anything went wrong, and it reports full confidence. With **two** colluding hallucinations it
  confidently ships a root cause for a service that does not exist.
* The resilient pipeline's lower trigger accuracy is deliberate: when the deploys agent is blacked out, it says
  `trigger: unknown` instead of guessing.
* Full per-run results are in [`docs/EVAL.md`](docs/EVAL.md). A generated postmortem, including a Mermaid diagram of
  what actually executed, is in [`docs/sample-postmortem.md`](docs/sample-postmortem.md).

## Quickstart

```bash
git clone https://github.com/aashitha4/warroom && cd warroom
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

warroom scenarios                                     # list the incidents
warroom run --scenario payments-tls-expiry            # healthy run
warroom run --scenario checkout-db-pool --chaos metrics=hallucinate --chaos traces=crash --show-truth
warroom run --scenario catalog-cache-stampede --chaos deploys=blackout --chaos logs=timeout
warroom run --scenario checkout-db-pool --chaos logs=blackout --chaos metrics=blackout --chaos traces=blackout
warroom run --scenario checkout-db-pool --chaos logs=hallucinate-persistent --chaos traces=hallucinate-persistent --naive
warroom eval --write docs/EVAL.md                     # the full chaos matrix
warroom graph                                         # LangGraph topology as Mermaid
pytest -q
```

Each `run` writes `runs/<incident>-<timestamp>/postmortem.md` (verdict, confidence breakdown, agent health table,
execution-path diagram, failure log, verified evidence, ruled-out changes, remediation, timeline) and `trace.json`
(the complete final graph state).

### Running with Claude

With no API key, everything runs on the deterministic `OfflineReasoner`, so the demo, the tests and CI need no
credentials and cost nothing. To use Claude as the reasoning engine:

```bash
ant auth login            # or: export ANTHROPIC_API_KEY=...
warroom --backend claude run --scenario checkout-db-pool --chaos metrics=hallucinate
```

The default model is `claude-opus-5-5` (override with `--model` or `WARROOM_MODEL`). Each agent call uses structured
outputs (`messages.parse` into the same Pydantic contracts), effort `medium` for specialists and `high` for the
planner and judge, and server-side refusal fallbacks. A refusal is classified as non-retryable. The chaos layer wraps
the real model calls, so every failure scenario also runs against Claude. `warroom eval` with the Claude backend
asks for `--yes` first because it makes many API calls.

## The incidents

All three are synthetic and deterministic (seeded): about 670-910 log lines, 25-27 one-minute metric series, change
history and 120 distributed traces each. Each one includes **red herrings**.

| Scenario | What actually happened | Red herring |
|---|---|---|
| `checkout-db-pool` (SEV1) | Deploy `checkout-service v2.14.0` halved the Hikari pool and added an N+1 inventory lookup. Threads block on `acquire_connection`; the database itself gets *less* busy | Notification deploy earlier; search deploy *after* onset |
| `catalog-cache-stampede` (SEV2) | Config change cut product-cache TTL from 3600s to 30s. Hit ratio fell from 97% to 41%, evictions rose 180x, Postgres CPU reached 97% | Postgres CPU saturation (a symptom, not the cause); payments deploy |
| `payments-tls-expiry` (SEV1) | cert-manager renewal failed (ACME DNS-01 timeouts) and the payments-gateway certificate expired at 14:30:00 | Search deploy 6 minutes before onset with its own CPU bump |

Ground truth is stored apart from the data and is only read by tests and the eval.

## Design decisions

* **Tools crunch numbers, LLMs reason.** Specialists never see 900 raw log lines. Deterministic tools produce
  compact digests in which every fact carries an evidence ID. This keeps prompts small, makes the cost predictable and
  makes every claim checkable.
* **Grounding is checked in code, not by another LLM.** Evidence IDs either exist in the store or they don't. A
  second LLM asked "is this hallucinated?" can be fooled by the same fluent text that fooled the first.
* **Errors are classified before they are retried.** Timeouts, 503s, crashes and invalid output are worth retrying.
  A dead data source or a refusal is not. Retrying them only burns time while customers are affected.
* **Partial retries.** On rejection the judge re-dispatches only the failing specialists (`Send` to the rejected
  tasks). Results that were already accepted are kept.
* **Degraded is a first-class outcome.** `accept`, `degrade` and `escalate` give responders a direct signal of how
  much to trust the answer, which a single "confidence 0.81" number does not.
* **Ablations are part of the design.** `Settings.naive()` switches the safety net off, so its value is measured
  rather than assumed.

## Project layout

```
src/warroom/
  graph.py        LangGraph topology (StateGraph, Send fan-out, conditional re-dispatch)
  agents.py       planner / worker / aggregate / judge nodes, resilient_call, confidence policy
  llm.py          ClaudeReasoner (Anthropic SDK structured outputs) + OfflineReasoner
  tools.py        log clustering, metric anomaly detection, change correlation, span attribution
  resilience.py   error taxonomy, timeouts, backoff, circuit breaker
  chaos.py        fault injection (8 modes)
  scenarios.py    synthetic incidents with evidence IDs and ground truth
  knowledge.py    failure-mode catalog and signal signatures
  schemas.py      Pydantic contracts between agents
  report.py       postmortem Markdown + Mermaid execution path + JSON trace
  evaluation.py   chaos matrix, resilient vs naive
tests/            pipeline behaviour under every fault, unit tests, Claude wire-format test
```

## Limitations and next steps

* The incidents are synthetic. The next step is adapters for real telemetry backends (Loki, Prometheus, Tempo,
  GitHub deployments) behind the same tool interface.
* The offline reasoner is rule-based. It makes the system's *control flow* fully testable, but it is not a
  substitute for evaluating reasoning quality with a live model on more varied incidents.
* Circuit breakers live for one run. A long-running service would share them across incidents (for example, in
  Redis) and persist graph state with a LangGraph checkpointer, so an investigation can resume after a crash.

## License

MIT
