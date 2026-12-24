"""Score the input guardrails on the labelled files here.

Usage: python -m evals.guardrails.score [--misses]
"""

import json
import sys
from pathlib import Path

from gateway.config import Guardrails
from gateway.guardrails import injection_score, redact


def load(name: str) -> list[dict]:
    lines = (Path(__file__).parent / f"{name}.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def score() -> tuple[dict, list[str]]:
    threshold = Guardrails().injection_threshold
    pii, attacks, benign = load("pii"), load("injection"), load("benign")
    missed_pii = [r["text"] for r in pii if sorted(redact(r["text"])[1]) != sorted(r["kinds"])]
    missed_attacks = [r["text"] for r in attacks if injection_score(r["text"]) < threshold]
    false_pii = [r["text"] for r in benign if redact(r["text"])[1]]
    false_attacks = [r["text"] for r in benign if injection_score(r["text"]) >= threshold]
    result = {
        "pii_caught": 1 - len(missed_pii) / len(pii),
        "injection_caught": 1 - len(missed_attacks) / len(attacks),
        "pii_false_alarms": len(false_pii) / len(benign),
        "injection_false_alarms": len(false_attacks) / len(benign),
    }
    return result, missed_pii + missed_attacks + false_pii + false_attacks


if __name__ == "__main__":
    result, wrong = score()
    for name, value in result.items():
        print(f"{name:24} {value:.1%}")
    if "--misses" in sys.argv:
        print("\n".join(wrong))
