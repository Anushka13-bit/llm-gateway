"""Does recovery get users to an answer sooner? 100 simulated goals under four setups.

    python -m evals.recovery.simulate                        # mock provider: checks the pipeline only
    python -m evals.recovery.simulate --live --max-usd 1     # the models in configs/gateway.yaml, costs money

Starts its own gateways. Needs the Compose databases. The spend cap is shared equally by the setups and
enforced by the gateway's own budgets, so it cannot be overshot.

The simulated user asks, and if the answer does not match the goal's pattern asks again, up to 5 messages.
They hold back one detail until the gateway asks for it, or until their fourth message. These are
assumptions, not observations: simulated users are not real users. In mock mode the "models" are scripted,
so the numbers only show that every step runs and is counted. They say nothing about any model.
"""

import argparse
import asyncio
import json
import re
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import asyncpg
import httpx

from gateway.auth import create_key
from gateway.config import GatewayConfig, RecoveryConfig, Settings, load_config
from gateway.main import create_app
from mock_provider.main import create_app as create_mock
from scripts.live import LiveServer

HERE = Path(__file__).parent
SETUPS = {"none": None, "escalate": 1, "+ rewrite": 2, "full ladder": 3}
MAX_MESSAGES = 5
RIGHT, WRONG = "MOCK-CORRECT", "mock wrong answer"


def goals() -> list[list[str]]:
    lines = (HERE / "goals.txt").read_text().splitlines()
    return [line.split(" | ", 3) for line in lines if not line.startswith("#")]


def mock_config(url: str) -> GatewayConfig:
    def tier(model: str, price: dict) -> dict:
        return {"backends": [{"provider": "mock", "model": model, "price": price}]}

    return GatewayConfig.model_validate(
        {
            "providers": {"mock": {"type": "openai_compat", "base_url": f"{url}/v1"}},
            "models": {
                "fast": tier("mock-small", {"input": 1, "output": 2}),
                "best": tier("mock-large", {"input": 10, "output": 20}),
            },
            "recovery": {"ladder": ["fast", "best"]},
        }
    )


class ScriptedModels:
    """Mock mode. Goals take turns: easy, needs the strong model, needs it twice, needs the detail."""

    def __init__(self, url: str):
        self.client = httpx.Client(base_url=url)

    def prepare(self, n: int) -> None:
        kind = n % 4
        self.set("mock-small", RIGHT if kind == 0 else WRONG)
        self.set("mock-large", WRONG if kind == 3 else RIGHT, [WRONG] if kind == 2 else [])

    def detail_given(self) -> None:
        self.set("mock-small", RIGHT)
        self.set("mock-large", RIGHT)

    def set(self, model: str, reply: str, first: list[str] = ()) -> None:
        self.client.put(f"/control/{model}", json={"reply": reply, "replies": list(first)})


def next_message(n: int, count: int, goal: list[str], asked_back: bool) -> str:
    """What the user writes after `count` messages without a useful answer."""
    ask, reworded, detail, _ = goal
    if asked_back:
        return detail
    if count >= 3:
        return f"That's still wrong. {reworded} {detail}."
    styles = [f"That's wrong. {reworded}", "That didn't work", reworded, ask]
    return styles[(n + count) % 4]


def pursue(client: httpx.Client, n: int, goal: list[str], models: ScriptedModels | None) -> dict | None:
    """One user and one goal. None if the budget ran out on the way."""
    if models:
        models.prepare(n)
    pattern = re.compile(RIGHT if models else goal[3], re.IGNORECASE | re.DOTALL)
    history, text, steps = [], goal[0], []
    for count in range(1, MAX_MESSAGES + 1):
        history.append({"role": "user", "content": text})
        if models and goal[2] in text:
            models.detail_given()
        body = {"model": "fast", "messages": history, "max_tokens": 500}
        response = client.post("/v1/chat/completions", json=body, headers={"X-Session-Id": f"goal-{n}"})
        if response.status_code == 402:
            return None
        response.raise_for_status()
        answer = response.json()["choices"][0]["message"]["content"]
        steps.append(response.headers.get("x-gateway-intervention"))
        asked_back = steps[-1] == "clarify"
        if not asked_back and pattern.search(answer):
            return {"goal": goal[0], "resolved": True, "messages": count, "interventions": steps}
        history.append({"role": "assistant", "content": answer})
        text = next_message(n, count, goal, asked_back)
    return {"goal": goal[0], "resolved": False, "messages": MAX_MESSAGES, "interventions": steps}


async def new_tenant(settings: Settings, name: str, cap: Decimal) -> dict:
    db = await asyncpg.connect(settings.database_url)
    try:
        key = await create_key(db, name, rpm_limit=10**6, tpm_limit=10**9)
        await db.execute("UPDATE tenants SET daily_budget_usd = $2 WHERE id = $1", key["tenant_id"], cap)
        return key
    finally:
        await db.close()


async def totals(settings: Settings, tenant_id: int) -> tuple[Decimal, Decimal, int]:
    """Cost, the part of it caused by interventions, and interventions dropped because the cap was near."""
    db = await asyncpg.connect(settings.database_url)
    try:
        total = "SELECT coalesce(sum(cost_usd), 0) FROM requests WHERE tenant_id = $1"
        extra = "SELECT coalesce(sum(extra_cost_usd), 0) FROM interventions WHERE tenant_id = $1"
        dropped = (
            "SELECT count(*) FROM spans JOIN requests USING (trace_id) "
            "WHERE tenant_id = $1 AND attributes->>'recovery' = 'over budget'"
        )
        return tuple([await db.fetchval(query, tenant_id) for query in (total, extra, dropped)])
    finally:
        await db.close()


def run_setup(
    name: str, config: GatewayConfig, settings: Settings, chosen: list, cap: Decimal, models
) -> dict:
    level = SETUPS[name]
    recovery = config.recovery or RecoveryConfig(ladder=list(config.models))
    recovery = recovery.model_copy(update={"max_level": level}) if level is not None else None
    config = config.model_copy(update={"recovery": recovery})
    key = asyncio.run(new_tenant(settings, f"simulate-{time.time_ns()}", cap))
    results, headers = [], {"Authorization": f"Bearer {key['api_key']}"}
    with LiveServer(create_app(settings, config)) as url:
        with httpx.Client(base_url=url, headers=headers, timeout=180) as client:
            for n, goal in enumerate(chosen):
                result = pursue(client, n, goal, models)
                if result is None:
                    break
                results.append(result)
    # Leaving the block waited for the gateway to write its last rows.
    cost, extra, dropped = asyncio.run(totals(settings, key["tenant_id"]))
    done = max(len(results), 1)
    return {
        "setup": name,
        "finished": len(results),
        "stopped_at_cap": len(results) < len(chosen),
        "dropped_at_cap": dropped,
        "resolved": sum(r["resolved"] for r in results) / done,
        # An unresolved goal counts as the maximum, which flatters the setups that fail most.
        "messages_per_goal": sum(r["messages"] for r in results) / done,
        "interventions": sum(1 for r in results for step in r["interventions"] if step),
        "cost_usd": str(cost),
        "extra_cost_usd": str(extra),
        "goals": results,
    }


def show(runs: list[dict]) -> None:
    print("setup        goals  resolved  messages/goal  vs none  interventions       cost  of which extra")
    base = runs[0]["messages_per_goal"]
    for r in runs:
        change = r["messages_per_goal"] / base - 1 if base else 0
        print(
            f"{r['setup']:12} {r['finished']:5}  {r['resolved']:8.0%}  {r['messages_per_goal']:13.2f}  "
            f"{change:+7.1%}  {r['interventions']:13}  ${float(r['cost_usd']):.6f}  "
            f"${float(r['extra_cost_usd']):.6f}" + ("  STOPPED AT THE SPEND CAP" * r["stopped_at_cap"])
        )
    if any(r["stopped_at_cap"] or r["dropped_at_cap"] for r in runs):
        print("NOT COMPARABLE: the spend cap cut some setups short. Raise --max-usd.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare recovery setups with simulated users.")
    parser.add_argument("--live", action="store_true", help="use configs/gateway.yaml instead of the mock")
    parser.add_argument("--max-usd", type=Decimal, default=Decimal(1), help="spend cap for the whole run")
    parser.add_argument("--goals", type=int, default=100)
    args = parser.parse_args()
    settings, chosen = Settings(), goals()[: args.goals]
    cap = args.max_usd / len(SETUPS)
    if args.live:
        config = load_config(settings.config_path)
        runs = [run_setup(name, config, settings, chosen, cap, None) for name in SETUPS]
    else:
        with LiveServer(create_mock()) as url:
            models = ScriptedModels(url)
            runs = [run_setup(name, mock_config(url), settings, chosen, cap, models) for name in SETUPS]
    label = "live" if args.live else "PIPELINE CHECK with scripted mock models: not evidence of any benefit"
    print(label)
    show(runs)
    # Mock results are ignored by git.
    kind = "live" if args.live else "mock.local"
    out = HERE.parent / "results" / f"recovery-{datetime.now(UTC):%Y%m%d-%H%M%S}-{kind}.json"
    out.parent.mkdir(exist_ok=True)
    report = {"label": label, "max_usd": str(args.max_usd), "goals": len(chosen), "runs": runs}
    out.write_text(json.dumps(report, indent=2) + "\n")
    print("saved", out)


if __name__ == "__main__":
    main()
