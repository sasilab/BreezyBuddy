"""
The BreezeBuddy ReAct decision engine.

This is the heart of the agent. It glues together everything else:

  1. SAFETY GATE  — rule-based, no LLM. If a storm/extreme-heat condition
                    is detected, we return a hardcoded alert and skip the LLM
                    entirely. Safety should never depend on a model.

  2. GATHER       — load preferences, current weather, recent history,
                    sunrise/sunset.

  3. BUILD PROMPT — system prompt + tools spec + the user message (or, for
                    proactive runs, a "decide if you should nudge" hint).

  4. ReAct LOOP   — up to 3 iterations:
                      - call the LLM
                      - if the reply is a `{"tool": ..., "params": ...}` JSON
                        line, run that tool, append the result, loop.
                      - otherwise, that text IS the agent's final answer.

  5. POST-PROCESS — proactive "SKIP" replies become `None` (no nudge fired),
                    everything else gets logged to history and returned.

We accept that LLMs sometimes wrap JSON in code fences or trailing prose, so
the parser is lenient: it scans for the FIRST valid JSON object that has a
`"tool"` key. If none is found, we treat the message as a final answer.
"""

import ast
import json
import re
from datetime import datetime
from typing import Iterator, Optional

from agent.tools import TOOLS, execute_tool, is_terminal_tool, tools_as_prompt_block
from llm.prompts import build_system_prompt
from llm.provider_router import LLMError, call_llm
from memory.preferences import (
    add_history_entry,
    get_nudge_types_on_cooldown,
    get_recent_history,
    get_recent_nudges,
    load_preferences,
    record_nudge,
)
from weather.open_meteo import check_extreme_weather, get_weather_summary

MAX_REACT_ITERATIONS = 3


# ----- Time-of-day → suggested nudge types ---------------------------------
#
# Used in proactive mode to bias the LLM toward suggestions that match the
# hour. Each window lists a few sensible types; the LLM picks one (and is
# told explicitly which types are on cooldown so it doesn't repeat).

TIME_BUCKETS = [
    # (start_hour, end_hour, label, suggested_types)
    (6,  9,  "morning",       ["fresh_air", "sunrise", "walk"]),
    (9,  11, "late morning",  ["walk", "cycling", "fresh_air"]),
    (11, 14, "midday",        ["hydrate", "stretch", "window"]),
    (14, 17, "afternoon",     ["walk", "cycling", "stretch"]),
    (17, 20, "evening",       ["sunset", "photography", "walk"]),
    (20, 23, "night",         ["window", "wind_down"]),
]

# Catch-all for 23-6 — quiet hours. The LLM is allowed to SKIP freely here.
LATE_NIGHT_TYPES = ["wind_down"]

ALL_NUDGE_TYPES = [
    "walk", "sunset", "fresh_air", "photography", "window",
    "stretch", "cycling", "hydrate", "sunrise", "wind_down",
]


def _time_bucket(now: Optional[datetime] = None) -> tuple:
    """Return (label, suggested_types) for the current hour."""
    now = now or datetime.now()
    h = now.hour
    for start, end, label, types in TIME_BUCKETS:
        if start <= h < end:
            return (label, types)
    return ("late night", LATE_NIGHT_TYPES)


def _build_proactive_addendum(
    bucket_label: str,
    suggested_types: list,
    cooldown_types: set,
    recent_nudges: list,
) -> str:
    """
    The extra block we append to the system prompt for proactive runs. It
    tells the LLM the current time-of-day, which nudge types to prefer,
    which to AVOID (cooldown), the last ~10 nudges so it doesn't repeat
    itself, and the exact output format we need (TYPE: / MESSAGE: or SKIP).
    """
    cooldown_str = ", ".join(sorted(cooldown_types)) if cooldown_types else "(none)"
    fresh = [t for t in suggested_types if t not in cooldown_types]
    fresh_str = ", ".join(fresh) if fresh else "(all suggested types are on cooldown — strongly consider SKIP)"
    all_types_str = ", ".join(ALL_NUDGE_TYPES)

    if recent_nudges:
        recent_lines = []
        for n in recent_nudges[-10:]:
            t = n.get("type", "?")
            when = n.get("timestamp", "")
            msg = (n.get("message") or "")[:80]
            recent_lines.append(f'  - [{when}] type={t}: "{msg}"')
        recent_block = "\n".join(recent_lines)
    else:
        recent_block = "  (no nudges yet)"

    return (
        "\n\nPROACTIVE NUDGE CONTEXT:\n"
        f"- Current time-of-day window: {bucket_label}\n"
        f"- Preferred types for this window: {fresh_str}\n"
        f"- Types on COOLDOWN (do NOT use, used within the last hour): {cooldown_str}\n"
        f"- Full type vocabulary: {all_types_str}\n\n"
        "RECENT NUDGES (do not repeat type, phrase, or theme):\n"
        f"{recent_block}\n\n"
        "OUTPUT FORMAT (proactive runs ONLY):\n"
        "If you decide to nudge, reply EXACTLY in this two-line shape:\n"
        "  TYPE: <one type from the vocabulary above, not on cooldown>\n"
        "  MESSAGE: <the nudge, 2-3 short sentences in your personality + language>\n"
        "If you decide NOT to nudge (boring weather, just sent one, quiet hours,\n"
        "user said no recently, etc.), reply with the single word SKIP.\n"
        "Only outdoor types (walk, cycling, sunset, sunrise, photography) are\n"
        "appropriate when the weather is genuinely pleasant for outdoors.\n"
        "Indoor types (window, stretch, hydrate, fresh_air, wind_down) work in\n"
        "any weather."
    )


_NUDGE_RESPONSE_RE = re.compile(
    r"^\s*TYPE\s*:\s*(?P<type>[A-Za-z_]+)\s*[\r\n]+\s*MESSAGE\s*:\s*(?P<msg>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _parse_nudge_response(text: str) -> tuple:
    """
    Parse a proactive LLM reply into (nudge_type, message). Returns:
      - ("skip", "")          if the model said SKIP
      - (type, message)       if the TYPE:/MESSAGE: format was followed
      - ("general", text)     as a best-effort fallback
    """
    if not text:
        return ("skip", "")
    stripped = text.strip()
    if stripped.upper().startswith("SKIP"):
        return ("skip", "")
    m = _NUDGE_RESPONSE_RE.match(stripped)
    if m:
        return (m.group("type").lower(), m.group("msg").strip())
    # Fallback: no TYPE prefix. Still usable — just no type tracking.
    return ("general", stripped)


# ----- Tool-call parsing & sanitisation ------------------------------------

_TOOL_KEY_RE = re.compile(r"""['"]tool['"]\s*:""")
_PARAMS_KEY_RE = re.compile(r"""['"]params['"]\s*:""")


def _iter_brace_blocks(text: str) -> Iterator[tuple]:
    """
    Yield (start, end_inclusive, content) for every balanced top-level
    `{...}` substring in `text`. Properly handles BOTH double- and
    single-quoted string literals inside the braces, so braces that appear
    inside strings (e.g. `{"k": "{nested}"}`) don't move the depth counter.

    Both quote styles matter because the LLM occasionally emits
    Python-dict-literal syntax (`{'tool': 'x', 'params': {}}`) instead of
    real JSON, and we need to recognise (and strip) that too.
    """
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        depth = 0
        in_str = False
        quote_ch = ""
        escape = False
        end = None
        for j in range(i, n):
            ch = text[j]
            if escape:
                escape = False
                continue
            if in_str:
                if ch == "\\":
                    escape = True
                elif ch == quote_ch:
                    in_str = False
                continue
            if ch in ('"', "'"):
                in_str = True
                quote_ch = ch
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = j
                    break
        if end is None:
            return
        yield (i, end, text[i:end + 1])
        i = end + 1


def _parse_brace_blob(blob: str) -> Optional[dict]:
    """Try JSON, then Python literal-eval (handles single-quoted dict syntax)."""
    try:
        obj = json.loads(blob)
    except json.JSONDecodeError:
        try:
            obj = ast.literal_eval(blob)
        except (ValueError, SyntaxError):
            return None
    return obj if isinstance(obj, dict) else None


def _extract_tool_call(text: str) -> Optional[dict]:
    """
    Find a `{"tool": ..., "params": ...}` (or single-quoted equivalent) object
    inside `text` and return it as a normal Python dict. Lenient about code
    fences and surrounding prose.
    """
    if not text:
        return None
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    for _, _, blob in _iter_brace_blocks(cleaned):
        obj = _parse_brace_blob(blob)
        if obj is not None and "tool" in obj:
            return {"tool": obj["tool"], "params": obj.get("params") or {}}
    return None


def _strip_tool_call_artifacts(text: str) -> str:
    """
    Remove every balanced brace block in `text` whose content contains a
    `"tool":` (or `'tool':`) key. This is the safety net that catches any
    tool-call JSON the LLM accidentally embeds in its final user-facing
    message, including:

      - real `{"tool": "x", "params": {}}` JSON
      - Python-dict-literal `{'tool': 'x', 'params': {}}`
      - the same thing wrapped in quotes (`"{'tool': ...}"`)
      - mixed-content sentences with the tool call in the middle

    We don't strip blocks that just happen to share braces — only those that
    actually have a tool-key inside.
    """
    if not text:
        return text
    out_parts: list[str] = []
    cursor = 0
    for start, end, blob in _iter_brace_blocks(text):
        if _TOOL_KEY_RE.search(blob):
            out_parts.append(text[cursor:start])
            cursor = end + 1
    out_parts.append(text[cursor:])
    cleaned = "".join(out_parts)

    # Tidy up the seams that stripping leaves behind.
    cleaned = re.sub(r"```(?:json)?\s*```", "", cleaned)   # empty code fences
    cleaned = re.sub(r'""|\'\'', "", cleaned)              # leftover empty quoted strings
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)           # trailing spaces on lines
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)           # collapse triple+ blank lines
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)           # collapse internal runs of spaces
    return cleaned.strip()


def _looks_like_tool_call(text: str) -> bool:
    """
    Defense-in-depth check used AFTER stripping. If anything still smells like
    a tool call we'd rather show a generic "I got confused" message than the
    raw artifact.
    """
    if not text:
        return False
    if _extract_tool_call(text) is not None:
        return True
    s = text.strip().lstrip("`").lstrip()
    if s.startswith('{"tool"') or s.startswith("{'tool'"):
        return True
    # Co-occurring "tool" and "params" keys anywhere in the text — likely a
    # mangled tool call.
    if _TOOL_KEY_RE.search(s) and _PARAMS_KEY_RE.search(s):
        return True
    return False


# ----- Public entrypoint ---------------------------------------------------

async def run_agent(
    user_message: Optional[str] = None,
    is_proactive: bool = False,
) -> Optional[dict]:
    """
    Returns a dict like:
      {"message": "...", "kind": "chat"|"nudge"|"safety"|"error", "skipped": bool}
    or `None` if this was a proactive run and the agent chose to stay silent.
    """
    prefs = await load_preferences()
    coords = (prefs.get("coordinates") or {})
    lat = coords.get("lat")
    lon = coords.get("lon")

    # If we don't have a location yet, we can't do anything weather-related.
    if lat is None or lon is None:
        if is_proactive:
            return None
        return {
            "message": (
                "I don't know where you are yet! Open Settings → Location and "
                "either let me detect it or type your city. 🌍"
            ),
            "kind": "chat",
            "skipped": False,
        }

    # --- Step 1: Safety gate ----------------------------------------------
    try:
        extreme = await check_extreme_weather(lat, lon)
    except Exception:  # noqa: BLE001
        extreme = {"is_extreme": False, "alerts": [], "summary": ""}

    if extreme["is_extreme"]:
        alert_text = " ".join(extreme["alerts"])
        await add_history_entry("safety", alert_text, accepted=None)
        return {"message": alert_text, "kind": "safety", "skipped": False}

    # --- Step 2: Gather context -------------------------------------------
    try:
        weather = await get_weather_summary(lat, lon)
        weather_summary = weather["summary"]
        weather_age = weather["age_seconds"]
    except Exception:  # noqa: BLE001
        weather_summary = "(weather data temporarily unavailable)"
        weather_age = None

    history = await get_recent_history(5)

    # --- Step 3: Build prompt ---------------------------------------------
    system_prompt = build_system_prompt(
        personality=prefs.get("personality", "friendly_friend"),
        language=prefs.get("language", "English"),
        weather_summary=weather_summary,
        preferences=prefs.get("preferences") or {},
        history=history,
        is_proactive=is_proactive,
    )
    system_prompt += "\n\n" + tools_as_prompt_block()

    if weather_age and weather_age > 60:
        system_prompt += f"\n\nNote: weather data is ~{weather_age // 60} minutes old."

    # Proactive runs get extra context: time-of-day window, suggested
    # nudge types, cooldown types, recent nudge_history, and the
    # TYPE:/MESSAGE: output format the parser expects.
    cooldown_types: set = set()
    if is_proactive:
        bucket_label, suggested = _time_bucket()
        cooldown_types = await get_nudge_types_on_cooldown()
        recent_nudges = await get_recent_nudges(10)
        system_prompt += _build_proactive_addendum(
            bucket_label, suggested, cooldown_types, recent_nudges,
        )

    messages: list[dict] = [{"role": "system", "content": system_prompt}]
    if user_message:
        messages.append({"role": "user", "content": user_message})
        await add_history_entry("user", user_message, accepted=None)
    elif is_proactive:
        messages.append(
            {"role": "user", "content": "(System) It's time for your scheduled check-in. Decide and respond."}
        )

    # --- Step 4: ReAct loop -----------------------------------------------
    # The loop produces ONLY a final human-readable message. Intermediate
    # tool-call JSON never leaves this function.
    final_text = ""
    stuck_in_tools = False
    try:
        for _ in range(MAX_REACT_ITERATIONS):
            reply = await call_llm(
                messages=messages,
                provider=prefs.get("provider", ""),
                model=prefs.get("model", ""),
                api_key=prefs.get("api_key", ""),
                base_url=prefs.get("base_url", ""),
                temperature=0.8,
            )

            tool_call = _extract_tool_call(reply)
            if not tool_call:
                # Final answer from the model. Last sanity check: if the
                # model somehow emitted tool-call-shaped text that the
                # parser couldn't load (truncated JSON, wrong quoting, etc.),
                # treat it as "no answer" rather than echoing the JSON.
                if _looks_like_tool_call(reply):
                    stuck_in_tools = True
                    break
                final_text = reply.strip()
                break

            messages.append({"role": "assistant", "content": reply})
            result = await execute_tool(tool_call["tool"], tool_call["params"], lat, lon)

            if is_terminal_tool(tool_call["tool"]):
                final_text = (tool_call.get("params") or {}).get("message", "").strip()
                break

            # Feed the tool result back to the model.
            messages.append({
                "role": "user",
                "content": f"Tool {tool_call['tool']} returned: {json.dumps(result, default=str)}",
            })
        else:
            # Loop exhausted without ever producing a final natural-language
            # answer. The last `reply` is still a tool call — DO NOT leak it
            # to the user.
            stuck_in_tools = True

    except LLMError as e:
        fallback = (
            f"😅 My brain is offline right now ({e.message}). "
            f"Here's what I can see: {weather_summary}."
        )
        await add_history_entry("agent", fallback, accepted=None)
        return {"message": fallback, "kind": "error", "skipped": False, "error_category": e.category}

    # --- Step 5: Post-process ---------------------------------------------
    # ALWAYS strip tool-call artifacts before checking SKIP / returning.
    # This is the backend safety net: even if the prompt directive fails,
    # nothing tool-call-shaped reaches /api/chat or /api/nudge.
    final_text = _strip_tool_call_artifacts(final_text)

    # Proactive runs use a structured (TYPE: / MESSAGE:) format. Parse it
    # out, enforce the per-type cooldown, and only then return.
    if is_proactive:
        nudge_type, nudge_message = _parse_nudge_response(final_text)

        if nudge_type == "skip" or not nudge_message:
            return None
        if stuck_in_tools or _looks_like_tool_call(nudge_message):
            return None
        # Backend-side cooldown enforcement: even if the LLM ignored the
        # directive and picked a type that's on cooldown, drop it.
        if nudge_type in cooldown_types:
            return None

        await record_nudge(nudge_type, nudge_message)
        await add_history_entry("nudge", nudge_message, accepted=None)
        return {
            "message": nudge_message,
            "kind": "nudge",
            "skipped": False,
            "nudge_type": nudge_type,
        }

    # Interactive (non-proactive) chat reply.
    if stuck_in_tools or _looks_like_tool_call(final_text) or not final_text:
        final_text = "I got a bit confused 😵‍💫 — give me another try."

    await add_history_entry("chat", final_text, accepted=None)
    return {"message": final_text, "kind": "chat", "skipped": False}
