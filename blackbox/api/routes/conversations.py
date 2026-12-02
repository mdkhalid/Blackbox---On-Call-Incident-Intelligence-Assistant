"""Conversation introspection: conversation, trace, memory and budget endpoints."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from blackbox.api.auth import Principal, require_roles
from blackbox.api.deps import get_services
from blackbox.api.regions import WrongRegion
from blackbox.api.schemas import FeedbackRequest
from blackbox.api.services import PersistenceUnavailable
from blackbox.api.trace_archive import turn_to_dict
from blackbox.observability.cost import conversation_cost

router = APIRouter(prefix="/api/conversations", tags=["conversations"])

_READ_ROLES = require_roles("viewer", "operator", "admin")
_READ_AUTH = Depends(_READ_ROLES)


@router.get("/{conversation_id}")
def get_conversation(
    conversation_id: str,
    request: Request,
    principal: Principal = _READ_AUTH,
):
    services = _with_storage(request)
    record = _record_or_404(services, conversation_id, principal.tenant_id)
    turns = services.conversations.get_turns(
        conversation_id, tenant_id=principal.tenant_id
    )
    last = turns[-1] if turns else None
    return {
        "id": record.id,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "turns": len(turns),
        "last_status": last.status if last else None,
        "last_message": last.user if last else None,
        "summary": record.memory.summary.text,
        "compression_count": record.memory.summary.compression_count,
    }


@router.get("/{conversation_id}/trace")
def get_trace(
    conversation_id: str,
    request: Request,
    principal: Principal = _READ_AUTH,
    limit: int = 100,
    offset: int = 0,
    include_archive: bool = False,
):
    """A page of the conversation's turns, optionally merged with archived turns.

    Postgres holds the recent window; turns older than the retention cutoff live in
    the archive. ``include_archive`` reads both and paginates the merged, ordered
    list, which is what the trace viewer needs when it scrolls past the hot window.
    """
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 500")
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset must be >= 0")

    services = _with_storage(request)
    _record_or_404(services, conversation_id, principal.tenant_id)

    recent = services.conversations.get_turns(
        conversation_id, tenant_id=principal.tenant_id
    )
    page: list[dict]
    total: int
    archive = services.get_trace_archive() if include_archive else None
    if archive is not None and archive.enabled:
        archived = archive.read(principal.tenant_id, conversation_id)
        # The hot store wins when an id exists in both: it is the authoritative copy
        # and a duplicate can only mean an interrupted prune.
        merged: dict[object, dict] = {row.get("id"): row for row in archived}
        merged.update({turn.id: turn_to_dict(turn) for turn in recent})
        ordered = sorted(
            merged.values(),
            key=lambda row: (str(row.get("created_at") or ""), str(row.get("id"))),
        )
        total = len(ordered)
        page = ordered[offset : offset + limit]
    else:
        total = services.conversations.count_turns(
            conversation_id, tenant_id=principal.tenant_id
        )
        page = [
            turn_to_dict(turn)
            for turn in services.conversations.get_turns_page(
                conversation_id,
                tenant_id=principal.tenant_id,
                limit=limit,
                offset=offset,
            )
        ]

    return {
        "conversation_id": conversation_id,
        "limit": limit,
        "offset": offset,
        "total": total,
        "returned": len(page),
        "has_more": offset + len(page) < total,
        "turns": page,
    }


@router.post("/{conversation_id}/turns/{turn_id}/feedback")
def record_feedback(
    conversation_id: str,
    turn_id: int,
    payload: FeedbackRequest,
    request: Request,
    principal: Principal = _READ_AUTH,
):
    """Record a helpful/not-helpful vote against the turn's retrieval.

    The repository copies the turn's stored chunk trail into the feedback row, so the
    vote remains tied to the retrieval that produced the answer rather than only to the
    conversation. A second vote for the same turn replaces the first.
    """
    services = _with_storage(request)
    _record_or_404(services, conversation_id, principal.tenant_id)
    try:
        row = services.conversations.record_feedback(
            conversation_id,
            turn_id,
            helpful=payload.helpful,
            comment=payload.comment,
            tenant_id=principal.tenant_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="turn not found") from exc
    return {"recorded": True, **row}


@router.get("/{conversation_id}/feedback")
def get_feedback(
    conversation_id: str,
    request: Request,
    principal: Principal = _READ_AUTH,
):
    services = _with_storage(request)
    _record_or_404(services, conversation_id, principal.tenant_id)
    return {
        "conversation_id": conversation_id,
        "feedback": services.conversations.get_feedback(
            conversation_id, tenant_id=principal.tenant_id
        ),
    }


@router.get("/{conversation_id}/related")
def get_related_incidents(
    conversation_id: str,
    request: Request,
    principal: Principal = _READ_AUTH,
):
    """Incidents related to the latest turn by service/error-code overlap.

    The score is computed from the last turn's stored chunk trail, so the sidebar
    reflects the retrieval the answer was actually produced from. Current-turn
    documents are excluded and results are scoped to the caller's tenant.
    """
    services = _with_storage(request)
    _record_or_404(services, conversation_id, principal.tenant_id)
    turns = services.conversations.get_turns(
        conversation_id, tenant_id=principal.tenant_id
    )
    if not turns:
        return {"conversation_id": conversation_id, "related": []}
    last = turns[-1]
    current_docs: set[str] = set()
    services_seen: set[str] = set()
    codes_seen: set[str] = set()
    for chunk in last.chunks or []:
        metadata = chunk.get("metadata") or {}
        doc_id = str(chunk.get("doc_id") or metadata.get("doc_id") or "")
        if doc_id:
            current_docs.add(doc_id)
        for value in metadata.get("services") or []:
            if isinstance(value, str) and value:
                services_seen.add(value)
        for value in metadata.get("error_codes") or []:
            if isinstance(value, str) and value:
                codes_seen.add(value)

    if not services_seen and not codes_seen:
        return {"conversation_id": conversation_id, "related": []}

    candidates: list[dict] = []
    retriever = services.retriever
    if retriever is None:
        try:
            services.ensure_runtime()
            retriever = services.retriever
        except Exception:  # noqa: BLE001 - related incidents are best-effort
            retriever = None

    query = " ".join(sorted(services_seen | codes_seen))
    if retriever is not None and query:
        filters = {}
        if services_seen:
            filters["services"] = sorted(services_seen)
        try:
            raw = retriever.retrieve(
                query,
                top_k=20,
                filter=filters or None,
                tenant_id=principal.tenant_id,
            )
        except Exception:  # noqa: BLE001 - related incidents are best-effort
            raw = []
        for hit in raw:
            metadata = dict(getattr(hit, "metadata", None) or {})
            doc_id = str(getattr(hit, "doc_id", "") or metadata.get("doc_id") or "")
            if not doc_id or doc_id in current_docs:
                continue
            candidates.append(
                {
                    "doc_id": doc_id,
                    "title": metadata.get("title") or doc_id,
                    "services": [s for s in (metadata.get("services") or []) if isinstance(s, str)],
                    "error_codes": [
                        c for c in (metadata.get("error_codes") or []) if isinstance(c, str)
                    ],
                    "score": float(getattr(hit, "fused_score", 0.0) or 0.0),
                }
            )

    grouped: dict[str, dict] = {}
    for item in candidates:
        doc_id = item["doc_id"]
        overlap_services = sorted(set(item["services"]) & services_seen)
        overlap_codes = sorted(set(item["error_codes"]) & codes_seen)
        overlap = len(overlap_services) + len(overlap_codes)
        if overlap <= 0:
            continue
        entry = grouped.get(doc_id)
        if entry is None or item["score"] > entry["score"]:
            grouped[doc_id] = {
                "doc_id": doc_id,
                "title": item["title"],
                "services": overlap_services,
                "error_codes": overlap_codes,
                "overlap": overlap,
                "score": item["score"],
            }

    related = sorted(
        grouped.values(),
        key=lambda row: (-row["overlap"], -row["score"], row["doc_id"]),
    )[:5]
    for row in related:
        row.pop("score", None)
    return {"conversation_id": conversation_id, "related": related}


@router.get("/{conversation_id}/memory")
def get_memory(
    conversation_id: str,
    request: Request,
    principal: Principal = _READ_AUTH,
):
    services = _with_storage(request)
    record = _record_or_404(services, conversation_id, principal.tenant_id)
    memory = record.memory
    return {
        "conversation_id": conversation_id,
        "entity": memory.entity.to_dict(),
        "summary": {
            "text": memory.summary.text,
            "compression_count": memory.summary.compression_count,
            "turns_since_compression": memory.summary.turns_since_compression,
        },
        "working": [
            {
                "user": turn.user,
                "assistant": turn.assistant,
                "timestamp": turn.timestamp,
            }
            for turn in memory.working.recent()
        ],
        "last_budget": record.last_budget,
    }


@router.get("/{conversation_id}/cost")
def get_cost(
    conversation_id: str,
    request: Request,
    principal: Principal = _READ_AUTH,
):
    """Per-node LLM cost for the conversation, derived from its stored traces."""
    services = _with_storage(request)
    _record_or_404(services, conversation_id, principal.tenant_id)
    turns = services.conversations.get_turns(
        conversation_id, tenant_id=principal.tenant_id
    )
    report = conversation_cost([turn.trace for turn in turns], services.config.cost)
    return {"conversation_id": conversation_id, **report}


@router.get("/{conversation_id}/budget")
def get_budget(
    conversation_id: str,
    request: Request,
    principal: Principal = _READ_AUTH,
):
    services = _with_storage(request)
    record = _record_or_404(services, conversation_id, principal.tenant_id)
    return record.last_budget or {}


def _guard_region(services, tenant_id: str) -> None:
    """Reject a home-region read that reached the wrong region (HTTP 421)."""
    if not services.settings.region_write_pinning:
        return
    try:
        services.tenant_region_resolver().assert_write_region(tenant_id)
    except WrongRegion as exc:
        raise HTTPException(
            status_code=421,
            detail=f"tenant {tenant_id} is homed in region {exc.home_region}",
            headers={"X-Blackbox-Home-Region": exc.home_region},
        ) from exc


def _with_storage(request: Request):
    services = get_services(request)
    try:
        services.ensure_storage()
    except PersistenceUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return services


def _record_or_404(services, conversation_id: str, tenant_id: str):
    _guard_region(services, tenant_id)
    record = services.conversations.get(conversation_id, tenant_id=tenant_id)
    if record is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    return record
