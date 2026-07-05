# Work Log — 3-Hour Time-Box

> A running logbook of how the 3 hours were actually spent, kept as I go. The brief asks for
> judgement under a hard time cap, so I'm treating the budget itself as a first-class
> constraint and recording it. Entries for completed phases are written in past tense with
> real times; upcoming phases show the planned budget and get confirmed (or corrected) as they
> happen. Deviations are logged, not hidden.
>
> **Tooling disclosure, up front:** this project is AI-assisted and human-directed. I used an
> LLM as a research and drafting accelerator for the definition phase and Claude Code as the
> implementation agent, working from a spec I authored and defend. Every design decision,
> scope cut and line of generated code passes through my review; the judgement is mine, the
> typing is shared. I consider this the honest simulation of how I'd work on a real internal
> MVP in 2026.

---

## Phase 0 — Product definition & design (planned 30 min · actual ~30 min) ✅

**Goal:** turn a deliberately vague brief into a defensible, buildable spec before writing any
code.

**What happened:**

- Read the brief twice; identified that the real evaluation targets are judgement, scope
  discipline and the 3-hour cap itself — not feature count.
- Ran an LLM-assisted benchmark of the current market (Bitly, TinyURL, Short.io, Dub) to map
  the feature landscape and extract the strategic read: analytics is the centre of gravity of
  the category, and reliability of the redirect is the invisible layer the comparisons ignore
  — which is exactly the layer a chaos role cares about.
- Fixed the governing design decision: **the redirect is the critical path**; everything else
  (creation, analytics) tolerates latency or partial failure.
- Made and documented the load-bearing choices: SQLite behind a `Repository` interface
  (friction-free evaluation, engine swappable), random base62 codes (non-enumerable) with
  DB-level collision retry, best-effort click recording off the response path, a
  fault-injection hook to make that resilience testable, pseudonymised IPs (GDPR-aware),
  and a two-mechanism model for idempotency (`Idempotency-Key` header) vs deduplication
  (designed, descoped).
- Ran an adversarial review pass over my own design (second LLM pass instructed to break it,
  not validate it). It caught real issues: a normalization rule that would have dropped URL
  fragments on redirect, fault injection placed in middleware where it cannot intercept
  background tasks, an unsupported claim about competitor behaviour, and — most importantly —
  scope inflation that would have violated the brief's own top rule. Deferred bulk creation and
  the dedup implementation from the initial build; bulk creation was later added as a post-build
  extension while dedup remained a written spec.

**Deliverables:** `DESIGN.md` (spec + rationale), `BENCHMARK.md` (market analysis and decision
justification), a build brief for the coding agent.

**Judgement note:** spending the first ~17% of the budget without code was deliberate. The
most expensive mistakes in a time-box are direction mistakes, and they're cheapest to fix on
paper.

---

## Phase 1 — Repo & skeleton (budget 10 min · actual ~10 min) ✅

- Project layout per `DESIGN.md §10`, `requirements.txt` (pinned-enough), venv on Python 3.13.
- Dependencies installed clean into `.venv`; all core imports verified.
- App package scaffolded (`app/`, `app/routers/`, `tests/`).

## Phase 2 — Build, layer by layer (budget 60 min · actual ~60 min) ✅

Built in dependency order, verifying each layer against `DESIGN.md` before the next:

- **config + database + models + schemas** — settings from env, engine behind `get_db`, two
  ORM tables (verbatim URL, hashed IP), Pydantic v2 models with OpenAPI examples. Verified:
  tables create, schemas validate.
- **codec + repository** — 7-char base62 via `secrets` + reserved-word reject; `Repository`
  interface with `SQLiteRepository`, `DuplicateCodeError` for the collision race, stats
  aggregation. Added `metrics.py` (flat counters) and `idempotency.py` (TTL store).
- **services** — `create_short_link` (URL validation → 400, expiry guard, code-retry loop),
  `resolve` (UTM merge, 404/410), `build_stats`, `record_click` with the chaos hook inside the
  background function (not middleware).
- **routers + middleware + main** — `links` (shorten w/ Idempotency-Key replay, redirect, stats,
  qr) and `ops` (health/ready/metrics); request-id JSON logging + per-IP rate limiter;
  app factory with domain→HTTP exception handlers and route ordering (catch-all last).

Checkpoint: smoke test of every endpoint green — `201` shorten, `302` redirect with
`Cache-Control: no-store`, stats/qr/metrics all correct, OpenAPI paths as expected.

## Phase 3 — Tests (budget 30 min · actual ~25 min) ✅

- Implemented the full suite from `DESIGN.md §12` across `test_shorten.py`, `test_redirect.py`,
  `test_errors.py` (invalid-URL parametrised over 3 dangerous/malformed schemes). Per-test
  isolation via a throwaway SQLite file + fresh app per test (`conftest.py`). **12 passed.**
- Honesty check done: stood up a deliberately naive _synchronous_ redirect that writes the
  click inline; under `CHAOS_ANALYTICS_ERROR_RATE=1.0` it returns **500**, confirming
  `test_redirect_survives_chaos` guards a real regression rather than a tautology.

## Phase 4 — Manual verification & chaos demo (budget 20 min · actual ~15 min) ✅

- Walked every endpoint against a live `uvicorn` server: shorten `201`, redirect `302` +
  `Cache-Control: no-store`, stats, qr `image/png`, metrics, health/ready.
- Idempotency verified live: same key → same code; different body under same key → `422`.
- UTM merge verified: `?utm_source=twitter` at click time overrode the stored `utm_source=old`
  and added `utm_campaign`, with `a=1` preserved.
- **Chaos, both faults:** `CHAOS_ANALYTICS_LATENCY_MS=2000` → redirect `time_total` stayed
  ~2.5 ms across repeats (latency isolation, the substantive claim); `CHAOS_ANALYTICS_ERROR_RATE=1.0`
  → redirect still `302`, JSON log shows the dropped click with its `request_id`, `errors`
  counter incremented.
- Rate-limit sanity: a 70-request burst began returning `429` once the per-minute window filled.

## Phase 5 — README & final pass (budget 25 min · actual ~20 min) ✅

- `README.md` written: local run, `/docs` pointer, curl for every endpoint (incl. the double
  `Idempotency-Key` call and the `422` conflict), both chaos snippets, config table, and the
  design-notes paragraph.
- Optional `Dockerfile` added, clearly marked not required to evaluate; `.gitignore` for venv /
  `*.db` / caches.
- Audit pass: all 15 modules carry docstrings; no forbidden `DESIGN.md`/D-tag references in
  code; required `# NEXT:` markers all present (Redis idempotency store + Redis rate limiter,
  409-in-flight, bulk creation, dedup with its `(owner, url_hash)` key). OpenAPI verified to
  carry examples and document `410`/`422`.

## Phase 6 — Hard stop (budget 5 min buffer) ✅

**Shipped:** the full v1 scope — shorten (new-code-per-call + Idempotency-Key replay/`422`),
redirect (`302` + `no-store` + UTM merge + best-effort background clicks), stats, qr, health/
ready/metrics, per-IP rate limiting, pseudonymised IPs, and the in-service chaos hook with a
proven latency-isolation property. 12/12 tests green.

**Deliberately not shipped in the initial build (specs kept):** the `dedup` flag; bulk creation
was added later as a post-build extension.

**First hour of a fourth hour would have been:** wire the `Repository` to a Postgres/Redis
implementation to retire the single-process caveat, then add the 409-in-flight idempotency case
that a shared store makes meaningful.

---

## Deviations log (continued)

| When | What changed | Why |
| --- | --- | --- |
| Phase 2 | Added `metrics.py` beyond the §10 list. | `/metrics` counters needed a thread-safe home and stayed separate from middleware. |
| Phase 2 | Typed URLs as `str` and validated them in the service. | This preserved the verbatim URL contract and returned the spec's `400` instead of Pydantic's `422`. |
| Post-build review | Fixed access-log `request_id` reporting. | The middleware had been resetting the context variable too early; the fix was confirmed by re-checking the Phase 4 demo output. |
| Post-build (requested) | Added `DELETE /{code}` link deactivation. | The groundwork already existed, so this was a cheap and low-risk extension with no idempotency machinery. |
| Post-build (requested) | Added `POST /shorten/bulk` as a transactional all-or-nothing batch endpoint. | The batch path was built around atomic validation-first behavior so failed batches roll back cleanly and the existing idempotency model stays intact. |
| Post-build (requested) | Battle-tested the service under load and fault injection. | The findings were captured in [`BATTLE_TEST.md`](BATTLE_TEST.md) and led to concrete resilience fixes. |
| Post-battle-test (requested) | Applied three resilience fixes. | WAL + busy timeout, a fail-fast pool timeout mapped to `503`, and counting `5xx` in `/metrics` removed the earlier collapse under load. |

---

## Deviations log

| When | What changed | Why |
| --- | --- | --- |
| Phase 0 | Deferred bulk and dedup implementation from the initial scope. | The adversarial review flagged scope inflation against the brief's hard cap; dedup remained a written spec and bulk was added later as a post-build extension. |
