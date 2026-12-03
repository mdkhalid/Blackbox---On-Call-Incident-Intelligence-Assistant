"""Structured logging setup (structlog) with request-id contextvar support."""
from __future__ import annotations

import logging
import sys
from typing import Any

import structlog

from blackbox.config.settings import Settings

_REDACT_KEYS = {
    "authorization",
    "authorization_header",
    "api_key",
    "apikey",
    "x_api_key",
    "password",
    "passphrase",
    "secret",
    "client_secret",
    "private_key",
    "credentials",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "session_token",
    "aws_access_key_id",
    "aws_secret_access_key",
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


def safe_log_value(value: Any, *, key: str | None = None) -> Any:
    """Key-aware value for log fields assembled outside structlog.

    High-risk fields can be passed through this helper before they reach a log call,
    whether that call uses structlog or a third-party stdlib logger.
    """
    return _redact_value(value, key=key)


def redact_log_record(record: logging.LogRecord) -> bool:
    """Filter for stdlib records emitted by libraries outside structlog."""
    try:
        message = record.getMessage()
    except Exception:  # noqa: BLE001 - a malformed third-party record must not crash
        message = str(record.msg)
    try:
        from blackbox.graph.output_guard import scrub_secrets
        from blackbox.pii import redact_pii

        record.msg = scrub_secrets(redact_pii(message))
    except Exception:  # noqa: BLE001 - never break logging for a redaction miss
        record.msg = "[redaction failed]"
    record.args = ()
    return True


class _StdlibRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return redact_log_record(record)


def setup_logging(settings: Settings) -> None:
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    logging.basicConfig(level=level, stream=sys.stdout, format="%(message)s")
    if settings.pii_redaction_enabled:
        root = logging.getLogger()
        if not any(isinstance(f, _StdlibRedactionFilter) for f in root.filters):
            root.addFilter(_StdlibRedactionFilter())
        for handler in root.handlers:
            if not any(isinstance(f, _StdlibRedactionFilter) for f in handler.filters):
                handler.addFilter(_StdlibRedactionFilter())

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
