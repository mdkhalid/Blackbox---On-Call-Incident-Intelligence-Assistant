"""LLM provider protocol and response types.

The graph talks to a narrow interface (`complete`) rather than a concrete SDK so that
grading, rewriting and generation can be driven by a deterministic offline provider in
tests and by a hosted model in deployment without touching node code.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(slots=True)
class LLMResponse:
    text: str
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached: bool = False

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass(slots=True)
class LLMStreamEvent:
    """One provider-stream event.

    Providers may yield many delta events and should finish with a final event carrying
    the complete `response`. Consumers must buffer deltas until the answer is verified.
    """

    delta: str = ""
    response: LLMResponse | None = None


class LLMProvider(Protocol):
    @property
    def name(self) -> str: ...

    def complete(
        self,
        *,
        system: str,
        prompt: str,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
        json_mode: bool = False,
    ) -> LLMResponse: ...

    async def acomplete(
        self,
        *,
        system: str,
        prompt: str,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
        json_mode: bool = False,
    ) -> LLMResponse: ...
