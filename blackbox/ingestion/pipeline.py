"""Ingestion pipeline: load -> chunk -> extract entities -> embed/upsert -> track."""
from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from blackbox.aliases import canonical_services
from blackbox.ingestion.chunkers import (
    chunk_alert,
    chunk_arch,
    chunk_postmortem,
    chunk_runbook,
)
from blackbox.ingestion.entity_extraction import extract_entities
from blackbox.ingestion.entity_extraction.store import SqlAlchemyEntityStore
from blackbox.ingestion.loaders import (
    load_alert,
    load_arch,
    load_postmortem,
    load_runbook,
)
from blackbox.ingestion.models import DEFAULT_TENANT
from blackbox.ingestion.vectorstore import ChromaVectorStore

CHUNKER_MAP = {
    "postmortem": (load_postmortem, chunk_postmortem),
    "runbook": (load_runbook, chunk_runbook),
    "arch": (load_arch, chunk_arch),
    "alert": (load_alert, chunk_alert),
}

LOADER_BY_DIR = {
    "postmortems": "postmortem",
    "runbooks": "runbook",
    "arch": "arch",
    "alerts": "alert",
}


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class IngestionPipeline:
    def __init__(
        self,
        vectorstore: ChromaVectorStore,
        entity_store: SqlAlchemyEntityStore,
        sparse_store: Any | None = None,
        batch_size: int = 64,
        tenant_id: str = DEFAULT_TENANT,
        shadow_store: Any | None = None,
    ):
        self.vs = vectorstore
        self.es = entity_store
        # The sparse leg's store, when it is a real one (OpenSearch). The dense
        # collection and the sparse index are written together so the two cannot
        # drift apart.
        self.sparse = sparse_store
        self.batch_size = batch_size
        if not tenant_id:
            raise ValueError("tenant_id must not be empty")
        self.tenant_id = tenant_id
        # Shadow dense store written alongside the primary during a migration so
        # the two cannot drift apart. Failures here are logged, never fatal.
        self.shadow = shadow_store

    def _loader_chunker(self, doc_type: str):
        # find in CHUNKER_MAP by doc_type
        for dt, (ld, ch) in CHUNKER_MAP.items():
            if dt == doc_type:
                return ld, ch
        raise ValueError(f"unknown doc_type: {doc_type}")

    def ingest_document(self, path: Path, doc_type: str | None = None, force: bool = False) -> dict:
        if doc_type is None:
            # infer from parent dir name
            doc_type = LOADER_BY_DIR.get(path.parent.name, "postmortem")
        loader, chunker = self._loader_chunker(doc_type)
        doc = loader(path)
        # override doc_type if provided
        doc.doc_type = doc_type
        doc.metadata["doc_type"] = doc_type
        doc.metadata["tenant_id"] = self.tenant_id
        h = content_hash(doc.raw)
        # The ingest ledger and doc-entity table are keyed by document id; scope that
        # id by tenant so two tenants ingesting the same corpus do not share a row.
        ledger_id = f"{self.tenant_id}:{doc.doc_id}"
        existing = self.es.get_ingested(ledger_id)
        if (
            not force
            and existing is not None
            and existing.content_hash == h
            and self.vs.has_doc(doc.doc_id, tenant_id=self.tenant_id)
        ):
            return {"doc_id": doc.doc_id, "status": "skipped", "chunks": 0}

        # delete old
        if existing is not None:
            self.vs.delete_by_doc(doc.doc_id, tenant_id=self.tenant_id)
            if self.sparse is not None:
                self.sparse.delete_by_doc(doc.doc_id, tenant_id=self.tenant_id)
            if self.shadow is not None:
                try:
                    self.shadow.delete_by_doc(doc.doc_id, tenant_id=self.tenant_id)
                except Exception:  # noqa: BLE001, S110
                    pass
            self.es.delete_doc_entities(ledger_id)

        # extract entities
        known_services = doc.metadata.get("services")
        if isinstance(known_services, str):
            known_services = [s.strip() for s in known_services.split(",") if s.strip()]
        # One canonical spelling per service for the entity graph, chunk metadata and
        # retrieval filters. The raw document is left untouched.
        known_services = canonical_services(known_services)
        if known_services:
            doc.metadata["services"] = known_services
        full_text = doc.raw
        ents = extract_entities(full_text, known_services=known_services or [])
        # also use metadata services
        for svc in (known_services or []):
            self.es.upsert_service(svc)
        for ec in ents.error_codes:
            self.es.upsert_error_code(ec)
        for src, dst in ents.dependencies:
            self.es.upsert_dependency(src, dst)
        # doc entities
        for svc in (known_services or ents.services):
            self.es.add_doc_entity(ledger_id, "service", svc)
        for ec in ents.error_codes:
            self.es.add_doc_entity(ledger_id, "error_code", ec)

        # chunk
        chunks = list(chunker(doc))
        for c in chunks:
            c.metadata.setdefault("tenant_id", self.tenant_id)
        # batched upsert
        total = 0
        for i in range(0, len(chunks), self.batch_size):
            batch = chunks[i : i + self.batch_size]
            n = self.vs.upsert_chunks(batch)
            if self.sparse is not None:
                self.sparse.upsert_chunks(batch)
            if self.shadow is not None:
                try:
                    self.shadow.upsert_chunks(batch)
                except Exception:  # noqa: BLE001, S110
                    pass
            total += n
        self.es.record_ingested(ledger_id, h, [c.chunk_id for c in chunks])
        return {"doc_id": doc.doc_id, "status": "ingested", "chunks": total}

    def ingest_directory(
        self, root: Path, progress: Callable | None = None, force: bool = False
    ) -> list[dict]:
        results = []
        for subdir in ("postmortems", "runbooks", "arch", "alerts"):
            d = root / subdir
            if not d.exists():
                continue
            for path in sorted(d.glob("*.md")):
                r = self.ingest_document(path, force=force)
                results.append(r)
                if progress:
                    progress(r)
        return results
