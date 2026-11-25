"""Minimal chat completion used by the summary / episodic strategies (mem0 handles semantic extraction itself)."""

from __future__ import annotations

import logging
from typing import Protocol

from .config import Settings

log = logging.getLogger(__name__)
MAX_TOKENS = 2000            # every call is capped (summaries / episodes / insights are short)
MAX_ATTEMPTS = 3             # bounded retries with backoff; the job queue retries the whole job later


class ChatModel(Protocol):
    def complete(self, system: str, user: str) -> str: ...


class OpenAICompatibleChat:
    def __init__(self, settings: Settings):
        from openai import OpenAI

        self.client = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key or "unused", max_retries=MAX_ATTEMPTS - 1)
        self.model = settings.llm_model
        self.temperature = settings.llm_temperature

    def complete(self, system: str, user: str) -> str:
        response = self.client.chat.completions.create(
            model=self.model,
            max_tokens=MAX_TOKENS,
            **({"temperature": self.temperature} if self.temperature is not None else {}),
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        )
        if response.usage:
            log.info("llm usage model=%s input_tokens=%s output_tokens=%s", self.model,  # nosemgrep  (token counts, not credentials)
                     response.usage.prompt_tokens, response.usage.completion_tokens)
        return (response.choices[0].message.content or "").strip()


def build_chat(settings: Settings) -> ChatModel:
    return OpenAICompatibleChat(settings)
