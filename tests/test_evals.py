import asyncio
import json
from collections import Counter
from decimal import Decimal

import httpx
import pytest

from evals import agreement, compare
from evals.harness import WORKLOAD, EvalError, read_jsonl, write_jsonl
from evals.scoring import (
    false_hits,
    family,
    last_number,
    pair_result,
    parse_score,
    passes,
    percentile,
    shared_family,
)
from tests.conftest import ADMIN_TOKEN, backend, base_config, seen, sql

CHECK = {"check": {"type": "contains", "any": ["France"]}}
RUBRIC = {"rubric": "Correct."}
ITEMS = [
    {"id": "a", "category": "faq", "group": "a", "kind": "base", "prompt": "Capital of France?"} | CHECK,
    {"id": "a2", "category": "faq", "group": "a", "kind": "repeat", "prompt": "Capital of France?"} | CHECK,
    {"id": "b", "category": "faq", "group": "b", "kind": "near_miss", "prompt": "Capital of France, Texas?"}
    | CHECK,
    {"id": "c", "category": "hard", "group": "c", "kind": "base", "prompt": "Explain tides."} | RUBRIC,
    {"id": "d", "category": "hard", "group": "d", "kind": "base", "prompt": "Why are rainbows round?"}
    | RUBRIC,
]


@pytest.fixture
def evals(make_gateway, mock, mock_url, tmp_path, monkeypatch):
    """Runs the eval commands against a gateway with a judge tier and a cache."""
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_TOKEN)
    models = base_config(mock_url)["models"] | {
        "fast-hosted": {"backends": [backend("mock-small")]},
        "judge": {"backends": [backend("mock-judge")]},
        "cousin": {"backends": [backend("mock-other")]},
        "with-backup": {"backends": [backend("mock-small"), backend("mock-judge")]},
    }
    cache = {"provider": "mock", "model": "mock-embed", "threshold": 0.8, "timeout_s": 5}
    url = make_gateway(models=models, cache=cache)
    write_jsonl(tmp_path / "workload.jsonl", ITEMS)

    def run(*args, command=compare, cap="5") -> str:
        paths = ["--workload", str(tmp_path / "workload.jsonl"), "--results", str(tmp_path)]
        return asyncio.run(command.main([*args, "--cap", cap, "--url", url, *paths]))

    run.folder = tmp_path
    return run


def cells(table: str, setup: str) -> list[str]:
    line = next(x for x in table.splitlines() if x.startswith(f"| {setup} |"))
    return [c.strip() for c in line.strip("|").split("|")]


def test_workload_is_well_formed():
    items = read_jsonl(WORKLOAD)
    assert 200 <= len(items) <= 500
    assert len({i["id"] for i in items}) == len(items)
    assert {i["category"] for i in items} == {"faq", "simple", "hard"}
    assert all(("check" in i) != ("rubric" in i) for i in items)
    kinds = Counter(i["kind"] for i in items)
    assert kinds["paraphrase"] >= 50 and kinds["near_miss"] >= 30 and kinds["repeat"] >= 30
    bases = {i["group"] for i in items if i["kind"] == "base"}
    assert all(i["group"] in bases for i in items if i["kind"] in ("repeat", "paraphrase"))
    assert not any(i["group"] in bases for i in items if i["kind"] == "near_miss")
    assert not any(passes(i["check"], "") for i in items if "check" in i)


@pytest.mark.parametrize(
    "check, good, bad",
    [
        ({"type": "exact", "any": ["yes"]}, ' "Yes." ', "yes, it is"),
        ({"type": "contains", "any": ["CO2", "git log"]}, "Use `git log`!", "git logs"),
        ({"type": "number", "value": "1200"}, "3 * 400 = 1,200.", "1200 / 3 = 400"),
        ({"type": "number", "value": "12"}, "a range, 10-12", "no digits"),
    ],
)
def test_validators(check, good, bad):
    assert passes(check, good) and not passes(check, bad)


def test_json_validator_checks_syntax_schema_and_values():
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    check = {"type": "json_schema", "schema": schema, "equals": {"n": 3}}
    assert passes(check, ' {"n": 3}\n')
    for wrong in ('{"n": "3"}', '{"n": 4}', "{}", '```json\n{"n": 3}\n```', "three"):
        assert not passes(check, wrong)


def test_last_number():
    assert last_number("-4") == -4 and last_number("5 - 2 = 3.5") == 3.5 and last_number("none") is None


@pytest.mark.parametrize(
    "reply, score",
    [
        ('{"reason": "ok", "score": 4}', 4),
        ('Sure!\n```json\n{"score": 1}\n```', 1),
        ('{"score": 9}', None),
        ('{"score": "4"}', None),
        ('{"score": true}', None),
        ('{"score": 4', None),
        ("I give it 4 of 5", None),
        ("", None),
        (None, None),
    ],
)
def test_judge_replies_are_parsed_strictly(reply, score):
    assert parse_score(reply) == score


@pytest.mark.parametrize(
    "a_first, b_first, result",
    [(1, 2, "a"), (2, 1, "b"), (1, 1, "tie"), (2, 2, "tie"), ("tie", 1, "tie"), (3, 1, None)],
)
def test_pair_verdict_needs_both_orders_to_agree(a_first, b_first, result):
    assert pair_result(json.dumps({"winner": a_first}), json.dumps({"winner": b_first})) == result


def test_model_families():
    assert family("claude-opus-5-6") == "claude" and family("mistral:latest") == "mistral"
    assert shared_family(["mixtral-8x7b"], ["claude-haiku-5-5", "mistral:latest"]) == "mistral"
    assert shared_family(["gemini-3-pro"], ["claude-haiku-5-5"]) is None
    for unknown in ("dolphin-7b", "my-finetune"):
        with pytest.raises(ValueError, match="unknown"):
            family(unknown)


def test_percentile_is_a_measured_value():
    assert percentile([30, 10, 20], 0.5) == 20 and percentile(list(range(1, 101)), 0.95) == 95


def test_false_hits_are_answers_to_another_question():
    def row(group, cache, text):
        return {"group": group}, {"ok": True, "cache": cache, "text": text}

    rows = [row("a", "miss", "Paris"), row("b", "miss", "Rome"), row("c", "miss", "Paris")]
    rows += [row("a", "hit", "Paris"), row("c", "hit", "Paris"), row("d", "hit", "Rome")]
    assert false_hits(rows) == (1, 0)
    assert false_hits([row("a", "hit", "lost")]) == (0, 1)


def test_kappa():
    # By hand: raw 0.7, chance 0.5 * 0.6 + 0.5 * 0.4 = 0.5, so kappa is 0.4.
    pairs = [("pass", "pass")] * 20 + [("pass", "fail")] * 5
    pairs += [("fail", "pass")] * 10 + [("fail", "fail")] * 15
    raw, kappa = agreement.agreement(pairs)
    assert raw == 0.7 and kappa == pytest.approx(0.4)
    assert agreement.agreement([("pass", "pass")] * 3) == (1, None)


def test_table_has_cost_latency_quality_and_cache(evals, mock):
    mock.put("/control/mock-judge", json={"reply": '{"score": 4, "winner": 1}'})
    for model in ("mock-large", "mock-small"):
        mock.put(f"/control/{model}", json={"tokens_in": 100, "tokens_out": 100})
    table = evals("--run", "r", "--judge", "judge", "--pairs", "always-large:always-small")
    assert "MOCK MODELS" in table
    large, cached = cells(table, "always-large"), cells(table, "cache-only")
    # 5 answers at 100 * $10/M + 100 * $20/M.
    assert large[1:4] == ["5/5", "$0.015000", "-"]
    assert large[4].endswith(" ms") and large[6] == "100.0% (3/3)" and large[7] == "4.00 of 5 (n=2)"
    assert large[8:10] == ["-", "-"]
    # The repeat is a true hit. The near miss is close enough for this low threshold, and false.
    assert cached[2:4] == ["$0.009000", "-40.0%"]
    assert cached[8:10] == ["40.0% (2/5)", "50.0% (1/2)"]
    assert cells(table, "always-small")[3] == "-90.0%"
    # This judge always prefers the first answer, so swapping shows it has no real preference.
    assert "always-large won 0, always-small won 0, ties 2, unusable 0" in table
    uid = json.loads((evals.folder / "r/run.json").read_text())["uid"]
    total = sql(
        "SELECT sum(cost_usd) AS usd FROM requests r JOIN tenants t ON t.id = r.tenant_id "
        "WHERE starts_with(t.name, $1)",
        f"eval-{uid}-",
    )[0]["usd"]
    assert f"Total spent ${total:.6f}" in table


def test_run_never_spends_more_than_its_cap(evals, mock):
    many = [ITEMS[3] | {"id": str(n), "group": str(n), "prompt": f"Explain {n}"} for n in range(20)]
    write_jsonl(evals.folder / "workload.jsonl", many)
    # Every answer uses the full 1000 tokens: $0.02 each. The cap pays for 4 of them, not for 5.
    mock.put("/control/mock-large", json={"tokens_in": 0, "tokens_out": 1000, "latency_ms": 100})
    args = ("--run", "capped", "--max-tokens", "1000", "--concurrency", "8")
    table = evals(*args, cap="0.09")
    assert "STOPPED during always-large: spend cap reached" in table
    assert "PARTIAL 4/20" in table and "not run: the run stopped first" in table
    assert "Total spent $0.080000 of a $0.09 cap" in table
    assert len(seen(mock)) == 4

    # With a larger cap the same command carries on, and what was spent before still counts.
    table = evals(*args, cap="0.13")
    assert "PARTIAL 6/20" in table and "Total spent $0.120000" in table
    assert len(seen(mock)) == 6


def test_reservations_in_flight_do_not_end_a_run_early(evals, mock):
    # Each request may cost $0.02 but costs $0.001, so only 2 of 4 can be in flight, and all fit.
    mock.put("/control/mock-large", json={"tokens_in": 0, "tokens_out": 50, "latency_ms": 100})
    table = evals("--run", "r", "--configs", "always-large", "--max-tokens", "1000", cap="0.05")
    assert cells(table, "always-large")[1:3] == ["5/5", "$0.005000"]


def test_cap_covers_all_setups_together(evals, mock):
    mock.put("/control/mock-large", json={"tokens_in": 0, "tokens_out": 1000})
    table = evals("--run", "r", "--max-tokens", "1000", cap="0.15")
    assert cells(table, "always-large")[1] == "5/5" and "PARTIAL" in cells(table, "cache-only")[1]
    spent = Decimal(table.split("Total spent $")[1].split()[0])
    assert Decimal("0.1") < spent <= Decimal("0.15")


def test_failed_and_lost_requests_are_sent_again_on_resume(evals, mock):
    args = ("--run", "r", "--configs", "always-large")
    mock.put("/control/mock-large", json={"error_rate": 1, "error_status": 400})
    assert "always-large: 5 requests failed" in evals(*args)
    mock.delete("/control")
    evals(*args)
    path = evals.folder / "r/always-large.jsonl"
    path.write_text(path.read_text()[:-40])  # as if the machine died while writing
    mock.delete("/control")
    assert cells(evals(*args), "always-large")[1] == "5/5"
    assert len(seen(mock)) == 1
    with pytest.raises(EvalError, match="max_tokens"):
        evals(*args, "--max-tokens", "7")


def test_malformed_judge_replies_are_counted(evals, mock):
    mock.put("/control/mock-judge", json={"replies": ["Great answer!"], "reply": '{"score": 2}'})
    table = evals("--run", "r", "--judge", "judge", "--configs", "always-large", "--concurrency", "1")
    assert cells(table, "always-large")[7] == "2.00 of 5 (n=1)"
    assert "judge scored 1 of 2, 1 malformed replies, 0 errors" in table


def test_same_family_judge_is_refused_before_spending(evals, mock):
    with pytest.raises(EvalError, match="same model family"):
        evals("--run", "r", "--judge", "cousin")
    assert seen(mock) == []


def test_answers_from_a_backup_related_to_the_judge_are_not_scored(evals, mock, monkeypatch):
    # This tier answers with mock-small, and with the judge's own model when that fails.
    monkeypatch.setattr(compare, "CONFIGS", [compare.Config("small", "with-backup")])
    mock.put("/control/mock-small", json={"error_rate": 1, "error_status": 401})
    table = evals("--run", "r", "--judge", "judge")
    assert cells(table, "small")[1] == "5/5" and "judge scored 0 of 2" in table


def test_failed_cache_lookups_are_reported(evals, mock):
    mock.put("/control/mock-embed", json={"error_rate": 1})
    table = evals("--run", "r", "--configs", "cache-only")
    assert "cache-only: 5 cache lookups FAILED" in table


def test_setup_without_a_provider_is_reported(evals, monkeypatch):
    setups = [compare.Config("claude", "off"), compare.Config("small", "fast")]
    monkeypatch.setattr(compare, "CONFIGS", setups)
    table = evals("--run", "r")
    assert "| claude | not run: no provider for 'off' |" in table
    assert cells(table, "small")[1] == "5/5"


def labelled(evals, labels: list[str]) -> str:
    row = {"prompt": "Explain tides.", "rubric": "Correct.", "answer": "The moon.", "model": "mock-small"}
    path = evals.folder / "labels.txt"
    write_jsonl(path, [{"label": label, "id": str(n)} | row for n, label in enumerate(labels)])
    return str(path)


def test_agreement_asks_for_missing_labels(evals, mock):
    for judge, labels, message in (
        ("judge", ["pass", ""], "needs labels: 1 of 2"),
        ("judge", ["good"], "pass or fail"),
        ("cousin", ["pass"], "same model family"),
    ):
        with pytest.raises(EvalError, match=message):
            evals("--judge", judge, "--labels", labelled(evals, labels), command=agreement)
    assert seen(mock) == []


def test_agreement_with_human_labels(evals, mock):
    replies = ['{"score": 5}', '{"score": 4}', '{"score": 3}', '{"score": 5}', "no idea"]
    mock.put("/control/mock-judge", json={"replies": replies})
    out = evals("--judge", "judge", "--labels", labelled(evals, ["pass"] * 5), command=agreement)
    assert "compared 4 of 5, 1 malformed replies, 0 errors" in out
    assert "raw agreement 75.0%" in out and "human pass, judge fail: 1" in out


def test_label_file_starts_empty_and_labels_are_never_overwritten(evals):
    items = [ITEMS[3] | {"id": str(n), "prompt": f"Explain {n}"} for n in range(60)]
    write_jsonl(evals.folder / "workload.jsonl", items)
    evals("--run", "r", "--configs", "always-small")
    labels = evals.folder / "labels.txt"
    args = ("--make", "r/always-small", "--labels", str(labels))
    evals(*args, command=agreement)
    rows = read_jsonl(labels)
    assert len(rows) == 50 and {r["label"] for r in rows} == {""}
    write_jsonl(labels, [rows[0] | {"label": "pass"}, *rows[1:]])
    with pytest.raises(EvalError, match="already has labels"):
        evals(*args, command=agreement)


def test_admin_lists_the_models_behind_each_alias(make_gateway):
    url = make_gateway(auto={"default": "best", "rules": [{"keywords_any": ["x"], "use": "fast"}]})
    models = httpx.get(f"{url}/admin/models", headers={"X-Admin-Token": ADMIN_TOKEN}).json()["models"]
    assert models["best"] == ["mock-large"] and models["off"] == []
    assert models["auto"] == ["mock-large", "mock-small"]
    assert httpx.get(f"{url}/admin/models").status_code == 401


def test_explorer_page_holds_no_data(gateway, client):
    client.chat(model="<img src=x onerror=alert(1)>")
    response = httpx.get(f"{gateway}/admin/explorer")
    page = response.text
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    assert "connect-src 'self'" in response.headers["content-security-policy"]
    for leak in (ADMIN_TOKEN, client.key["api_key"], "onerror"):
        assert leak not in page
    # Request fields come from clients: never parse them as HTML. The token must not be kept.
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "Storage", "cookie"):
        assert unsafe not in page
    assert "http://" not in page and "https://" not in page
    for path in ("/admin/requests", "/admin/traces/00000000-0000-0000-0000-000000000000"):
        assert httpx.get(gateway + path).status_code == 401
        assert httpx.get(gateway + path, headers={"X-Admin-Token": "wrong"}).status_code == 401
