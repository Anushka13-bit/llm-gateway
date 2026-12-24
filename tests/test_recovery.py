import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
import redis
from pydantic import ValidationError

from evals.recovery.simulate import ScriptedModels, goals, mock_config, run_setup
from gateway.config import GatewayConfig, RecoveryConfig, Settings
from gateway.recovery import CLARIFY, REWRITE, Check, Question, Recovery
from tests.conftest import DATABASE_URL, REDIS_URL, backend, base_config, eventually, request_row, seen, sql
from tests.test_cache import CACHE, QUESTION, REWORDED, entries
from tests.test_limits import DEAD_REDIS, set_budget, settled

LADDER = {"ladder": ["fast", "best"]}
SESSION = {"X-Session-Id": "chat-1"}
NO = "That's wrong."  # one signal, two with a quick reply: enough for level 1
WRONG = f"{NO} {QUESTION}"  # also repeats the question: enough for level 2
store = redis.Redis.from_url(REDIS_URL, decode_responses=True)


@pytest.fixture
def start(make_gateway, make_client, mock):
    """A client of a gateway with recovery on. Options go into the recovery config."""

    def make(cache=None, tenant=None, **options):
        config = {"recovery": LADDER | options} | ({"cache": cache} if cache else {})
        return make_client(make_gateway(**config), rpm_limit=10_000, tenant=tenant)

    return make


def ask(client, text=QUESTION, history=(), session=SESSION, **options):
    """Send one message, with the conversation so far as a chat app would. Returns the response."""
    messages = [*history, {"role": "user", "content": text}]
    response = client.chat(messages=messages, headers=session, **options)
    assert response.status_code == 200, response.text
    return response


def talk(client, *texts, **options) -> list:
    """A conversation in which every message carries the whole history."""
    history, responses = [], []
    for text in texts:
        response = ask(client, text, history, **options)
        history += [
            {"role": "user", "content": text},
            {"role": "assistant", "content": "earlier answer"},
        ]
        responses.append(response)
    return responses


def did(response) -> str | None:
    return response.headers.get("x-gateway-intervention")


def interventions(client) -> list[dict]:
    query = "SELECT * FROM interventions WHERE tenant_id = $1 ORDER BY created_at"
    return sql(query, client.key["tenant_id"])


def conversations(client) -> list[str]:
    return [k for k in store.keys(f"conv:{client.key['tenant_id']}:*") if not k.endswith(":turns")]


# --- The rule that matters most: never repeat the answer the user is complaining about.


@pytest.mark.parametrize("similarity", [None, 0.9])
@pytest.mark.parametrize("again", [QUESTION, REWORDED, WRONG])
@pytest.mark.parametrize("stream", [False, True])
def test_a_reask_never_gets_the_rejected_cached_answer(start, mock, similarity, again, stream):
    # Without a similarity threshold, REWORDED is noticed only because the cache matches the same entry.
    client = start(cache=CACHE | {"threshold": 0.9}, similarity=similarity, max_level=0)
    # Not "bad": random ids are hexadecimal and can contain that.
    mock.put("/control/mock-small", json={"reply": "rubbish answer"})
    ask(client, stream=stream)
    assert len(entries(client)) == 1
    mock.put("/control/mock-small", json={"reply": "good answer"})
    second = ask(client, again, stream=stream)
    assert second.headers["x-gateway-cache"] != "hit" and did(second) == "cache_skip"
    assert "rubbish" not in second.text
    assert entries(client)[0]["evicted_reason"] == "reask"
    # Nobody else gets it either.
    assert "rubbish" not in ask(client, session=None).text


def test_rejecting_an_answer_that_came_from_the_cache(start, mock):
    client = start(cache=CACHE, max_level=0)
    ask(client, session=None)
    eventually(lambda: entries(client))
    assert ask(client).headers["x-gateway-cache"] == "hit"
    second = ask(client)
    assert second.headers["x-gateway-cache"] == "skip" and len(seen(mock)) == 2
    assert entries(client)[0]["evicted_reason"] == "reask"
    # A hit would have been free, so this whole call is the cost of the intervention.
    row = eventually(lambda: interventions(client))[0]
    assert row["extra_cost_usd"] == request_row(second)["cost_usd"] > 0


def test_a_first_question_and_a_follow_up_still_use_the_cache(start, mock):
    client = start(cache=CACHE, similarity=0.9)
    ask(client, session=None)
    eventually(lambda: entries(client))
    ask(client, "Who painted Guernica in Paris?")
    hit = ask(client)
    assert hit.headers["x-gateway-cache"] == "hit" and did(hit) is None


def test_eviction_checks_the_tenant(start, mock):
    owner, other = start(cache=CACHE, tenant="recovery-owner"), start(cache=CACHE)
    ask(owner, session=None)
    entry = eventually(lambda: entries(owner))[0]["id"]
    ask(other)
    turns = f"{conversations(other)[0]}:turns"
    turn = json.loads(store.lindex(turns, 0)) | {"entry": entry}
    store.lset(turns, 0, json.dumps(turn))
    assert did(ask(other))
    assert entries(owner)[0]["evicted_reason"] is None


# --- Conversations


@pytest.mark.parametrize(
    "identity",
    [{"headers": SESSION}, {"headers": {"X-User-Id": "a:b@example.com"}}, {"user": "a:b@example.com"}],
)
def test_conversations_are_scoped_hashed_and_expire(start, make_client, mock, identity):
    client = start(similarity=0.9, cache=CACHE)
    other = make_client(str(client.base_url))
    for c in (client, other):
        response = c.chat(QUESTION, **identity)
        assert did(response) is None  # the same id under another tenant is another conversation
    [key] = conversations(client)
    everything = key + json.dumps(store.hgetall(key)) + json.dumps(store.lrange(f"{key}:turns", 0, -1))
    for private in ("example.com", "chat-1", "France", "capital", "Mock answer"):
        assert private not in everything
    assert 0 < store.ttl(key) <= 600 and 0 < store.ttl(f"{key}:turns") <= 600
    row = request_row(response)
    assert row["session_id"] and "example" not in row["session_id"]


def test_without_an_id_nothing_is_tracked(start, mock):
    client = start()
    for _ in range(2):
        assert did(ask(client, WRONG, session=None)) is None
    assert conversations(client) == []


def test_without_redis_the_request_is_served_as_usual(start, make_gateway, mock):
    client = start(cache=CACHE)
    ask(client, session=None)
    eventually(lambda: entries(client))
    client.base_url = make_gateway(redis_url=DEAD_REDIS, cache=CACHE, recovery=LADDER)
    response = ask(client)
    assert response.headers["x-gateway-cache"] == "hit" and request_row(response)["session_id"] is None


def test_only_the_last_turns_are_kept(start, mock):
    client = start()
    for n in range(8):
        ask(client, f"Unrelated question number {n} please")
    assert store.llen(f"{conversations(client)[0]}:turns") == 5


# --- Levels


@pytest.mark.parametrize("stream", [False, True])
def test_complaint_moves_to_the_stronger_tier(start, mock, stream):
    client = start()
    first, second, third = talk(client, QUESTION, NO, "How many people live there?", stream=stream)
    assert [did(r) for r in (first, second, third)] == [None, "escalate", None]
    assert [r["model"] for r in seen(mock)] == ["mock-small", "mock-large", "mock-small"]
    row = request_row(second)
    assert row["intervention"] == "escalate"
    [saved] = eventually(lambda: [i for i in interventions(client) if i["outcome"]])
    # mock-large costs ten times mock-small, so nine tenths of the bill is extra.
    assert saved["extra_cost_usd"] == row["cost_usd"] * 9 / 10
    assert (saved["level"], saved["outcome"]) == (1, "resolved")
    settled(client, sum(request_row(r)["cost_usd"] for r in (first, second, third)))


def test_outcome_is_kept_when_the_next_message_is_saved_first(start, monkeypatch):
    settle = Recovery.settle

    async def slow(self, check, *args):
        if check.level:
            await asyncio.sleep(0.4)
        return await settle(self, check, *args)

    monkeypatch.setattr(Recovery, "settle", slow)
    client = start()
    talk(client, QUESTION, NO, "How many people live there?")
    [saved] = eventually(lambda: [i for i in interventions(client) if i["outcome"]])
    assert saved["outcome"] == "resolved"


def test_key_limits_also_limit_escalation(start, make_client, mock):
    client = make_client(str(start().base_url), allowed_models=["fast"])
    talk(client, QUESTION, NO)
    assert [r["model"] for r in seen(mock)] == ["mock-small", "mock-small"]


def test_third_attempt_is_rewritten(start, mock):
    client = start()
    mock.put(
        "/control/mock-small",
        json={"replies": ["a1", "Name the capital city of France."], "tokens_in": 100, "tokens_out": 10},
    )
    mock.put("/control/mock-large", json={"tokens_in": 100, "tokens_out": 10})
    responses = talk(client, QUESTION, NO, "That's still wrong. I meant the capital city")
    assert [did(r) for r in responses] == [None, "escalate", "rewrite"]
    rewriter, final = seen(mock)[-2:]
    assert rewriter["model"] == "mock-small" and rewriter["messages"][0]["content"] == REWRITE
    assert (
        QUESTION in rewriter["messages"][1]["content"] and "Message 3" in rewriter["messages"][1]["content"]
    )
    # The failed attempts and their answers are gone.
    assert final["model"] == "mock-large"
    assert final["messages"] == [{"role": "user", "content": "Name the capital city of France."}]
    row = request_row(responses[2])
    assert row["cost_usd"] == Decimal("0.00012") + Decimal("0.0012")
    saved = eventually(lambda: (r := interventions(client)) and len(r) == 2 and r)
    assert [i["outcome"] for i in saved] == ["repeated", None]
    assert saved[1]["extra_cost_usd"] == row["cost_usd"] - Decimal("0.00012")


@pytest.mark.parametrize("trouble", [{"error_rate": 1}, {"reply": ""}, {"finish_reason": "length"}])
def test_failed_rewrite_still_escalates(start, mock, trouble):
    client = start()
    history = [{"role": "user", "content": QUESTION}, {"role": "assistant", "content": "a"}]
    ask(client)
    ask(client, WRONG, history)
    history += [{"role": "user", "content": WRONG}, {"role": "assistant", "content": "a"}]
    mock.put("/control/mock-small", json=trouble)
    response = ask(client, "That's wrong again", history)
    assert did(response) == "escalate"
    assert seen(mock)[-1]["messages"] == [*history, {"role": "user", "content": "That's wrong again"}]
    settled(client, sum(r["cost_usd"] for r in rows(client, 3)))


def rows(client, n: int) -> list[dict]:
    query = "SELECT * FROM requests WHERE tenant_id = $1 ORDER BY id"
    return eventually(lambda: (r := sql(query, client.key["tenant_id"])) and len(r) == n and r)


def test_no_rewrite_when_the_client_sends_no_history(start, mock):
    client = start()
    texts = (QUESTION, WRONG, WRONG)
    assert [did(ask(client, t)) for t in texts] == [None, "escalate", "escalate"]


@pytest.mark.parametrize("stream", [False, True])
def test_clarifying_question_comes_after_a_failed_rewrite(start, mock, stream):
    client = start(max_level=3, max_interventions=9)
    texts = (QUESTION, NO, WRONG + " Now.", "That is not helpful", "You misunderstood. " + QUESTION)
    responses = talk(client, *texts, stream=stream)
    # One rewrite and one question per problem, then only the stronger tier is left.
    assert [did(r) for r in responses] == [None, "escalate", "rewrite", "clarify", "escalate"]
    asked = seen(mock)[-2]
    assert asked["model"] == "mock-small" and asked["messages"][-1]["content"] == CLARIFY


def test_json_clients_never_get_a_question(start, mock):
    client = start(max_level=3, max_interventions=9)
    texts = (QUESTION, WRONG, WRONG + " Now.", "That is not helpful")
    responses = talk(client, *texts, response_format={"type": "json_object"})
    assert "clarify" not in [did(r) for r in responses]


def test_settings_can_differ_per_tenant(start, mock):
    tenants = {"recovery-quiet": {"max_level": 0}, "recovery-off": {"enabled": False}}
    quiet = start(tenant="recovery-quiet", tenants=tenants)
    talk(quiet, QUESTION, WRONG)
    assert {r["model"] for r in seen(mock)} == {"mock-small"} and conversations(quiet)
    off = start(tenant="recovery-off", tenants=tenants)
    ask(off)
    assert conversations(off) == []


def test_escalation_replaces_the_cascade(make_gateway, make_client, mock):
    auto = {"default": "best", "cascade": {"cheap": "fast", "strong": "best"}}
    client = make_client(make_gateway(auto=auto, recovery=LADDER))
    talk(client, QUESTION, NO, model="auto")
    assert [r["model"] for r in seen(mock)] == ["mock-small", "mock-large"]


# --- Caps, budgets and failures


def test_interventions_are_capped(start, mock):
    client = start(max_interventions=2, max_level=1)
    assert [did(ask(client, WRONG)) for _ in range(5)] == [None, "escalate", "escalate", None, None]


def test_extra_spend_is_capped(start, mock):
    # The answer may cost up to 100 output tokens at $20 instead of $2 per million: $0.0018 extra.
    client = start(max_level=1, max_extra_usd=0.001)
    ask(client, max_tokens=100)
    assert did(ask(client, WRONG, max_tokens=100)) is None
    assert did(ask(client, WRONG, max_tokens=10)) == "escalate"


def test_caps_hold_for_parallel_messages(start, mock):
    client = start(max_level=1, max_interventions=3)
    mock.put("/control/mock-large", json={"latency_ms": 100})
    ask(client)
    with ThreadPoolExecutor(12) as pool:
        responses = list(pool.map(lambda _: ask(client, WRONG), range(12)))
    assert [did(r) for r in responses].count("escalate") == 3
    rows(client, 13)
    saved = eventually(lambda: (i := interventions(client)) and len(i) == 3 and i)
    spent = sum(i["extra_cost_usd"] for i in saved)
    held = lambda: int(store.hget(conversations(client)[0], "extra_nano"))  # noqa: E731
    eventually(lambda: held() == spent * 10**9)


def test_small_budget_gets_an_ordinary_answer(start, mock):
    client = start()
    ask(client, max_tokens=100)
    rows(client, 1)
    set_budget(client, "0.001")
    response = ask(client, WRONG, max_tokens=100)
    assert did(response) is None and seen(mock)[-1]["model"] == "mock-small"
    settled(client, sum(r["cost_usd"] for r in rows(client, 2)))
    eventually(lambda: store.hget(conversations(client)[0], "interventions") == "0")


@pytest.mark.parametrize("stream", [False, True])
def test_dead_stronger_tier_falls_back_to_the_ordinary_one(start, mock, stream):
    client = start()
    ask(client)
    mock.put("/control/mock-large", json={"error_rate": 1})
    response = ask(client, NO, stream=stream)
    assert response.headers["x-gateway-model"] == "mock-small" and did(response) == "cache_skip"
    saved = eventually(lambda: interventions(client))[0]
    assert (saved["level"], saved["extra_cost_usd"]) == (0, 0)
    settled(client, sum(r["cost_usd"] for r in rows(client, 2)))


def test_failed_request_releases_everything(start, mock):
    client = start()
    first = ask(client)
    for model in ("mock-small", "mock-large"):
        mock.put(f"/control/{model}", json={"error_rate": 1})
    assert client.chat(WRONG, headers=SESSION).status_code == 502
    settled(client, request_row(first)["cost_usd"])
    state = lambda: store.hmget(conversations(client)[0], "interventions", "extra_nano")  # noqa: E731
    eventually(lambda: state() == ["0", "0"])
    assert interventions(client) == []
    # The failed request was never answered, so the retry is still the second attempt.
    client.base_url = start().base_url  # a gateway whose breakers have not opened
    mock.delete("/control")
    row = request_row(ask(client, WRONG))
    query = "SELECT attempt_count FROM conversations WHERE id = $1::text::uuid"
    eventually(lambda: sql(query, row["session_id"])[0]["attempt_count"] == 2)


def test_stopping_a_bad_stream_counts_as_a_turn(start, mock):
    client = start()
    mock.put("/control/mock-small", json={"reply": "word " * 200, "chunk_ms": 20})
    body = {"model": "fast", "messages": [{"role": "user", "content": QUESTION}], "stream": True}
    with client.stream("POST", "/v1/chat/completions", json=body, headers=SESSION) as response:
        next(response.iter_lines())
    assert request_row(response)["status"] == "cancelled"
    eventually(lambda: store.llen(f"{conversations(client)[0]}:turns") == 1)
    assert did(ask(client, WRONG)) == "escalate"


# --- Feedback and reporting


def test_feedback_is_limited_to_your_own_traces(start, make_client, mock):
    client = start()
    _, second = talk(client, QUESTION, WRONG)
    trace = str(request_row(second)["trace_id"])
    eventually(lambda: interventions(client))
    stranger = make_client(str(client.base_url))
    for path_client, body, status in (
        (stranger, {"trace_id": trace, "rating": "up"}, 404),
        (client, {"trace_id": trace, "rating": "great"}, 400),
        (client, {"trace_id": trace, "rating": "up", "comment": "x"}, 400),
        (client, {"trace_id": trace, "rating": "up"}, 200),
        (client, {"trace_id": trace, "rating": "down"}, 200),
    ):
        assert path_client.post("/v1/feedback", json=body).status_code == status
    del client.headers["Authorization"]
    assert client.post("/v1/feedback", json={"trace_id": trace, "rating": "up"}).status_code == 401
    assert [r["rating"] for r in sql("SELECT * FROM feedback WHERE trace_id = $1::text::uuid", trace)] == [
        "down"
    ]
    assert interventions(client)[0]["outcome"] == "repeated"


def test_frustration_report(start, mock):
    client = start()
    responses = talk(client, QUESTION, NO, "How many people live there?")
    client.post("/v1/feedback", json={"trace_id": responses[0].headers["x-trace-id"], "rating": "down"})
    eventually(lambda: [i for i in interventions(client) if i["outcome"]])
    rows(client, 3)
    path = f"/admin/frustration?tenant_id={client.key['tenant_id']}"
    assert client.get(path).status_code == 401
    report = client.get(path, headers={"X-Admin-Token": "test-admin-token-123"}).json()
    [tenant], [done] = report["tenants"], report["interventions"]
    assert (tenant["turns"], tenant["conversations"], tenant["reasks"]) == (3, 1, 1)
    assert (done["type"], done["outcome"], done["count"]) == ("escalate", "resolved", 1)


# --- Detection


@pytest.mark.parametrize(
    ("before", "after", "reask"),
    [
        (QUESTION, QUESTION, True),
        (QUESTION, "that’s wrong", True),
        (QUESTION, "How many people live there?", False),
        ("What is HTTP 404?", "What is HTTP 403?", False),
        (QUESTION, "What's wrong with asking that?", False),
        ("continue", "continue", False),
        ("tell me more", "tell me more", False),
    ],
)
def test_detection(before, after, reask):
    cfg = RecoveryConfig(ladder=["fast"])
    turn = {
        "problem": 0,
        "at": time.time(),
        "attempt": 1,
        "asked": Question.read(before).asked,
        "vector": None,
    }
    check = Check("", "", None, cfg, Question.read(after), [turn])
    check.judge(cfg, time.time())
    assert check.reask is reask
    assert (check.score > 0) is reask


def test_complaint_without_an_earlier_answer_is_ignored(start, mock):
    assert did(ask(start(), WRONG)) is None


def test_ladder_must_name_real_models(mock_url):
    with pytest.raises(ValidationError, match="unknown models: nope"):
        GatewayConfig.model_validate(base_config(mock_url) | {"recovery": {"ladder": ["nope"]}})


def test_ladder_climbs_one_step_at_a_time(make_gateway, make_client, mock):
    models = {a: {"backends": [backend(a)]} for a in ("small", "middle", "large")}
    recovery = {"ladder": list(models), "max_level": 1}
    client = make_client(make_gateway(models=models, recovery=recovery))
    for text in (QUESTION, WRONG, WRONG, WRONG):
        ask(client, text, model="small")
    assert [r["model"] for r in seen(mock)] == ["small", "middle", "large", "large"]


# --- The benchmark


def test_benchmark_counts_messages_and_respects_its_cap(database, mock_url, mock):
    settings = Settings(
        admin_token="benchmark-test-token", database_url=DATABASE_URL, redis_url=REDIS_URL, _env_file=None
    )
    config, models, four = mock_config(mock_url), ScriptedModels(mock_url), goals()[:4]
    assert len(goals()) == 100

    def run(setup: str, cap: str) -> dict:
        return run_setup(setup, config, settings, four, Decimal(cap), models)

    plain, helped, broke = run("none", "1"), run("escalate", "1"), run("escalate", "0.000001")
    assert plain["interventions"] == 0 and Decimal(plain["extra_cost_usd"]) == 0
    assert helped["interventions"] > 0
    assert 0 < Decimal(helped["extra_cost_usd"]) < Decimal(helped["cost_usd"])
    assert helped["messages_per_goal"] < plain["messages_per_goal"]
    assert broke["stopped_at_cap"] and Decimal(broke["cost_usd"]) == 0
