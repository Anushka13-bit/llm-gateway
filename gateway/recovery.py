"""Re-prompt recovery: when a user asks the same thing again, the last answer failed, so do better.

Active only when the client identifies the conversation. Nothing the user wrote is stored: Redis holds
embeddings, hashes and ids until the conversation goes quiet, and Postgres holds scores and outcomes.
"""

import asyncio
import hashlib
import json
import logging
import math
import re
import time
import uuid
from array import array
from base64 import b64decode, b64encode
from dataclasses import dataclass, field
from decimal import Decimal

from redis.exceptions import RedisError

from gateway.auth import DB_ERRORS, Auth
from gateway.cache import MAX_CHARS, compatible, fingerprint
from gateway.config import Backend, RecoveryConfig, RecoveryPolicy
from gateway.cost import cost_usd, estimate_prompt
from gateway.limits import to_nano
from gateway.schemas import ChatRequest, Message

log = logging.getLogger("gateway")

KEEP_TURNS = 5
KINDS = ("cache_skip", "escalate", "rewrite", "clarify")
SIGNS = {"similar", "complaint", "quick"}

# Phrases that reject the previous answer. Chosen on evals/recovery/tuning.txt only.
_BAD = r"(?:wrong|incorrect|not (?:right|correct|true|helpful|useful|it|working)|useless)"
COMPLAINT = re.compile(
    r"\b(?:that|this|it|your (?:last )?(?:answer|reply|response))(?:'s| is| was| looks| seems)"
    r"(?: still| just| also| completely| totally)? " + _BAD + r"\b(?! with\b)"
    r"|\bthat (?:can't|cannot|isn't|wasn't) (?:be )?(?:right|correct|helpful|what i (?:asked|meant|wanted))\b"
    r"|\b(?:that|this|it)(?: still)? (?:didn't|did not|doesn't|does not|won't) (?:work|help)\b"
    r"|^(?:still )?(?:doesn't|does not|didn't|did not|not) work(?:ing)?\b"
    r"|^wrong(?: answer)?\b"
    r"|(?:^|\bthat(?:'s| is| was) |\bthis is )not what (?:i|i'm|i am) ?"
    r"(?:asked|meant|wanted|need|looking)(?: for)?\b"
    r"|\byou (?:misunderstood|didn't answer|did not answer|didn't understand)(?: my question)?\b"
    r"|\byou(?:'re| are) (?:wrong|mistaken|not listening)\b"
    r"|\bi(?:'ve)? (?:already )?(?:told|asked) you\b"
    r"|\bi don't think that(?:'s| is) (?:right|correct)\b"
    r"|^(?:please )?try (?:it )?again\b"
    r"|^are you sure\b"
    r"|^i meant\b"
    r"|\bgives? me the same error\b"
    r"|\bthat(?:'s| is) too (?:long|short|vague|complicated)\b"
    r"|^nope\b"
    r"|^no,? (?=i (?:said|asked|meant|want)\b)",
    re.IGNORECASE,
)
# "Another one" twice in a row is a request for more, not a complaint.
MORE = re.compile(r"\b(?:more|another|next|continue|go on)\b", re.IGNORECASE)

# Both scripts leave the time to live alone, and do nothing once the conversation is forgotten.
CLAIM = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
local count = tonumber(redis.call('HGET', KEYS[1], 'interventions') or 0)
local spent = tonumber(redis.call('HGET', KEYS[1], 'extra_nano') or 0)
if count >= tonumber(ARGV[1]) or spent + tonumber(ARGV[2]) > tonumber(ARGV[3]) then return 0 end
redis.call('HINCRBY', KEYS[1], 'interventions', 1)
redis.call('HINCRBY', KEYS[1], 'extra_nano', ARGV[2])
return 1
"""
ADJUST = """
if redis.call('EXISTS', KEYS[1]) == 0 then return end
redis.call('HINCRBY', KEYS[1], 'interventions', ARGV[1])
redis.call('HINCRBY', KEYS[1], 'extra_nano', ARGV[2])
"""

REWRITE_TOKENS = 1024
REWRITE = (
    "A user asked the same thing several times because the answers did not help. The messages are listed in "
    "order. Write the one clear, complete request they should have sent. Keep every fact, constraint, name "
    "and number they gave. Prefer the latest message where they disagree. Do not answer it, add nothing of "
    "your own, and leave out complaints. Reply with the request only."
)
CLARIFY = (
    "Earlier answers to this user's question did not help them. Do not answer it again. Reply with exactly "
    "one short question asking for the detail you most need in order to answer it properly."
)

SAVE_CONVERSATION = """
INSERT INTO conversations (id, tenant_id, user_ref, attempt_count, frustration_score, status)
VALUES ($1, $2, $3, $4, $5, $6)
ON CONFLICT (id) DO UPDATE SET last_seen_at = now(), attempt_count = EXCLUDED.attempt_count,
  frustration_score = EXCLUDED.frustration_score, status = EXCLUDED.status
"""
SAVE_SIGNAL = (
    "INSERT INTO turn_signals (trace_id, conversation_id, signal_type, value) VALUES ($1, $2, $3, $4)"
)
SAVE_INTERVENTION = """
INSERT INTO interventions (trace_id, conversation_id, tenant_id, level, type, reason, extra_cost_usd)
VALUES ($1, $2, $3, $4, $5, $6, $7)
"""
SET_OUTCOME = (
    "UPDATE interventions SET outcome = $3 WHERE trace_id = $1 AND tenant_id = $2 AND outcome IS NULL"
)
# A rating is the clearest outcome there is, so it replaces a guessed one.
SAVE_FEEDBACK = """
WITH own AS (SELECT trace_id FROM requests WHERE trace_id = $1 AND tenant_id = $2),
outcome AS (
  UPDATE interventions SET outcome = CASE $3::text WHEN 'up' THEN 'resolved' ELSE 'repeated' END
  WHERE trace_id IN (SELECT trace_id FROM own)
)
INSERT INTO feedback (trace_id, tenant_id, rating) SELECT trace_id, $2, $3 FROM own
ON CONFLICT (trace_id) DO UPDATE SET rating = EXCLUDED.rating, created_at = now()
RETURNING trace_id
"""


def short_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


@dataclass
class Question:
    """One user message, reduced to what may be stored."""

    seen: str  # hash of the whole message
    complaint: bool
    text: str  # without the complaint; never stored
    asked: list[str] | None = None  # fingerprint of `text`, or None if that is not a question by itself
    vector: list[float] | None = None

    @classmethod
    def read(cls, message: str) -> "Question":
        message = message.replace("’", "'").strip()
        text, complaints = COMPLAINT.subn(" ", message)
        text = text.strip(" \t\n,.;:!?-")
        words = re.findall(r"\w+", text)
        question = cls(short_hash(message), complaints > 0, text)
        if len(words) >= 3 and not (len(words) <= 5 and MORE.search(text)):
            facts, *hashes = fingerprint(text)
            question.asked = [short_hash(facts), *hashes]
        return question

    def likeness(self, turn: dict, threshold: float | None) -> float | None:
        """How alike the two questions are, or None if they are not the same question."""
        if not self.asked or not turn["asked"]:
            return None
        if self.asked == turn["asked"]:
            return 1.0
        if threshold is None or not self.vector or not turn["vector"]:
            return None
        old = unpack(turn["vector"])
        if len(old) != len(self.vector) or not compatible(self.asked, turn["asked"]):
            return None
        size = math.hypot(*old) * math.hypot(*self.vector)
        value = math.sumprod(old, self.vector) / size if size else 0.0
        return value if value >= threshold else None


def pack(vector: list[float] | None) -> str | None:
    return b64encode(array("f", vector).tobytes()).decode() if vector else None


def unpack(text: str) -> array:
    return array("f", b64decode(text))


@dataclass
class Step:
    """What to do for a re-ask at level 1 or above."""

    level: int
    reason: str
    alias: str
    backends: list[Backend]
    messages: list[Message]
    prompt_tokens: int
    attempts: list[str] = field(default_factory=list)  # for level 2: what the user wrote so far
    rewriters: list[Backend] = field(default_factory=list)


@dataclass
class Check:
    """What the re-prompt check found for one request, and what was done about it."""

    key: str
    ref: str
    conversation_id: uuid.UUID
    policy: RecoveryPolicy
    question: Question
    turns: list[dict]
    signals: dict[str, float] = field(default_factory=dict)
    score: float = 0.0
    rejected: dict | None = None  # the turn whose answer the user is not happy with
    level: int | None = None
    reason: str = ""
    evicted: bool = False
    skipped_hit: bool = False  # without the re-ask, the evicted entry would have answered for free
    remembered: bool = False
    base: Backend | None = None  # what would have answered without the intervention
    side_tokens: tuple[int, int] = (0, 0)
    claimed: int | None = None  # nano-dollars held against the conversation's cap

    @property
    def reask(self) -> bool:
        return self.rejected is not None

    @property
    def attempt(self) -> int:
        return self.rejected["attempt"] + 1 if self.rejected else 1

    def judge(self, cfg: RecoveryConfig, now: float) -> None:
        """Compare with the answered turns, newest first, and score the result."""
        for turn in reversed(self.turns):
            if likeness := self.question.likeness(turn, cfg.similarity):
                self.blame(cfg, turn, now, similar=round(likeness, 4))
                return
        if self.question.complaint and self.turns:
            self.blame(cfg, self.turns[-1], now)

    def blame(self, cfg: RecoveryConfig, turn: dict, now: float, **signals: float) -> None:
        # The match may be an early attempt. What was tried since then is on the newest one.
        turn = next(t for t in reversed(self.turns) if t["problem"] == turn["problem"])
        self.rejected, self.signals = turn, signals
        if self.question.complaint:
            self.signals["complaint"] = 1
        if (gap := now - turn["at"]) <= cfg.quick_s:
            self.signals["quick"] = round(max(gap, 0), 1)
        if self.attempt > 2:
            self.signals["repeat"] = self.attempt - 2
        w = cfg.weights.model_dump()
        score = sum(w[s] for s in SIGNS & self.signals.keys()) + w["repeat"] * (self.attempt - 2)
        self.score = min(1.0, round(score, 4))

    def plan(self, cfg: RecoveryConfig, req: ChatRequest, alias: str, tiers: dict, may_use) -> Step | None:
        """The step this re-ask calls for, or None if skipping the cache is all there is to do."""
        policy, strong = self.policy, len(SIGNS & self.signals.keys()) >= 2
        wanted, reason = 0, f"score {self.score:.2f}"
        if self.score > policy.escalate_above:
            wanted = 1
        if strong and (self.score > policy.rewrite_above or self.attempt >= 3):
            wanted, reason = 2, f"{reason}, attempt {self.attempt}"
        tried = self.rejected["tried"]
        if 2 in tried and 3 not in tried and policy.max_level >= 3 and not req.wants_json:
            return self.clarify(req, alias, tiers[alias])
        if 2 in tried:
            wanted = min(wanted, 1)  # one rewrite per question
        wanted = min(wanted, policy.max_level)
        if not wanted:
            return None
        stronger = next_tier(cfg.ladder, alias, self.rejected["tier"], tiers, may_use)
        if wanted == 2 and (step := self.rewrite(cfg, req, reason, stronger or alias, tiers)):
            return step
        if stronger is None:
            return None
        tokens = estimate_prompt(req.messages, req.response_format)
        return Step(1, reason, stronger, tiers[stronger], req.messages, tokens)

    def clarify(self, req: ChatRequest, alias: str, backends: list[Backend]) -> Step:
        messages = [*req.messages, Message(role="system", content=CLARIFY)]
        return Step(3, "rewrite did not help", alias, backends, messages, estimate_prompt(messages))

    def rewrite(self, cfg, req: ChatRequest, reason: str, alias: str, tiers: dict) -> Step | None:
        """Only possible when the client sent the earlier attempts along, because they are not stored."""
        rewriters = next((tiers[a] for a in cfg.ladder if tiers[a]), None)
        earlier, kept, drop_reply = [], [], False
        for message in req.messages[:-1]:
            failed = message.role == "user" and Question.read(message.content).seen in self.rejected["chain"]
            if failed:
                earlier.append(message.content)
            elif not (drop_reply and message.role == "assistant"):
                kept.append(message)
            drop_reply = failed
        if not earlier or not rewriters:
            return None
        # The rewritten request replaces the attempts, so the original size plus the rewrite is enough.
        tokens = estimate_prompt(req.messages, req.response_format) + REWRITE_TOKENS
        attempts = [*earlier, req.messages[-1].content]
        return Step(2, reason, alias, tiers[alias], kept, tokens, attempts, rewriters)


def next_tier(ladder: list[str], requested: str, previous: str, tiers: dict, may_use) -> str | None:
    """One usable step above the tier that failed. Once at the top, stay there."""
    if requested not in ladder:
        return None
    start = ladder.index(requested)
    failed = max(start, ladder.index(previous) if previous in ladder else 0)
    allowed = [n for n in range(start + 1, len(ladder)) if tiers[ladder[n]] and may_use(ladder[n])]
    above = [n for n in allowed if n > failed] or allowed[-1:]
    return ladder[above[0]] if above else None


def rewrite_request(step: Step) -> ChatRequest:
    numbered = "\n\n".join(f"Message {n}:\n{text}" for n, text in enumerate(step.attempts, 1))
    messages = [Message(role="system", content=REWRITE), Message(role="user", content=numbered)]
    return ChatRequest(model=step.alias, messages=messages, max_tokens=REWRITE_TOKENS)


class Recovery:
    def __init__(self, cfg: RecoveryConfig, limiter, db, cache):
        self.cfg, self.redis, self.db, self.cache = cfg, limiter.redis, db, cache
        self._claim = self.redis.register_script(CLAIM)
        self._adjust = self.redis.register_script(ADJUST)

    async def check(self, call, req: ChatRequest, session: str | None, user: str | None) -> Check | None:
        """Load the conversation and judge this message. None if there is no conversation to go by.

        Never raises: without Redis the request carries on as if the feature were off.
        """
        auth: Auth = call.auth
        policy = self.cfg.policy(auth.tenant)
        name = f"session:{session}" if session else f"user:{auth.key_id}:{user}" if user else None
        if not policy.enabled or not name or req.messages[-1].role != "user":
            return None
        with call.trace.span("reprompt_check") as attrs:
            try:
                # Hashed, because clients put email addresses and separators in these.
                ref = hashlib.sha256(name.encode()).hexdigest()[:32]
                key = f"conv:{auth.tenant_id}:{ref}"
                async with self.redis.pipeline() as pipe:
                    pipe.hsetnx(key, "id", str(uuid.uuid4()))
                    pipe.hget(key, "id")
                    pipe.lrange(f"{key}:turns", 0, -1)
                    pipe.expire(key, self.cfg.window_s)
                    pipe.expire(f"{key}:turns", self.cfg.window_s)
                    _, conversation, turns, *_ = await pipe.execute()
                question = Question.read(req.messages[-1].content)
                check = Check(
                    key, ref, uuid.UUID(conversation), policy, question, [json.loads(t) for t in turns]
                )
                if self.cfg.similarity and self.cache and question.asked and len(question.text) <= MAX_CHARS:
                    question.vector = await self.cache.embed(question.text, attrs)
                check.judge(self.cfg, time.time())
            except Exception as exc:
                attrs["error"] = type(exc).__name__
                log.warning("re-prompt check skipped: %s", type(exc).__name__)
                return None
            attrs |= {"reask": check.reask, "attempt": check.attempt, "score": check.score}
            attrs["signals"] = check.signals
            if check.reask:
                await self.evict(auth, check, check.rejected["entry"])
                attrs["evicted"] = check.evicted
        call.row["session_id"] = str(check.conversation_id)
        return check

    async def evict(self, auth: Auth, check: Check, entry_id: int | None) -> None:
        """Nobody else should get the answer this user rejected."""
        if not entry_id or not self.cache:
            return
        try:
            check.evicted = await self.cache.evict(auth.tenant_id, entry_id, "reask")
        except DB_ERRORS as exc:
            log.warning("rejected cache entry not evicted: %s", type(exc).__name__)

    async def same_entry(self, call, check: Check, entry_id: int) -> bool:
        """The cache found the answer this conversation already got, so it is a re-ask after all."""
        turn = next((t for t in reversed(check.turns) if t["entry"] == entry_id), None)
        if turn:
            check.blame(self.cfg, turn, time.time(), similar=1.0)
            await self.evict(call.auth, check, entry_id)
        return turn is not None

    async def claim(self, check: Check, extra: Decimal) -> bool:
        """Count one more intervention, holding its worst-case extra cost, if the caps allow it."""
        nano = to_nano(max(extra, Decimal(0)))
        limits = check.policy.max_interventions, nano, to_nano(check.policy.max_extra_usd)
        try:
            allowed = await self._claim(keys=[check.key], args=limits)
        except RedisError as exc:
            log.warning("no intervention, Redis is unavailable: %s", type(exc).__name__)
            return False
        if allowed:
            check.claimed = nano
        return bool(allowed)

    async def settle(self, check: Check, count: int, extra: Decimal) -> None:
        """Replace the claim with what it really cost. count is -1 to take the intervention back."""
        if check.claimed is None:
            return
        change, check.claimed = to_nano(extra) - check.claimed, None
        try:
            await self._adjust(keys=[check.key], args=[count, change])
        except RedisError as exc:
            log.warning("conversation spend not corrected: %s", type(exc).__name__)

    async def remember(self, check: Check, trace_id: uuid.UUID, tier: str, entry_id: int | None) -> None:
        """Add this answered turn. Awaited before the answer ends, so the next message always sees it."""
        if check.remembered:
            return
        check.remembered = True
        old, q = check.rejected, check.question
        turn = {
            "trace": str(trace_id),
            "problem": old["problem"] if old else str(trace_id),
            "at": time.time(),
            "attempt": check.attempt,
            "tier": tier,
            "entry": entry_id,
            "tried": [*old["tried"], check.level or 0] if old else [],
            "chain": [*(old["chain"] if old else []), q.seen][-KEEP_TURNS:],
            # "That's wrong" has no question in it, so the earlier one still stands.
            "asked": q.asked or (old and old["asked"]),
            "vector": pack(q.vector) if q.asked else old and old["vector"],
        }
        try:
            async with self.redis.pipeline() as pipe:
                pipe.rpush(f"{check.key}:turns", json.dumps(turn))
                pipe.ltrim(f"{check.key}:turns", -KEEP_TURNS, -1)
                pipe.expire(f"{check.key}:turns", self.cfg.window_s)
                pipe.expire(check.key, self.cfg.window_s)
                await pipe.execute()
        except RedisError as exc:
            log.warning("conversation turn not stored: %s", type(exc).__name__)

    def extra_cost(self, call, check: Check) -> Decimal:
        """What the intervention added. The cost without it is an estimate: same tokens, usual backend."""
        if check.skipped_hit:
            return call.cost
        if not check.level or not check.base:
            return Decimal(0)
        side_in, side_out = check.side_tokens
        usual = cost_usd(check.base.price, call.tokens_in - side_in, call.tokens_out - side_out)
        return max(call.cost - usual, Decimal(0))

    async def save(self, call, check: Check, answered: bool) -> None:
        """The permanent record, written after the reply."""
        extra = self.extra_cost(call, check)
        await self.settle(check, 0 if answered else -1, extra)
        tenant, conversation = call.auth.tenant_id, check.conversation_id
        status = "struggling" if check.reask else "ok"
        signals = [(call.trace_id, conversation, name, value) for name, value in check.signals.items()]
        async with self.db.acquire() as conn, conn.transaction():
            await conn.execute(
                SAVE_CONVERSATION, conversation, tenant, check.ref, check.attempt, check.score, status
            )
            await conn.executemany(SAVE_SIGNAL, signals)
            if check.level is not None and answered:
                await conn.execute(
                    SAVE_INTERVENTION,
                    call.trace_id,
                    conversation,
                    tenant,
                    check.level,
                    KINDS[check.level],
                    check.reason,
                    extra,
                )
        if not check.turns:
            return
        last = check.turns[-1]
        outcome = "repeated" if check.rejected is last else "resolved"
        # The last turn is also saved in the background, maybe by another gateway, so its row can be late.
        # Only a turn that was itself a re-ask can have one.
        for wait in (0.1, 0.4, 1.5, 0) if last["tried"] else (0,):
            done = await self.db.execute(SET_OUTCOME, uuid.UUID(last["trace"]), tenant, outcome)
            if done != "UPDATE 0":
                return
            await asyncio.sleep(wait)
