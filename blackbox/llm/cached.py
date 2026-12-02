"""LLM response cache for development.

Keys include provider, model and every generation parameter, so a model or temperature
change can never return a stale answer. Disabled in production.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from dataclasses import asdict

from blackbox.cache.backend import CacheBackend
from blackbox.llm.base import LLMResponse, LLMStreamEvent


class CachedLLMProvider:
    def __init__(
        self,
        provider,
        cache: CacheBackend,
        *,
        ttl_s: float = 86400,
        prefix: str = "llm:",
    ) -> None:
        self.provider = provider
        self.cache = cache
        self.ttl_s = ttl_s
        self.prefix = prefix

    @property
    def name(self) -> str:
        return getattr(self.provider, "name", type(self.provider).__name__)

    def _key(
        self,
        *,
        system: str,
        prompt: str,
        model: str | None,
        temperature: float,
        max_tokens: int,
        json_mode: bool,
    ) -> str:
        payload = json.dumps(
            {
                "provider": self.name,
                "model": model,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "json_mode": json_mode,
                "system": system,
                "prompt": prompt,
            },
            sort_keys=True,
        )
        return f"{self.prefix}{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"

    def complete(
        self,
        *,
        system: str,
        prompt: str,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
        json_mode: bool = False,
    ) -> LLMResponse:
        key = self._key(
            system=system,
            prompt=prompt,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
        )
        cached = self.cache.get(key)
        if isinstance(cached, dict):
            data = dict(cached)
            data["cached"] = True
            return LLMResponse(**data)

        response = self.provider.complete(
            system=system,
            prompt=prompt,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
        )
        self.cache.set(key, asdict(response), self.ttl_s)
        return response

    async def acomplete(
        self,
        *,
        system: str,
        prompt: str,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
        json_mode: bool = False,
    ) -> LLMResponse:
        """Async twin of `complete`.

        The cache backend is synchronous, so its calls are pushed to a worker thread
        rather than run on the event loop.
        """
        key = self._key(
            system=system,
            prompt=prompt,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
        )
        cached = await asyncio.to_thread(self.cache.get, key)
        if isinstance(cached, dict):
            data = dict(cached)
            data["cached"] = True
            return LLMResponse(**data)

        response = await self.provider.acomplete(
            system=system,
            prompt=prompt,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
        )
        await asyncio.to_thread(self.cache.set, key, asdict(response), self.ttl_s)
        return response

    async def astream(
        self,
        *,
        system: str,
        prompt: str,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
        json_mode: bool = False,
    ) -> AsyncIterator[LLMStreamEvent]:
        """Stream with cache: replay a hit, or forward-and-cache a miss."""
        key = self._key(
            system=system,
            prompt=prompt,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
        )
        cached = await asyncio.to_thread(self.cache.get, key)
        if isinstance(cached, dict):
            data = dict(cached)
            data["cached"] = True
            response = LLMResponse(**data)
            if response.text:
                yield LLMStreamEvent(delta=response.text)
            yield LLMStreamEvent(response=response)
            return

        stream = getattr(self.provider, "astream", None)
        if stream is None:
            response = await self.provider.acomplete(
                system=system,
                prompt=prompt,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                json_mode=json_mode,
            )
            if response.text:
                yield LLMStreamEvent(delta=response.text)
            await asyncio.to_thread(self.cache.set, key, asdict(response), self.ttl_s)
            yield LLMStreamEvent(response=response)
            return

        parts: list[str] = []
        final: LLMResponse | None = None
        async for event in stream(
            system=system,
            prompt=prompt,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
        ):
            if event.delta:
                parts.append(event.delta)
                yield LLMStreamEvent(delta=event.delta)
            if event.response is not None:
                final = event.response
        if final is None:
            final = LLMResponse(text="".join(parts), model=model or "")
        await asyncio.to_thread(self.cache.set, key, asdict(final), self.ttl_s)
        yield LLMStreamEvent(response=final)
