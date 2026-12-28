"""Router dispatch layer.

This module provides a single entrypoint for querying models while allowing the
caller to choose the router per request/conversation.

Supported router types:
- "openrouter"
- "trustedrouter"
- "ollama"

No fallback is implemented here; the selected router is authoritative.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Union

from . import config
from . import openrouter, ollama, trustedrouter
from .usage import stage_scope

logger = logging.getLogger(__name__)

RouterType = str

# Cloud routers: they share one client, so they take the same arguments.
_CLOUD_ROUTERS = {"openrouter": openrouter, "trustedrouter": trustedrouter}


def _normalize_router_type(router_type: Optional[str]) -> str:
    rt = (router_type or config.ROUTER_TYPE or "openrouter").lower()
    if rt not in {*_CLOUD_ROUTERS, "ollama"}:
        raise ValueError(f"Invalid router_type: {router_type}")
    return rt


def build_message_content(
    router_type: Optional[str],
    text: str,
    images: Optional[List[Dict[str, str]]] = None,
) -> Union[str, List[Dict[str, Any]]]:
    rt = _normalize_router_type(router_type)
    if rt in _CLOUD_ROUTERS:
        return _CLOUD_ROUTERS[rt].build_message_content(text, images)

    # Fail closed: never silently discard image inputs for the text-only adapter.
    if images:
        raise ValueError("Ollama images are not supported. Select OpenRouter or remove image attachments.")
    return text


async def query_model(
    router_type: Optional[str],
    *,
    model: str,
    messages: List[Dict[str, Any]],
    timeout: float | None = None,
    stage: str | None = None,
    retry_on_rate_limit: bool = True,
    temperature: float | None = None,
) -> Optional[Dict[str, Any]]:
    with stage_scope(stage or None):
        rt = _normalize_router_type(router_type)
        if rt in _CLOUD_ROUTERS:
            return await _CLOUD_ROUTERS[rt].query_model(
                model=model,
                messages=messages,
                timeout=timeout,
                stage=stage,
                retry_on_rate_limit=retry_on_rate_limit,
                temperature=temperature,
            )

        return await ollama.query_model(
            model=model,
            messages=messages,  # type: ignore[arg-type]
            timeout=timeout,
            temperature=temperature,
        )


async def query_models_parallel(
    router_type: Optional[str],
    models: List[str],
    messages: List[Dict[str, Any]],
    *,
    stage: str | None = None,
    temperature: float | None = None,
) -> Dict[str, Optional[Dict[str, Any]]]:
    with stage_scope(stage or 'STAGE1'):
        rt = _normalize_router_type(router_type)
        if rt in _CLOUD_ROUTERS:
            return await _CLOUD_ROUTERS[rt].query_models_parallel(
                models=models,
                messages=messages,
                stage=stage,
                temperature=temperature,
            )

        # Ollama router doesn't accept stage.
        return await ollama.query_models_parallel(
            models=models,
            messages=messages,  # type: ignore[arg-type]
            temperature=temperature,
        )


async def query_models_streaming(
    router_type: Optional[str],
    models: List[str],
    messages: List[Dict[str, Any]],
    *,
    temperature: float | None = None,
):
    rt = _normalize_router_type(router_type)
    provider = _CLOUD_ROUTERS.get(rt, ollama)
    iterator = provider.query_models_streaming(models=models, messages=messages, temperature=temperature)
    try:
        while True:
            # Scope the await that starts/advances provider tasks, not the
            # generator yield: aclose may run in another task/context.
            with stage_scope('STAGE1'):
                try:
                    item = await iterator.__anext__()
                except StopAsyncIteration:
                    break
            yield item
    finally:
        await iterator.aclose()


async def query_models_with_stage_timeout(
    router_type: Optional[str],
    models: List[str],
    messages: List[Dict[str, Any]] | Dict[str, List[Dict[str, Any]]],
    *,
    stage: str | None = None,
    stage_timeout: float = 90.0,
    min_results: int = 3,
    temperature: float | None = None,
) -> Dict[str, Optional[Dict[str, Any]]]:
    with stage_scope(stage or 'STAGE2'):
        rt = _normalize_router_type(router_type)
        if rt in _CLOUD_ROUTERS:
            return await _CLOUD_ROUTERS[rt].query_models_with_stage_timeout(
                models=models,
                messages=messages,
                stage=stage,
                stage_timeout=stage_timeout,
                min_results=min_results,
                temperature=temperature,
            )

        return await ollama.query_models_with_stage_timeout(
            models=models,
            messages=messages,  # type: ignore[arg-type]
            stage=stage,
            stage_timeout=stage_timeout,
            min_results=min_results,
            temperature=temperature,
        )
