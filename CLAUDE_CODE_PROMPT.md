# Claude Code build prompt — Mini URL Shortener

> Paste this into Claude Code with `DESIGN.md` and `BENCHMARK.md` attached (or present in the
> working directory). They are the source of truth; this prompt tells you how to build from
> them and, above all, how to document.

---

## Role & goal

You are building a small, production-minded MVP URL shortener in **Python 3.11+ with FastAPI**,
following `DESIGN.md` exactly. `DESIGN.md` is authoritative for scope, endpoints, status codes,
data model and the idempotency model (D6). `BENCHMARK.md` explains *why* those decisions were
made — read it so your code comments reflect the same reasoning. This is an MVP under a hard
3-hour spirit: a small core done properly, honest about what is deliberately left out. Scope
discipline is part of what is being graded. Do **not** add features beyond `DESIGN.md §2` —
in particular do NOT implement bulk creation or the `dedup` flag; both are *specified but
descoped* (D6c, §14). If you think of an improvement, leave a `# NEXT:` comment instead of
implementing it.

## What to build

Implement exactly the v1 scope in `DESIGN.md`:
- `POST /shorten` → `201` with `{code, short_url, expires_at}`; a **new code per call** (D6a);
  safe retries via an optional **`Idempotency-Key` header** that caches and **replays the
  original response verbatim** (including the `201`) and returns `422` if the same key arrives
  with a different body (D6b). The key store is in-memory with a TTL (`IDEMPOTENCY_TTL`,
  default 24 h). Leave `# NEXT:` notes that the store becomes Redis in production and that the
  IETF draft's `409`-while-in-flight case is a named cut.
- `GET /{code}` → `302` with correct `Location`, **`Cache-Control: no-store`** on the response,
  UTM merge (stored params are the base, incoming query params win on conflict), best-effort
  background click recording, `404` unknown / `410` expired-or-inactive. Store and redirect the
  URL **verbatim, never normalized**.
- `GET /stats/{code}` → the exact payload in `DESIGN.md §5.3`.
- `GET /qr/{code}` → PNG via `qrcode[pil]`; `404` unknown.
- `GET /health` (liveness), `GET /ready` (checks DB, `503` if down), `GET /metrics` (simple
  JSON counters: redirects, errors, links created — **no percentiles**, that's a deliberate cut).
- **Chaos hook:** fault injection (`CHAOS_ANALYTICS_ERROR_RATE`, `CHAOS_ANALYTICS_LATENCY_MS`)
  implemented **inside the click-recording service function**, NOT as HTTP middleware —
  middleware wraps the request lifecycle and cannot intercept a `BackgroundTask`. The redirect
  must be provably unaffected.
- In-memory per-IP rate limiting (`429`), no external services.
- Privacy: store `sha256(ip+salt)[:16]`, never the raw IP.
- Code generation: 7-char base62 via `secrets`, retry on `UNIQUE` violation, and reject
  reserved words (`shorten`, `stats`, `qr`, `health`, `ready`, `metrics`, `docs`, `redoc`,
  `openapi.json`).

Follow the layout and layering in `DESIGN.md §10` (`router → service → repository → models`,
dependencies pointing inward; no `normalize.py` — that belongs to the descoped dedup feature).
Storage must sit behind a `Repository` interface with a `SQLiteRepository` implementation, so
the engine is swappable.

## Documentation standard (this is a hard requirement, not a nice-to-have)

Documentation quality is graded. Follow these rules everywhere:

- **Explain the *why*, never the *how*.** The code already shows *how*. Comments and docstrings
  must justify decisions: why best-effort here, why a retry there, why this status code, why
  `Cache-Control: no-store` on the redirect. A comment that restates the code (`# increment i`)
  is worse than no comment. If a line is obvious, say nothing.
- **Google-style docstrings, PEP 257 compliant**, on every module, class, and public function.
  Module docstrings state the module's responsibility and its key design rationale in two or
  three sentences. Function docstrings use `Args:`, `Returns:`, `Raises:` sections where
  relevant, but lead with a one-line summary of the function's *purpose*.
- **Full type hints (PEP 484)** on every signature; **PEP 8** formatting throughout.
- **Comments must be self-contained. Do NOT reference `DESIGN.md`, `BENCHMARK.md`, or the
  D-tags (D1, D6c, …) from code.** Those are internal, unversioned artifacts: a reference to
  them rots the moment a decision is renumbered and is meaningless to anyone reading the code
  without that exact file open. Inline the *reasoning itself* instead, so it travels with the
  code. Write `# Best-effort by design: a failing analytics write must never degrade the
  redirect, the one contract this service must keep.` — never `# ... (DESIGN.md D1)`.
- **Exception:** referencing a *stable, external* standard is encouraged where it justifies a
  choice — an RFC, a CVE, a ticket ID, or a well-known API convention. For example,
  `# Idempotency-Key semantics follow the Stripe model: replay the first response, 422 on body
  mismatch.` is good, because it points to a durable spec rather than an internal doc.
- Where something was deliberately cut for the time-box, mark it `# NEXT: <what and why>` so the
  reviewer can see the boundary was a choice. Required `# NEXT:` notes at minimum: Redis for the
  idempotency store and rate limiter (all in-memory state is single-process only), the 409
  in-flight case, bulk creation, and the dedup flag with its `(owner, url_hash)` multi-tenant key.

Example of the expected docstring/comment tone:

```python
def record_click(link_id: int, request: Request) -> None:
    """Persist a click event on a best-effort basis.

    Runs off the redirect's critical path (via BackgroundTasks) so that a failing or slow
    analytics write can never degrade the redirect itself — the core contract this service
    must keep. Failures are swallowed and logged, never re-raised.

    Args:
        link_id: FK of the link that was resolved.
        request: The inbound request, used to derive referrer, user-agent and a hashed IP.
    """
    # IP is hashed, not stored raw: an IP is personal data (GDPR) and we only need approximate
    # uniqueness, not identity. Pseudonymisation, not anonymisation — minimise, don't pretend.
    ...
```

## Interactive API docs (Swagger)

FastAPI generates an OpenAPI schema automatically and serves **Swagger UI at `/docs`** and
**ReDoc at `/redoc`** with no extra dependency — use this instead of hand-rolling anything.
Make the generated docs genuinely useful:
- Set app-level `title`, `description`, `version`, and organise routes with `tags`
  (e.g. `links`, `operations`).
- On every route give an explicit `status_code`, a `response_model`, and a `summary` plus a
  short `description`. Document alternate responses (`404`, `410`, `422`, `429`) via the
  `responses={}` argument so they appear in the schema.
- Put realistic `examples` on the Pydantic request/response models (via `Field(examples=[...])`
  or `model_config = {"json_schema_extra": {...}}`), so the Swagger "try it out" panel is
  pre-filled with something that works.

## Tests

Implement the pytest suite in `DESIGN.md §12` using FastAPI's `TestClient`:
`test_shorten_ok`, `test_default_creates_new` (same URL twice → two different codes),
`test_idempotency_key_replays` (same key → same code and status, one link),
`test_idempotency_key_conflict` (`422`), `test_shorten_invalid_url` (`400`),
`test_redirect_ok` (`302` + `Location` + `Cache-Control: no-store`), `test_redirect_unknown`
(`404`), `test_redirect_expired` (`410`), `test_stats_counts_clicks`, and
`test_redirect_survives_chaos` (chaos error rate 1.0 → redirect still `302`; its docstring must
state honestly that it is a **regression guard against coupling analytics into the response
path** — a naive synchronous implementation fails it). Each test carries a one-line docstring
stating the invariant it protects.

## Deliverables

- The full `app/` package and `tests/` per the layout.
- `requirements.txt` with pinned-enough versions (the stack in `DESIGN.md §11`).
- `README.md` containing: how to run locally (`uvicorn app.main:app --reload`), a note that
  interactive docs live at `/docs`, working `curl` examples for every endpoint (shorten —
  including one with `-H "Idempotency-Key: demo-1"` sent twice —, redirect with `-I`, stats,
  qr), a short "chaos demo" snippet (`CHAOS_ANALYTICS_ERROR_RATE=1.0 uvicorn ...` then a
  redirect that still works), and the design-notes paragraph from `DESIGN.md §13`.
- An **optional** `Dockerfile` (app only, SQLite inside), clearly marked as not required to
  evaluate — the default path must be zero-dependency `uvicorn`.

## Constraints & definition of done

- Python 3.11+, FastAPI, no external services, SQLite by default.
- `uvicorn app.main:app` starts cleanly on a fresh machine with only `pip install -r
  requirements.txt`.
- All tests pass. `/docs` renders with examples. The chaos toggle demonstrably leaves the
  redirect green (and its latency flat) while failing or slowing analytics.
- Every module has a docstring explaining its responsibility and rationale; no comment merely
  restates code; the required `# NEXT:` notes are present.

Build it incrementally: models and schemas first, then repository, then services, then routers
and middleware, then tests, then the README. After each layer, briefly confirm it matches
`DESIGN.md` before moving on.
