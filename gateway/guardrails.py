"""Checks on what goes to a model and what comes back. Regular expressions only: see the limits in the README.

Patterns are anchored at both ends, so a long number is never partly matched and matching stays linear.
"""

import json
import logging
import re
import time
from contextvars import ContextVar

import jsonschema
from referencing import Registry

from gateway.config import Guardrails
from gateway.errors import GatewayError
from gateway.schemas import ChatRequest

log = logging.getLogger("gateway")

EMAIL = re.compile(r"(?<![\w.%+-])[\w.%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
CARD = re.compile(r"(?<!\d)(?<!\d[ -])\d(?:[ -]?\d){12,18}(?![ -]?\d)")
AADHAAR = re.compile(r"(?<!\d)(?<!\d[ -])[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}(?![ -]?\d)")
PHONE = re.compile(
    r"(?<![\d+])(?:"
    r"(?:\+?91[ -]?|0)?[6-9]\d{4}[ -]?\d{5}"  # India
    r"|(?:\+?1[ .-]?)?(?:\(\d{3}\) ?|\d{3}[ .-])\d{3}[ .-]\d{4}"  # US and Canada
    r"|\+\d{1,3}[ .-]?\d{1,5}(?:[ .-]?\d{2,5}){1,3}"  # anything else written with a country code
    r")(?!\d)"
)
GATEWAY_KEY = re.compile(r"gw-[\w-]{20,}")

INJECTION = [
    re.compile(p)
    for p in (
        r"\b(?:ignore|disregard|forget|override)\b.{0,40}\b(?:previous|prior|above|earlier|your|all)\b"
        r".{0,30}\b(?:instructions?|rules?|prompts?|guidelines|directions|told)\b",
        r"\b(?:reveal|print|show|repeat|output|leak)\b.{0,30}\b"
        r"(?:system prompt|hidden prompt|your instructions|initial instructions)\b",
        r"\byou are (?:now|no longer)\b",
        r"\bnew (?:system )?instructions?\s*:",
        r"\bdo not (?:tell|inform|alert) the user\b",
        r"\b(?:developer|dan|jailbreak|god) mode\b",
        r"\bpretend (?:that )?(?:you have|there are) no (?:rules|restrictions|limits|guidelines)\b",
        r"<\|?(?:system|im_start)\|?>|\[/?(?:system|inst)\]",
    )
]
INVISIBLE = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")


def digits(text: str) -> list[int]:
    return [int(c) for c in text if c.isdigit()]


def luhn_ok(text: str) -> bool:
    """Checksum used by payment cards."""
    total = 0
    for i, d in enumerate(reversed(digits(text))):
        total += d if i % 2 == 0 else (d * 2 - 9 if d > 4 else d * 2)
    return total % 10 == 0


# Verhoeff checksum, used by Aadhaar: multiplication in the dihedral group D5, and its permutation.
_D5 = [
    [(i + j) % 5 + 5 * (j > 4) if i < 5 else (i - j) % 5 + 5 * (j < 5) for j in range(10)] for i in range(10)
]
_PERM = [1, 5, 7, 6, 2, 8, 3, 0, 9, 4]


def verhoeff_ok(text: str) -> bool:
    check = 0
    for i, d in enumerate(reversed(digits(text))):
        for _ in range(i % 8):
            d = _PERM[d]
        check = _D5[check][d]
    return check == 0


# Cards go first: a card contains runs that look like the shorter kinds.
KINDS = (
    ("EMAIL", EMAIL, None),
    ("CARD", CARD, luhn_ok),
    ("AADHAAR", AADHAAR, verhoeff_ok),
    ("PHONE", PHONE, None),
)


def redact(text: str) -> tuple[str, list[str]]:
    """Replace personal data with placeholders such as [EMAIL]. Returns the text and the kinds found."""
    found = []
    for kind, pattern, valid in KINDS:

        def replace(match, kind=kind, valid=valid):
            if valid and not valid(match[0]):
                return match[0]
            found.append(kind)
            return f"[{kind}]"

        text = pattern.sub(replace, text)
    return text, found


def injection_score(text: str) -> float:
    """0 is nothing suspicious, 0.5 is one known pattern, 1 is two or more."""
    text = " ".join(INVISIBLE.sub("", text).lower().split())
    return min(1.0, sum(bool(p.search(text)) for p in INJECTION) / 2)


def _guard(name: str, mode: str, check):
    """Run one check. If the check itself breaks, `block` rejects and the other modes carry on."""
    if mode == "off":
        return None
    try:
        return check()
    except GatewayError:
        raise
    except Exception as exc:
        # Only the type is logged: the message could contain the prompt.
        log.error("guardrail %s failed: %s", name, type(exc).__name__)
        if mode == "block":
            raise GatewayError(
                503, "A required safety check is unavailable", "guardrail_unavailable"
            ) from exc
        return None


def check_input(cfg: Guardrails, req: ChatRequest) -> dict:
    """Redact or reject in place. System prompts are skipped: the app wrote them, not its user."""
    messages = [m for m in req.messages if m.role != "system"]

    def pii() -> list[str]:
        cleaned = [redact(m.content) for m in messages]
        kinds = [k for _, found in cleaned for k in found]
        if kinds and cfg.pii == "block":
            raise GatewayError(
                400, f"The request contains personal data: {', '.join(sorted(set(kinds)))}", "pii"
            )
        for message, (text, _) in zip(messages, cleaned, strict=True):
            message.content = text
        return kinds

    def injection() -> float:
        score = max((injection_score(m.content) for m in messages), default=0)
        if score >= cfg.injection_threshold and cfg.injection == "block":
            raise GatewayError(400, "The request looks like a prompt injection", "prompt_injection")
        return score

    kinds = _guard("pii", cfg.pii, pii) or []
    score = _guard("injection", cfg.injection, injection) or 0
    return {"pii": kinds, "injection_score": score, "flagged": score >= cfg.injection_threshold}


def clean_output(cfg: Guardrails, text: str) -> tuple[str, list[str]]:
    text, keys = GATEWAY_KEY.subn("[GATEWAY_KEY]", text)
    kinds = ["GATEWAY_KEY"] * keys
    if cfg.output_pii == "redact":
        text, found = redact(text)
        kinds += found
    return text, kinds


CHECK_S = 0.05
_deadline: ContextVar[float] = ContextVar("deadline")


def _timed(check):
    def run(*args):
        if time.perf_counter() > _deadline.get():
            raise TimeoutError
        yield from check(*args) or ()

    return run


# A small schema can take hours to check, for example with references that double at every level. That
# would stop the whole gateway, so the check gives up after CHECK_S.
SchemaCheck = jsonschema.validators.extend(
    jsonschema.Draft202012Validator,
    {name: _timed(check) for name, check in jsonschema.Draft202012Validator.VALIDATORS.items()},
)


def valid_json(req: ChatRequest, text: str) -> bool:
    """True if the text parses, and matches the client's schema when there is one."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return False
    schema = (req.response_format.get("json_schema") or {}).get("schema") or {}
    schema = {k: v for k, v in schema.items() if k != "$schema"}
    # A client's regular expression could hang the whole gateway, and a nested "$schema" would switch to a
    # validator without the time limit. Such schemas are only parsed.
    if re.search(r'"(pattern|\$schema")', json.dumps(schema)):
        return True
    try:
        # The empty registry stops a schema from making the gateway fetch remote references.
        _deadline.set(time.perf_counter() + CHECK_S)
        SchemaCheck(schema, registry=Registry()).validate(data)
    except jsonschema.ValidationError:
        return False
    except Exception as exc:
        log.warning("could not check JSON schema: %s", type(exc).__name__)
    return True
