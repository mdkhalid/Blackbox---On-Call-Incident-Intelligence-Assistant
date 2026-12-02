"""Deterministic temporal intent and occurrence evidence.

Two jobs, both deliberately rule-based rather than model-driven:

* Resolve a natural-language window ("this quarter", "last month", "past 90 days")
  into inclusive ISO dates so retrieval can filter on the chunk's ``date_ord``.
* Count distinct matching incidents in the retrieved evidence and emit one derived
  evidence chunk. The derived chunk is what makes a sentence like "this is the third
  time this quarter" verifiable by the existing ground check: without it the count is
  a number the model made up, and the sentence would (correctly) be stripped.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

from blackbox.aliases import canonical_service, expand_service_aliases

_MONTHS = {
    name: index
    for index, name in enumerate(
        (
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ),
        start=1,
    )
}

_ERROR_CODE_RE = re.compile(r"\bERR_[A-Z_]+\b")
_SERVICE_TOKEN_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)*\b")
_NUMBER_WORDS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
}


@dataclass(frozen=True, slots=True)
class TimeWindow:
    start: dt.date
    end: dt.date
    label: str

    def contains(self, value: str | None) -> bool:
        parsed = _parse_date(value)
        return parsed is not None and self.start <= parsed <= self.end

    @property
    def date_from(self) -> str:
        return self.start.isoformat()

    @property
    def date_to(self) -> str:
        return self.end.isoformat()


def _parse_date(value: str | None) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _quarter_bounds(today: dt.date, offset: int = 0) -> TimeWindow:
    index = (today.year * 4) + ((today.month - 1) // 3) + offset
    year, quarter = divmod(index, 4)
    start_month = quarter * 3 + 1
    start = dt.date(year, start_month, 1)
    if start_month == 10:
        end = dt.date(year, 12, 31)
    else:
        end = dt.date(year, start_month + 3, 1) - dt.timedelta(days=1)
    if offset == 0:
        label = "this quarter"
    elif offset == -1:
        label = "last quarter"
    else:
        label = f"{start.year} Q{quarter + 1}"
    return TimeWindow(start, end, label)


def _month_bounds(today: dt.date, offset: int = 0) -> TimeWindow:
    index = (today.year * 12) + (today.month - 1) + offset
    year, month = divmod(index, 12)
    month += 1
    start = dt.date(year, month, 1)
    if month == 12:
        end = dt.date(year, 12, 31)
    else:
        end = dt.date(year, month + 1, 1) - dt.timedelta(days=1)
    label = "this month" if offset == 0 else "last month" if offset == -1 else f"{year}-{month:02d}"
    return TimeWindow(start, end, label)


def _year_bounds(today: dt.date, offset: int = 0) -> TimeWindow:
    year = today.year + offset
    label = "this year" if offset == 0 else "last year" if offset == -1 else str(year)
    return TimeWindow(dt.date(year, 1, 1), dt.date(year, 12, 31), label)


def _rolling(today: dt.date, days: int, label: str) -> TimeWindow:
    start = today - dt.timedelta(days=max(days, 1) - 1)
    return TimeWindow(start, today, label)


def parse_window(query: str, *, today: dt.date | None = None) -> TimeWindow | None:
    """Return the first recognised time window in ``query``.

    Recognised forms are intentionally conservative; an unrecognised phrase means
    retrieval stays date-agnostic rather than guessing a range.
    """
    text = (query or "").lower()
    if not text:
        return None
    now = today or dt.date.today()

    if re.search(r"\bthis\s+quarter\b", text):
        return _quarter_bounds(now)
    if re.search(r"\b(?:last|previous)\s+quarter\b", text):
        return _quarter_bounds(now, -1)
    if re.search(r"\bthis\s+month\b", text):
        return _month_bounds(now)
    if re.search(r"\b(?:last|previous)\s+month\b", text):
        return _month_bounds(now, -1)
    if re.search(r"\bthis\s+year\b", text):
        return _year_bounds(now)
    if re.search(r"\b(?:last|previous)\s+year\b", text):
        return _year_bounds(now, -1)

    rolling = re.search(
        r"\b(?:past|last|in\s+the\s+last|over\s+the\s+last)\s+"
        r"(?P<count>\d{1,4}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+"
        r"(?P<unit>day|week|month|year)s?\b",
        text,
    )
    if rolling:
        raw = rolling.group("count")
        count = int(raw) if raw.isdigit() else _NUMBER_WORDS.get(raw, 1)
        unit = rolling.group("unit")
        days = {
            "day": 1,
            "week": 7,
            "month": 30,
            "year": 365,
        }[unit] * max(count, 1)
        label = f"past {count} {unit}{'' if count == 1 else 's'}"
        return _rolling(now, days, label)

    # Explicit "since 2026-01-01" / "after 2026-01-01" / "before 2026-02-01".
    since = re.search(r"\b(?:since|after)\s+(\d{4}-\d{2}-\d{2})\b", text)
    before = re.search(r"\bbefore\s+(\d{4}-\d{2}-\d{2})\b", text)
    if since:
        start = _parse_date(since.group(1))
        if start:
            return TimeWindow(start, now, f"since {start.isoformat()}")
    if before:
        end = _parse_date(before.group(1))
        if end:
            return TimeWindow(now - dt.timedelta(days=3650), end, f"before {end.isoformat()}")
    return None


def ordinal(value: int) -> str:
    if 10 <= value % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(value % 10, "th")
    return f"{value}{suffix}"


def _query_entities(query: str) -> tuple[set[str], set[str]]:
    expanded = expand_service_aliases(query or "")
    services: set[str] = set()
    for token in _SERVICE_TOKEN_RE.findall(expanded):
        canonical = canonical_service(token)
        if canonical and canonical.lower() != token.lower() and "-" in (canonical or ""):
            services.add(canonical)
    if not services:
        # The query may already use the canonical spelling.
        for token in _SERVICE_TOKEN_RE.findall(expanded):
            if token.lower().endswith(
                ("-service", "-gateway", "-api", "-db", "-cache", "-worker", "-svc")
            ):
                services.add(canonical_service(token) or token)
    codes = set(_ERROR_CODE_RE.findall(query or ""))
    return services, codes


def matching_incidents(
    query: str,
    chunks: list[dict],
    *,
    window: TimeWindow,
    max_occurrences: int = 20,
) -> list[dict]:
    """Distinct documents inside ``window`` matching the query's entities.

    A chunk without a date is treated as outside the window: an undated document
    cannot support a statement about what happened in a named period.
    """
    services, codes = _query_entities(query)
    seen: set[str] = set()
    incidents: list[dict] = []
    for chunk in chunks:
        metadata = chunk.get("metadata") or {}
        doc_id = str(chunk.get("doc_id") or metadata.get("doc_id") or "")
        if not doc_id or doc_id in seen:
            continue
        if not window.contains(metadata.get("date")):
            continue
        doc_services = {
            canonical_service(str(value)) or str(value)
            for value in (_as_list(metadata.get("services")))
        }
        doc_codes = set(_as_list(metadata.get("error_codes")))
        if services and not (services & doc_services):
            continue
        if codes and not (codes & doc_codes):
            continue
        seen.add(doc_id)
        incidents.append(
            {
                "doc_id": doc_id,
                "title": metadata.get("title") or doc_id,
                "date": metadata.get("date"),
                "services": sorted(doc_services),
                "error_codes": sorted(doc_codes),
            }
        )
        if len(incidents) >= max_occurrences:
            break
    return incidents


def occurrence_evidence(
    query: str,
    chunks: list[dict],
    *,
    window: TimeWindow,
    max_occurrences: int = 20,
) -> dict | None:
    """Build the derived evidence chunk for a temporal query, if anything matched."""
    incidents = matching_incidents(
        query, chunks, window=window, max_occurrences=max_occurrences
    )
    if not incidents:
        return None
    count = len(incidents)
    services, codes = _query_entities(query)
    subject_parts: list[str] = []
    if services:
        subject_parts.append(", ".join(sorted(services)))
    if codes:
        subject_parts.append(", ".join(sorted(codes)))
    subject = " / ".join(subject_parts) or "any document"
    dates = ", ".join(
        f"{item['date']} ({item['doc_id']})" for item in incidents[:5]
    )
    more = "" if count <= 5 else f" and {count - 5} more"
    text = (
        f"This is the {ordinal(count)} documented incident matching {subject} in "
        f"{window.label} ({window.date_from} to {window.date_to}). "
        f"The matching incident dates are {dates}{more}."
    )
    return {
        "chunk_id": f"temporal::occurrences::{window.date_from}::{window.date_to}",
        "doc_id": "temporal:occurrences",
        "section": "Occurrence count",
        "doc_type": "derived",
        "text": text,
        "metadata": {
            "title": f"Occurrence count for {window.label}",
            "date": window.date_to,
            "services": sorted(services),
            "error_codes": sorted(codes),
            "occurrences": count,
            "window": {"from": window.date_from, "to": window.date_to, "label": window.label},
        },
        "fused_rank": 1,
        "score": 1.0,
    }


def _as_list(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value]
