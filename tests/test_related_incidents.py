"""Related-incidents sidebar computed from entity overlap."""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from blackbox.api.services import AppServices
from blackbox.api.store import SqlAlchemyConversationRepository
from blackbox.cache import TTLCache
from blackbox.config.settings import AppConfig, GuardrailsConfig, MemoryConfig, RetrievalConfig
from blackbox.graph.build import build_graph
from blackbox.ingestion.entity_extraction.store import SqlAlchemyEntityStore
from blackbox.llm import FakeLLMProvider
from blackbox.main import create_app
from blackbox.retrieval.hybrid_retriever import build_hybrid_retriever


def _services(tmp_path, vectorstore, settings) -> AppServices:
    retrieval = RetrievalConfig(
        top_k=3, candidate_pool=10, rerank=False, rerank_provider="none"
    )
    config = AppConfig(
        retrieval=retrieval,
        memory=MemoryConfig(working_turns=2, summary_trigger_turns=3),
        guardrails=GuardrailsConfig(rate_limit_rps=100),
    )
    repo = SqlAlchemyConversationRepository(
        f"sqlite:///{tmp_path / 'conv.db'}", memory_config=config.memory
    )
    repo.init()
    entity_store = SqlAlchemyEntityStore(f"sqlite:///{tmp_path / 'entities.db'}")
    entity_store.init()
    retriever = build_hybrid_retriever(vectorstore, retrieval)
    llm = FakeLLMProvider()
    graph = build_graph(
        retriever=retriever,
        llm=llm,
        entity_store=entity_store,
        settings=settings,
        config=config,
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
    events: list[dict] = []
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


def test_related_incidents_excludes_current_docs(tmp_path, vectorstore, settings):
    services = _services(tmp_path, vectorstore, settings)
    client = TestClient(create_app(settings, services=services))

    resp = client.post(
        "/api/chat",
        json={"message": "What caused ERR_POOL_EXHAUSTED in checkout-service?"},
    )
    assert resp.status_code == 200, resp.text
    cid = _parse_sse(resp.text)[-1]["data"]["conversation_id"]

    rel = client.get(f"/api/conversations/{cid}/related")
    assert rel.status_code == 200
    body = rel.json()
    assert body["conversation_id"] == cid
    assert isinstance(body["related"], list)

    trace = client.get(f"/api/conversations/{cid}/trace").json()
    current = {
        c.get("doc_id") or (c.get("metadata") or {}).get("doc_id")
        for c in trace["turns"][0].get("chunks", [])
    }
    for item in body["related"]:
        assert item["doc_id"] not in current
        assert item["overlap"] >= 1
        assert "services" in item or "error_codes" in item


def test_related_incidents_empty_for_unknown_conversation(tmp_path, vectorstore, settings):
    services = _services(tmp_path, vectorstore, settings)
    client = TestClient(create_app(settings, services=services))
    assert client.get("/api/conversations/missing/related").status_code == 404


def test_related_incidents_rank_by_overlap(tmp_path, vectorstore, settings):
    services = _services(tmp_path, vectorstore, settings)

    # Seed a conversation with a turn whose chunks point at known entities.
    repo = services.conversations
    repo.get_or_create("conv-related", tenant_id="default")
    repo.append_turn(
        "conv-related",
        "what happened",
        "answer",
        "answered",
        [],
        {},
        [
            {
                "chunk_id": "c1",
                "doc_id": "pm-current",
                "metadata": {
                    "doc_id": "pm-current",
                    "title": "Current",
                    "services": ["checkout-service"],
                    "error_codes": ["ERR_POOL_EXHAUSTED"],
                },
            }
        ],
        tenant_id="default",
    )

    class _Hit:
        def __init__(self, doc_id, services, codes, score):
            self.doc_id = doc_id
            self.fused_score = score
            self.metadata = {
                "doc_id": doc_id,
                "title": doc_id,
                "services": services,
                "error_codes": codes,
            }

    class _Retriever:
        def retrieve(self, query, *, top_k, filter, tenant_id=None):
            return [
                _Hit("pm-current", ["checkout-service"], ["ERR_POOL_EXHAUSTED"], 1.0),
                _Hit("pm-overlap-2", ["checkout-service"], ["ERR_POOL_EXHAUSTED"], 0.5),
                _Hit("pm-overlap-1", ["checkout-service"], [], 0.9),
                _Hit("pm-unrelated", ["search-service"], ["ERR_OTHER"], 0.8),
            ]

    services.retriever = _Retriever()
    client = TestClient(create_app(settings, services=services))

    rel = client.get("/api/conversations/conv-related/related")
    assert rel.status_code == 200
    items = rel.json()["related"]
    assert [i["doc_id"] for i in items] == ["pm-overlap-2", "pm-overlap-1"]
    assert items[0]["overlap"] == 2
    assert items[1]["overlap"] == 1