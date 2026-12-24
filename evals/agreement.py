"""Does the judge agree with a human? Usage:

  python -m evals.agreement --make <run>/<setup>     write 50 answers to labels.jsonl, labels empty
  python -m evals.agreement --judge judge --cap 0.50 [--url http://localhost:8000]

A person fills in each "label" with pass or fail, before looking at any judge score. Until all are filled
in, the second command only says how many are missing.
"""

import argparse
import asyncio
import random
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path

from evals.compare import refuse_same_family
from evals.harness import (
    RESULTS,
    WORKLOAD,
    EvalError,
    Gateway,
    Job,
    Run,
    digest,
    latest,
    read_jsonl,
    run_batch,
    write_jsonl,
)
from evals.scoring import PASS_SCORE, agreement, parse_score, rubric_prompt
from gateway.config import Settings

LABELS = Path(__file__).with_name("labels.jsonl")
SAMPLE = 50


def make(folder: Path, labels: Path, workload: Path) -> str:
    if labels.exists() and any(r["label"] for r in read_jsonl(labels)):
        raise EvalError(f"{labels} already has labels, so it was not replaced")
    items = {i["prompt"]: i for i in read_jsonl(workload) if "rubric" in i}  # each question once
    records = latest(folder.parent / f"{folder.name}.jsonl")
    usable = [i for i in items.values() if records.get(i["id"], {}).get("ok")]
    if len(usable) < SAMPLE:
        raise EvalError(f"{folder} has {len(usable)} answers to open questions, {SAMPLE} are needed")
    rows = [
        {
            "label": "",
            "id": i["id"],
            "prompt": i["prompt"],
            "rubric": i["rubric"],
            "answer": records[i["id"]]["text"],
            "model": records[i["id"]]["model"],
        }
        for i in random.Random(0).sample(usable, SAMPLE)
    ]
    write_jsonl(labels, rows)
    return f"wrote {SAMPLE} answers to {labels}. Fill in each label with pass or fail."


def missing_labels(rows: list[dict]) -> int:
    if wrong := {r["label"] for r in rows} - {"pass", "fail", ""}:
        raise EvalError(f"labels must be pass or fail, not: {', '.join(sorted(wrong))}")
    return sum(not r["label"] for r in rows)


async def measure(gateway: Gateway, run: Run, rows: list[dict], judge: str) -> str:
    judge_models = (await gateway.models()).get(judge)
    if not judge_models:
        raise EvalError(f"no provider for the judge '{judge}'")
    refuse_same_family(judge_models, [r["model"] for r in rows])
    jobs = [Job(r["id"], judge, rubric_prompt(r["prompt"], r["rubric"], r["answer"])) for r in rows]
    stopped = await run_batch(gateway, run, "judge", [jobs], run.meta["settings"]["max_tokens"])
    records = run.records("judge")
    replies = [(r["label"], records[r["id"]]) for r in rows if r["id"] in records]
    scores = [(label, parse_score(r["text"])) for label, r in replies if r["ok"]]
    pairs = [(label, "pass" if s >= PASS_SCORE else "fail") for label, s in scores if s is not None]
    failed, malformed = len(replies) - len(scores), len(scores) - len(pairs)
    models = ", ".join(sorted({r["model"] for _, r in replies if r["ok"]}))
    lines = [
        f"judge {models or judge}: compared {len(pairs)} of {len(rows)}, "
        f"{malformed} malformed replies, {failed} errors, stopped: {stopped or 'no'}"
    ]
    if pairs:
        raw, kappa = agreement(pairs)
        lines.append(f"raw agreement {raw:.1%}")
        lines.append(
            f"Cohen's kappa {'undefined, only one label was used' if kappa is None else f'{kappa:.2f}'}"
        )
        counts = Counter(pairs)
        lines += [f"human {h}, judge {j}: {counts[h, j]}" for h in ("pass", "fail") for j in ("pass", "fail")]
    return "\n".join(lines)


async def main(argv: list[str] | None = None) -> str:
    parser = argparse.ArgumentParser(prog="python -m evals.agreement")
    todo = parser.add_mutually_exclusive_group(required=True)
    todo.add_argument("--make", metavar="RUN/SETUP")
    todo.add_argument("--judge")
    parser.add_argument("--cap", type=Decimal, help="most the judge may spend, in USD")
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--labels", type=Path, default=LABELS)
    parser.add_argument("--workload", type=Path, default=WORKLOAD)
    parser.add_argument("--results", type=Path, default=RESULTS)
    args = parser.parse_args(argv)
    if args.make:
        return make(args.results / args.make, args.labels, args.workload)
    rows = read_jsonl(args.labels)
    if not rows:
        raise EvalError(f"no {args.labels}. Create it with --make")
    if missing := missing_labels(rows):
        raise EvalError(f"needs labels: {missing} of {len(rows)} are still empty in {args.labels}")
    if args.cap is None:
        raise EvalError("--cap is needed")
    answers = digest([{k: v for k, v in r.items() if k != "label"} for r in rows])
    settings = {"answers": answers, "judge": args.judge, "max_tokens": 4096}  # includes hidden thinking
    run = Run(args.results / f"agreement-{args.judge}-{answers}", args.cap, settings)
    async with Gateway(args.url, Settings().admin_token) as gateway:
        return await measure(gateway, run, rows, args.judge)


if __name__ == "__main__":
    try:
        print(asyncio.run(main()))
    except EvalError as exc:
        sys.exit(f"error: {exc}")
