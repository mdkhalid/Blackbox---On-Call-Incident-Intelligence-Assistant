"""Service aliases: one canonical spelling across ingestion, routing and filters."""
from __future__ import annotations

from blackbox.aliases import (
    ServiceAliasMap,
    build_service_alias_map,
    canonical_service,
    canonical_services,
    expand_service_aliases,
)
from blackbox.graph.router import find_service
from blackbox.ingestion.chunkers.base import make_metadata
from blackbox.ingestion.entity_extraction.extractor import extract_entities
from blackbox.ingestion.models import Document
from blackbox.memory.updates import _services
from blackbox.retrieval.filters import MetadataFilter, parse_filter


class _Store:
    def __init__(self, services):
        self._services = services

    def get_services(self):
        return self._services


def test_alias_map_collapses_spellings():
    aliases = build_service_alias_map()
    for spelling in ("CheckoutAPI", "checkout-svc", "checkout_api", "checkout-service"):
        assert aliases.resolve(spelling) == "checkout-service"


def test_duplicate_alias_keeps_first_canonical():
    aliases = ServiceAliasMap({"one-service": ("shared",)})
    aliases.add_group("two-service", ("shared", "two-svc"))
    assert aliases.resolve("shared") == "one-service"
    assert aliases.resolve("two-svc") == "two-service"


def test_resolve_many_deduplicates():
    assert canonical_services(["checkout-svc", "CheckoutAPI", "checkout-service"]) == [
        "checkout-service"
    ]


def test_expand_rewrites_whole_tokens_only():
    text = "CheckoutAPI and checkout-svc hit checkout-service, not checkoutservice."
    expanded = expand_service_aliases(text)
    assert "checkout-service and checkout-service" in expanded
    # A longer token containing the alias must not be rewritten.
    assert "checkoutservice" in expanded


def test_expand_does_not_rewrite_a_canonical_name_again():
    assert expand_service_aliases("checkout-service") == "checkout-service"
    assert _services("checkout-service was involved") == ["checkout-service"]


def test_unknown_service_is_returned_trimmed():
    assert canonical_service("  billing-service ") == "billing-service"


def test_router_matches_aliases():
    store = _Store(["checkout-service"])
    assert find_service("Why did CheckoutAPI fail?", store) == "checkout-service"
    assert find_service("checkout-svc p99 is high", store) == "checkout-service"


def test_filters_canonicalise_services():
    parsed = parse_filter({"service": "checkout-svc"})
    assert parsed.to_chroma_where() == {"services": {"$contains": "checkout-service"}}
    assert MetadataFilter(services=["CheckoutAPI"]).normalized().services == [
        "checkout-service"
    ]
    assert MetadataFilter(services=["checkout-service"]).matches(
        {"services": ["checkout-service"]}
    )


def test_ingestion_metadata_and_entities_use_canonical_names():
    doc = Document(
        doc_id="doc-1",
        doc_type="postmortem",
        title="Checkout outage",
        metadata={"services": ["CheckoutAPI"], "date": "2026-01-02"},
        sections={"Summary": "CheckoutAPI depends on order-svc. ERR_TIMEOUT in checkout-svc."},
        raw="CheckoutAPI depends on order-svc. ERR_TIMEOUT in checkout-svc.",
    )
    md = make_metadata(doc, "Summary")
    assert md["services"] == ["checkout-service"]
    entities = extract_entities(
        doc.raw, known_services=["CheckoutAPI", "order-svc"]
    )
    assert entities.services == ["checkout-service", "order-service"]
    assert ("checkout-service", "order-service") in entities.dependencies


def test_memory_service_update_uses_canonical_names():
    assert _services("CheckoutAPI and checkout-svc are involved") == ["checkout-service"]
