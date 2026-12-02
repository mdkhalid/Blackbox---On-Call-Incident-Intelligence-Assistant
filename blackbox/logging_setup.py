"""Structured logging setup (structlog) with request-id contextvar support."""
from __future__ import annotations

import logging
import sys
from typing import Any

import structlog

from blackbox.config.settings import Settings

_REDACT_KEYS = {
    "authorization",
    "api_key",
    "apikey",
    "password",
    "secret",
    "token",
    "cookie",
    "set-cookie",
}


def _redact_value(value: Any, *, key: str | None = None) -> Any:
    if key and key.lower().replace("-", "_") in _REDACT_KEYS:
        return "[redacted]"
    if isinstance(value, str):
        from blackbox.graph.output_guard import scrub_secrets
        from blackbox.pii import redact_pii

        redacted = redact_pii(value)
        return scrub_secrets(redacted)
    if isinstance(value, dict):
        return {str(k): _redact_value(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    return value


def _redaction_processor(_: Any, __: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    return {str(k): _redact_value(v, key=str(k)) for k, v in event_dict.items()}


def setup_logging(settings: Settings) -> None:
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    logging.basicConfig(level=level, stream=sys.stdout, format="%(message)s")

    processors: list = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
    ]
    if settings.pii_redaction_enabled:
        processors.append(_redaction_processor)
    if settings.env == "prod":
        processors.append(structlog.processors.JSONRenderer())
    else:
        processors.append(structlog.dev.ConsoleRenderer(colors=False))

    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str | None = None):
    """Structured logger factory; safe to call before `setup_logging`."""
    return structlog.get_logger(name) if name else structlog.get_logger()
