"""Run the workload through several setups and print one comparison table.

Usage: python -m evals.compare --run first --cap 2.00 [--judge judge] [--configs always-small,cache-only]
         [--pairs always-large:always-small] [--url http://localhost:8000]

Needs a running gateway, and ADMIN_TOKEN in the environment or .env. The cap covers the whole run,
judge included. The same command resumes a run that stopped. Results go to evals/results/<run>/.
"""

import argparse
import asyncio
import sys
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from evals.harness import RESULTS, WORKLOAD, EvalError, Gateway, Job, Run, digest, read_jsonl, run_batch
from evals.scoring import (
    false_hits,
    pair_prompt,
    pair_result,
    parse_score,
    passes,
    percentile,
    rubric_prompt,
    shared_family,
)
from gateway.config import Settings


@dataclass
class Config:
    name: str
    model: str
    cache: bool = False
    headers: dict = field(default_factory=dict)


# To compare another setup, add a line. `model` is an alias in the gateway's config.
CONFIGS = [
    Config("always-large", "best"),
    Config("cache-only", "best", cache=True),
    Config("always-small", "fast"),
    Config("always-small-hosted", "fast-hosted"),  # the same without the free local model
]
BASELINE = "always-large"


def answered(run: Run, config: str, items: list[dict]) -> list[tuple[dict, dict]]:
    """Open questions with a good reply: the ones a judge has to look at."""
    records = run.records(config)
    return [(i, records[i["id"]]) for i in items if "rubric" in i and records.get(i["id"], {}).get("ok")]


def related(judge_models: list[str], model: str) -> bool:
    try:
        return bool(shared_family(judge_models, [model]))
    except ValueError as exc:
        raise EvalError(str(exc)) from exc


def refuse_same_family(judge_models: list[str], candidates: list[str]) -> None:
    try:
        shared = shared_family(judge_models, candidates)
    except ValueError as exc:
        raise EvalError(str(exc)) from exc
    if shared:
        raise EvalError(f"the judge is from the same model family as a model it would judge: {shared}")


async def compare(
    gateway: Gateway,
    run: Run,
    items: list[dict],
    configs: list[Config],
    judge: str | None,
    pairs: list[tuple[str, str]],
    max_tokens: int,
    concurrency: int,
) -> None:
    """Fill the run's result files. Stops everything at the first batch that is stopped."""
    models = await gateway.models()
    skipped = {c.name: f"no provider for '{c.model}'" for c in configs if not models.get(c.model)}
    run.meta["skipped"] = skipped
    configs = [c for c in configs if c.name not in skipped]
    if judge:
        if not models.get(judge):
            raise EvalError(f"no provider for the judge '{judge}'")
        # Before anything is spent. A backup may be related: its answers are left out below.
        refuse_same_family(models[judge], [models[c.model][0] for c in configs])
        for model in {m for c in configs for m in models[c.model]}:
            related(models[judge], model)  # stops here if a name is unknown

    async def send(batch: str, waves: list[list[Job]]) -> bool:
        return await run_batch(gateway, run, batch, waves, max_tokens, concurrency) is None

    for c in configs:
        jobs = [(i["kind"], Job(i["id"], c.model, i["prompt"], c.cache, c.headers)) for i in items]
        first = [job for kind, job in jobs if kind == "base"]
        if not await send(c.name, [first, [job for kind, job in jobs if kind != "base"]]):
            return
    if not judge:
        return
    to_judge = {
        c.name: [(i, r) for i, r in answered(run, c.name, items) if not related(models[judge], r["model"])]
        for c in configs
    }
    for name, rows in to_judge.items():
        jobs = [Job(i["id"], judge, rubric_prompt(i["prompt"], i["rubric"], r["text"])) for i, r in rows]
        if not await send(f"judge.{judge}.{name}", [jobs]):
            return
    for a, b in pairs:
        jobs, other = [], {i["id"]: r for i, r in to_judge[b]}
        for item, record in to_judge[a]:
            if item["id"] in other:
                texts = record["text"], other[item["id"]]["text"]
                for order, (first, second) in (("ab", texts), ("ba", texts[::-1])):
                    prompt = pair_prompt(item["prompt"], item["rubric"], first, second)
                    jobs.append(Job(f"{item['id']}#{order}", judge, prompt))
        if not await send(f"pair.{judge}.{a}.{b}", [jobs]):
            return


def share(part: int, whole: int) -> str:
    return f"{part / whole:.1%} ({part}/{whole})" if whole else "-"


def spent(run: Run, batch: str) -> Decimal:
    """Counts every attempt, also the failed ones that were sent again."""
    return sum((Decimal(r["cost_usd"]) for r in read_jsonl(run.path(batch))), Decimal(0))


def summarise(run: Run, config: Config, items: list[dict], judge: str | None) -> dict:
    records = run.records(config.name)
    rows = [(i, records[i["id"]]) for i in items if i["id"] in records]
    good = [(i, r) for i, r in rows if r["ok"]]
    checked = [(i, r) for i, r in good if "check" in i]
    verdicts = run.records(f"judge.{judge}.{config.name}").values() if judge else []
    scores = [parse_score(r["text"]) for r in verdicts if r["ok"]]
    valid = [s for s in scores if s is not None]
    false, unknown = false_hits(good)
    return {
        "items": len(items),
        "sent": len(rows),
        "errors": len(rows) - len(good),
        "cost": spent(run, config.name),
        "latency": [r["latency_ms"] for _, r in good],
        "checked": len(checked),
        "passed": sum(passes(i["check"], r["text"]) for i, r in checked),
        "scores": valid,
        "to_judge": sum("rubric" in i for i, _ in good),
        "judge_malformed": len(scores) - len(valid),
        "judge_errors": len(verdicts) - len(scores),
        "cache": config.cache,
        "hits": sum(r["cache"] == "hit" for _, r in good),
        "false_hits": false,
        "unknown_hits": unknown,
        "lookup_errors": sum(bool(r["cache_error"]) for _, r in good),
        "models": Counter(r["model"] for _, r in good),
    }


def report(
    run: Run, configs: list[Config], items: list[dict], judge: str | None, pairs: list[tuple[str, str]]
) -> str:
    head = "Setup|Answered|Cost|Cost vs large|p50|p95|Checks passed|Judge score|Cache hits|False hits|Models"
    lines = ["| " + " | ".join(head.split("|")) + " |", "|---" * len(head.split("|")) + "|"]
    notes = [f"STOPPED during {batch}: {why}" for batch, why in run.meta["stopped"].items()]
    used = Counter()
    results = {c.name: summarise(run, c, items, judge) for c in configs}
    base = results.get(BASELINE)
    whole = {name for name, s in results.items() if s["sent"] == s["items"] and not s["errors"]}
    for name, s in results.items():
        if not s["sent"]:
            reason = run.meta["skipped"].get(name, "the run stopped first")
            lines.append(f"| {name} | not run: {reason} |" + " |" * 9)
            continue
        used += s["models"]
        state = f"{s['sent'] - s['errors']}/{s['items']}"
        if name not in whole:
            state = f"PARTIAL {state}"
            notes.append(f"{name}: {s['errors']} requests failed, {s['items'] - s['sent']} were not sent.")
        saving = "-"
        if name != BASELINE and {name, BASELINE} <= whole and base["cost"]:
            saving = f"{s['cost'] / base['cost'] - 1:+.1%}"
        judged = "-"
        if s["scores"]:
            judged = f"{sum(s['scores']) / len(s['scores']):.2f} of 5 (n={len(s['scores'])})"
        times = [f"{percentile(s['latency'], p):.0f} ms" if s["latency"] else "-" for p in (0.5, 0.95)]
        cells = [name, state, f"${s['cost']:.6f}", saving, *times, share(s["passed"], s["checked"]), judged]
        cells += [share(s["hits"], sum(s["models"].values())) if s["cache"] else "-"]
        cells += [share(s["false_hits"], s["hits"]) if s["cache"] else "-"]
        cells += [", ".join(f"{m} {n}" for m, n in s["models"].most_common())]
        lines.append("| " + " | ".join(cells) + " |")
        if judge and len(s["scores"]) != s["to_judge"]:
            notes.append(
                f"{name}: judge scored {len(s['scores'])} of {s['to_judge']}, "
                f"{s['judge_malformed']} malformed replies, {s['judge_errors']} errors. "
                "Answers from a model related to the judge are not scored."
            )
        if s["lookup_errors"]:
            notes.append(f"{name}: {s['lookup_errors']} cache lookups FAILED, so the hit rate is too low.")
        if s["unknown_hits"]:
            notes.append(f"{name}: the source of {s['unknown_hits']} hits is unknown.")
    for a, b in pairs:
        records = run.records(f"pair.{judge}.{a}.{b}")
        ids = {i.partition("#")[0] for i in records}
        texts = {i: r["text"] if r["ok"] else None for i, r in records.items()}
        wins = Counter(pair_result(texts.get(f"{i}#ab"), texts.get(f"{i}#ba")) for i in ids)
        notes.append(
            f"Pairs, both orders: {a} won {wins['a']}, {b} won {wins['b']}, ties {wins['tie']}, "
            f"unusable {wins[None]}."
        )
    batches = [p.stem for p in run.folder.glob("*.jsonl")]
    judging = sum((spent(run, b) for b in batches if b.startswith(("judge.", "pair."))), Decimal(0))
    total = sum((spent(run, b) for b in batches), Decimal(0))
    notes.append(f"Total spent ${total:.6f} of a ${run.cap} cap, of which judging ${judging:.6f}.")
    if any(m.startswith("mock") for m in used):
        lines.insert(0, "**MOCK MODELS: this checks the pipeline. It says nothing about quality.**\n")
    return "\n".join(lines + [""] + [f"- {n}" for n in notes])


def pick(names: str | None) -> list[Config]:
    known = {c.name: c for c in CONFIGS}
    chosen = names.split(",") if names else list(known)
    if unknown := set(chosen) - set(known):
        raise EvalError(f"unknown setup: {', '.join(sorted(unknown))}. Known: {', '.join(known)}")
    return [known[n] for n in chosen]


async def main(argv: list[str] | None = None) -> str:
    parser = argparse.ArgumentParser(prog="python -m evals.compare")
    parser.add_argument("--run", required=True, help="name of the results folder")
    parser.add_argument("--cap", required=True, type=Decimal, help="most this run may spend, in USD")
    parser.add_argument("--judge", help="alias of the judge model")
    parser.add_argument("--configs", help="comma separated, all by default")
    parser.add_argument("--pairs", default="", help="setups to judge side by side: a:b,c:d")
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--workload", type=Path, default=WORKLOAD)
    parser.add_argument("--results", type=Path, default=RESULTS)
    parser.add_argument("--max-tokens", type=int, default=4096)  # includes hidden thinking
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args(argv)
    if not args.cap.is_finite() or args.cap < 0:
        raise EvalError("--cap cannot be negative")
    configs = pick(args.configs)
    pairs = [tuple(p.split(":")) for p in args.pairs.split(",") if p]
    names = {c.name for c in configs}
    if any(len(p) != 2 or not set(p) <= names for p in pairs) or (pairs and not args.judge):
        raise EvalError("--pairs needs --judge, and setups that are part of this run, as a:b")
    items = read_jsonl(args.workload)
    if not items:
        raise EvalError(f"no workload at {args.workload}")
    settings = {"workload": digest(items), "max_tokens": args.max_tokens}
    run = Run(args.results / args.run, args.cap, settings)
    async with Gateway(args.url, Settings().admin_token) as gateway:
        await compare(gateway, run, items, configs, args.judge, pairs, args.max_tokens, args.concurrency)
    table = report(run, configs, items, args.judge, pairs)
    (run.folder / "report.md").write_text(table + "\n")
    return table


if __name__ == "__main__":
    try:
        print(asyncio.run(main()))
    except EvalError as exc:
        sys.exit(f"error: {exc}")
