"""Score re-ask detection. Usage: python -m evals.recovery.tune [embeddings URL] [model]

Chooses the similarity threshold on tuning.txt only, and reports both files. Without an embedding model
similarity cannot be judged, so only exact repeats and complaints are scored and nothing is chosen.

The labels are drafts by the author of the rules (see the top of each file), so treat every number as
provisional until someone else has reviewed them. The pairs carry no timing, so nothing here says
whether the `quick` and `repeat` weights are right: those are design choices.
"""

import sys
from pathlib import Path

import httpx

from gateway.cache import MAX_CHARS
from gateway.config import RecoveryConfig, load_config
from gateway.recovery import Check, Question, pack

URL, MODEL = "http://localhost:11434/v1/embeddings", "nomic-embed-text"
# Bothering a user who was happy is worse than missing one who was not.
MAX_FALSE = 0.05


def read(name: str) -> list[list[str]]:
    lines = Path(__file__).with_name(name).read_text().splitlines()
    return [[cell.strip() for cell in line.split("|")] for line in lines if not line.startswith("#")]


def embed(texts: set[str], url: str, model: str) -> dict[str, list[float]]:
    with httpx.Client(timeout=60) as client:

        def one(text: str) -> list[float]:
            response = client.post(url, json={"model": model, "input": text}).raise_for_status()
            return response.json()["data"][0]["embedding"]

        return {text: one(text) for text in sorted(texts)}


def judge(cfg: RecoveryConfig, before: str, after: str, vectors: dict, gap_s: float) -> Check:
    """Run the gateway's own check on one pair."""
    first, second = Question.read(before), Question.read(after)
    second.vector = vectors.get(second.text)
    turn = {
        "problem": 0,
        "at": 0,
        "attempt": 1,
        "asked": first.asked,
        "vector": pack(vectors.get(first.text)),
    }
    check = Check("", "", None, cfg, second, [turn])
    check.judge(cfg, gap_s)
    return check


def rates(cfg: RecoveryConfig, rows: list, vectors: dict, level: int, gap_s: float = 0) -> tuple[float, ...]:
    """Precision, recall and the share of happy users who were bothered, at level 0 or 1 and above."""
    caught = false = 0
    for label, before, after in rows:
        check = judge(cfg, before, after, vectors, gap_s)
        fired = check.reask and (level == 0 or check.score > cfg.escalate_above)
        caught += fired and label == "R"
        false += fired and label != "R"
    retries = sum(label == "R" for label, *_ in rows)
    precision = caught / (caught + false) if caught + false else float("nan")
    return precision, caught / retries, false / (len(rows) - retries)


def main(url: str = URL, model: str = MODEL) -> None:
    tuning, holdout = read("tuning.txt"), read("holdout.txt")
    cfg = load_config("configs/gateway.yaml").recovery.model_copy(update={"similarity": None})
    texts = {Question.read(t).text for _, *pair in tuning + holdout for t in pair}
    print("DRAFT LABELS by the author of the rules, not reviewed. Provisional numbers.")
    try:
        vectors = embed({t for t in texts if t and len(t) <= MAX_CHARS}, url, model)
    except httpx.HTTPError as exc:
        vectors = {}
        print(f"No embeddings from {model} ({type(exc).__name__}): the similarity threshold was NOT tuned.")
    if vectors:
        steps = [t / 100 for t in range(60, 100)]
        options = [cfg.model_copy(update={"similarity": t}) for t in steps]
        found = [(o, rates(o, tuning, vectors, 0)) for o in options]
        allowed = [(o, r) for o, r in found if r[2] <= MAX_FALSE]
        if allowed:
            # The most retries caught, and the strictest of equals.
            cfg = max(allowed, key=lambda f: (f[1][1], f[0].similarity))[0]
            print(f"similarity: {cfg.similarity}  (chosen on tuning.txt, embeddings: {model})")
        else:
            print(f"No threshold keeps false interventions under {MAX_FALSE:.0%}: similarity stays off.")
    print(f"{'':8} {'pairs':>5}  {'fires at':26} precision  recall  false interventions")
    views = [
        ("any re-ask (level 0+)", 0, 0),
        ("level 1+, asked at once", 1, 0),
        ("level 1+, asked later", 1, 9999),
    ]
    for name, rows in (("tuning", tuning), ("holdout", holdout)):
        for title, level, gap_s in views:
            p, r, f = rates(cfg, rows, vectors, level, gap_s)
            print(f"{name:8} {len(rows):5}  {title:26} {p:9.1%} {r:7.1%} {f:20.1%}")


if __name__ == "__main__":
    main(*sys.argv[1:])
