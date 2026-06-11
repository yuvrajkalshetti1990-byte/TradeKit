"""
Phase 2A — raw append-only capture of broker API traffic (design: PHASE2_REPLAY_DESIGN.md §1).

Records exactly what Fyers sent, at the broker-client boundary, with zero
transformation and zero influence on the data path.

Activation: env RAW_CAPTURE=1 at process start. Default OFF — when off, every
public function is a constant-check no-op.

Fail-safe contract (hard guarantees):
  - record() NEVER raises and NEVER blocks (bounded queue; drop-with-counter on overflow).
  - Any internal error permanently self-disables capture for the session and logs
    one RAW_CAPTURE_DISABLED line. The data path is never affected.
  - Files are append-only JSONL, one per (session date, stream), never rewritten.

Store layout: data/capture/<YYYY-MM-DD>/{history,quotes,ws,spot,meta}.jsonl
Record schema:
  {"seq": N, "ts_wall": ISO-IST, "ts_mono": float, "stream": str,
   "request": <params or null>, "response": <raw payload as received>,
   "latency_ms": float|null}
`seq` is global and monotonic across ALL streams — replay (Phase 2B) uses it to
re-create exact cross-stream arrival order.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")

BASE_DIR = Path(__file__).resolve().parents[2] / "data" / "capture"
_QUEUE_MAX = 10_000
_VALID_STREAMS = {"history", "quotes", "ws", "spot", "meta"}


class RawCapture:
    """Single-writer-thread append-only JSONL capturer. See module docstring."""

    def __init__(self, base_dir: Path = BASE_DIR, retention_sessions: int = 10) -> None:
        self._base_dir = Path(base_dir)
        self._retention = retention_sessions
        self._q: queue.Queue = queue.Queue(maxsize=_QUEUE_MAX)
        self._lock = threading.Lock()
        self._disabled = False
        self._disable_reason: Optional[str] = None
        self._drops = 0
        self._written = 0
        self._files: dict[tuple[str, str], Any] = {}
        self._base_dir.mkdir(parents=True, exist_ok=True)
        # `seq` contract: globally unique + monotonic per session DATE, across
        # restarts (files are append-only). Resume from the max seq already on
        # disk for today; if the resume scan fails we DISABLE capture rather
        # than risk ambiguous replay ordering (PR #2 review finding).
        self._seq = self._resume_seq()
        self._cleanup_retention()
        self._thread = threading.Thread(
            target=self._writer_loop, daemon=True, name="raw-capture-writer"
        )
        self._thread.start()

    # -- public ------------------------------------------------------------

    def record(
        self,
        stream: str,
        request: Any,
        response: Any,
        latency_ms: Optional[float] = None,
    ) -> None:
        if self._disabled:
            return
        try:
            if stream not in _VALID_STREAMS:
                stream = "meta"
            with self._lock:
                self._seq += 1
                seq = self._seq
            rec = {
                "seq": seq,
                "ts_wall": datetime.now(_IST).isoformat(),
                "ts_mono": time.monotonic(),
                "stream": stream,
                "request": request,
                "response": response,
                "latency_ms": round(latency_ms, 2) if latency_ms is not None else None,
            }
            self._q.put_nowait(rec)
        except queue.Full:
            self._drops += 1
        except Exception as e:  # never propagate into the data path
            self._disable(f"record:{e!r}")

    def status(self) -> dict:
        return {
            "enabled": not self._disabled,
            "disableReason": self._disable_reason,
            "seq": self._seq,
            "written": self._written,
            "drops": self._drops,
            "queued": self._q.qsize(),
            "baseDir": str(self._base_dir),
        }

    def close(self) -> None:
        """Flush and stop the writer thread (tests / shutdown only)."""
        try:
            self._q.put_nowait(None)
        except queue.Full:
            self._disabled = True
        self._thread.join(timeout=5)
        for f in self._files.values():
            try:
                f.close()
            except Exception:
                pass
        self._files.clear()

    # -- internal ----------------------------------------------------------

    def _disable(self, reason: str) -> None:
        if not self._disabled:
            self._disabled = True
            self._disable_reason = reason
            logger.error(f"RAW_CAPTURE_DISABLED | reason={reason}")

    def _resume_seq(self) -> int:
        """Max seq already written for TODAY's session date, or 0.

        Each per-stream JSONL is append-only and the counter is global, so
        within one file seqs are strictly increasing — the file's max is its
        LAST line. We read only the tail of each file (no full scan).
        On any parse/IO error: capture is disabled (duplicate seqs would make
        Phase 2B replay ordering ambiguous — fail safe, not fail open).
        """
        try:
            today_dir = self._base_dir / datetime.now(_IST).date().isoformat()
            if not today_dir.is_dir():
                return 0
            max_seq = 0
            for fp in today_dir.glob("*.jsonl"):
                last = self._read_last_line(fp)
                if not last:
                    continue
                max_seq = max(max_seq, int(json.loads(last)["seq"]))
            return max_seq
        except Exception as e:
            self._disable(f"seq_resume:{e!r}")
            return 0

    @staticmethod
    def _read_last_line(fp: Path, tail_bytes: int = 65536) -> Optional[str]:
        """Last complete line of an append-only file, reading only the tail."""
        size = fp.stat().st_size
        if size == 0:
            return None
        with open(fp, "rb") as f:
            f.seek(max(0, size - tail_bytes))
            chunk = f.read().decode("utf-8", errors="strict")
        lines = [ln for ln in chunk.splitlines() if ln.strip()]
        return lines[-1] if lines else None

    def _get_file(self, date_str: str, stream: str):
        key = (date_str, stream)
        f = self._files.get(key)
        if f is None:
            d = self._base_dir / date_str
            d.mkdir(parents=True, exist_ok=True)
            f = open(d / f"{stream}.jsonl", "a", encoding="utf-8")
            self._files[key] = f
        return f

    def _writer_loop(self) -> None:
        while True:
            rec = self._q.get()
            if rec is None:
                return
            if self._disabled:
                continue  # drain silently after disable
            try:
                f = self._get_file(rec["ts_wall"][:10], rec["stream"])
                f.write(json.dumps(rec, default=str, separators=(",", ":")) + "\n")
                f.flush()
                self._written += 1
            except Exception as e:
                self._disable(f"writer:{e!r}")

    def _cleanup_retention(self) -> None:
        """Startup-only: delete oldest session dirs beyond retention. Never raises."""
        try:
            dirs = sorted(
                p for p in self._base_dir.iterdir()
                if p.is_dir() and len(p.name) == 10  # YYYY-MM-DD
            )
            for old in dirs[: max(0, len(dirs) - self._retention)]:
                shutil.rmtree(old, ignore_errors=True)
                logger.info(f"RAW_CAPTURE_RETENTION_DELETE | dir={old.name}")
        except Exception as e:
            logger.warning(f"RAW_CAPTURE_RETENTION_SKIP | reason={e!r}")


# ---------------------------------------------------------------------------
# Module-level singleton — flag-gated at import time, default OFF
# ---------------------------------------------------------------------------

_capture: Optional[RawCapture] = None

if os.getenv("RAW_CAPTURE", "0") == "1":
    try:
        _capture = RawCapture(
            retention_sessions=int(os.getenv("RAW_CAPTURE_RETENTION", "10"))
        )
        _capture.record("meta", None, {"event": "CAPTURE_STARTED", "pid": os.getpid()})
        logger.info("RAW_CAPTURE_ENABLED | dir=%s", _capture._base_dir)
    except Exception as _e:
        logger.error(f"RAW_CAPTURE_DISABLED | reason=init:{_e!r}")
        _capture = None


def enabled() -> bool:
    return _capture is not None and not _capture._disabled


def record(stream: str, request: Any, response: Any, latency_ms: Optional[float] = None) -> None:
    """Module-level hook entry point — no-op unless RAW_CAPTURE=1. Never raises."""
    if _capture is not None:
        _capture.record(stream, request, response, latency_ms)


def status() -> dict:
    if _capture is None:
        return {"enabled": False, "disableReason": "RAW_CAPTURE not set", "seq": 0,
                "written": 0, "drops": 0, "queued": 0, "baseDir": str(BASE_DIR)}
    return _capture.status()


def wrap_ws_on_message(cb: Callable) -> Callable:
    """Wrap a runner-owned WS on_message callback so each raw message is captured
    before forwarding. Returns cb unchanged when capture is disabled — zero overhead
    and unchanged callback identity in the default (off) configuration."""
    if not enabled():
        return cb

    def _capturing_on_message(msg: Any) -> None:
        record("ws", None, msg)
        cb(msg)

    return _capturing_on_message
