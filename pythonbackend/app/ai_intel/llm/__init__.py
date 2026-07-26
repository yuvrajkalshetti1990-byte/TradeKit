"""Bounded-authority LLM review layer — populated PR-8.

The LLM may only lower confidence, veto to NO_TRADE, or re-rank the rules
engine's candidates (§2.2). It never decides direction, strategy, or strikes,
and it is never a data source — every claim must trace to a pack input.
"""
from __future__ import annotations
