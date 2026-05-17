"""
LLM provider router (LiteLLM wrapper).

LiteLLM gives us one function — `litellm.acompletion(...)` — that talks to
OpenAI, Groq, Gemini, Claude, Ollama, LM Studio, and many others. Each
provider just wants a slightly differently-formatted model string and,
sometimes, a custom `api_base`.

This module's job is to map a friendly (provider, model) pair into the right
LiteLLM call and to turn any failure into a clear, user-readable error
message.
"""

import asyncio
from typing import Optional

try:
    import litellm
    # Keep litellm quiet — we handle errors ourselves.
    litellm.suppress_debug_info = True
    litellm.drop_params = True
except ImportError:  # pragma: no cover
    litellm = None  # The /api/chat route will surface a clear error.


class LLMError(Exception):
    """A normalised LLM failure with a user-friendly message and a category."""

    def __init__(self, message: str, category: str = "unknown"):
        super().__init__(message)
        self.message = message
        self.category = category  # auth | rate_limit | connection | timeout | parse | unknown


# ----- Model-string builders ----------------------------------------------

def _build_model_string(provider: str, model: str) -> str:
    """
    LiteLLM expects model strings like:
      OpenAI:    "gpt-4o"
      Groq:      "groq/llama-3.1-8b-instant"
      Gemini:    "gemini/gemini-1.5-pro"
      Claude:    "claude-3-5-sonnet-20241022"  (anthropic/* also accepted)
      Ollama:    "ollama/llama3"
      LM Studio: "openai/<model>" with api_base pointed at LM Studio
    """
    provider = (provider or "").lower().strip()
    model = (model or "").strip()

    if not model:
        raise LLMError("No model name configured. Open Settings and pick a model.", "config")

    if provider == "openai":
        return model
    if provider == "groq":
        return model if model.startswith("groq/") else f"groq/{model}"
    if provider == "gemini":
        return model if model.startswith("gemini/") else f"gemini/{model}"
    if provider == "claude" or provider == "anthropic":
        return model  # litellm accepts "claude-*" directly
    if provider == "ollama":
        return model if model.startswith("ollama/") else f"ollama/{model}"
    if provider == "lmstudio" or provider == "lm_studio" or provider == "lm-studio":
        # LM Studio exposes an OpenAI-compatible API.
        return model if model.startswith("openai/") else f"openai/{model}"

    # Unknown provider: pass the model string through unchanged.
    return model


def _needs_base_url(provider: str) -> bool:
    p = (provider or "").lower()
    return p in ("ollama", "lmstudio", "lm_studio", "lm-studio")


def _default_base_url(provider: str) -> Optional[str]:
    p = (provider or "").lower()
    if p == "ollama":
        return "http://localhost:11434"
    if p in ("lmstudio", "lm_studio", "lm-studio"):
        return "http://localhost:1234/v1"
    return None


# ----- Public entrypoint ---------------------------------------------------

# When a provider returns 429 / "rate limit", we silently wait this long and
# retry once. Most provider rate limits are short bursts; a single backoff
# makes them invisible to the user. If the retry also fails we surface the
# error normally — repeated retries would just chain the wait.
RATE_LIMIT_RETRY_DELAY_SECONDS = 3.0


async def call_llm(
    messages: list,
    provider: str,
    model: str,
    api_key: str = "",
    base_url: str = "",
    temperature: float = 0.8,
    timeout: float = 30.0,
) -> str:
    """
    Send `messages` (OpenAI-style chat list) to the chosen provider and
    return the assistant text. On a transient rate_limit failure, waits
    RATE_LIMIT_RETRY_DELAY_SECONDS and retries once before giving up.
    Raises `LLMError` with a friendly message on any other failure (or if
    the retry also rate-limits).
    """
    try:
        return await _call_llm_once(
            messages=messages,
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            temperature=temperature,
            timeout=timeout,
        )
    except LLMError as e:
        if e.category != "rate_limit":
            raise
        print(
            f"[BreezeBuddy] Rate limited by {provider}, retrying in "
            f"{RATE_LIMIT_RETRY_DELAY_SECONDS:.0f}s...",
            flush=True,
        )
        await asyncio.sleep(RATE_LIMIT_RETRY_DELAY_SECONDS)
        return await _call_llm_once(
            messages=messages,
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            temperature=temperature,
            timeout=timeout,
        )


async def _call_llm_once(
    messages: list,
    provider: str,
    model: str,
    api_key: str = "",
    base_url: str = "",
    temperature: float = 0.8,
    timeout: float = 30.0,
) -> str:
    """Single-shot LLM call. Raises LLMError on any failure."""
    if litellm is None:
        raise LLMError("LiteLLM isn't installed on the server. Run `uv pip install -e .` from the project root.", "config")

    model_str = _build_model_string(provider, model)

    kwargs = {
        "model": model_str,
        "messages": messages,
        "temperature": temperature,
        "timeout": timeout,
    }

    if api_key:
        kwargs["api_key"] = api_key

    if _needs_base_url(provider):
        kwargs["api_base"] = base_url or _default_base_url(provider)

    try:
        resp = await litellm.acompletion(**kwargs)
    except asyncio.TimeoutError as e:
        raise LLMError("LLM request timed out. Try again or pick a faster model.", "timeout") from e
    except Exception as e:  # noqa: BLE001 — litellm raises many provider-specific types
        msg = str(e).lower()
        if "api key" in msg or "unauthorized" in msg or "authentication" in msg or "401" in msg:
            raise LLMError(f"{provider} rejected this API key. Double-check it in Settings.", "auth") from e
        if "rate limit" in msg or "429" in msg or "quota" in msg:
            raise LLMError(f"{provider} is rate-limiting us right now. Wait a moment and retry.", "rate_limit") from e
        if "connection" in msg or "could not connect" in msg or "network" in msg or "refused" in msg:
            raise LLMError(f"Can't reach {provider}. Is the service running and reachable?", "connection") from e
        if "timeout" in msg or "timed out" in msg:
            raise LLMError("LLM took too long to respond. Try again.", "timeout") from e
        raise LLMError(f"LLM failed: {e}", "unknown") from e

    # Pull text out of the OpenAI-style response.
    try:
        return resp["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError) as e:
        raise LLMError("Got an unparseable response from the LLM.", "parse") from e


async def test_connection(provider: str, model: str, api_key: str = "", base_url: str = "") -> dict:
    """
    Light "are-you-alive" probe used by the Settings → Test Connection button.
    """
    try:
        text = await call_llm(
            messages=[{"role": "user", "content": "Reply with the single word: OK"}],
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            temperature=0.0,
            timeout=15.0,
        )
        return {"ok": True, "reply": text.strip()[:200]}
    except LLMError as e:
        return {"ok": False, "category": e.category, "error": e.message}
