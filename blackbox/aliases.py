"""Canonical service names and alias resolution.

Service names are written in several ways across a corpus: ``checkout-service`` in a
postmortem front-matter block, ``checkout-svc`` in a chat message and ``CheckoutAPI`` in
an architecture note. Retrieval, routing and the entity graph must agree on one spelling
or they silently describe different services.

The registry is configuration-driven (:class:`ServiceAliasMap`) with a built-in default
set for the seeded corpus. Resolution is keyed on the alphanumeric characters only, so
hyphenation, underscores and camel case collapse to the same key. Query expansion rewrites
the spellings it sees to the canonical name before retrieval; ingestion canonicalises the
metadata it stores, so both sides meet in the middle.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

# Canonical name -> other spellings seen in documents, chats and architecture notes.
# Keep this small and domain-specific: an over-broad alias is worse than a missed one.
DEFAULT_SERVICE_ALIASES: dict[str, tuple[str, ...]] = {
    "auth-service": ("auth-svc", "authapi", "auth-api", "auth"),
    "checkout-service": ("checkout-svc", "checkoutapi", "checkout-api", "checkout"),
    "inventory-service": ("inventory-svc", "inventoryapi", "inventory-api", "inventory"),
    "notification-service": (
        "notification-svc",
        "notifications",
        "notificationapi",
        "notification-api",
    ),
    "order-service": ("order-svc", "orderapi", "order-api", "orders"),
    "search-service": ("search-svc", "searchapi", "search-api", "search"),
    "user-service": ("user-svc", "userapi", "user-api", "users"),
}

_ALNUM = re.compile(r"[^a-z0-9]+")


def alias_key(value: str) -> str:
    """Return the spelling-insensitive key used for alias lookup."""
    return _ALNUM.sub("", (value or "").lower())


class ServiceAliasMap:
    """A canonical-name registry with both lookup and query expansion."""

    def __init__(self, groups: Mapping[str, Iterable[str]] | None = None) -> None:
        self._canonical: dict[str, str] = {}
        self._groups: dict[str, list[str]] = {}
        for canonical, aliases in (groups or {}).items():
            self.add_group(canonical, aliases)

    @property
    def groups(self) -> dict[str, list[str]]:
        return {canonical: list(aliases) for canonical, aliases in self._groups.items()}

    def add_group(self, canonical: str, aliases: Iterable[str] = ()) -> None:
        canonical = (canonical or "").strip()
        if not canonical:
            return
        spellings = [canonical, *aliases]
        canonical = self._canonical.setdefault(alias_key(canonical), canonical)
        group = self._groups.setdefault(canonical, [])
        for alias in spellings:
            alias = (alias or "").strip()
            if not alias:
                continue
            key = alias_key(alias)
            if not key:
                continue
            # The first group to claim a key wins, so a later duplicate cannot
            # silently move an existing service under a different canonical name.
            self._canonical.setdefault(key, canonical)
            if alias.lower() != canonical.lower() and alias not in group:
                group.append(alias)

    def resolve(self, name: str | None) -> str | None:
        """Return the canonical spelling for ``name``, or the trimmed input."""
        if name is None:
            return None
        cleaned = name.strip()
        if not cleaned:
            return cleaned
        return self._canonical.get(alias_key(cleaned), cleaned)

    def resolve_many(self, names: Iterable[str] | None) -> list[str]:
        """Canonicalise a list, preserving order and dropping duplicates."""
        found: list[str] = []
        seen: set[str] = set()
        for name in names or []:
            if not isinstance(name, str):
                continue
            canonical = self.resolve(name)
            if not canonical:
                continue
            key = canonical.lower()
            if key not in seen:
                seen.add(key)
                found.append(canonical)
        return found

    def expand(self, text: str) -> str:
        """Rewrite known aliases in free text to their canonical spelling.

        Matching is bounded by the full token alphabet (alphanumerics, hyphens and
        underscores), so ``checkout`` inside ``checkout-service`` is not rewritten a
        second time into ``checkout-service-service``.
        """
        if not text or not self._groups:
            return text
        aliases = sorted(
            (
                (alias, canonical)
                for canonical, spellings in self._groups.items()
                for alias in spellings
            ),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        if not aliases:
            return text
        pattern = re.compile(
            "|".join(
                rf"(?<![A-Za-z0-9_-]){re.escape(alias)}(?![A-Za-z0-9_-])"
                for alias, _canonical in aliases
            ),
            re.IGNORECASE,
        )
        lookup = {alias_key(alias): canonical for alias, canonical in aliases}

        def _replace(match: re.Match[str]) -> str:
            return lookup.get(alias_key(match.group(0)), match.group(0))

        return pattern.sub(_replace, text)


def build_service_alias_map(
    groups: Mapping[str, Iterable[str]] | None = None,
) -> ServiceAliasMap:
    """Build a map from the built-in defaults plus configured groups.

    Configured aliases extend the defaults rather than replacing them: a deployment may
    add its own services, but the shipped corpus keeps working with an empty config.
    """
    merged: dict[str, list[str]] = {
        canonical: list(aliases) for canonical, aliases in DEFAULT_SERVICE_ALIASES.items()
    }
    for canonical, aliases in (groups or {}).items():
        bucket = merged.setdefault(canonical, [])
        for alias in aliases or []:
            if alias not in bucket:
                bucket.append(alias)
    return ServiceAliasMap(merged)


_default_aliases = build_service_alias_map()


def configure_service_aliases(groups: Mapping[str, Iterable[str]] | None = None) -> None:
    """Replace the process-wide alias map (built-ins plus ``groups``)."""
    global _default_aliases
    _default_aliases = build_service_alias_map(groups)


def canonical_service(name: str | None, aliases: ServiceAliasMap | None = None) -> str | None:
    return (aliases or _default_aliases).resolve(name)


def canonical_services(
    names: Iterable[str] | None, aliases: ServiceAliasMap | None = None
) -> list[str]:
    return (aliases or _default_aliases).resolve_many(names)


def expand_service_aliases(text: str, aliases: ServiceAliasMap | None = None) -> str:
    return (aliases or _default_aliases).expand(text)
