"""Environment-driven Gateway provider selection."""

from config.env import (
    get_ai_api_key,
    get_ai_base_url,
    get_ai_model,
    get_ai_provider_name,
    get_ai_timeout_seconds,
)
from core.gateway import DeterministicTemplateProvider
from core.openai_provider import OpenAICompatibleJsonProvider


def build_gateway_provider():
    provider_name = get_ai_provider_name()
    if provider_name == "deterministic":
        return DeterministicTemplateProvider()
    if provider_name == "openai_compatible":
        base_url = get_ai_base_url()
        model = get_ai_model()
        if not base_url or not model:
            raise ValueError(
                "AI_BASE_URL and AI_MODEL are required for openai_compatible provider"
            )
        return OpenAICompatibleJsonProvider(
            base_url=base_url,
            model=model,
            api_key=get_ai_api_key(),
            timeout_seconds=get_ai_timeout_seconds(),
        )
    raise ValueError("AI_PROVIDER must be deterministic or openai_compatible")
