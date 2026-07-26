"""Deterministic decision engines (direction/strategy/strikes) — populated PR-7.

These modules own EVERY decision (§2.2): direction call, strategy posture,
candidate strikes, entry window, invalidation levels. Their output alone is a
complete, publishable recommendation with no LLM involved.
"""
from __future__ import annotations
