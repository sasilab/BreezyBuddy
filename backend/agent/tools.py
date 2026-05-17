"""
Tool definitions for the BreezeBuddy agent.

We describe each tool both as a JSON spec (what the LLM sees) and as a Python
implementation (what we actually run when the LLM asks for it). The LLM is
free-text — we don't rely on OpenAI's "function calling" API because that
would lock us to one provider. Instead, the prompt tells the model how to
emit a tool call as JSON, and `decision_engine.py` parses it.
"""

from typing import Any

from weather.open_meteo import (
    check_extreme_weather,
    get_forecast_6h,
    get_sun_times,
    get_weather_summary,
)


# ----- Tool catalogue (the LLM-visible spec) -------------------------------

TOOLS: list[dict] = [
    {
        "name": "get_weather_now",
        "description": "Get current weather conditions for the user's location.",
        "parameters": {},
    },
    {
        "name": "get_weather_forecast",
        "description": "Get the weather forecast for the next 6 hours.",
        "parameters": {},
    },
    {
        "name": "get_sun_times",
        "description": "Get today's sunrise and sunset times.",
        "parameters": {},
    },
    {
        "name": "check_extreme_weather",
        "description": "Check for extreme weather warnings (storms, extreme heat, dangerous UV).",
        "parameters": {},
    },
    {
        "name": "send_nudge",
        "description": "Send a lifestyle nudge to the user.",
        "parameters": {
            "message": "string - the nudge message",
            "priority": "string - low/medium/high",
        },
    },
]


def tools_as_prompt_block() -> str:
    """
    Render the tool catalogue as a Markdown block we can append to the system
    prompt. Models read JSON well; this format matches that.
    """
    lines = ["AVAILABLE TOOLS (JSON):"]
    for t in TOOLS:
        lines.append(
            f"- {t['name']}({', '.join(t['parameters'].keys()) or ''}) — {t['description']}"
        )
    lines.append("")
    lines.append(
        "To call a tool, reply with EXACTLY this JSON on its own line and nothing else:\n"
        '{"tool": "<tool_name>", "params": { ... }}\n'
        "After you see the tool's result, you may either call another tool or write your final "
        "answer as a normal message (NOT JSON).\n\n"
        "CRITICAL: tool calls are INTERNAL ONLY. NEVER include tool-call JSON, "
        "Python dict literals, or any {\"tool\": ...} / {'tool': ...} fragments in the "
        "final natural-language message you send back to the user. The user must see "
        "ONLY clean prose — no curly braces, no \"tool\"/\"params\" keys, no JSON "
        "wrappers, not even quoted or as an example. If you've already used a tool, "
        "just answer the question in plain language."
    )
    return "\n".join(lines)


# ----- Tool dispatcher -----------------------------------------------------

async def execute_tool(tool_name: str, params: dict, lat: float, lon: float) -> dict:
    """
    Run the named tool and return a dict result.
    `lat` and `lon` come from the server (never from the LLM) so the model can't
    leak or invent coordinates.
    """
    params = params or {}

    if tool_name == "get_weather_now":
        return await get_weather_summary(lat, lon)

    if tool_name == "get_weather_forecast":
        return await get_forecast_6h(lat, lon)

    if tool_name == "get_sun_times":
        return await get_sun_times(lat, lon)

    if tool_name == "check_extreme_weather":
        return await check_extreme_weather(lat, lon)

    if tool_name == "send_nudge":
        # This tool is essentially a marker — the agent's "final message".
        # The decision engine treats a `send_nudge` call as a terminal action.
        return {
            "delivered": True,
            "message": params.get("message", ""),
            "priority": params.get("priority", "medium"),
        }

    return {"error": f"Unknown tool: {tool_name}"}


def is_terminal_tool(tool_name: str) -> bool:
    """Whether calling this tool should end the ReAct loop immediately."""
    return tool_name == "send_nudge"
