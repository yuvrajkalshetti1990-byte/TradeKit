"""
Tests for parity/parity_classify.py + divergence_registry.yaml (Phase 1 gap-fill).

Pure post-processing tests — no engine, no network, no DB.
"""

import os
import sys

import pytest

_BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

from parity.parity_classify import (
    DEFAULT_REGISTRY,
    classify_rows,
    load_registry,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _row(field, status="FAIL", bar=10, ts="2026-06-10 10:30:00", **kw):
    base = {
        "bar_index": bar, "timestamp": ts, "field": field,
        "pine_value": 1.0, "py_value": 2.0, "delta": 1.0, "status": status,
    }
    base.update(kw)
    return base


def _registry(entries):
    return {"schema_version": 1, "entries": entries}


WL_SUPERTREND = {
    "id": "DIV-001", "classification": "WHITELISTED",
    "approved_by": "Yuvi", "approved_on": "2026-06-10",
    "match": {"fields": ["supertrend_value", "supertrend_direction"]},
}


# ---------------------------------------------------------------------------
# Registry file — schema and approved seed content
# ---------------------------------------------------------------------------

class TestRegistryFile:
    def test_loads_and_validates(self):
        reg = load_registry(DEFAULT_REGISTRY)
        assert reg["schema_version"] == 1
        assert len(reg["entries"]) >= 10

    def test_ids_unique(self):
        reg = load_registry(DEFAULT_REGISTRY)
        ids = [e["id"] for e in reg["entries"]]
        assert len(ids) == len(set(ids))

    def test_whitelisted_entries_have_approval(self):
        reg = load_registry(DEFAULT_REGISTRY)
        for e in reg["entries"]:
            if e["classification"] == "WHITELISTED":
                assert e.get("approved_by") and e.get("approved_on"), e["id"]

    def test_s2_cedo_is_unclassified_and_doc_only(self):
        # Yuvi sign-off (Phase 0, Q6): S2 ceDO must stay UNCLASSIFIED and
        # must never auto-absorb mismatches until semantics are proven.
        reg = load_registry(DEFAULT_REGISTRY)
        cedo = next(e for e in reg["entries"] if e["id"] == "DIV-002")
        assert cedo["classification"] == "UNCLASSIFIED"
        assert cedo.get("match") is None

    def test_supertrend_entry_matches_only_supertrend_fields(self):
        reg = load_registry(DEFAULT_REGISTRY)
        st = next(e for e in reg["entries"] if e["id"] == "DIV-001")
        assert set(st["match"]["fields"]) == {"supertrend_value", "supertrend_direction"}


class TestRegistryValidation:
    def test_duplicate_id_rejected(self, tmp_path):
        p = tmp_path / "r.yaml"
        p.write_text(
            "schema_version: 1\nentries:\n"
            "  - {id: X, classification: UNCLASSIFIED}\n"
            "  - {id: X, classification: UNCLASSIFIED}\n"
        )
        with pytest.raises(ValueError, match="duplicate"):
            load_registry(str(p))

    def test_whitelisted_without_approval_rejected(self, tmp_path):
        p = tmp_path / "r.yaml"
        p.write_text(
            "schema_version: 1\nentries:\n"
            "  - {id: X, classification: WHITELISTED, match: {fields: [rsi]}}\n"
        )
        with pytest.raises(ValueError, match="approved_by"):
            load_registry(str(p))

    def test_invalid_classification_rejected(self, tmp_path):
        p = tmp_path / "r.yaml"
        p.write_text(
            "schema_version: 1\nentries:\n"
            "  - {id: X, classification: MAYBE}\n"
        )
        with pytest.raises(ValueError, match="classification"):
            load_registry(str(p))


# ---------------------------------------------------------------------------
# Classification core
# ---------------------------------------------------------------------------

class TestClassification:
    def test_whitelisted_match(self):
        reg = _registry([WL_SUPERTREND])
        classified, totals = classify_rows([_row("supertrend_value")], reg, "tv")
        assert totals["WHITELISTED"] == 1
        assert totals["UNCLASSIFIED"] == 0
        assert classified[0]["classification"] == "WHITELISTED"
        assert classified[0]["registry_id"] == "DIV-001"

    def test_unmatched_field_is_unclassified(self):
        reg = _registry([WL_SUPERTREND])
        classified, totals = classify_rows([_row("rsi")], reg, "tv")
        assert totals["UNCLASSIFIED"] == 1
        assert classified[0]["registry_id"] is None

    def test_bug_entry_classifies_as_bug(self):
        reg = _registry([{
            "id": "BUG-001", "classification": "BUG",
            "match": {"fields": ["adx"]},
        }])
        _, totals = classify_rows([_row("adx")], reg, "tv")
        assert totals["BUG"] == 1

    def test_pass_and_nonmismatch_rows_not_classified(self):
        reg = _registry([WL_SUPERTREND])
        rows = [
            _row("rsi", status="PASS"),
            _row("rsi", status="WARMUP"),
            _row("rsi", status="NO_PINE"),
            _row("rsi", status="BOTH_NA"),
            _row("rsi", status="PINE_NA"),  # tv: Pine na, engine has value — not a mismatch
        ]
        classified, totals = classify_rows(rows, reg, "tv")
        assert classified == []
        assert totals["mismatches"] == 0
        assert totals["pass"] == 1
        assert totals["other"] == 4

    def test_tool_specific_mismatch_statuses(self):
        reg = _registry([])
        # PY_NA is a mismatch in tv mode; LIVE_NA in internal mode
        _, t_tv = classify_rows([_row("rsi", status="PY_NA")], reg, "tv")
        assert t_tv["mismatches"] == 1
        _, t_int = classify_rows(
            [_row("rsi", status="LIVE_NA", ref_value=1.0, live_value=None)],
            reg, "internal")
        assert t_int["mismatches"] == 1
        # and not vice versa
        _, t_x = classify_rows([_row("rsi", status="LIVE_NA")], reg, "tv")
        assert t_x["mismatches"] == 0

    def test_internal_rows_value_normalization(self):
        reg = _registry([])
        row = {"bar_index": 5, "timestamp": "t", "field": "rsi",
               "ref_value": 50.0, "live_value": 49.0, "delta": 1.0, "status": "FAIL"}
        classified, _ = classify_rows([row], reg, "internal")
        assert classified[0]["expected"] == 50.0
        assert classified[0]["actual"] == 49.0

    def test_first_matching_entry_wins(self):
        reg = _registry([
            {"id": "A", "classification": "BUG", "match": {"fields": ["rsi"]}},
            {"id": "B", "classification": "WHITELISTED",
             "approved_by": "Yuvi", "approved_on": "2026-06-10",
             "match": {"fields": ["rsi"]}},
        ])
        classified, _ = classify_rows([_row("rsi")], reg, "tv")
        assert classified[0]["registry_id"] == "A"
        assert classified[0]["classification"] == "BUG"

    def test_doc_only_entry_never_matches(self):
        reg = _registry([{
            "id": "DOC", "classification": "WHITELISTED",
            "approved_by": "Yuvi", "approved_on": "2026-06-10", "match": None,
        }])
        _, totals = classify_rows([_row("rsi")], reg, "tv")
        assert totals["UNCLASSIFIED"] == 1

    def test_tools_filter(self):
        reg = _registry([{
            "id": "TVONLY", "classification": "WHITELISTED",
            "approved_by": "Yuvi", "approved_on": "2026-06-10",
            "match": {"fields": ["volume"], "tools": ["tv"]},
        }])
        _, t_tv = classify_rows([_row("volume")], reg, "tv")
        assert t_tv["WHITELISTED"] == 1
        _, t_int = classify_rows(
            [_row("volume", ref_value=1, live_value=2)], reg, "internal")
        assert t_int["UNCLASSIFIED"] == 1

    def test_statuses_filter(self):
        reg = _registry([{
            "id": "FAILONLY", "classification": "WHITELISTED",
            "approved_by": "Yuvi", "approved_on": "2026-06-10",
            "match": {"fields": ["rsi"], "statuses": ["FAIL"]},
        }])
        _, totals = classify_rows(
            [_row("rsi", status="FAIL"), _row("rsi", status="PY_NA")], reg, "tv")
        assert totals["WHITELISTED"] == 1
        assert totals["UNCLASSIFIED"] == 1


# ---------------------------------------------------------------------------
# Condition gating (config-dependent entries)
# ---------------------------------------------------------------------------

class TestConditionGating:
    GATED = {
        "id": "GATED", "classification": "WHITELISTED",
        "approved_by": "Yuvi", "approved_on": "2026-06-10",
        "match": {
            "fields": ["ttype"],
            "conditions": [{"path": "logic.chopThreshold", "op": "ne", "value": 61.8}],
        },
    }

    def test_inactive_without_config(self):
        reg = _registry([self.GATED])
        _, totals = classify_rows([_row("ttype")], reg, "tv", config=None)
        assert totals["UNCLASSIFIED"] == 1

    def test_inactive_when_value_is_default(self):
        reg = _registry([self.GATED])
        cfg = {"logic": {"chopThreshold": 61.8}}
        _, totals = classify_rows([_row("ttype")], reg, "tv", config=cfg)
        assert totals["UNCLASSIFIED"] == 1

    def test_active_when_value_non_default(self):
        reg = _registry([self.GATED])
        cfg = {"logic": {"chopThreshold": 55.0}}
        _, totals = classify_rows([_row("ttype")], reg, "tv", config=cfg)
        assert totals["WHITELISTED"] == 1

    def test_truthy_condition(self):
        reg = _registry([{
            "id": "T", "classification": "WHITELISTED",
            "approved_by": "Yuvi", "approved_on": "2026-06-10",
            "match": {"fields": ["tmode"],
                      "conditions": [{"path": "short.ignoreLogic", "op": "truthy"}]},
        }])
        _, t_off = classify_rows([_row("tmode")], reg, "tv",
                                 config={"short": {"ignoreLogic": False}})
        assert t_off["UNCLASSIFIED"] == 1
        _, t_on = classify_rows([_row("tmode")], reg, "tv",
                                config={"short": {"ignoreLogic": True}})
        assert t_on["WHITELISTED"] == 1

    def test_missing_path_fails_ne_condition(self):
        # ne against a missing key must NOT activate (None is treated as no-evidence)
        reg = _registry([self.GATED])
        _, totals = classify_rows([_row("ttype")], reg, "tv", config={"logic": {}})
        assert totals["UNCLASSIFIED"] == 1


# ---------------------------------------------------------------------------
# Time-window matching
# ---------------------------------------------------------------------------

class TestTimeWindow:
    WINDOWED = {
        "id": "W", "classification": "WHITELISTED",
        "approved_by": "Yuvi", "approved_on": "2026-06-10",
        "match": {"fields": ["rsi"],
                  "time_window": {"start": "09:15:00", "end": "09:15:07"}},
    }

    def test_inside_window_matches(self):
        reg = _registry([self.WINDOWED])
        _, totals = classify_rows(
            [_row("rsi", ts="2026-06-10 09:15:03")], reg, "tv")
        assert totals["WHITELISTED"] == 1

    def test_outside_window_does_not_match(self):
        reg = _registry([self.WINDOWED])
        _, totals = classify_rows(
            [_row("rsi", ts="2026-06-10 10:15:03")], reg, "tv")
        assert totals["UNCLASSIFIED"] == 1


# ---------------------------------------------------------------------------
# Real registry end-to-end behavior on synthetic mismatches
# ---------------------------------------------------------------------------

class TestRealRegistry:
    def test_supertrend_fail_whitelisted(self):
        reg = load_registry(DEFAULT_REGISTRY)
        classified, totals = classify_rows(
            [_row("supertrend_value"), _row("supertrend_direction")], reg, "tv")
        assert totals["WHITELISTED"] == 2
        assert all(c["registry_id"] == "DIV-001" for c in classified)

    def test_volume_whitelisted_in_tv_mode_only(self):
        reg = load_registry(DEFAULT_REGISTRY)
        _, t_tv = classify_rows([_row("volume")], reg, "tv")
        assert t_tv["WHITELISTED"] == 1  # DIV-006
        _, t_int = classify_rows(
            [_row("volume", ref_value=1, live_value=2)], reg, "internal")
        assert t_int["UNCLASSIFIED"] == 1

    def test_signal_path_fields_never_silently_whitelisted(self):
        # RSI/ROC/EMA/DMI/ADX/CHOP/VWAP/VWMA and regime fields must come out
        # UNCLASSIFIED (no registry entry may absorb signal-path math errors).
        reg = load_registry(DEFAULT_REGISTRY)
        fields = ["rsi", "roc", "ema", "plus_di", "minus_di", "adx", "chop",
                  "vwap", "vwma", "tmode", "regime", "ind_reg", "lead"]
        _, totals = classify_rows([_row(f) for f in fields], reg, "tv")
        assert totals["WHITELISTED"] == 0
        assert totals["BUG"] == 0
        assert totals["UNCLASSIFIED"] == len(fields)

    def test_ttype_gated_entry_inactive_with_default_real_config(self):
        import json
        reg = load_registry(DEFAULT_REGISTRY)
        cfg_path = os.path.join(_BACKEND_ROOT, "data", "strategy_config_nifty.json")
        with open(cfg_path) as f:
            cfg = json.load(f)
        _, totals = classify_rows([_row("ttype")], reg, "tv", config=cfg)
        # real config has chopThreshold == 61.8 → DIV-009 must stay dormant
        if cfg["logic"]["chopThreshold"] == 61.8:
            assert totals["UNCLASSIFIED"] == 1
        else:
            assert totals["WHITELISTED"] == 1
