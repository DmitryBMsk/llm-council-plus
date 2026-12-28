"""TrustedRouter API client.

TrustedRouter takes the same requests as OpenRouter, so this is the OpenRouter
client with TrustedRouter's own address, key and header.
"""

from functools import partial

from . import openrouter
from .openrouter import build_message_content

__all__ = [
    "build_message_content",
    "query_model",
    "query_models_parallel",
    "query_models_streaming",
    "query_models_with_stage_timeout",
]

TRUSTEDROUTER = openrouter.Gateway(
    router_type="trustedrouter",
    label="TrustedRouter",
    key_setting="TRUSTEDROUTER_API_KEY",
    url_setting="TRUSTEDROUTER_API_URL",
    website="https://trustedrouter.com/console/api-keys?utm_source=llm-council-plus",
    headers={"X-Title": "LLM Council Plus"},
)

query_model = partial(openrouter.query_model, gateway=TRUSTEDROUTER)
query_models_parallel = partial(openrouter.query_models_parallel, gateway=TRUSTEDROUTER)
query_models_streaming = partial(openrouter.query_models_streaming, gateway=TRUSTEDROUTER)
query_models_with_stage_timeout = partial(
    openrouter.query_models_with_stage_timeout, gateway=TRUSTEDROUTER)
