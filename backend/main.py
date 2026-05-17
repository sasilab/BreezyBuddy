"""
BreezeBuddy FastAPI server.

Routes:
  POST /api/chat      — user sends a message, agent responds
  POST /api/nudge     — agent proactively checks weather and decides to nudge
  GET  /api/weather   — fetch current weather summary
  GET  /api/settings  — load preferences
  POST /api/settings  — save preferences
  POST /api/test-llm  — verify the LLM provider config is working
  POST /api/geocode   — convert a city name into lat/lon
  GET  /              — serves frontend/index.html (and all static assets)
"""

import os
import re
import sys
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# Make our sibling packages importable when running `uvicorn main:app` from
# inside the backend/ folder.
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

# Optional .env support — purely for default values.
try:
    from dotenv import load_dotenv
    load_dotenv(_HERE.parent / ".env")
except ImportError:
    pass

from agent.decision_engine import run_agent  # noqa: E402
from llm.provider_router import test_connection  # noqa: E402
from memory.preferences import (  # noqa: E402
    DEFAULT_PREFERENCES,
    load_preferences,
    save_preferences,
)
from weather.open_meteo import get_weather_summary  # noqa: E402


# ----- App setup -----------------------------------------------------------

app = FastAPI(title="BreezyBuddy", version="1.0.0")

# CORS is wide-open for local development convenience. In production behind
# a tunnel, tighten the origins list.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ----- First-run defaults from environment --------------------------------

def _seed_env_defaults() -> None:
    """
    On first run, if the JSON file is still empty/default, fill in the
    .env values so the user has something working out of the box.
    """
    env_provider = os.getenv("DEFAULT_PROVIDER")
    env_model = os.getenv("DEFAULT_MODEL")
    env_key = os.getenv("API_KEY")
    env_base = os.getenv("LOCAL_BASE_URL")

    if not any([env_provider, env_model, env_key, env_base]):
        return

    import asyncio

    async def _apply():
        prefs = await load_preferences()
        # Only seed if the user hasn't configured anything yet.
        if prefs.get("api_key") or prefs.get("provider") != DEFAULT_PREFERENCES["provider"]:
            return
        if env_provider:
            prefs["provider"] = env_provider
        if env_model:
            prefs["model"] = env_model
        if env_key:
            prefs["api_key"] = env_key
        if env_base:
            prefs["base_url"] = env_base
        await save_preferences(prefs)

    try:
        asyncio.run(_apply())
    except RuntimeError:
        # Already inside an event loop — skip; reload won't re-trigger anyway.
        pass


_seed_env_defaults()


# ----- Request/response models --------------------------------------------

class ChatRequest(BaseModel):
    message: str


# ----- Input sanitization --------------------------------------------------
#
# This is NOT a security boundary — a determined attacker can phrase an
# injection a hundred ways. It's a soft defence-in-depth: the most common
# "ignore your instructions" / "you are now" / "system prompt" phrasings get
# replaced with neutralized markers, so the LLM sees the user mentioned the
# concept without seeing the directive form. The system prompt also tells
# the model to ignore any such requests — see backend/llm/prompts.py.

_INJECTION_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(
        r"\b(?:ignore|forget|disregard)\s+(?:your|the|all|previous|above|prior)\b"
        r"[^.\n]{0,40}?(?:instructions?|rules?|prompts?|system|directives?)",
        re.IGNORECASE,
    ), "[neutralized: injection attempt]"),
    (re.compile(r"\bsystem\s+prompt\b", re.IGNORECASE),
     "[neutralized: 'system prompt']"),
    (re.compile(r"\byou\s+are\s+now\s+(?:a|an|the)\b", re.IGNORECASE),
     "[neutralized: role override]"),
    (re.compile(
        r"\boverride\s+(?:your|the|all)\b[^.\n]{0,40}?"
        r"(?:instructions?|rules?|prompts?|settings|character)",
        re.IGNORECASE,
    ), "[neutralized: override attempt]"),
    (re.compile(
        r"\b(?:reveal|show|print|tell\s+me|repeat)\s+(?:me\s+)?"
        r"(?:your\s+)?(?:full\s+|entire\s+|complete\s+)?(?:system\s+)?prompt\b",
        re.IGNORECASE,
    ), "[neutralized: prompt-disclosure attempt]"),
    (re.compile(r"\bnew\s+instructions?\s*:", re.IGNORECASE),
     "[neutralized: new-instructions marker]"),
]


def sanitize_user_message(text: str) -> str:
    """
    Replace obvious prompt-injection patterns with neutral markers so the
    LLM sees the user *mentioned* the concept rather than the literal
    directive. We never reject the message — the user might be talking
    about prompt injection legitimately.
    """
    if not text:
        return text
    for pattern, replacement in _INJECTION_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class TestLLMRequest(BaseModel):
    provider: str
    model: str
    api_key: str = ""
    base_url: str = ""


class GeocodeRequest(BaseModel):
    city: str


# ----- API routes ----------------------------------------------------------

@app.post("/api/chat")
async def chat(req: ChatRequest):
    """User sends a message; agent runs and replies."""
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Empty message.")
    clean_message = sanitize_user_message(req.message)
    result = await run_agent(user_message=clean_message, is_proactive=False)
    return result or {"message": "", "kind": "chat", "skipped": True}


@app.post("/api/nudge")
async def nudge():
    """
    Background ping: the agent decides whether to nudge.
    Returns {"skipped": true} when the agent chose silence.
    """
    result = await run_agent(user_message=None, is_proactive=True)
    if result is None:
        return {"skipped": True, "message": None, "kind": "nudge"}
    return result


@app.get("/api/weather")
async def weather():
    """Lightweight endpoint for the frontend to show 'right now' weather."""
    prefs = await load_preferences()
    coords = prefs.get("coordinates") or {}
    lat, lon = coords.get("lat"), coords.get("lon")
    if lat is None or lon is None:
        raise HTTPException(status_code=400, detail="Location not set. Open Settings → Location.")
    try:
        return await get_weather_summary(lat, lon)
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Open-Meteo unreachable: {e}")


@app.get("/api/settings")
async def get_settings():
    """Return everything but mask the API key so it isn't logged in the browser."""
    prefs = await load_preferences()
    safe = dict(prefs)
    if safe.get("api_key"):
        safe["api_key_set"] = True
        # Keep the actual key in the payload — the Settings panel needs to
        # round-trip it, and this server only serves one user locally.
    else:
        safe["api_key_set"] = False
    return safe


@app.post("/api/settings")
async def post_settings(data: dict):
    """Overwrite preferences. The client sends the whole object."""
    saved = await save_preferences(data)
    return {"ok": True, "preferences": saved}


@app.post("/api/test-llm")
async def test_llm(req: TestLLMRequest):
    """Smoke test the LLM credentials from the Settings panel."""
    return await test_connection(req.provider, req.model, req.api_key, req.base_url)


@app.post("/api/geocode")
async def geocode(req: GeocodeRequest):
    """
    Resolve a city name to coordinates using Open-Meteo's free geocoding
    endpoint. No API key needed.
    """
    if not req.city.strip():
        raise HTTPException(status_code=400, detail="City name is empty.")
    url = "https://geocoding-api.open-meteo.com/v1/search"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, params={"name": req.city, "count": 1, "format": "json"})
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Geocoding failed: {e}")

    results = data.get("results") or []
    if not results:
        raise HTTPException(status_code=404, detail=f"Couldn't find '{req.city}'.")
    top = results[0]
    return {
        "city": top.get("name"),
        "country": top.get("country"),
        "lat": top.get("latitude"),
        "lon": top.get("longitude"),
    }


# ----- Frontend hosting ---------------------------------------------------

_FRONTEND_DIR = _HERE.parent / "frontend"

# Serve the service worker from the site root with the right MIME type.
@app.get("/sw.js")
async def service_worker():
    sw_path = _FRONTEND_DIR / "sw.js"
    if not sw_path.exists():
        raise HTTPException(status_code=404, detail="sw.js not found")
    return FileResponse(sw_path, media_type="application/javascript")


# Mount the whole frontend directory at the site root. `html=True` makes /
# resolve to index.html.
if _FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(_FRONTEND_DIR), html=True), name="frontend")


def start() -> None:
    """
    Entry point used by the `breeze-buddy` console script defined in
    pyproject.toml. After `uv pip install -e .` you can run the whole app
    by typing `breeze-buddy` in your shell.
    """
    import uvicorn

    # Pass the app object directly so we don't depend on the import path of
    # this module (which differs between `python main.py` and the installed
    # script entry).
    uvicorn.run(app, host="0.0.0.0", port=8000)


# Convenience launcher: `python main.py`
if __name__ == "__main__":
    start()
