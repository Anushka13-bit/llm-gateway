"""Lookup time with a full cache scope. Usage: python -m scripts.cache_latency <base_url> <api_key> [entries]

Reads times from the traces, so it measures the gateway and not the client.
"""

import asyncio
import json
import random
import sys

import asyncpg
import httpx

from gateway.config import Settings

FILL = """
INSERT INTO cache_entries
  (tenant_id, scope, fingerprint, embedding, response, model, tokens_in, tokens_out, expires_at)
SELECT tenant_id, scope, ARRAY['', 'filler', 'filler ' || n], $3::text::vector, 'filler', 'filler', 1, 1,
  now() + interval '1 hour'
FROM cache_entries, generate_series(1, $2::int) n WHERE id = $1
"""
TIMES = """
SELECT attributes->>'status' AS status, count(*) AS n,
  percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) AS p50,
  percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) AS p95
FROM spans WHERE name = 'cache_lookup' AND trace_id = ANY($1::uuid[]) GROUP BY 1
"""


async def main(url: str, key: str, entries: int) -> None:
    db = await asyncpg.connect(Settings().database_url)
    async with httpx.AsyncClient(
        base_url=url, headers={"Authorization": f"Bearer {key}"}, timeout=60
    ) as client:

        async def ask(text: str) -> httpx.Response:
            body = {"model": "fast", "max_tokens": 5, "messages": [{"role": "user", "content": text}]}
            return (await client.post("/v1/chat/completions", json=body)).raise_for_status()

        await db.execute("DELETE FROM cache_entries WHERE model = 'filler'")
        for text in ("Name a colour of the rainbow.", "Name one."):
            await ask(text)
        await asyncio.sleep(1)
        newest = await db.fetchrow(
            "SELECT id, vector_dims(embedding) AS size FROM cache_entries ORDER BY id DESC LIMIT 1"
        )
        unrelated = json.dumps([random.uniform(-1, 1) for _ in range(newest["size"])])
        await db.execute(FILL, newest["id"], entries, unrelated)
        await db.execute("ANALYZE cache_entries")
        start = random.randrange(10**9)
        questions = [f"Name city number {start + n} in a list of cities." for n in range(60)]
        replies = [await ask(q) for q in questions * 2]
        await asyncio.sleep(1)
        rows = await db.fetch(TIMES, [r.headers["x-trace-id"] for r in replies])
        await db.execute("DELETE FROM cache_entries WHERE model = 'filler'")
    await db.close()
    print(f"{entries} other entries in the same scope")
    for r in rows:
        print(f"{r['status']:5} n={r['n']} lookup p50 {r['p50']:.0f} ms, p95 {r['p95']:.0f} ms")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 5000))
