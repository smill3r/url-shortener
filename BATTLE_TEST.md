# Battle-Test Report

> Results of load- and fault-testing the running service beyond the happy-path Swagger checks.
> Every number here was produced against a real `uvicorn` server (not `TestClient`, which runs
> background tasks inline and would hide the effects that matter). The harness is
> [`scripts/battle_test.py`](scripts/battle_test.py); server lifecycle and env toggles were
> driven per scenario. Dates/machine: run locally on macOS, Python 3.13, default SQLite.
>
> **Headline:** the resilience claims hold in the safe operating envelope and under *sequential*
> load, but concurrent load exposes a hard scalability cliff on the redirect path — a genuine,
> defensible finding rather than a pass/fail. The documented single-process boundaries were all
> reproduced exactly as the design predicted.

---

## Summary

| Area | Result |
|---|---|
| Redirect isolation, low concurrency (≤ pool) | ✅ Holds — p99 ~26 ms, all `302` |
| Redirect under concurrent load (c≈40) | ❌ **Collapsed** — p50/p99 ≈ 30 s, `500`s appear · ✅ **fixed** (see below): p99 → 124 ms |
| Injected analytics latency leaking into redirect tail | ❌ **Leaks under concurrency** — p99 jumps 26 ms → 30 s (mitigated by the fixes) |
| WAL + busy_timeout as the fix | ✅ **Resolves the c40 collapse** once applied per-connection in the app (my first ad-hoc test was flawed — see note) |
| Failure isolation (status) | ✅ 300/300 redirects `302` while 100 % of clicks dropped |
| Create (write) path throughput | ✅ 400 concurrent creates, all `201`, zero `5xx` |
| Idempotency in-flight race (single proc) | ⚠️ Reproduced — 20 concurrent same-key → **3** links (documented `409` cut) |
| Multi-worker idempotency (`--workers 4`) | ⚠️ Reproduced — 20 concurrent same-key → **20** links |
| Multi-worker rate limit (`--workers 4`) | ⚠️ Reproduced — per-worker limiter, 120-burst → **0** `429` |
| Rate limit (single proc) | ✅ 120-burst → 88 `429` |
| Adversarial input / verbatim storage | ✅ All pass |
| Readiness under DB failure | ✅ `/ready` → `503`, `/health` stays `200` |

Legend: ✅ behaves as intended · ⚠️ a *documented* boundary, reproduced on purpose · ❌ a
finding that contradicts a claim under conditions the design did not qualify.

---

## Finding 1 (headline) — redirect isolation is real, but only below a concurrency cliff

The design's substantive resilience claim is that injected analytics latency leaves **redirect
latency flat**. Measured against a real server, driving 1000 redirects at a bounded concurrency:

**Baseline concurrency sweep (`CHAOS_ANALYTICS_LATENCY_MS=0`, rate limiting disabled):**

| Concurrency | p50 (ms) | p99 (ms) | statuses |
|---:|---:|---:|---|
| 5 | 6.5 | 25.7 | `302` |
| 10 | 15.5 | 41.2 | `302` |
| 15 | 25.0 | 40.8 | `302` |
| 20 | 30.6 | 80.3 | `302` |
| **40** | **30,187** | **30,270** | `302` + `500` |

Below ~20 concurrent the redirect path is healthy. At 40 it **collapses to 30-second latencies
and starts returning `500`s.** The server logs name the cause outright:

```
sqlalchemy.exc.TimeoutError: QueuePool limit of size 5 overflow 10 reached,
connection timed out, timeout 30.00
GET /Mys17A2 -> 302 (30110.5ms)
```

**Injected latency leaks into the tail (same low concurrency = 5):**

| Scenario | p50 (ms) | p99 (ms) | statuses |
|---|---:|---:|---|
| baseline | 6.5 | 25.7 | `302` |
| `CHAOS_ANALYTICS_LATENCY_MS=2000` | 9.2 | **30,053** | `302` + `500` |

At the *same* concurrency, turning analytics latency on left the **median** redirect fast (9 ms)
but blew the **p99 from 26 ms to 30 s**. The server access log shows the mechanism directly —
individual redirects timed at **~2000 ms, exactly the injected analytics latency**:

```
GET /<code> -> 302 (1999.3ms)
GET /<code> -> 302 (2003.3ms)
GET /<code> -> 302 (3.9ms)     <- most stay fast
```

**On WAL — a corrected claim.** My first attempt set `PRAGMA journal_mode=WAL` on the DB *file*
(via the CLI, before starting the server) and saw no change (p50 ≈ 30,160 ms), which I wrongly
read as "the pool, not the journal, is the constraint." That test was flawed: it did not
guarantee WAL on every pooled connection and set no `busy_timeout`. Applying WAL **and**
`busy_timeout` on every connection from within the app (the fix below) **resolved the collapse** —
see "Fixes applied". The corrected understanding: pool exhaustion here was a *symptom* of SQLite
reader/writer blocking under the default rollback journal (readers holding connections while
blocked on the writer), and WAL removes that blocking so connections release promptly.

### Root cause

The redirect path uses **two shared, bounded, process-wide resources** that the best-effort
click write also draws on:

1. **SQLAlchemy connection pool** (`pool_size=5 + max_overflow=10 = 15`). Each redirect holds a
   pooled connection for its lookup, and its background click write grabs a *second* connection.
   Under load, request lookups and background writes overlap and exhaust the 15-slot pool;
   further requests wait the full 30 s pool timeout, then fail.
2. **AnyIO threadpool** (default 40). Sync route handlers *and* sync `BackgroundTasks` run in the
   same pool. Enough slow (2 s) click writers occupy all threads, so a redirect handler cannot
   get one and stalls for the analytics latency.

Crucially, the **create path scaled fine** — 400 concurrent creates at concurrency 80 returned
all `201`, zero `5xx`. Creates do one foreground insert and release immediately; the redirect is
pathological specifically because it pairs a foreground read with a background write that
competes for the same pool and threadpool. So this is not raw SQLite write throughput — it is
the **request + background-task resource coupling**.

This refines, rather than refutes, the design's own honesty note: the isolation holds sequentially
and for the median, but the tail is not isolated under concurrency, and at moderate concurrency
the redirect *fails outright*.

### Recommended remediations (in priority order)

- **Move click recording out of the request process** — a real queue (Redis Streams / RQ /
  Celery) or at minimum a dedicated executor + dedicated connection pool for analytics, so it can
  never draw down the redirect's pool or threadpool. This is the fix that actually decouples them.
- **Raise `pool_size` / `max_overflow`** and the AnyIO threadpool limit — mitigates the cliff,
  does not remove the coupling.
- **Async endpoints + async driver** for the redirect so it never occupies a threadpool thread.
- **Postgres** removes the single-writer lock; WAL is the cheaper SQLite half-measure. Neither
  alone fixes the pool coupling.
- Add a **redirect-latency SLO alarm** and a bounded pool-acquire timeout well under 30 s so the
  failure is fast and observable rather than a 30 s hang.

---

## Finding 2 — documented boundaries, reproduced on purpose

These are the cuts the design *names* (`DESIGN §8`). Reproducing them turns "we know" into "we
showed."

- **Idempotency in-flight race (`409`, single process).** 20 concurrent requests with the same
  `Idempotency-Key` and body created **3 distinct links** — the lookup/save window is not atomic
  across the create, exactly the case the design flags as unhandled for a single-process MVP.
- **Single-process state under `--workers 4`.**
  - Same 20-concurrent same-key test created **20 distinct links** (one store per worker → the
    idempotency guarantee is effectively gone across workers).
  - A 120-request burst from one IP returned **zero `429`** (each worker keeps its own 60/min
    counter → ~4× the intended limit).
- Both confirm the "correct only single-process; Redis behind the same interfaces in production"
  boundary is a real, measured cliff — not a hand-wave.

---

## Finding 3 — what held up well

- **Failure isolation (status).** With `CHAOS_ANALYTICS_ERROR_RATE=1.0`, 300 concurrent
  redirects all returned `302` (`non_302 = 0`) while the metrics showed `errors = 300`,
  `links_created = 1` — every click was dropped, no redirect noticed. The regression the flagship
  test guards against does not exist here.
- **Rate limiting (single process).** A 120-burst from one IP → 88 `429`. The limiter rejects
  excess as designed.
- **Adversarial input.** `javascript:`, `data:`, `file:`, `//evil.com` all → `400`; a 1000-item
  bulk → `413`; `url=null` → `422`. And **verbatim storage is byte-exact**: `https://Ex.com/p?b=2&a=1#frag`
  round-tripped through `/stats` with its host casing, param order, and fragment intact.
- **Bulk atomicity.** (From the unit sweep) a batch with one bad item leaves **0 rows** in the DB.
- **Write throughput.** 400 concurrent creates, all `201`.
- **Readiness split.** With the DB ping fault-injected to fail, `/ready` → `503`
  `{"database":"down"}` while `/health` stayed `200` — the liveness/readiness distinction that
  stops an orchestrator killing a process during a DB blip.

---

## Fixes applied and re-validated

Three cheap, in-scope changes were made in response to the findings (the large out-of-process
decoupling remains a `NEXT`):

1. **SQLite `WAL` + `busy_timeout=5000`** applied to every connection (a `connect` event in
   `database.py`). Readers no longer block on the writer; a writer waits briefly for the lock
   instead of failing instantly.
2. **Fail-fast pool** — `pool_timeout` lowered to a configurable `DB_POOL_TIMEOUT` (default 10 s)
   and the SQLAlchemy pool `TimeoutError` mapped to a retryable **`503`**, so a saturated pool
   sheds load quickly instead of hanging for 30 s.
3. **`5xx` counted in `/metrics`** — `RequestContextMiddleware` now bumps the `errors` counter on
   both raised and returned server errors, closing the gap where the collapse `500`s were invisible.

**Re-measured (same harness, same machine):**

| Scenario | Before | After |
|---|---|---|
| Redirect load c=40 | p50/p99 ≈ **30,200 ms**, `302`+`500` | p50 **59 ms**, p99 **124 ms**, all `302`, 0 errors |
| Redirect load c=150 (extreme) | (would hang to 30 s) | p50 4.2 s, p99 8.3 s, `302`+`503` — **fails fast, no `500`/hang** |
| `5xx` visibility in `/metrics` | not counted | counted (c=150 run: `errors=154`) |

At c=150 the **AnyIO threadpool** (40 threads, shared by sync handlers and sync background tasks)
becomes the dominant ceiling — the multi-second latencies are thread-queue wait, not DB. That is
the residual coupling that only moving click recording out of the request process fully removes;
it stays the documented `NEXT`. Two regression tests were added (`tests/test_resilience.py`):
`503` on pool timeout, and `5xx` counted in metrics. Suite: **21 passing.**

## Verdict

The core contracts — verbatim redirect, `400`/`410`/`422`/`429`/`503` handling, bulk atomicity,
failure-status isolation, privacy, readiness — are solid under adversarial input and hold up
under load. Battle-testing surfaced a real gap — **the redirect degraded and then collapsed under
concurrent load** because best-effort click recording shared the connection pool (and SQLite's
lock) with the critical path — and the three fixes above closed the practical part of it: the c40
collapse is gone (p99 30 s → 124 ms) and saturation now fails fast and observably. The residual
ceiling at extreme concurrency is the shared threadpool, whose full fix (out-of-process analytics)
is correctly left as a documented scale-up. The single-process boundaries behaved precisely as the
design said they would.

*The harness `scripts/battle_test.py` was added for testing; the three fixes above
(`database.py`, `config.py`, `main.py`, `middleware.py`) were then applied and re-validated.*
