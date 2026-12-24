"""Send prompts through a running gateway, save every answer, and never spend more than the cap.

The cap is the gateway's own budget: each batch gets a tenant whose budget is what is left of the cap.
The gateway reserves the most a request could cost before sending it, so requests in flight are counted.
That also means a run can stop slightly early, when what is left cannot cover the next request.
"""

import asyncio
import hashlib
import json
import secrets
from collections import deque
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

import httpx

WORKLOAD = Path(__file__).with_name("workload.jsonl")
RESULTS = Path(__file__).with_name("results")
CAPPED = "spend cap reached"


class EvalError(Exception):
    """Something the person running the eval has to fix. The message is all they need to see."""


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def latest(path: Path) -> dict[str, dict]:
    """The newest record for each id. A failed request that was tried again has two."""
    return {r["id"]: r for r in read_jsonl(path)}


@dataclass
class Job:
    id: str
    model: str
    prompt: str
    cache: bool = False
    headers: dict = field(default_factory=dict)


class Run:
    """One saved run: a folder with run.json and one JSONL file of records per batch."""

    def __init__(self, folder: Path, cap: Decimal, settings: dict):
        """Opens the run, or resumes it if the folder exists. Resuming with other settings is refused."""
        self.folder, self.cap, self.file = folder, cap, folder / "run.json"
        if self.file.exists():
            self.meta = json.loads(self.file.read_text())
            changed = [k for k, v in settings.items() if self.meta["settings"].get(k) != v]
            if changed:
                raise EvalError(f"{folder} was started with other settings: {', '.join(changed)}")
            for path in folder.glob("*.jsonl"):
                # A crash can cut off the last line. Drop it, and that request is sent again.
                text = path.read_text()
                if not text.endswith("\n"):
                    path.write_text(text[: text.rfind("\n") + 1])
        else:
            folder.mkdir(parents=True, exist_ok=True)
            # The random part gives every run an empty cache and an unspent budget.
            self.meta = {"uid": secrets.token_hex(4), "settings": settings, "tenants": {}, "stopped": {}}
        self.save()

    def save(self) -> None:
        self.meta["cap_usd"] = str(self.cap)
        self.file.write_text(json.dumps(self.meta, indent=2) + "\n")

    def path(self, batch: str) -> Path:
        return self.folder / f"{batch}.jsonl"

    def records(self, batch: str) -> dict[str, dict]:
        return latest(self.path(batch))


class Gateway:
    def __init__(self, url: str, admin_token: str):
        self.http = httpx.AsyncClient(base_url=url, timeout=300)
        self.admin_headers = {"X-Admin-Token": admin_token}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.http.aclose()

    async def admin(self, method: str, path: str, **kwargs):
        try:
            response = await self.http.request(method, f"/admin{path}", headers=self.admin_headers, **kwargs)
        except httpx.HTTPError as exc:
            raise EvalError(f"cannot reach the gateway at {self.http.base_url}: {exc}") from exc
        if response.status_code >= 400:
            raise EvalError(f"{method} /admin{path} failed: {response.status_code} {response.text[:200]}")
        return response.json(parse_float=Decimal)

    async def models(self) -> dict[str, list[str]]:
        """Alias to the models that may answer it. Only backends that are switched on."""
        return (await self.admin("GET", "/models"))["models"]

    async def spent(self, tenant_id: int) -> Decimal:
        """Everything the tenant was charged, including requests whose answer never reached us."""
        total, before = Decimal(0), None
        while True:
            params = {"tenant_id": tenant_id, "limit": 500} | ({"before": before} if before else {})
            rows = (await self.admin("GET", "/requests", params=params))["requests"]
            total += sum((Decimal(r["cost_usd"]) for r in rows), Decimal(0))
            if len(rows) < 500:
                return total
            before = rows[-1]["created_at"]

    async def logged(self, trace_id: str) -> dict:
        """The gateway's own record of a request. It is written just after the reply is sent."""
        path = f"/admin/traces/{trace_id}"
        for _ in range(100):
            response = await self.http.get(path, headers=self.admin_headers)
            if response.status_code == 200:
                return response.json(parse_float=Decimal)
            await asyncio.sleep(0.05)
        raise EvalError(f"no log for trace {trace_id}, so its cost is unknown")

    async def ask(self, key: str, job: Job, max_tokens: int) -> dict:
        headers = {"Authorization": f"Bearer {key}"} | ({} if job.cache else {"X-Cache": "bypass"})
        body = {
            "model": job.model,
            "messages": [{"role": "user", "content": job.prompt}],
            "temperature": 0,
            "max_tokens": max_tokens,
        }
        response = await self.http.post("/v1/chat/completions", json=body, headers=headers | job.headers)
        if "x-trace-id" not in response.headers:
            raise EvalError(f"the gateway answered {response.status_code} without a trace ID")
        trace = await self.logged(response.headers["x-trace-id"])
        row = trace["request"]
        lookup = next((s["attributes"] for s in trace["spans"] if s["name"] == "cache_lookup"), {})
        ok = response.status_code == 200
        choice = response.json()["choices"][0] if ok else {}
        return {
            "id": job.id,
            "ok": ok,
            "error": row["error"],
            "text": choice["message"]["content"] if ok else None,
            "finish_reason": choice.get("finish_reason"),
            "model": row["model_used"],
            "cache": row["cache_status"],
            "cache_error": lookup.get("error"),
            "cost_usd": str(row["cost_usd"]),
            "latency_ms": float(row["latency_ms"]),
            "trace_id": row["trace_id"],
        }


async def run_batch(
    gateway: Gateway, run: Run, batch: str, waves: list[list[Job]], max_tokens: int, concurrency: int = 4
) -> str | None:
    """Send what has no answer yet. Returns why it stopped early, or None if everything was sent.

    A wave starts only when the one before it is finished, so paraphrases find the cache filled.
    """
    done = {i for i, r in run.records(batch).items() if r["ok"]}
    waves = [[job for job in wave if job.id not in done] for wave in waves]
    run.meta["stopped"].pop(batch, None)
    if not any(waves):
        run.save()
        return None
    name = f"eval-{run.meta['uid']}-{batch}"
    # The key is never saved, so resuming makes another one for the same tenant.
    limits = {"rpm_limit": 1_000_000, "tpm_limit": 1_000_000_000}
    key = await gateway.admin("POST", "/keys", json={"tenant": name} | limits)
    tenants = run.meta["tenants"]
    if tenants.setdefault(batch, key["tenant_id"]) != key["tenant_id"]:
        raise EvalError(f"{run.folder} was started on another gateway database")
    run.save()
    others = [await gateway.spent(t) for b, t in tenants.items() if b != batch]
    left = max(run.cap - sum(others, Decimal(0)), Decimal(0)).quantize(Decimal("0.000001"), ROUND_DOWN)
    # shortcut: gateway budgets restart each month, so a run resumed in a later month can overspend.
    # Start a new run instead, or give budgets a fixed start date if long runs become normal.
    budget = {"daily_usd": str(left), "monthly_usd": str(left)}
    await gateway.admin("PUT", f"/budgets/{key['tenant_id']}", json=budget)

    stopped: str | None = None
    active = 0
    with run.path(batch).open("a") as out:

        async def worker(todo: deque[Job]) -> None:
            nonlocal stopped, active
            while todo and not stopped:
                job = todo.popleft()
                try:
                    record = await gateway.ask(key["api_key"], job, max_tokens)
                except (httpx.HTTPError, EvalError) as exc:
                    stopped = f"{type(exc).__name__}: {exc}"
                    return
                if record["error"] == "budget_exceeded":
                    # Others in flight hold more than they will cost, so leave the job to them. If there
                    # are none, the money is really gone.
                    todo.appendleft(job)
                    if active == 1:
                        stopped = CAPPED
                    break
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
                out.flush()
            active -= 1

        for wave in waves:
            todo, active = deque(wave), concurrency
            # Every worker finishes the request it is on, so nothing is paid for and then lost.
            await asyncio.gather(*(worker(todo) for _ in range(concurrency)))
    if stopped:
        run.meta["stopped"][batch] = stopped
    run.save()
    return stopped


def digest(rows: list[dict]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:16]
