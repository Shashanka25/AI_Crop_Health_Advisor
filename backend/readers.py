"""
The two services that can read a leaf photo: Google Gemini and Claude.

Gemini is used when GEMINI_API_KEY is set, because it has a free tier.
Claude is used when only ANTHROPIC_API_KEY is set. PATTA_PROVIDER=claude
or PATTA_PROVIDER=gemini picks one when both keys are there.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import time

log = logging.getLogger("patta")

CLAUDE_MODEL = os.getenv("PATTA_MODEL") or "claude-sonnet-5-6"
GEMINI_MODEL = os.getenv("PATTA_GEMINI_MODEL") or "gemini-helium"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
# How hard the model thinks before it answers. Set it to an empty string
# for a model that does not accept the setting.
EFFORT = os.getenv("PATTA_EFFORT", "low")
# Thinking counts towards this, so it is far more than the reply needs.
MAX_TOKENS = 8000
TIMEOUT = 50  # seconds

# Google reports errors in two formats. One has the code "quota_exceeded",
# the other names the limit, as in "GenerateRequestsPerDayPerProject".
DAILY_LIMIT = re.compile(r"quota_exceeded|per\s?day", re.IGNORECASE)

_TEXT = {"type": "string"}
_LINES = {"type": "array", "items": _TEXT}
# The same shape prompt.txt asks for. safety.py still checks every field.
SCHEMA = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "is_plant": {"type": "boolean"},
        "image_quality": {"type": "string", "enum": ["good", "poor"]},
        "retake_tip": _TEXT,
        "crop": _TEXT,
        "problem": _TEXT,
        "problem_local": _TEXT,
        "confidence": {"type": "number"},
        "severity": {"type": "string", "enum": ["low", "moderate", "high"]},
        "spread_risk": {"type": "string", "enum": ["low", "medium", "high"]},
        "what_i_see": _TEXT,
        "why_it_happens": _TEXT,
        "steps": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["field", "organic", "chemical"]},
                "title": _TEXT, "detail": _TEXT, "when": _TEXT,
            },
            "required": ["kind", "title", "detail", "when"],
        }},
        "prevention": _LINES,
        "see_expert_if": _LINES,
        "neighbour_alert": _TEXT,
    },
    "required": ["is_plant", "image_quality", "problem", "confidence", "severity", "spread_risk", "steps"],
}


class ReaderError(Exception):
    """reason is one of: busy, daily_limit, unavailable, unfinished."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _key(name: str) -> str:
    return (os.getenv(name) or "").strip()


def provider() -> str | None:
    """Which service will answer, or None when no key is set for it."""
    ready = {"gemini": bool(_key("GEMINI_API_KEY")), "claude": bool(_key("ANTHROPIC_API_KEY"))}
    wanted = (os.getenv("PATTA_PROVIDER") or "").strip().lower()
    if wanted in ready:
        return wanted if ready[wanted] else None
    return next((name for name, ok in ready.items() if ok), None)


def model_name() -> str:
    return CLAUDE_MODEL if provider() == "claude" else GEMINI_MODEL


def read_leaf(jpeg: bytes, prompt: str) -> str:
    """Send the photo to whichever service is set up. Returns its raw reply."""
    photo = base64.standard_b64encode(jpeg).decode()
    return (_ask_claude if provider() == "claude" else _ask_gemini)(photo, prompt)


def _ask_gemini(photo: str, prompt: str) -> str:
    import httpx

    config = {"max_output_tokens": MAX_TOKENS}
    if EFFORT:
        config["thinking_level"] = EFFORT
    body = {
        "model": GEMINI_MODEL,
        "store": False,  # otherwise Google keeps every request for a day or more
        "input": [
            {"type": "image", "data": photo, "mime_type": "image/jpeg"},
            {"type": "text", "text": prompt},
        ],
        "response_format": {"type": "text", "mime_type": "application/json", "schema": SCHEMA},
        "generation_config": config,
    }
    headers = {"x-goog-api-key": _key("GEMINI_API_KEY"), "Api-Revision": "2026-05-20"}

    for attempt in (1, 2):
        try:
            res = httpx.post(GEMINI_URL, json=body, headers=headers, timeout=TIMEOUT)
        except httpx.HTTPError as exc:
            log.warning("gemini could not be reached: %s", type(exc).__name__)
            raise ReaderError("unavailable") from None
        # The free tier is sometimes overloaded for a moment. Try once more.
        if res.status_code in (500, 503) and attempt == 1:
            time.sleep(1.5)
            continue
        break

    if res.status_code != 200:
        log.warning("gemini said %s: %s", res.status_code, " ".join(res.text.split())[:400])
        if res.status_code == 429:
            raise ReaderError("daily_limit" if DAILY_LIMIT.search(res.text) else "busy")
        raise ReaderError("unavailable")

    try:
        reply = res.json()
    except ValueError:
        reply = None
    if not isinstance(reply, dict):
        log.warning("gemini sent something that is not JSON")
        raise ReaderError("unfinished")

    if reply.get("status") != "completed":
        log.warning("gemini stopped early: %s", reply.get("status"))
        raise ReaderError("unfinished")

    return "".join(
        block.get("text") or ""
        for step in reply.get("steps") or [] if step.get("type") == "model_output"
        for block in step.get("content") or [] if block.get("type") == "text"
    )


def _ask_claude(photo: str, prompt: str) -> str:
    try:
        from anthropic import Anthropic, RateLimitError
    except ImportError:
        log.error("anthropic package not installed")
        raise ReaderError("unavailable") from None

    options = {"output_config": {"effort": EFFORT}} if EFFORT else {}
    try:
        message = Anthropic().messages.create(
            model=CLAUDE_MODEL,
            max_tokens=MAX_TOKENS,
            **options,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image", "source": {
                        "type": "base64", "media_type": "image/jpeg", "data": photo,
                    }},
                    {"type": "text", "text": prompt},
                ],
            }],
        )
    except RateLimitError as exc:
        log.warning("claude is busy: %s", exc)
        raise ReaderError("busy") from None
    except Exception as exc:
        log.warning("claude call failed: %s", exc)
        raise ReaderError("unavailable") from None

    if message.stop_reason in ("refusal", "max_tokens"):
        log.warning("claude stopped early: %s", message.stop_reason)
        raise ReaderError("unfinished")
    return "".join(block.text for block in message.content if block.type == "text")
