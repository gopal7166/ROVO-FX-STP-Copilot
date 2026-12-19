import os

# Use LiteLLM's bundled pricing map instead of fetching from GitHub at startup
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

from functools import lru_cache
from typing import Any

import litellm
from litellm import Router
from pydantic import BaseModel, ConfigDict

from rovo_shared.config import settings

# Prevent cross-provider failovers from breaking on provider-specific optional flags
litellm.drop_params = True
litellm.suppress_debug_info = True


class LLMCallResult(BaseModel):
    """Normalized response + audit metadata returned by the LLM gateway."""

    model_config = ConfigDict(extra="forbid")

    content: str
    requested_alias: str
    served_model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_usd: float = 0.0


def build_llm_router(
    *,
    groq_api_key: str | None = None,
    google_api_key: str | None = None,
    num_retries: int = 0,
) -> Router:
    """Builds a LiteLLM Router with logical role aliases, fast failover, and 3-tier fallbacks."""
    groq_key = (settings.groq_api_key if groq_api_key is None else groq_api_key).strip()
    google_key = (settings.google_api_key if google_api_key is None else google_api_key).strip()

    model_list: list[dict[str, Any]] = []
    fallbacks: list[dict[str, list[str]]] = []

    if groq_key:
        model_list.append(
            {
                "model_name": "rovo-parser",
                "litellm_params": {
                    "model": f"groq/{settings.groq_fast_model}",
                    "api_key": groq_key,
                },
            }
        )
        model_list.append(
            {
                "model_name": "rovo-synthesizer-fallback",
                "litellm_params": {
                    "model": f"groq/{settings.groq_fast_model}",
                    "api_key": groq_key,
                },
            }
        )

    if google_key:
        model_list.append(
            {
                "model_name": "rovo-parser-fallback",
                "litellm_params": {
                    "model": f"gemini/{settings.gemini_fallback_model}",
                    "api_key": google_key,
                },
            }
        )
        model_list.append(
            {
                "model_name": "rovo-synthesizer",
                "litellm_params": {
                    "model": f"gemini/{settings.gemini_llm_model}",
                    "api_key": google_key,
                },
            }
        )
        model_list.append(
            {
                "model_name": "rovo-synthesizer-lite",
                "litellm_params": {
                    "model": f"gemini/{settings.gemini_fallback_model}",
                    "api_key": google_key,
                },
            }
        )

    if groq_key and google_key:
        fallbacks = [
            {"rovo-parser": ["rovo-parser-fallback"]},
            {"rovo-synthesizer": ["rovo-synthesizer-lite", "rovo-synthesizer-fallback"]},
        ]
    elif google_key:
        fallbacks = [
            {"rovo-synthesizer": ["rovo-synthesizer-lite"]},
        ]

    return Router(
        model_list=model_list,
        fallbacks=fallbacks,
        num_retries=num_retries,
        allowed_fails=2,
        cooldown_time=30,
        timeout=15,
    )


@lru_cache(maxsize=1)
def get_default_router() -> Router:
    return build_llm_router()


def call_llm(
    model_alias: str,
    messages: list[dict[str, str]],
    *,
    response_format: dict[str, Any] | None = None,
    temperature: float = 0.0,
    max_tokens: int = 400,
    reasoning_effort: str | None = None,
    router: Any | None = None,
) -> LLMCallResult:
    """Single entry point for all ROVO LLM completions through LiteLLM."""
    active_router = router or get_default_router()

    kwargs: dict[str, Any] = {
        "model": model_alias,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if response_format is not None:
        kwargs["response_format"] = response_format
    if reasoning_effort is not None:
        kwargs["reasoning_effort"] = reasoning_effort

    resp = active_router.completion(**kwargs)
    content = (resp.choices[0].message.content or "").strip()
    served_model = str(getattr(resp, "model", model_alias))

    usage = getattr(resp, "usage", None)
    prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)

    try:
        cost_usd = float(litellm.completion_cost(completion_response=resp))
    except Exception:
        cost_usd = 0.0

    return LLMCallResult(
        content=content,
        requested_alias=model_alias,
        served_model=served_model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        estimated_cost_usd=cost_usd,
    )