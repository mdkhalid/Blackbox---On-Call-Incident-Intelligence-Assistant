"""Opt-in provider token streaming: buffered until after ground check."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from blackbox.api.services import AppServices
from blackbox.api.store import SqlAlchemyConversationRepository
from blackbox.cache import TTLCache
from blackbox.config.settings import (
    AppConfig,
    GraphConfig,
    GuardrailsConfig,
    MemoryConfig,
    RetrievalConfig,
)
from blackbox.graph.build import build_graph
from blackbox.ingestion.entity_extraction.store import SqlAlchemyEntityStore
from blackbox.llm import FakeLLMProvider
from blackbox.llm.base import LLMResponse
from blackbox.llm.cached import CachedLLMProvider
from blackbox.llm.resilient import ResilientLLMProvider
from blackbox.main import create_app
from blackbox.retrieval.hybrid_retriever import build_hybrid_retriever


class StreamingFake(FakeLLMProvider):
    def __init__(self):
        super().__init__()
        self.stream_calls = 0

    async def astream(self, **kwargs):
        self.stream_calls += 1
        async for event in super().astream(**kwargs):
            yield event


@pytest.mark.asyncio
async def test_fake_provider_astream_yields_deltas_and_final_response():
    llm = FakeLLMProvider()
    events = []
    async for event in llm.astream(
        system="s",
        prompt="TASK: GENERATE\nQUESTION: q\nEVIDENCE:\n[c1] checkout-service failed.\nReturn JSON.",
        json_mode=True,
    ):
        events.append(event)
    assert any(e.delta for e in events)
    assert events[-1].response is not None
    assert "answer" in events[-1].response.text


@pytest.mark.asyncio
async def test_cached_provider_astream_caches_miss_and_replays_hit(tmp_path):
    inner = StreamingFake()
    cache = TTLCache(default_ttl_s=60)
    llm = CachedLLMProvider(inner, cache)
    kwargs = {"system": "s", "prompt": "hello", "model": "m", "temperature": 0.0, "max_tokens": 8, "json_mode": False}

    first = [e async for e in llm.astream(**kwargs)]
    second = [e async for e in llm.astream(**kwargs)]

    assert inner.stream_calls == 1
    assert first[-1].response is not None
    assert second[-1].response is not None
    assert second[-1].response.cached is True
    assert "".join(e.delta for e in second) == second[-1].response.text


@pytest.mark.asyncio
async def test_resilient_provider_astream_falls_back_without_astream():
    class _NoStream:
        name = "nostream"

        async def acomplete(self, **kwargs):
            return LLMResponse(text="ok", model="m")

    llm = ResilientLLMProvider(_NoStream())
    events = [e async for e in llm.astream(system="s", prompt="p")]
    assert events[-1].response.text == "ok"


def _services(tmp_path, vectorstore, settings, *, stream_tokens: bool) -> AppServices:
    retrieval = RetrievalConfig(top_k=3, candidate_pool=10, rerank=False, rerank_provider="none")
    config = AppConfig(
        retrieval=retrieval,
        memory=MemoryConfig(working_turns=2, summary_trigger_turns=3),
        guardrails=GuardrailsConfig(rate_limit_rps=100),
        graph=GraphConfig(stream_tokens=stream_tokens),
    )
    repo = SqlAlchemyConversationRepository(
        f"sqlite:///{tmp_path / 'conv.db'}", memory_config=config.memory
    )
    repo.init()
    entity_store = SqlAlchemyEntityStore(f"sqlite:///{tmp_path / 'entities.db'}")
    entity_store.init()
    retriever = build_hybrid_retriever(vectorstore, retrieval)
    llm = StreamingFake()
    graph = build_graph(
        retriever=retriever, llm=llm, entity_store=entity_store, settings=settings, config=config
    )
    return AppServices(
        settings=settings,
        config=config,
        conversations=repo,
        retriever=retriever,
        llm=llm,
        graph=graph,
        entity_store=entity_store,
        storage_ready=True,
        runtime_ready=True,
        storage_backend="sqlite",
        cache_backend=TTLCache(default_ttl_s=60),
    )


def _parse_sse(body: str) -> list[dict]:
    events = []
    for block in body.strip().split("\n\n"):
        if not block.strip():
            continue
        event = data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[len("event: ") :]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: ") :])
        events.append({"event": event, "data": data})
    return events


def test_chat_uses_provider_stream_when_opted_in(tmp_path, vectorstore, settings):
    services = _services(tmp_path, vectorstore, settings, stream_tokens=True)
    client = TestClient(create_app(settings, services=services))

    resp = client.post("/api/chat", json={"message": "What caused ERR_POOL_EXHAUSTED in checkout-service?"})
    assert resp.status_code == 200, resp.text
    events = _parse_sse(resp.text)
    final = events[-1]["data"]
    assert final["status"] == "answered"
    # Provider stream was consumed.
    assert services.llm.stream_calls >= 1
    # Tokens were still emitted, and only as the final verified answer.
    streamed = "".join(e["data"]["text"] for e in events if e["event"] == "token")
    assert streamed == final["answer"]


def test_chat_does_not_use_provider_stream_when_disabled(tmp_path, vectorstore, settings):
    services = _services(tmp_path, vectorstore, settings, stream_tokens=False)
    client = TestClient(create_app(settings, services=services))

    resp = client.post("/api/chat", json={"message": "What caused ERR_POOL_EXHAUSTED in checkout-service?"})
    assert resp.status_code == 200
    assert services.llm.stream_calls == 0