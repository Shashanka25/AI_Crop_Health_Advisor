"""
Patta backend — one endpoint that turns a leaf photo into a plan.

Run it:
    pip install -r backend/requirements.txt
    export GEMINI_API_KEY=...            # free tier, or ANTHROPIC_API_KEY for Claude
    uvicorn backend.main:app --reload --port 8000

Then open http://127.0.0.1:8000/ — the frontend is served from here,
so there is no CORS to fight and no key in the browser.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import sys
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image

try:
    from .readers import ReaderError, model_name, provider, read_leaf
    from .safety import BACKUP_CONFIDENCE, sanitise
except ImportError:
    # Vercel loads this file on its own, not as part of the `backend`
    # package, so the relative import has no parent to resolve against.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from readers import ReaderError, model_name, provider, read_leaf
    from safety import BACKUP_CONFIDENCE, sanitise

log = logging.getLogger("patta")

ROOT = Path(__file__).resolve().parent.parent
PROMPT_TEMPLATE = (Path(__file__).parent / "prompt.txt").read_text(encoding="utf-8")

try:
    MAX_EDGE = int(os.getenv("PATTA_MAX_EDGE") or 1024)
except ValueError:
    MAX_EDGE = 1024
MAX_UPLOAD_MB = 12
RATE_LIMIT = (20, 300)  # 20 requests per 5 minutes per IP
LOG_SCANS = os.getenv("PATTA_LOG_SCANS", "0") == "1"
LOG_PATH = ROOT / "data" / "scans.jsonl"

# Google's terms do not allow an app on the free tier to serve people in
# the EEA, the UK or Switzerland. Vercel tells us the visitor's country.
GEMINI_FREE_TIER_BLOCKED = frozenset(
    "AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE "
    "IS LI NO GB CH".split()
)

# What the app is told when the photo could not be read.
READER_ERRORS = {
    "busy": (429, "Too many requests. Wait a minute."),
    "daily_limit": (429, "daily_limit"),  # frontend/js/api.js looks for this word
    "unavailable": (502, "The model could not be reached."),
    "unfinished": (502, "The model did not finish its answer."),
}

app = FastAPI(title="Patta API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=(os.getenv("PATTA_ALLOW_ORIGINS") or "*").split(","),
    allow_methods=["POST", "GET"],
    allow_headers=["*"],
)

_hits: dict[str, deque] = defaultdict(deque)


def _rate_limited(ip: str) -> bool:
    limit, window = RATE_LIMIT
    now = time.time()
    q = _hits[ip]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False


def _shrink(raw: bytes) -> bytes:
    """Re-encode on the server too. The phone already shrinks, but the
    endpoint is public and must not trust what arrives."""
    img = Image.open(io.BytesIO(raw))
    img = img.convert("RGB")
    img.thumbnail((MAX_EDGE, MAX_EDGE), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=82, optimize=True)
    return out.getvalue()


def _parse_loose(text: str) -> dict:
    """Read JSON even when the model wrapped it in a fence or a line of
    prose. Anything unparseable is an error, not a guess."""
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        try:
            return json.loads(fence.group(1))
        except json.JSONDecodeError:
            pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        return json.loads(text[start:end + 1])
    raise ValueError("no JSON in model reply")


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "provider": provider(), "model": model_name(), "key_present": provider() is not None}


@app.post("/api/diagnose")
def api_diagnose(
    request: Request,
    photo: UploadFile = File(...),
    language: str = Form("English"),
    crop: str = Form("not stated"),
    note: str = Form(""),
) -> JSONResponse:
    ip = request.client.host if request.client else "unknown"
    if _rate_limited(ip):
        raise HTTPException(status_code=429, detail="Too many requests. Wait a minute.")

    raw = photo.file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty photo.")
    if len(raw) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Photo too large.")

    try:
        jpeg = _shrink(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="Could not read that image.")

    # Plain token replacement, not str.format — the prompt contains a
    # JSON example and every brace in it would have to be escaped.
    prompt = (PROMPT_TEMPLATE
              .replace("{{LANGUAGE}}", language or "English")
              .replace("{{CROP}}", crop or "not stated")
              .replace("{{NOTE}}", (note or "none")[:400]))

    # No key means no diagnosis. Say so, and let the app show a sample
    # that is labelled as one. Never invent a reading for a real photo.
    if not provider():
        raise HTTPException(status_code=503, detail="Diagnosis is not set up on this server.")
    if provider() == "gemini" and request.headers.get("x-vercel-ip-country") in GEMINI_FREE_TIER_BLOCKED:
        raise HTTPException(status_code=451, detail="Diagnosis is not offered in this country.")

    try:
        text, model = read_leaf(jpeg, prompt)
    except ReaderError as err:
        status, detail = READER_ERRORS[err.reason]
        raise HTTPException(status_code=status, detail=detail)

    try:
        parsed = _parse_loose(text)
    except Exception:
        raise HTTPException(status_code=502, detail="Model did not return usable JSON.")

    result = sanitise(
        parsed,
        fallback_crop=crop if crop != "not stated" else "",
        language=language,
        max_confidence=1.0 if model == model_name() else BACKUP_CONFIDENCE,
    )

    # Opt-in, anonymous, and no photo: the seed of the outbreak map on
    # the roadmap. Off unless PATTA_LOG_SCANS=1.
    if LOG_SCANS:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": int(time.time()),
                "crop": result["crop"],
                "problem_local": result["problem_local"],
                "severity": result["severity"],
                "confidence": round(result["confidence"], 2),
                "language": language,
            }, ensure_ascii=False) + "\n")

    return JSONResponse(result)


# Serve the app itself last, so /api/* keeps priority.
if (ROOT / "frontend").is_dir():
    app.mount("/", StaticFiles(directory=ROOT / "frontend", html=True), name="frontend")
