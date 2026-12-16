"""DeepSeek Chat Completions streaming adapter (deepseek-flash, deepseek-v4-pro, ...).

Uses DeepSeek's OpenAI-compatible /chat/completions endpoint with multimodal
image_url support. Disables thinking mode by default (`deepseek:<model>`) so
command lines stream immediately without spending the max_tokens budget on
reasoning tokens; use `deepseek-thinking:<model>` to explicitly enable thinking.
"""
from __future__ import annotations

from typing import Sequence

from ..commands import NORM1000
from .base import Frame, Message, ProviderError
from .openai_compatible import OpenAICompatibleProvider

MIN_THINKING_TOKENS = 3200


class DeepSeekProvider(OpenAICompatibleProvider):
    vendor = "deepseek"

    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str,
        *,
        vendor: str = "deepseek",
        thinking: bool = False,
    ):
        super().__init__(model, api_key, base_url, vendor=vendor)
        self.thinking = thinking
        # Official Freefall v0.2.0 finding: asked for raw pixels, deepseek-flash often
        # misses vertically; on the 0-1000 grid it lands squarely on target (+0 ms cost).
        self.coordinate_space = NORM1000

    def headers(self) -> dict[str, str]:
        if not self._key:
            raise ProviderError("no DeepSeek API key (set DEEPSEEK_API_KEY)")
        return super().headers()

    def payload(self, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
        budget = max(max_tokens, MIN_THINKING_TOKENS) if self.thinking else max_tokens
        p = super().payload(messages, images, budget)
        if self.thinking:
            p["thinking"] = {"type": "enabled"}
            p["reasoning_effort"] = "low"
        else:
            # Keep TTFT low and avoid burning max_tokens on hidden reasoning.
            p["thinking"] = {"type": "disabled"}
        return p


def create(model: str, config, vendor: str = "deepseek") -> DeepSeekProvider:
    thinking = vendor == "deepseek-thinking"
    return DeepSeekProvider(
        model,
        config.api_key("deepseek"),
        config.base_url("deepseek"),
        vendor=vendor,
        thinking=thinking,
    )
