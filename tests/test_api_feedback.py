"""Helpful/not-helpful feedback stored against the retrieval that produced a turn."""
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


def _repo(tmp_path) -> SqlAlchemyConversationRepository:
    repo = SqlAlchemyConversationRepository(f"sqlite:///{tmp_path / 'feedback.db'}")
    repo.init()
    return repo


def _turn(repo, conversation_id="conv-1", tenant_id="default"):
    repo.get_or_create(conversation_id, tenant_id=tenant_id)
    return repo.append_turn(
        conversation_id,
        "what happened?",
        "pool exhaustion",
        "answered",
        [{"node": "retrieve"}],
        {"total_tokens": 10},
        [{"chunk_id": "c1", "doc_id": "pm-1", "fused_score": 0.9}],
        tenant_id=tenant_id,
    )


def test_record_feedback_snapshots_the_turn_retrieval(tmp_path):
    repo = _repo(tmp_path)
    turn = _turn(repo)

    row = repo.record_feedback(
        "conv-1", turn.id, helpful=True, comment="exactly right"
    )

    assert row["helpful"] is True
    assert row["comment"] == "exactly right"
    assert row["turn_id"] == turn.id
    # The vote is tied to the retrieval, not just the conversation.
    assert row["retrieval"][0]["chunk_id"] == "c1"


def test_second_vote_replaces_the_first_for_a_turn(tmp_path):
    repo = _repo(tmp_path)
    turn = _turn(repo)

    repo.record_feedback("conv-1", turn.id, helpful=True)
    repo.record_feedback("conv-1", turn.id, helpful=False, comment="wrong")

    rows = repo.get_feedback("conv-1")
    assert len(rows) == 1
    assert rows[0]["helpful"] is False
    assert rows[0]["comment"] == "wrong"


def test_feedback_is_tenant_scoped_and_unknown_turn_fails(tmp_path):
    repo = _repo(tmp_path)
    turn = _turn(repo, tenant_id="tenant-a")

    assert repo.get_feedback("conv-1", tenant_id="tenant-b") == []
    try:
        repo.record_feedback(
            "conv-1", turn.id, helpful=True, tenant_id="tenant-b"
        )
    except LookupError:
        pass
    else:  # pragma: no cover - assertion message path
        raise AssertionError("cross-tenant feedback must not be recorded")

    try:
        repo.record_feedback("conv-1", 999, helpful=True)
    except LookupError:
        pass
    else:  # pragma: no cover
        raise AssertionError("feedback for a missing turn must fail")


def test_deleting_a_turn_removes_its_feedback(tmp_path):
    repo = _repo(tmp_path)
    turn = _turn(repo)
    repo.record_feedback("conv-1", turn.id, helpful=True)

    assert repo.delete_turn_ids([turn.id]) == 1
    assert repo.get_feedback("conv-1") == []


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


def test_feedback_round_trips_through_the_api(tmp_path, vectorstore, settings):
    services = _services(tmp_path, vectorstore, settings)
    client = TestClient(create_app(settings, services=services))

    response = client.post(
        "/api/chat", json={"message": "What caused ERR_POOL_EXHAUSTED in checkout-service?"}
    )
    assert response.status_code == 200, response.text
    final = _parse_sse(response.text)[-1]["data"]
    conversation_id = final["conversation_id"]

    trace = client.get(f"/api/conversations/{conversation_id}/trace").json()
    turn_id = trace["turns"][0]["id"]

    vote = client.post(
        f"/api/conversations/{conversation_id}/turns/{turn_id}/feedback",
        json={"helpful": True, "comment": "cited the right postmortem"},
    )
    assert vote.status_code == 200, vote.text
    body = vote.json()
    assert body["recorded"] is True
    assert body["retrieval"]

    listed = client.get(f"/api/conversations/{conversation_id}/feedback").json()
    assert len(listed["feedback"]) == 1
    assert listed["feedback"][0]["helpful"] is True
    assert listed["feedback"][0]["comment"] == "cited the right postmortem"

    # Re-voting replaces rather than doubles the row.
    client.post(
        f"/api/conversations/{conversation_id}/turns/{turn_id}/feedback",
        json={"helpful": False},
    )
    listed = client.get(f"/api/conversations/{conversation_id}/feedback").json()
    assert len(listed["feedback"]) == 1
    assert listed["feedback"][0]["helpful"] is False


def test_feedback_unknown_turn_and_conversation_return_404(tmp_path, vectorstore, settings):
    services = _services(tmp_path, vectorstore, settings)
    client = TestClient(create_app(settings, services=services))

    response = client.post(
        "/api/chat", json={"message": "What caused ERR_POOL_EXHAUSTED in checkout-service?"}
    )
    conversation_id = _parse_sse(response.text)[-1]["data"]["conversation_id"]

    assert (
        client.post(
            f"/api/conversations/{conversation_id}/turns/999/feedback",
            json={"helpful": True},
        ).status_code
        == 404
    )
    assert (
        client.get("/api/conversations/missing/feedback").status_code == 404
    )
