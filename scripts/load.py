"""Throughput and gateway overhead under load. Usage: python -m scripts.load [--seconds 10] [--rate 100]

Starts its own mock provider and one gateway process, in a temporary database on the Compose Postgres and
in Redis database 15, and removes both at the end. Three runs of Locust:

  direct  steady rate, straight to the mock: the time without a gateway
  steady  the same rate through the gateway
  max     as fast as the users can go

Overhead comes from the traces (request time minus provider time) and, as a check that the traces do not
flatter us, from the difference between what clients saw in `steady` and in `direct`.
"""

import argparse
import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import httpx
import psutil
import redis

from gateway.auth import create_key
from gateway.config import Settings
from gateway.migrate import migrate

DATABASE = "gateway_load"
REDIS_DB = 15
TOKEN = "load-test-only-token"
OVERHEAD = """
SELECT count(*) AS n, coalesce(sum((status <> 'ok')::int), 0) AS failed,
  percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms - upstream_ms) FILTER (WHERE status = 'ok') AS p50,
  percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms - upstream_ms) FILTER (WHERE status = 'ok') AS p95
FROM requests WHERE created_at BETWEEN $1 AND $2
"""
STAGES = """
SELECT name, percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) AS p50,
  percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) AS p95
FROM spans WHERE start_ts BETWEEN $1 AND $2 GROUP BY 1 ORDER BY 3 DESC
"""


def config(mock: str, cache: bool) -> dict:
    provider = {"type": "openai_compat", "base_url": f"{mock}/v1"}
    backend = {"provider": "mock", "model": "mock", "price": {"input": 1, "output": 2}}
    body = {"providers": {"mock": provider}, "models": {"fast": {"backends": [backend]}}}
    if cache:
        # A long timeout: a skipped lookup would make the gateway look faster than it is.
        body["cache"] = {"provider": "mock", "model": "mock-embed", "threshold": 0.94, "timeout_s": 5}
    return body


def serve(app: str, port: int, env: dict) -> subprocess.Popen:
    command = [sys.executable, "-m", "uvicorn", app, "--factory", "--port", str(port)]
    return subprocess.Popen([*command, "--log-level", "warning"], env=os.environ | env)


def wait_for(url: str, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and process.poll() is None:
        try:
            httpx.get(url)
            return
        except httpx.TransportError:
            time.sleep(0.1)
    raise SystemExit(f"nothing answered at {url}")


def cpu_seconds(process: subprocess.Popen) -> float:
    times = psutil.Process(process.pid).cpu_times()
    return times.user + times.system


def locust(target: str, key: str, model: str, users: int, rate: float, seconds: int, out: Path) -> dict:
    env = {"LOAD_KEY": key, "LOAD_MODEL": model, "LOAD_RATE": str(rate / users), "LOAD_OUT": str(out)}
    command = [sys.executable, "-m", "locust", "-f", str(Path(__file__).with_name("locustfile.py"))]
    command += ["--headless", "--host", f"{target}/v1", "-u", str(users), "-r", str(users)]
    # Three more seconds, because the first three are warm-up and not counted.
    command += ["-t", f"{seconds + 3}s", "--only-summary", "--exit-code-on-error", "0"]
    done = subprocess.run(command, env=os.environ | env, capture_output=True, text=True)
    if done.returncode or not out.exists():
        raise SystemExit(f"locust failed:\n{done.stderr[-2000:]}")
    result = json.loads(out.read_text())
    out.unlink()
    if not result["times"]:
        raise SystemExit(f"no request succeeded: {result['failures']}")
    cuts = statistics.quantiles(result["times"], n=100)
    rps = len(result["times"]) / result["seconds"]
    failed = sum(result["failures"].values())
    return {"rps": rps, "p50": cuts[49], "p95": cuts[94], "failed": failed, "why": result["failures"]}


async def rebuild(admin_url: str, create: bool) -> None:
    conn = await asyncpg.connect(admin_url)
    await conn.execute(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)")
    if create:
        await conn.execute(f"CREATE DATABASE {DATABASE}")
    await conn.close()


async def new_key(url: str) -> str:
    await migrate(url)
    conn = await asyncpg.connect(url)
    key = await create_key(conn, "load", rpm_limit=10**9, tpm_limit=2 * 10**9)
    await conn.execute("UPDATE tenants SET daily_budget_usd = 900000, monthly_budget_usd = 900000")
    await conn.close()
    return key["api_key"]


async def traces(url: str, start, end) -> tuple:
    conn = await asyncpg.connect(url)
    overhead = await conn.fetchrow(OVERHEAD, start, end)
    stages = await conn.fetch(STAGES, start, end)
    await conn.close()
    return overhead, stages


async def database_now(url: str):
    conn = await asyncpg.connect(url)
    now = await conn.fetchval("SELECT now()")
    await conn.close()
    return now


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=10, help="length of each of the three runs")
    parser.add_argument("--rate", type=float, default=100, help="requests per second in the steady runs")
    parser.add_argument("--users", type=int, default=20)
    parser.add_argument("--latency-ms", type=int, default=50, help="how long the mock provider thinks")
    parser.add_argument("--no-cache", action="store_true", help="leave the semantic cache out")
    parser.add_argument("--port", type=int, default=8130, help="gateway port; the mock uses the next one")
    args = parser.parse_args()

    base = Settings(admin_token=TOKEN)
    db_url = urlsplit(base.database_url)._replace(path=f"/{DATABASE}").geturl()
    redis_url = urlsplit(base.redis_url)._replace(path=f"/{REDIS_DB}").geturl()
    store = redis.Redis.from_url(redis_url)
    asyncio.run(rebuild(base.database_url, create=True))
    store.flushdb()
    processes = []
    with tempfile.TemporaryDirectory() as folder:
        try:
            key = asyncio.run(new_key(db_url))
            mock, gateway = f"http://127.0.0.1:{args.port + 1}", f"http://127.0.0.1:{args.port}"
            path, out = Path(folder, "config.yaml"), Path(folder, "times.json")
            path.write_text(json.dumps(config(mock, not args.no_cache)))
            env = {"DATABASE_URL": db_url, "REDIS_URL": redis_url, "CONFIG_PATH": str(path)}
            latency = {"MOCK_LATENCY_MS": str(args.latency_ms)}
            processes.append(serve("mock_provider.main:create_app", args.port + 1, latency))
            processes.append(serve("gateway.main:create_app", args.port, env | {"ADMIN_TOKEN": TOKEN}))
            wait_for(f"{mock}/control", processes[0])
            wait_for(f"{gateway}/health", processes[1])

            print(f"{platform.platform()}, {os.cpu_count()} cores, load average {os.getloadavg()[0]:.1f}")
            print(
                f"{args.users} users, provider {args.latency_ms} ms, cache {'off' if args.no_cache else 'on'}"
            )
            runs = {}
            for name, target, model, rate in (
                ("direct", mock, "mock", args.rate),
                ("steady", gateway, "fast", args.rate),
                ("max", gateway, "fast", 0),
            ):
                start = asyncio.run(database_now(db_url))
                cpu = cpu_seconds(processes[1])
                run = runs[name] = locust(target, key, model, args.users, rate, args.seconds, out)
                line = (
                    f"{name:6} {run['rps']:6.0f} req/s  client p50 {run['p50']:6.1f} p95 {run['p95']:6.1f} ms"
                )
                print(f"{line}  failed {run['failed']} {run['why'] or ''}")
                if target == mock:
                    continue
                time.sleep(2)  # rows are written after the reply
                overhead, stages = asyncio.run(traces(db_url, start, asyncio.run(database_now(db_url))))
                print(
                    f"       overhead in {overhead['n']} traces: p50 {overhead['p50']:.1f} "
                    f"p95 {overhead['p95']:.1f} ms, not ok: {overhead['failed']}, "
                    f"gateway CPU {(cpu_seconds(processes[1]) - cpu) / overhead['n'] * 1000:.1f} ms a request"
                )
                print("       stage p50/p95:", ", ".join(f"{s[0]} {s[1]:.1f}/{s[2]:.1f}" for s in stages))
            extra = {p: runs["steady"][p] - runs["direct"][p] for p in ("p50", "p95")}
            print(f"steady minus direct, seen by clients: p50 {extra['p50']:.1f} p95 {extra['p95']:.1f} ms")
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                process.wait(15)
            asyncio.run(rebuild(base.database_url, create=False))
            store.flushdb()


if __name__ == "__main__":
    main()
