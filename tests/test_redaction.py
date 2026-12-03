"""Redaction coverage: more secret shapes and stdlib log records."""
from __future__ import annotations

import logging

from blackbox.logging_setup import (
    _redaction_processor,
    redact_log_record,
    safe_log_value,
)
from blackbox.pii import redact_pii, summarize_query


def test_redact_pii_covers_tokens_keys_and_connection_urls():
    cases = [
        "token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signaturevalue123",
        "key=AKIAIOSFODNN7EXAMPLE",
        "key=AIzaSyD-abcdefghijklmnopqrstuvwxyz12345",
        "postgres://oncall:s3cr3t@db.internal:5432/blackbox",
        "-----BEGIN PRIVATE KEY-----\nsecret\n-----END PRIVATE KEY-----",
    ]
    for text in cases:
        redacted = redact_pii(text)
        assert "s3cr3t" not in redacted
        assert "AKIAIOSFODNN7EXAMPLE" not in redacted
        assert "AIzaSyD" not in redacted
        assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
        assert "BEGIN PRIVATE KEY" not in redacted


def test_redaction_processor_handles_nested_secret_keys():
    event = _redaction_processor(
        None,
        "info",
        {
            "event": "test",
            "note": "checkout-service recovered",
            "credentials": {"access_token": "abc123", "note": "safe"},
            "creds": {"access_token": "abc123", "note": "safe"},
            "rows": [{"client_secret": "xyz789", "ok": True}],
            "aws_secret_access_key": "verysecret",
        },
    )
    # A field named "credentials" is redacted wholesale; other containers keep their
    # shape so a single secret key does not erase the rest of the diagnostic context.
    assert event["credentials"] == "[redacted]"
    assert event["creds"]["access_token"] == "[redacted]"
    assert event["creds"]["note"] == "safe"
    assert event["rows"][0]["client_secret"] == "[redacted]"
    assert event["aws_secret_access_key"] == "[redacted]"
    assert event["note"] == "checkout-service recovered"


def test_safe_log_value_is_key_aware():
    assert safe_log_value("secret-value", key="refresh_token") == "[redacted]"
    assert safe_log_value({"password": "x", "service": "checkout-service"}) == {
        "password": "[redacted]",
        "service": "checkout-service",
    }


def test_stdlib_log_records_are_redacted():
    record = logging.LogRecord(
        "third-party",
        logging.WARNING,
        "lib.py",
        10,
        "calling %s with password=%s",
        ("sk-abcdefghijklmnopqrst", "hunter2"),
        None,
    )
    assert redact_log_record(record) is True
    message = record.getMessage()
    assert "sk-abcdefghijklmnopqrst" not in message
    assert "hunter2" not in message


def test_redact_query_mode_uses_the_same_patterns():
    query = "why did AKIAIOSFODNN7EXAMPLE fail in checkout-service"
    redacted = summarize_query(query, "redact")
    assert "AKIAIOSFODNN7EXAMPLE" not in redacted
    assert "checkout-service" in redacted
