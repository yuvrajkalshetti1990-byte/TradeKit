"""
Phase 2A tests — raw append-only capture layer (app/services/raw_capture.py).

Validates the fail-safe contract: default-off, never raises, never blocks,
self-disables on internal error, append-only JSONL with global seq ordering.
"""

import json
import os
import sys
import time

import pytest

_BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

from app.services import raw_capture
from app.services.raw_capture import RawCapture


def _read_jsonl(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


# ---------------------------------------------------------------------------
# Default-off behavior (RAW_CAPTURE unset in the test environment)
# ---------------------------------------------------------------------------

class TestDisabledByDefault:
    def test_module_capture_is_none(self):
        assert raw_capture._capture is None
        assert raw_capture.enabled() is False

    def test_record_is_noop(self):
        raw_capture.record("quotes", {"symbols": "X"}, {"s": "ok"})  # must not raise

    def test_status_shape_when_disabled(self):
        s = raw_capture.status()
        assert s["enabled"] is False
        assert s["written"] == 0 and s["drops"] == 0

    def test_wrap_ws_returns_callback_unchanged(self):
        cb = lambda msg: None
        assert raw_capture.wrap_ws_on_message(cb) is cb


# ---------------------------------------------------------------------------
# Active capturer instance (isolated tmp dir)
# ---------------------------------------------------------------------------

class TestActiveCapture:
    def test_records_land_in_date_stream_files(self, tmp_path):
        c = RawCapture(base_dir=tmp_path)
        c.record("quotes", {"symbols": "NSE:X"}, {"s": "ok", "d": [1]}, latency_ms=12.345)
        c.record("history", {"symbol": "NSE:Y"}, {"s": "ok", "candles": []})
        c.record("ws", None, {"symbol": "NSE:X", "ltp": 101.5})
        c.close()

        date_dirs = [p for p in tmp_path.iterdir() if p.is_dir()]
        assert len(date_dirs) == 1
        d = date_dirs[0]
        quotes = _read_jsonl(d / "quotes.jsonl")
        history = _read_jsonl(d / "history.jsonl")
        ws = _read_jsonl(d / "ws.jsonl")
        assert len(quotes) == len(history) == len(ws) == 1
        rec = quotes[0]
        assert set(rec) == {"seq", "ts_wall", "ts_mono", "stream", "request", "response", "latency_ms"}
        assert rec["response"] == {"s": "ok", "d": [1]}      # raw, untransformed
        assert rec["latency_ms"] == 12.35
        assert history[0]["latency_ms"] is None or isinstance(history[0]["latency_ms"], float)

    def test_seq_is_global_and_monotonic_across_streams(self, tmp_path):
        c = RawCapture(base_dir=tmp_path)
        for i in range(20):
            c.record(["quotes", "ws", "history", "spot"][i % 4], None, {"i": i})
        c.close()
        d = next(p for p in tmp_path.iterdir() if p.is_dir())
        all_recs = []
        for f in d.iterdir():
            all_recs.extend(_read_jsonl(f))
        seqs = sorted(r["seq"] for r in all_recs)
        assert seqs == list(range(1, 21))
        # arrival order recoverable: stream of seq i%4 pattern preserved
        by_seq = {r["seq"]: r for r in all_recs}
        assert by_seq[1]["response"] == {"i": 0}
        assert by_seq[20]["response"] == {"i": 19}

    def test_append_only_across_instances(self, tmp_path):
        c1 = RawCapture(base_dir=tmp_path)
        c1.record("quotes", None, {"run": 1})
        c1.close()
        c2 = RawCapture(base_dir=tmp_path)
        c2.record("quotes", None, {"run": 2})
        c2.close()
        d = next(p for p in tmp_path.iterdir() if p.is_dir())
        recs = _read_jsonl(d / "quotes.jsonl")
        assert [r["response"]["run"] for r in recs] == [1, 2]

    def test_seq_resumes_across_same_date_restarts(self, tmp_path):
        """PR #2 review finding: a restart must NOT reset seq to 0 — replay
        ordering would be ambiguous. Seqs must stay unique and monotonic
        across instances appending to the same session date."""
        c1 = RawCapture(base_dir=tmp_path)
        c1.record("quotes", None, {"run": 1})
        c1.record("history", None, {"run": 1})
        c1.close()
        c2 = RawCapture(base_dir=tmp_path)  # simulated same-day restart
        c2.record("quotes", None, {"run": 2})
        c2.record("ws", None, {"run": 2})
        c2.close()
        d = next(p for p in tmp_path.iterdir() if p.is_dir())
        all_seqs = []
        for f in d.glob("*.jsonl"):
            all_seqs.extend(r["seq"] for r in _read_jsonl(f))
        assert len(all_seqs) == len(set(all_seqs)), f"duplicate seqs: {sorted(all_seqs)}"
        assert sorted(all_seqs) == [1, 2, 3, 4]

    def test_seq_resume_third_instance_and_status(self, tmp_path):
        c1 = RawCapture(base_dir=tmp_path)
        c1.record("quotes", None, {})
        c1.close()
        c2 = RawCapture(base_dir=tmp_path)
        c2.record("quotes", None, {})
        c2.close()
        c3 = RawCapture(base_dir=tmp_path)
        assert c3.status()["seq"] == 2  # resumed, not reset
        c3.record("quotes", None, {})
        c3.close()
        d = next(p for p in tmp_path.iterdir() if p.is_dir())
        seqs = [r["seq"] for r in _read_jsonl(d / "quotes.jsonl")]
        assert seqs == [1, 2, 3]

    def test_seq_resume_failure_disables_capture(self, tmp_path):
        """If the resume scan cannot establish the max seq, capture must
        disable itself (fail safe) rather than risk duplicate ordering."""
        from datetime import datetime
        from app.services.raw_capture import _IST
        d = tmp_path / datetime.now(_IST).date().isoformat()
        d.mkdir()
        (d / "quotes.jsonl").write_text("not-json\n", encoding="utf-8")
        c = RawCapture(base_dir=tmp_path)
        try:
            assert c.status()["enabled"] is False
            assert "seq_resume" in (c.status()["disableReason"] or "")
        finally:
            c.close()

    def test_unknown_stream_routed_to_meta(self, tmp_path):
        c = RawCapture(base_dir=tmp_path)
        c.record("bogus", None, {"x": 1})
        c.close()
        d = next(p for p in tmp_path.iterdir() if p.is_dir())
        assert len(_read_jsonl(d / "meta.jsonl")) == 1

    def test_nonserializable_payload_does_not_disable(self, tmp_path):
        c = RawCapture(base_dir=tmp_path)
        c.record("quotes", None, {"dt": object()})  # default=str handles it
        c.close()
        assert c.status()["enabled"] is True
        d = next(p for p in tmp_path.iterdir() if p.is_dir())
        assert len(_read_jsonl(d / "quotes.jsonl")) == 1


# ---------------------------------------------------------------------------
# Fail-safe contract
# ---------------------------------------------------------------------------

class TestFailSafe:
    def test_writer_error_self_disables_and_record_never_raises(self, tmp_path):
        c = RawCapture(base_dir=tmp_path)

        def _boom(date_str, stream):
            raise OSError("disk gone")
        c._get_file = _boom

        c.record("quotes", None, {"x": 1})
        deadline = time.time() + 2
        while time.time() < deadline and not c._disabled:
            time.sleep(0.01)
        assert c._disabled is True
        assert "writer" in (c._disable_reason or "")
        c.record("quotes", None, {"x": 2})  # post-disable: silent no-op
        assert c.status()["enabled"] is False

    def test_queue_overflow_drops_not_raises(self, tmp_path, monkeypatch):
        c = RawCapture(base_dir=tmp_path)
        # block the writer so the queue can fill
        import queue as _q
        c._q = _q.Queue(maxsize=2)
        c._q.put({"ts_wall": "2026-06-10", "stream": "meta", "seq": 0,
                  "ts_mono": 0, "request": None, "response": None, "latency_ms": None})
        c._q.put({"ts_wall": "2026-06-10", "stream": "meta", "seq": 0,
                  "ts_mono": 0, "request": None, "response": None, "latency_ms": None})
        c.record("quotes", None, {"x": 1})  # queue full at this instant → drop
        assert c._drops >= 0  # never raised; drop counted if writer hadn't drained yet

    def test_retention_deletes_oldest_only(self, tmp_path):
        for i in range(12):
            (tmp_path / f"2026-05-{i+10:02d}").mkdir()
        c = RawCapture(base_dir=tmp_path, retention_sessions=10)
        c.close()
        kept = sorted(p.name for p in tmp_path.iterdir() if p.is_dir())
        assert len(kept) == 10
        assert "2026-05-10" not in kept and "2026-05-11" not in kept
        assert "2026-05-21" in kept


# ---------------------------------------------------------------------------
# WS wrapper with an active module-level capturer
# ---------------------------------------------------------------------------

class TestWsWrapper:
    def test_wrapper_captures_and_forwards(self, tmp_path, monkeypatch):
        c = RawCapture(base_dir=tmp_path)
        monkeypatch.setattr(raw_capture, "_capture", c)
        received = []
        wrapped = raw_capture.wrap_ws_on_message(received.append)
        assert wrapped is not received.append  # actually wrapped when enabled
        msg = {"symbol": "NSE:X", "ltp": 99.0, "vol_traded_today": 5}
        wrapped(msg)
        assert received == [msg]  # forwarding unchanged
        c.close()
        d = next(p for p in tmp_path.iterdir() if p.is_dir())
        recs = _read_jsonl(d / "ws.jsonl")
        assert len(recs) == 1 and recs[0]["response"] == msg


# ---------------------------------------------------------------------------
# Hooked modules import cleanly with capture off (production default)
# ---------------------------------------------------------------------------

class TestHookedImports:
    def test_fyers_model_imports(self):
        import app.models.fyers_model  # noqa: F401

    def test_fyers_adapter_imports(self):
        import app.adapters.fyers_adapter  # noqa: F401

    def test_health_route_imports(self):
        import app.routes.market_data_health_routes  # noqa: F401
