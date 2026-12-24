"""Choose the similarity threshold. Usage: python -m evals.cache.tune

Each line of topics.txt is: question | paraphrase | paraphrase | near miss | near miss.
Picks the lowest threshold that reaches the target on both files. topics.txt was used to design the
fingerprint check in gateway/cache.py, holdout.txt was not. A pair counts as served only if it passes
that check too.
"""

import sys
from pathlib import Path

import httpx

from gateway.cache import compatible, fingerprint

URL, MODEL = "http://localhost:11434/v1/embeddings", "nomic-embed-text"
TARGET = 0.98


def pairs(lines: list[list[str]]) -> list[tuple[str, str, bool]]:
    out = []
    for base, p1, p2, n1, n2 in lines:
        out += [(base, p1, True), (base, p2, True), (base, n1, False), (base, n2, False), (p1, n1, False)]
    return out


def embed(texts: list[str], prefix: str) -> dict[str, list[float]]:
    body = {"model": MODEL, "input": [prefix + t for t in texts]}
    data = httpx.post(URL, json=body, timeout=120).raise_for_status().json()["data"]
    return {t: d["embedding"] for t, d in zip(texts, data, strict=True)}


def scored(lines, vectors) -> list[tuple[float, bool]]:
    out = []
    for a, b, same in pairs(lines):
        similarity = sum(x * y for x, y in zip(vectors[a], vectors[b], strict=True))
        out.append((similarity if compatible(fingerprint(a), fingerprint(b)) else 0.0, same))
    return out


def read(name: str) -> list[list[str]]:
    rows = Path(__file__).with_name(name).read_text().splitlines()
    return [[cell.strip() for cell in row.split("|")] for row in rows]


def at(scores, threshold: float) -> tuple[float, float]:
    """Precision (served answers that were right) and recall (paraphrases that were served)."""
    served = [same for value, same in scores if value >= threshold]
    return (sum(served) / len(served) if served else 1.0), sum(served) / sum(s for _, s in scores)


def main(prefix: str) -> None:
    lines, unseen = read("topics.txt"), read("holdout.txt")
    vectors = embed(sorted({t for row in lines + unseen for t in row}), prefix)
    tune, check = scored(lines, vectors), scored(unseen, vectors)
    steps = [t / 100 for t in range(70, 100)]
    good = {t for t in steps if min(at(tune, t)[0], at(check, t)[0]) >= TARGET}
    chosen = next((t for t in steps if good.issuperset(u for u in steps if u >= t)), None)
    print(f"{len(tune)} pairs to choose, {len(check)} to check, prefix {prefix!r}")
    print("threshold  precision  recall   precision(check)  recall(check)")
    for t in steps[8:]:
        mark = "  <- chosen" if t == chosen else ""
        print("{:9.2f}  {:9.1%}  {:6.1%}  {:16.1%}  {:13.1%}{}".format(t, *at(tune, t), *at(check, t), mark))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "")
