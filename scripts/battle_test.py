"""Battle-test client: drives a *running* shortener with concurrent load and adversarial input.

Each scenario is a self-contained probe run against a base URL, printing machine-readable result
lines. Server lifecycle (env toggles, worker count) is managed by the caller, because the
interesting variables — injected latency, error rate, `--workers N` — are process-level and must
differ per scenario. Uses only stdlib + httpx (already a dependency), so no extra install.
"""

from __future__ import annotations

import asyncio
import statistics
import sys
import time

import httpx


async def _create(client: httpx.AsyncClient, url: str = "https://example.com/x") -> str:
    r = await client.post("/shorten", json={"url": url})
    return r.json()["code"]


async def _concurrent(coro_factory, total: int, concurrency: int) -> list:
    """Run ``total`` coroutines with a bounded concurrency, returning their results."""
    sem = asyncio.Semaphore(concurrency)

    async def guarded(i: int):
        async with sem:
            return await coro_factory(i)

    return await asyncio.gather(*[guarded(i) for i in range(total)])


def _percentiles(latencies_ms: list[float]) -> tuple[float, float, float]:
    s = sorted(latencies_ms)
    p50 = statistics.median(s)
    p99 = s[min(len(s) - 1, int(len(s) * 0.99))]
    return p50, p99, s[-1]


async def redirect_load(base_url: str, label: str, total: int = 1000, concurrency: int = 50) -> None:
    """Measure redirect latency distribution under concurrent load."""
    async with httpx.AsyncClient(
        base_url=base_url, limits=httpx.Limits(max_connections=concurrency), timeout=45.0
    ) as c:
        code = await _create(c)

        async def hit(_):
            t = time.perf_counter()
            r = await c.get(f"/{code}", follow_redirects=False)
            return (time.perf_counter() - t) * 1000.0, r.status_code

        results = await _concurrent(hit, total, concurrency)
    lat = [x[0] for x in results]
    statuses = sorted({x[1] for x in results})
    p50, p99, mx = _percentiles(lat)
    print(f"[{label}] n={total} concurrency={concurrency} statuses={statuses}")
    print(f"[{label}] redirect_latency_ms p50={p50:.1f} p99={p99:.1f} max={mx:.1f}")


async def failure_isolation(base_url: str) -> None:
    """Redirect must stay 302 while analytics is forced to fail; errors counter must climb."""
    total, concurrency = 300, 50
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as c:
        code = await _create(c)

        async def hit(_):
            r = await c.get(f"/{code}", follow_redirects=False)
            return r.status_code

        statuses = await _concurrent(hit, total, concurrency)
        await asyncio.sleep(0.5)  # let background click writes finish failing
        metrics = (await c.get("/metrics")).json()
    non_302 = [s for s in statuses if s != 302]
    print(f"[failure] redirects={total} non_302={len(non_302)} statuses={sorted(set(statuses))}")
    print(f"[failure] metrics={metrics}")


async def idempotency_race(base_url: str) -> None:
    """Fire the same key concurrently: single-process store has a lookup/save race window."""
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as c:
        headers = {"Idempotency-Key": "race-key"}

        async def hit(_):
            r = await c.post("/shorten", json={"url": "https://a.b/c"}, headers=headers)
            return r.json().get("code")

        codes = await _concurrent(hit, 20, 20)
    distinct = {x for x in codes if x}
    print(f"[idem_race] requests=20 distinct_codes={len(distinct)} (>1 => in-flight race hit)")


async def idempotency_sequential(base_url: str) -> None:
    """Two SEQUENTIAL requests, same key: a well-behaved client should get one code."""
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as c:
        headers = {"Idempotency-Key": "seq-key"}
        a = (await c.post("/shorten", json={"url": "https://a.b/c"}, headers=headers)).json()["code"]
        b = (await c.post("/shorten", json={"url": "https://a.b/c"}, headers=headers)).json()["code"]
    print(f"[idem_seq] code_a={a} code_b={b} same={(a == b)} (False => cross-worker duplicate)")


async def ratelimit_burst(base_url: str, n: int) -> None:
    """Burst n requests from one IP; count how many are rejected with 429."""
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as c:
        async def hit(_):
            return (await c.get("/nope", follow_redirects=False)).status_code

        statuses = await _concurrent(hit, n, 20)
    from collections import Counter

    print(f"[ratelimit] burst={n} status_counts={dict(Counter(statuses))}")


async def create_contention(base_url: str) -> None:
    """Hammer the write path; surface SQLite lock-induced 5xx if any."""
    total, concurrency = 400, 80
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as c:
        async def hit(_):
            return (await c.post("/shorten", json={"url": "https://a.b/c"})).status_code

        statuses = await _concurrent(hit, total, concurrency)
    from collections import Counter

    counts = Counter(statuses)
    five_xx = sum(v for k, v in counts.items() if k >= 500)
    print(f"[create_load] n={total} concurrency={concurrency} status_counts={dict(counts)} 5xx={five_xx}")


async def adversarial(base_url: str) -> None:
    """Assorted malformed / dangerous inputs; each line reports the observed status."""
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as c:
        checks = []
        for scheme in ["javascript:alert(1)", "data:text/html,x", "file:///etc/passwd", "//evil.com"]:
            s = (await c.post("/shorten", json={"url": scheme})).status_code
            checks.append((f"scheme {scheme[:20]!r} -> {s}", s == 400))
        # verbatim storage: fragment + params must survive byte-for-byte
        weird = "https://Ex.com/p?b=2&a=1#frag"
        code = (await c.post("/shorten", json={"url": weird})).json()["code"]
        stored = (await c.get(f"/stats/{code}")).json()["original_url"]
        checks.append((f"verbatim stored == sent ({stored})", stored == weird))
        # oversized batch -> 413
        big = {"items": [{"url": "https://a.b/c"}] * 1000}
        s = (await c.post("/shorten/bulk", json=big)).status_code
        checks.append((f"bulk 1000 items -> {s}", s == 413))
        # malformed json body -> 422 (pydantic)
        s = (await c.post("/shorten", json={"url": None})).status_code
        checks.append((f"url=null -> {s}", s == 422))
    for desc, ok in checks:
        print(f"[adversarial] {'PASS' if ok else 'FAIL'} {desc}")


SCENARIOS = {
    "redirect_load": lambda b, a: redirect_load(
        b, a[0] if a else "run", int(a[1]) if len(a) > 1 else 1000, int(a[2]) if len(a) > 2 else 50
    ),
    "failure_isolation": lambda b, a: failure_isolation(b),
    "idempotency_race": lambda b, a: idempotency_race(b),
    "idempotency_sequential": lambda b, a: idempotency_sequential(b),
    "ratelimit_burst": lambda b, a: ratelimit_burst(b, int(a[0]) if a else 100),
    "create_contention": lambda b, a: create_contention(b),
    "adversarial": lambda b, a: adversarial(b),
}


def main() -> None:
    scenario = sys.argv[1]
    base_url = sys.argv[2]
    extra = sys.argv[3:]
    asyncio.run(SCENARIOS[scenario](base_url, extra))


if __name__ == "__main__":
    main()
