# Mini URL Shortener — Spec & Design

> Design document for the technical exercise (Chaos Engineering @ Octopus Energy).
> It serves two purposes: (1) an actionable specification to build the service and
> (2) a defense script for the interview. Every decision carries its _why_.
> **Implementation time-box: 3 h — and the scope below is sized to be honest about it.**

---

## 1. Context and philosophy

The requirements are deliberately vague: what is being assessed is judgement, not the number
of features. The brief is explicit that respecting the 3-hour cap matters more than shipping a
full product, so the strategy is a **flawless, deliberately small core** plus a few cheap,
high-signal extras — and being **explicit about what was cut and why**. Several features in
this document are _specified but descoped_: designed on paper, consciously not built.

Differentiator for the role: treat **resilience and observability as product features**, not
as decoration. The goal is not the shortener with the most buttons, but the one that does not
fall over and can be reasoned about under failure.

---

## 2. Scope

### In (v1)

- `POST /shorten` — create a short link (new code per call; safe retries via an optional
  `Idempotency-Key` header — see D6).
- `GET /{code}` — 302 redirect + click recording (best-effort).
- `GET /stats/{code}` — analytics for a code.
- `GET /qr/{code}` — PNG QR code for the short link.
- Optional expiry (`expires_at` → 410).
- Per-IP rate limiting (in-memory, no external services).
- UTM parameter preservation / append on redirect.
- Observability: `/health`, `/ready`, structured logging, simple counters at `/metrics`.
- Controlled fault injection on the click-recording path (the "chaos toggle").

### Added after the initial build (implemented as a post-build extension)

- `POST /shorten/bulk` — transactional batch creation. Added after the initial build to cover
  the common “create many at once” workflow while keeping the MVP tight.
- URL deduplication (`dedup` flag) — fully designed in D6c; kept as a follow-on rather than
  built in the initial time-box.

### Out (roadmap — see §14)

Custom domains, user-defined slugs, auth / multi-tenancy, dashboard UI, conversion tracking,
mobile deep linking, geo enrichment (GeoIP), distributed code generation (counter / Snowflake),
migration to Postgres / Redis.

---

## 3. Personas and the critical path

| Persona                   | Needs                                            | Endpoint                     |
| ------------------------- | ------------------------------------------------ | ---------------------------- |
| Creator (dev / marketing) | a short link, optionally labelled and measurable | `POST /shorten`              |
| Visitor                   | a **fast, reliable** redirect                    | `GET /{code}`                |
| Analyst                   | to understand click behaviour                    | `GET /stats/{code}`          |
| Operator (chaos eng.)     | availability + observability                     | `/health`, `/ready`, metrics |

**Governing decision:** the **critical path is the redirect**. Everything else (create,
analyse) tolerates latency or partial failure. This hierarchy drives the rest of the design.

---

## 4. Design decisions (defensible)

### D1 — Decouple the critical path from the non-critical path

Click recording is **best-effort**: it runs outside the response path (FastAPI
`BackgroundTasks`) and **never** blocks or breaks the redirect. If the analytics write fails
or is slow, the visitor is still redirected.
_Defense:_ graceful degradation. A failure in a secondary subsystem must not degrade the core
product contract.
_Honesty note (anticipating the sharp question):_ `BackgroundTasks` run **after** the response
is sent, so "the redirect survives an analytics failure" is partly a framework guarantee. What
the design (and its test, §12) actually protects is the **regression** to a naive synchronous
implementation, where a failing or slow analytics write would 500 or stall the redirect. The
substantive resilience claim is about **latency**: injected analytics latency must not move
redirect latency (§9).

### D2 — Storage behind a `Repository` interface

The default is **SQLite** (no external dependencies → the evaluator runs the project with a
single command). Business logic depends on a `Repository` interface, not on SQLite.
_Defense:_ moving to Postgres / Redis is swapping an implementation, not a rewrite.
Scalability lives in the abstraction, not in the engine. Choosing SQLite is a decision to
**reduce evaluation friction**, not a limitation.

### D3 — Code generation: random base62 + retry, with reserved words excluded

A 7-char code `[a-zA-Z0-9]` generated with `secrets`; collisions resolved by a `UNIQUE`
constraint plus retry. Space ≈ 62⁷ ≈ 3.5×10¹². The generator additionally rejects reserved
route names (`shorten`, `metrics`, and the rest of §8's reserved list) — collisions with them
are astronomically unlikely, but excluding them costs two lines and removes the class of bug.
_Trade-off (important for the defense):_ the counter→base62 alternative is denser but
**enumerable** (link enumeration / scraping = a security and privacy risk) and introduces a
shared-state contention point in a distributed setting. For an MVP, random + retry is simpler
and non-enumerable. At large distributed scale one would migrate to a Snowflake-style
generator or per-node pre-allocated ranges.

### D4 — Chaos & observability by default

- A **fault-injection hook inside the click-recording service function**, driven by environment
  variables. _Why not middleware:_ HTTP middleware wraps the request/response lifecycle and
  **cannot intercept a `BackgroundTask`**, which runs after the response is sent; the injection
  point must live where the fault would occur — in the service layer.
- `/health` (liveness), `/ready` (checks the DB), JSON logging with a `request_id`, and simple
  counters (redirects, errors, links created) at `/metrics`. Latency percentiles are a
  deliberate cut: an in-process histogram is real code for zero requirement; in production this
  is Prometheus's job.
  _Defense:_ a service without observability is a black box; for a chaos role, being able to
  inject and observe failure is the core of the job.

### D5 — Privacy by design (GDPR / EU context)

Raw IPs are not stored. Each click keeps a **salted, truncated hash**
(`sha256(ip+salt)[:16]`), enough for approximate-uniqueness metrics.
_Stated precisely:_ this is **pseudonymisation and data minimisation, not an exit from GDPR** —
pseudonymised data is still personal data while the salt exists. The design reduces risk and
re-identification surface; it does not claim exemption.
_Defense:_ Octopus operates in the UK/EU; collecting the raw IP by default would be retaining
personal data the product does not need. Country-level geo is left as _next_ because it
requires a GeoIP dependency.

### D6 — Idempotency and deduplication are two separate concerns

Conflating the two is the most common mistake in this category. They are handled with the
right mechanism each:

- **D6a — Default: a new code per creation.** Two calls with the same URL produce two different
  codes. This stands on its own merits: each link remains an independent unit of analytics
  (two campaigns pointing at the same page keep separate stats), creation has no surprising
  cross-request coupling, and the behaviour survives the arrival of multi-tenancy unchanged.

- **D6b — Safe retries via an optional `Idempotency-Key` header (true HTTP idempotency).**
  A client that retries a `POST /shorten` (e.g. after a dropped response) sends a stable
  `Idempotency-Key`. The first request for that key is processed and its response is cached;
  any later request with the same key **replays the original response verbatim** (same status,
  same body) without creating a second link. If the same key arrives with a _different_ request
  body, we return `422` to surface the client bug rather than silently doing the wrong thing.
  (The IETF Idempotency-Key draft also defines `409` for a retry that lands while the original
  is still in flight — named in §8 as a known cut for a single-process MVP.)
  _Defense:_ idempotency in its correct, resilience-oriented sense — it exists to make writes
  safe under exactly the network failures and retries that chaos engineering induces. The key
  store is in-memory with a TTL (`IDEMPOTENCY_TTL`, default 24 h); in production it moves to
  Redis.

- **D6c — Destination deduplication (`dedup: true` flag): specified, descoped.** The design:
  an opt-in body flag; when set, creation reuses an existing **active, non-expired** link with
  the same normalized URL (`200 OK` + a `created:false` marker) instead of minting a new one.
  It requires an indexed `url_hash = sha256(normalized_url)` column and a normalization step
  (lowercase scheme/host, strip default port, drop fragment; path and query preserved).
  **Normalization feeds `url_hash` only — the stored and redirected URL is always verbatim.**
  (Otherwise `https://ex.com/page#section` would redirect without its fragment: a changed
  destination, i.e. a bug.)
  _Why opt-in:_ URL-keyed dedup as a default does not survive multi-tenancy — the key must
  become `(owner, url_hash)` or user B would receive user A's link, label and analytics.
  _Why descoped:_ it is the lowest-value item per unit of time in the box, and cutting it keeps
  the deliverable honest about 3 hours. The design costs nothing to keep on paper.

---

## 5. API contract

Base URL configurable via `BASE_URL` (default `http://localhost:8000`).
Interactive docs are auto-generated by FastAPI at `/docs` (Swagger UI) and `/redoc`.

### 5.1 `POST /shorten`

Headers (optional): `Idempotency-Key: <opaque string>` — enables safe retries (D6b).
Request:

```json
{
  "url": "https://example.com/page?a=1",
  "label": "home",
  "expires_at": "2026-12-31T23:59:59Z"
}
```

- `url` (req): valid http/https URL. Stored **verbatim**.
- `label` (opt): descriptive string (metadata, **not** the code).
- `expires_at` (opt): ISO 8601 UTC.

Response `201 Created`:

```json
{
  "code": "aZ3kP9q",
  "short_url": "http://localhost:8000/aZ3kP9q",
  "expires_at": "2026-12-31T23:59:59Z"
}
```

An `Idempotency-Key` replay returns the **original response verbatim** (including the `201`).
Errors: `400` invalid URL / non-http(s) scheme / `expires_at` in the past.
`422` same `Idempotency-Key` reused with a different request body (D6b).

### 5.2 `GET /{code}`

- `302 Found` with a `Location` header to the original URL.
- **Why 302 and not 301:** a `301` is cached aggressively by browsers, so subsequent clicks
  never reach the server and the analytics silently die; `302` keeps every click observable
  and leaves the destination editable. The response also sets **`Cache-Control: no-store`** so
  intermediaries don't swallow clicks either.
- **UTM merge:** the stored URL's parameters are the base; query params arriving on the short
  link are merged on top (incoming wins on conflict). This lets UTMs be added at click time
  without recreating the link.
- Records a click in the background (D1): `clicked_at`, `referrer`, `user_agent`, `ip_hash`.
- `404` unknown code. `410` expired or deactivated code.

### 5.3 `GET /stats/{code}`

Response `200`:

```json
{
  "code": "aZ3kP9q",
  "original_url": "https://example.com/page?a=1",
  "label": "home",
  "created_at": "2026-07-04T10:00:00Z",
  "expires_at": null,
  "is_active": true,
  "total_clicks": 42,
  "unique_visitors_approx": 27,
  "clicks_by_day": [{ "day": "2026-07-04", "clicks": 42 }],
  "top_referrers": [{ "referrer": "t.co", "clicks": 30 }]
}
```

Errors: `404` unknown code.

### 5.4 `GET /qr/{code}`

`200` `image/png` with the QR for the short URL. `404` if the code does not exist.

### 5.5 Operations

- `GET /health` → `200 {"status":"ok"}` while the process is alive (liveness).
- `GET /ready` → `200` if the DB responds, `503` otherwise (readiness).
- `GET /metrics` → JSON counters (redirects, errors, links created). No percentiles by design
  (D4): that is a metrics backend's job, not an MVP's.

---

## 6. Data model

**links**
| field | type | notes |
|---|---|---|
| id | int PK | autoincrement |
| code | str | **UNIQUE**, indexed |
| original_url | text | **stored verbatim, always** — never normalized (see D6c) |
| label | str? | nullable |
| created_at | datetime | UTC |
| expires_at | datetime? | nullable |
| is_active | bool | default true (soft-delete → 410) |

_(The descoped dedup feature (D6c) would add an indexed `url_hash` column; it is not in v1.)_

**clicks** (append-only)
| field | type | notes |
|---|---|---|
| id | int PK | |
| link_id | int FK | → links.id, indexed |
| clicked_at | datetime | UTC |
| referrer | str? | nullable |
| user_agent | str? | nullable |
| ip_hash | str? | sha256(ip+salt)[:16] (D5) |

**Idempotency-Key store (ephemeral, not a DB table):** an in-memory map
`key → {request_hash, response_json, status_code, created_at}` with a TTL (`IDEMPOTENCY_TTL`).
Same pattern as the rate limiter; becomes Redis in production (D6b).

---

## 7. Validation and error matrix

| Situation                                                                     | Status |
| ----------------------------------------------------------------------------- | ------ |
| Created (incl. an `Idempotency-Key` replay, which returns the original `201`) | `201`  |
| Redirect OK                                                                   | `302`  |
| Invalid URL / non-http(s) scheme                                              | `400`  |
| `expires_at` in the past                                                      | `400`  |
| Unknown code                                                                  | `404`  |
| Expired / deactivated code                                                    | `410`  |
| `Idempotency-Key` reused with a different body                                | `422`  |
| Rate limit exceeded                                                           | `429`  |
| DB unavailable (readiness)                                                    | `503`  |

URL validation uses Pydantic v2 (`HttpUrl`), which enforces the http/https scheme and rejects
`javascript:`, `data:`, `file:` (mitigating use as an open redirector for phishing).

---

## 8. Exceptional cases

**Covered in v1:**

- **Retries (D6b):** a repeated `POST` with the same `Idempotency-Key` replays the first
  response instead of creating a duplicate; a mismatched body → `422`.
- **Reserved paths:** `shorten`, `stats`, `qr`, `health`, `ready`, `metrics`, `docs`, `redoc`,
  `openapi.json` cannot be codes → rejected by the generator (D3) and resolved by route
  ordering (specific routes registered before the catch-all).
- **Dangerous schemes** on the target URL → rejected (§7).
- **Code collision** under concurrency → `UNIQUE` constraint + retry (race resolved in the DB,
  not in the application).
- **Expiry** → `410`.
- **Persistence** across restarts → SQLite on disk.

**Known, out of scope (naming them is itself judgement):**

- **Multi-worker deployment:** all in-memory state (idempotency store, rate limiter, metrics
  counters) is correct **only single-process**. `uvicorn --workers N` silently gives each
  worker its own copy. This is a deliberate MVP boundary; the fix is Redis behind the same
  interfaces.
- **Concurrent idempotent retry:** the IETF Idempotency-Key draft returns `409` when a retry
  arrives while the original request is still in flight; unhandled here (single-process,
  sub-millisecond writes make the window negligible), but named.
- Multi-tenant dedup: once auth exists, the dedup key becomes `(owner, url_hash)` (see D6c).
- Redirect-loop detection (shortening one's own short URL).
- Malware / phishing blocklist (Safe Browsing) — a shortener is an open redirector.
- IDN / homograph URLs.

---

## 9. The chaos angle (what to build and what to demonstrate)

**Build:** a fault-injection hook inside the click-recording service (not middleware — D4),
configured by environment:

- `CHAOS_ANALYTICS_ERROR_RATE` (0.0–1.0): probability that click recording fails.
- `CHAOS_ANALYTICS_LATENCY_MS`: latency injected into click recording.

**Demonstrate in the interview — with honest framing:**

1. Set `CHAOS_ANALYTICS_ERROR_RATE=1.0` → `GET /{code}` still returns `302`; the logs show the
   analytics write failing and being dropped without touching the visitor.
2. Say the honest sentence before the interviewer does: _"Part of this is a framework
   guarantee — background tasks run post-response. What the test pins down is that nobody can
   regress this to a synchronous write that would 500 the redirect."_
3. The substantive claim: set `CHAOS_ANALYTICS_LATENCY_MS=2000` and show **redirect latency
   stays flat** while the analytics path is slow. Fault isolation shown as a latency property,
   not just a status code.

---

## 10. Architecture and layout

Layers: `router` → `service` → `repository` → `models`. Dependencies point inward.

```
app/
  main.py          # app factory, router + middleware registration, OpenAPI metadata
  config.py        # settings from env (BASE_URL, CHAOS_*, IDEMPOTENCY_TTL, limits, salt)
  database.py      # engine + SQLite session
  models.py        # SQLAlchemy models (links, clicks)
  schemas.py       # Pydantic v2 (request/response, with OpenAPI examples)
  codec.py         # base62 generation (secrets) + reserved-word check + retry
  idempotency.py   # in-memory Idempotency-Key store with TTL (D6b)
  repository.py    # Repository interface + SQLiteRepository
  services.py      # logic: shorten, resolve, record_click (chaos hook lives here), stats
  middleware.py    # request_id + structured logging, in-memory rate limit
  routers/
    links.py       # /shorten, /{code}, /stats/{code}, /qr/{code}
    ops.py         # /health, /ready, /metrics
tests/
  test_shorten.py
  test_redirect.py
  test_errors.py
README.md
DESIGN.md
BENCHMARK.md
requirements.txt
Dockerfile          # optional (app only, SQLite inside) — NOT required to evaluate
```

**Concurrency notes:** synchronous FastAPI routes (sync SQLAlchemy) run in a threadpool;
simple and sufficient for the MVP. Click recording goes through `BackgroundTasks`. Full async

- async driver is left as _next_. All in-memory state is **single-process only** (§8): the
  deployment story is one process for the MVP, Redis behind the same interfaces beyond it.

---

## 11. Stack and dependencies

```
fastapi
uvicorn[standard]
pydantic>=2
sqlalchemy>=2
qrcode[pil]        # /qr
pytest             # tests
httpx              # TestClient
```

No external services. No mandatory Docker. `uvicorn app.main:app --reload` and it runs.
Interactive OpenAPI docs come for free at `/docs` and `/redoc`.

---

## 12. Tests (pytest, minimal but meaningful)

- `test_shorten_ok` — valid `POST /shorten` → `201`, code format, correct `short_url`.
- `test_default_creates_new` — same URL twice, no header → **two different** codes (D6a).
- `test_idempotency_key_replays` — same URL + same `Idempotency-Key` twice → same code and
  status, no second link created (D6b).
- `test_idempotency_key_conflict` — same key, different body → `422` (D6b).
- `test_shorten_invalid_url` — non-http(s) scheme → `400`.
- `test_redirect_ok` — create + `GET /{code}` → `302`, correct `Location`, and
  `Cache-Control: no-store`.
- `test_redirect_unknown` — unknown code → `404`.
- `test_redirect_expired` — link with a past `expires_at` → `410`.
- `test_stats_counts_clicks` — 2 hits → `total_clicks == 2`.
- `test_redirect_survives_chaos` — with `CHAOS_ANALYTICS_ERROR_RATE=1.0`, the redirect still
  returns `302`. _Honest purpose: a regression guard against coupling analytics back into the
  response path — a naive synchronous implementation fails this test._

---

## 13. Design notes (draft, ready for the README)

> **Trade-offs.** I sized the scope to the 3-hour cap on purpose: a small core done properly,
> plus a written design for what remains deliberately out of scope (URL deduplication) while
> bulk creation was later added as a post-build extension. SQLite by default to guarantee
> friction-free evaluation; the storage
> layer is abstracted (`Repository`) so Postgres/Redis is a drop-in. Click recording is
> best-effort and decoupled from the redirect; a fault-injection hook plus a test guard against
> ever coupling them back, and injected analytics latency demonstrably leaves redirect latency
> flat. The redirect is a `302` (not `301`) so clicks stay observable, with `Cache-Control:
no-store`. Codes are random base62 (non-enumerable) with retry on collision. Safe retries use
> an optional `Idempotency-Key` header (replay the original response; `422` on body mismatch).
> Click IPs are pseudonymised (salted, truncated hash) — data minimisation, not a GDPR
> exemption claim. All in-memory state is single-process by design; Redis is the drop-in
> beyond that.
>
> **With more time:** further bulk hardening; opt-in URL deduplication (designed in DESIGN.md D6c);
> custom slugs and domains; anti-phishing blocklist; geo enrichment; Postgres/Redis and
> distributed code generation; an analytics dashboard; end-to-end async.

---

## 14. Roadmap (out of scope for 3 h)

Bulk creation · URL dedup (`dedup` flag, designed in D6c) · custom slugs · custom domains ·
auth / multi-tenancy · multi-tenant dedup `(owner, url_hash)` · dashboard UI · conversion
tracking · mobile deep linking · GeoIP · distributed generation (Snowflake) · Postgres/Redis ·
anti-abuse blocklist · latency percentiles via a real metrics backend.
