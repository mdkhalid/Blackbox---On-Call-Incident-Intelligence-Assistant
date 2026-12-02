"""Temporal windows and derived occurrence evidence."""
from __future__ import annotations

import datetime as dt
import types

import pytest

from blackbox.config.settings import AppConfig
from blackbox.graph.nodes import GraphDeps, retrieve_node
from blackbox.retrieval.models import RetrievalResult, RetrievedChunk
from blackbox.temporal import (
    TimeWindow,
    matching_incidents,
    occurrence_evidence,
    ordinal,
    parse_window,
)


def test_parse_this_and_last_quarter():
    today = dt.date(2026, 5, 15)
    this_q = parse_window("is this the third time this quarter?", today=today)
    last_q = parse_window("what happened last quarter", today=today)
    assert this_q == TimeWindow(dt.date(2026, 4, 1), dt.date(2026, 6, 30), "this quarter")
    assert last_q == TimeWindow(dt.date(2026, 1, 1), dt.date(2026, 3, 31), "last quarter")


def test_parse_months_years_and_rolling_windows():
    today = dt.date(2026, 5, 15)
    assert parse_window("this month", today=today).date_from == "2026-05-01"
    assert parse_window("last month", today=today).date_from == "2026-04-01"
    assert parse_window("this year", today=today).date_from == "2026-01-01"
    assert parse_window("past 90 days", today=today) == TimeWindow(
        dt.date(2026, 2, 15), today, "past 90 days"
    )
    assert parse_window("in the last 3 weeks", today=today).date_from == "2026-04-25"


def test_parse_explicit_date_and_no_window():
    today = dt.date(2026, 5, 15)
    assert parse_window("since 2026-01-01", today=today).date_from == "2026-01-01"
    assert parse_window("before 2026-03-01", today=today).date_to == "2026-03-01"
    assert parse_window("checkout is slow", today=today) is None


def test_ordinal():
    assert [ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 23)] == [
        "1st",
        "2nd",
        "3rd",
        "4th",
        "11th",
        "12th",
        "13th",
        "21st",
        "22nd",
        "23rd",
    ]


def _chunk(doc_id: str, date: str, service: str = "checkout-service") -> dict:
    return {
        "chunk_id": f"{doc_id}::summary",
        "doc_id": doc_id,
        "text": f"{service} {date}",
        "metadata": {
            "doc_id": doc_id,
            "title": f"Incident {doc_id}",
            "date": date,
            "services": [service],
            "error_codes": ["ERR_POOL_EXHAUSTED"],
        },
    }


def test_matching_incidents_filters_by_window_entity_and_dedupes():
    window = TimeWindow(dt.date(2026, 10, 1), dt.date(2026, 12, 31), "this quarter")
    chunks = [
        _chunk("pm-1", "2026-10-10"),
        _chunk("pm-1", "2026-10-10"),  # duplicate doc, should count once
        _chunk("pm-2", "2026-11-02"),
        _chunk("pm-3", "2026-09-30"),  # outside the window
        _chunk("pm-4", "2026-10-11", service="search-service"),  # wrong service
        {**_chunk("pm-5", "2026-10-12"), "metadata": {"doc_id": "pm-5", "title": "undated"}},
    ]
    incidents = matching_incidents(
        "checkout-svc this quarter", chunks, window=window
    )
    assert [item["doc_id"] for item in incidents] == ["pm-1", "pm-2"]


def test_occurrence_evidence_is_groundable_text():
    window = TimeWindow(dt.date(2026, 10, 1), dt.date(2026, 12, 31), "this quarter")
    chunks = [
        _chunk("pm-1", "2026-10-10"),
        _chunk("pm-2", "2026-11-02"),
        _chunk("pm-3", "2026-12-01"),
    ]
    derived = occurrence_evidence(
        "is this the third time checkout-svc has failed this quarter?",
        chunks,
        window=window,
    )
    assert derived is not None
    assert "3rd documented incident" in derived["text"]
    assert "checkout-service" in derived["text"]
    assert derived["metadata"]["occurrences"] == 3
    assert derived["doc_type"] == "derived"


def test_occurrence_evidence_absent_without_matches():
    window = TimeWindow(dt.date(2026, 10, 1), dt.date(2026, 12, 31), "this quarter")
    assert occurrence_evidence("checkout this quarter", [_chunk("x", "2020-01-01")], window=window) is None


class _Retriever:
    def __init__(self, chunks):
        self.chunks = chunks
        self.calls = []

    def retrieve_detailed(self, query, *, top_k, filter, tenant_id=None):
        self.calls.append({"query": query, "filter": filter, "tenant_id": tenant_id})
        hits = [
            RetrievedChunk(
                chunk_id=chunk["chunk_id"],
                text=chunk["text"],
                metadata=chunk["metadata"],
                fused_score=1.0,
                fused_rank=index + 1,
            )
            for index, chunk in enumerate(self.chunks)
        ]
        return RetrievalResult(chunks=hits)


@pytest.mark.asyncio
async def test_retrieve_node_applies_window_and_appends_evidence():
    today = dt.date.today()
    quarter_start = dt.date(today.year, ((today.month - 1) // 3) * 3 + 1, 1)
    inside = (quarter_start + dt.timedelta(days=2)).isoformat()
    retriever = _Retriever([_chunk("pm-1", inside), _chunk("pm-2", inside)])
    deps = GraphDeps(
        retriever=retriever,
        llm=object(),
        config=AppConfig(),
        settings=types.SimpleNamespace(query_log_mode="hash"),
    )
    update = await retrieve_node(
        {
            "query": "is this the third time checkout-svc failed this quarter?",
            "filters": {},
            "tenant_id": "t1",
        },
        deps,
    )
    assert retriever.calls[0]["filter"]["date_from"] == quarter_start.isoformat()
    assert retriever.calls[0]["query"].startswith("is this the third time checkout-service")
    assert update["chunks"][-1]["doc_id"] == "temporal:occurrences"
    assert update["trace"][0]["temporal"]["occurrences"] == 2
