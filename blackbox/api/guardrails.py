"""Input guardrail facade.

The heuristics live in :mod:`blackbox.injection` so the graph can check untrusted
retrieved evidence without importing the API layer. This module keeps the original
import path working for callers and tests.
"""
from __future__ import annotations

from blackbox.injection import detect_injection

__all__ = ["detect_injection"]
