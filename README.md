# Mini URL Shortener

A small, production-minded URL shortener built in **Python 3.11+ / FastAPI**, with SQLite by
default and **no external services**. It treats resilience and observability as product
features: the redirect is the critical path, click analytics run off it on a best-effort basis,
and a built-in chaos toggle lets you prove the two are decoupled.

The scope, status codes and data model are specified in [`DESIGN.md`](DESIGN.md); the market
analysis and the _why_ behind each decision are in [`BENCHMARK.md`](BENCHMARK.md); the
hour-by-hour build log is in [`TIMELINE.md`](TIMELINE.md).

---

## Run it locally

Only `pip install` — no Docker, no database server, no message broker.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

The server starts on <http://localhost:8000>. A SQLite file (`shortener.db`) is created on
first boot, so links survive restarts.

### Interactive API docs

FastAPI generates them for free — open them in a browser and use "Try it out"; the request
bodies come pre-filled with working examples:

- **Swagger UI:** <http://localhost:8000/docs>
- **ReDoc:** <http://localhost:8000/redoc>

---

## Endpoints, by example

All commands below assume the server is running on `localhost:8000`.

### Create a short link — `POST /shorten`

```bash
curl -s -X POST http://localhost:8000/shorten \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/page?a=1", "label": "home"}'
# -> 201 {"code":"aZ3kP9q","short_url":"http://localhost:8000/aZ3kP9q","expires_at":null}
```

A **new code is minted on every call** — two calls with the same URL give two different codes,
so each link is an independent unit of analytics.

#### Create many at once — `POST /shorten/bulk`

Transactional and **all-or-nothing**: every item is validated first, and if any is invalid the
whole batch is rejected with `400` (listing the offending indices) and **nothing is created**.
Atomicity is what makes the batch-level `Idempotency-Key` safe. Batch size is capped by
`MAX_BULK` (`413` if exceeded).

```bash
curl -s -X POST http://localhost:8000/shorten/bulk \
  -H 'Content-Type: application/json' \
  -d '{"items": [{"url": "https://example.com/a"}, {"url": "https://example.com/b"}]}'
# -> 201 {"created":[{"code":"...","short_url":"...","expires_at":null}, ...]}
```

#### Safe retries with `Idempotency-Key`

Send the same key twice and the **first response is replayed verbatim** (same `201`, same code):
no second link is created. This makes creation safe under the dropped-response retries that
chaos engineering induces.

```bash
# Send this exact command twice — the code in both responses is identical:
curl -s -X POST http://localhost:8000/shorten \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-1' \
  -d '{"url": "https://example.com/page?a=1"}'
```

Reusing the same key with a **different body** is a client bug and returns `422`:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://localhost:8000/shorten \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-1' \
  -d '{"url": "https://example.com/DIFFERENT"}'
# -> 422
```

### Redirect — `GET /{code}`

```bash
curl -I http://localhost:8000/aZ3kP9q
# -> HTTP/1.1 302 Found
#    location: https://example.com/page?a=1
#    cache-control: no-store
```

`302` (not `301`) keeps every click observable — a `301` is cached hard by browsers and
analytics silently die. `Cache-Control: no-store` stops intermediaries swallowing clicks too.
Query params on the short link are **merged** onto the stored URL (incoming wins on conflict),
so UTMs can be added at click time:

```bash
curl -I 'http://localhost:8000/aZ3kP9q?utm_source=twitter'
# location merges utm_source=twitter onto the stored params
```

### Analytics — `GET /stats/{code}`

```bash
curl -s http://localhost:8000/stats/aZ3kP9q
# -> {"code":"aZ3kP9q","original_url":"...","total_clicks":2,
#     "unique_visitors_approx":1,"clicks_by_day":[...],"top_referrers":[...], ...}
```

Visitor IPs are never stored raw — only a salted, truncated `sha256(ip+salt)[:16]`, enough to
approximate uniques without retaining personal data (GDPR-aware data minimisation).

### QR code — `GET /qr/{code}`

```bash
curl -s http://localhost:8000/qr/aZ3kP9q -o qr.png   # image/png; 404 if the code is unknown
```

### Deactivate a link — `DELETE /{code}`

A **soft delete**: the link stops redirecting (future hits get `410 Gone`) but its click history
is preserved and its code is never reused. The operation is idempotent — deleting twice is a
no-op `204`.

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X DELETE http://localhost:8000/aZ3kP9q   # -> 204
curl -I http://localhost:8000/aZ3kP9q                                              # -> 410 Gone
curl -s http://localhost:8000/stats/aZ3kP9q                                        # stats survive, is_active:false
```

### Operations

```bash
curl -s http://localhost:8000/health    # {"status":"ok"} — liveness, no I/O
curl -s http://localhost:8000/ready     # 200 if DB answers, 503 if not — readiness
curl -s http://localhost:8000/metrics   # {"redirects":N,"errors":N,"links_created":N}
```

`/metrics` is deliberately just flat counters — no latency percentiles, which are a metrics
backend's job (Prometheus), not an MVP's.

---

## Chaos demo — resilience you can prove

Two environment toggles inject faults **inside the click-recording background task** (not in
middleware — middleware cannot reach a task that runs after the response):

- `CHAOS_ANALYTICS_ERROR_RATE` (0.0–1.0) — probability an analytics write fails.
- `CHAOS_ANALYTICS_LATENCY_MS` — latency injected into analytics writes.

**Failure isolation — the redirect stays green while analytics fails:**

```bash
CHAOS_ANALYTICS_ERROR_RATE=1.0 uvicorn app.main:app
# in another shell, after creating a link:
curl -I http://localhost:8000/<code>
# -> still HTTP/1.1 302 Found; the server log shows "Dropped click ... (best-effort)"
#    and /metrics errors increments — the visitor never notices.
```

_Honest framing:_ because background tasks run after the response is sent, part of this is a
framework guarantee. What the test `test_redirect_survives_chaos` actually pins down is the
**regression**: nobody can re-couple analytics into the response path with a naive synchronous
write that would `500` the redirect.

**Latency isolation — the substantive claim:**

```bash
CHAOS_ANALYTICS_LATENCY_MS=2000 uvicorn app.main:app
curl -s -o /dev/null -w 'redirect time=%{time_total}s\n' http://localhost:8000/<code>
# -> ~0.003s: redirect latency stays flat while the analytics path is slowed by 2s.
```

---

## Tests

```bash
pytest -q      # 12 passing: the DESIGN §12 suite
```

The suite covers the `201` contract, the new-code-per-call default, both halves of the
Idempotency-Key model (replay + `422` conflict), invalid-URL rejection (`400`), the redirect
(`302` + `Location` + `Cache-Control: no-store`), `404`/`410`, click counting, and the chaos
regression guard.

---

## Configuration

All via environment variables (defaults in parentheses):

| Variable                                    | Purpose                                                                                                                   |
| ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `BASE_URL` (`http://localhost:8000`)        | Origin used to build `short_url` values.                                                                                  |
| `DATABASE_URL` (`sqlite:///./shortener.db`) | SQLAlchemy URL; swap for Postgres in prod. SQLite runs in WAL mode with a busy timeout for better read/write concurrency. |
| `DB_POOL_TIMEOUT` (`10`)                    | Seconds to wait for a pooled DB connection before shedding load with a retryable `503`.                                   |
| `IDEMPOTENCY_TTL` (`86400`)                 | Seconds a cached Idempotency-Key response is replayable.                                                                  |
| `RATE_LIMIT_PER_MINUTE` (`60`)              | Per-IP request cap before `429`.                                                                                          |
| `MAX_BULK` (`100`)                          | Largest batch `POST /shorten/bulk` accepts before `413`.                                                                  |
| `IP_HASH_SALT` (`dev-only-insecure-salt`)   | **Set a real secret in production** — a known salt lets an attacker re-identify IPs.                                      |
| `CHAOS_ANALYTICS_ERROR_RATE` (`0.0`)        | Injected analytics failure probability.                                                                                   |
| `CHAOS_ANALYTICS_LATENCY_MS` (`0`)          | Injected analytics latency.                                                                                               |

> **Single-process by design.** The idempotency store, rate limiter and metrics counters live
> in process memory; they are correct only under one worker. `uvicorn --workers N` gives each
> worker its own copy. The production fix is Redis behind the same interfaces — noted in the
> code as `# NEXT:` markers.

---

## Design notes

I sized the scope to the 3-hour cap on purpose: a small core done properly, plus a written
design for what remains out of the initial MVP (URL deduplication), while bulk creation was
added later as a post-build extension. SQLite by default guarantees friction-free evaluation;
the storage layer is abstracted (`Repository`) so Postgres/Redis is a drop-in. Click recording
is best-effort and decoupled from the redirect; a fault-injection hook plus a test guard against
ever coupling them back, and
injected analytics latency demonstrably leaves redirect latency flat. The redirect is a `302`
(not `301`) so clicks stay observable, with `Cache-Control: no-store`. Codes are random base62
(non-enumerable) with retry on collision. Safe retries use an optional `Idempotency-Key` header
(replay the original response; `422` on body mismatch). Click IPs are pseudonymised (salted,
truncated hash) — data minimisation, not a GDPR exemption claim. All in-memory state is
single-process by design; Redis is the drop-in beyond that.

**With more time:** further bulk hardening; opt-in URL deduplication (designed in `DESIGN.md`); custom
slugs and domains; anti-phishing blocklist; geo enrichment; Postgres/Redis and distributed code
generation; an analytics dashboard; end-to-end async.
