"""READ-ONLY probe: can Fyers serve a CORRECT, DETERMINISTIC 09:15 straddle open
within ~15s of 09:15:00 — without waiting for the 09:18 finalized 3-min candle?

Hypothesis under test (day_open fix): the 09:15 candle OPEN (= first trade at
09:15:00) is knowable from a 1-min (or forming) Fyers history candle seconds after
the open, and equals the 09:18 finalized 3-min open. This probe MEASURES that
LATENCY + correctness so we can validate the fix BEFORE any production change.

What it does (no app state mutation; only Fyers history reads):
  - For each configured strike, builds CE/PE Fyers symbols.
  - At offsets +3s/+5s/+10s/+15s after 09:15:00 IST, fetches the 09:15:00 bar OPEN
    at resolution "1" (1-min) AND "3" (3-min, forming) for CE and PE.
  - Records straddle open = ce_open + pe_open per (offset, resolution).
  - At ~09:18:20 fetches the FINALIZED 3-min 09:15 open = ground truth.
  - Prints, per strike, whether each early candle-open MATCHES the finalized open
    (±1.0) and how early it became available.

Run on BOTH environments before 09:15 IST:
  LOCAL:    cd pythonbackend && python3 scratch/probe_0915_candle_open.py
  STAGING:  ssh root@72.60.202.180 'cd /root/TradeKit/pythonbackend && \
              venv/bin/python3 scratch/probe_0915_candle_open.py'
Then diff the two JSONL outputs to confirm cross-environment determinism.

Output: scratch/logs/probe_0915_YYYYMMDD.jsonl  (retention: keeps newest 2 days)
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import sys
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

IST = ZoneInfo("Asia/Kolkata")
LOG_DIR = Path(__file__).parent / "logs"
LOG_DIR.mkdir(exist_ok=True)
OFFSETS = (3, 5, 10, 15)          # seconds after 09:15:00 to probe
FINAL_AT = 200                     # seconds after 09:15:00 (~09:18:20) for ground truth
TOL = 1.0                          # |early - finalized| <= TOL → MATCH


def _prune(keep=2):
    fs = sorted(LOG_DIR.glob("probe_0915_*.jsonl"))
    for f in fs[:-keep] if len(fs) > keep else []:
        try: f.unlink()
        except OSError: pass


def _load_cfg():
    cfg = json.load(open(ROOT / "data" / "strategy_config_nifty.json"))
    strikes = [(s["label"], float(s["price"])) for s in cfg.get("strikes", [])
               if s.get("enabled", True) and float(s.get("price") or 0) > 0]
    return cfg, strikes


async def _bar_open_0915(symbol, resolution, today):
    """Return the OPEN of the 09:15:00 bar for `symbol` at `resolution`, or None."""
    from app.models.fyers_model import fetch_symbol_history
    frm = today.strftime("%Y-%m-%d")
    res = await fetch_symbol_history(symbol, resolution=str(resolution),
                                     range_from=frm, range_to=frm)
    if isinstance(res, dict):
        candles = res.get("candles") or res.get("data") or []
    else:
        candles = res or []
    # Rows are dicts {'date': ISO, 'open':..} (fetch_symbol_history) OR lists
    # [epoch, open, ...]. Find the 09:15:00 IST bar and return its OPEN.
    for c in candles:
        try:
            if isinstance(c, dict):
                if "09:15:00" in str(c.get("date", "")):
                    return round(float(c["open"]), 2)
            else:
                ts = datetime.fromtimestamp(int(c[0]), IST)
                if ts.hour == 9 and ts.minute == 15 and ts.second == 0:
                    return round(float(c[1]), 2)
        except Exception:
            continue
    return None


async def _straddle_open(ce_sym, pe_sym, resolution, today):
    ce, pe = await asyncio.gather(_bar_open_0915(ce_sym, resolution, today),
                                  _bar_open_0915(pe_sym, resolution, today))
    if ce is None or pe is None:
        return None, ce, pe
    return round(ce + pe, 2), ce, pe


async def main():
    _prune()
    from app.strategy.data_engine import build_fyers_symbol
    cfg, strikes = _load_cfg()
    yy, mm, dd = cfg["expiry_yy"], cfg["expiry_mm"], cfg["expiry_dd"]
    today = datetime.now(IST)
    syms = {lbl: (build_fyers_symbol("NIFTY", px, "CE", yy, mm, dd),
                  build_fyers_symbol("NIFTY", px, "PE", yy, mm, dd)) for lbl, px in strikes}
    log = LOG_DIR / f"probe_0915_{today:%Y%m%d}.jsonl"
    out = open(log, "a")
    print(f"Probe -> {log}\nStrikes: {[l for l,_ in strikes]}  expiry {yy}-{mm}-{dd}")

    open_0915 = today.replace(hour=9, minute=15, second=0, microsecond=0)
    if today > open_0915 + timedelta(seconds=30):
        print(f"WARNING: it is {today:%H:%M:%S} IST — past the 09:15 window; results may be post-hoc.")

    async def _wait_until(sec_after):
        target = open_0915 + timedelta(seconds=sec_after)
        while datetime.now(IST) < target:
            await asyncio.sleep(0.2)

    results = {}  # (strike, offset, res) -> straddle_open
    for off in OFFSETS:
        await _wait_until(off)
        ts = datetime.now(IST)
        for lbl, (ce, pe) in syms.items():
            for res in (1, 3):
                so, ceo, peo = await _straddle_open(ce, pe, res, today)
                row = {"ts": ts.strftime("%H:%M:%S.%f")[:12], "offset_s": off,
                       "strike": lbl, "resolution": res, "straddle_open": so,
                       "ce_open": ceo, "pe_open": peo, "available": so is not None}
                out.write(json.dumps(row) + "\n"); out.flush()
                results[(lbl, off, res)] = so
                print(f"  +{off:>2}s {lbl} res{res}: open={so} (ce={ceo} pe={peo})")

    # Ground truth: finalized 3-min open after 09:18.
    await _wait_until(FINAL_AT)
    print("\n=== finalized 3-min 09:15 open (ground truth) vs early candle opens ===")
    for lbl, (ce, pe) in syms.items():
        fin, _, _ = await _straddle_open(ce, pe, 3, today)
        out.write(json.dumps({"ts": datetime.now(IST).strftime("%H:%M:%S"),
                              "strike": lbl, "finalized_3min_open": fin}) + "\n")
        out.flush()
        # earliest offset whose 1-min open matched finalized within TOL
        earliest = None
        for off in OFFSETS:
            v = results.get((lbl, off, 1))
            if v is not None and fin is not None and abs(v - fin) <= TOL:
                earliest = off; break
        verdict = (f"MATCH at +{earliest}s" if earliest is not None
                   else "NO MATCH within 15s (1-min)")
        print(f"  {lbl}: finalized={fin}  1-min-opens="
              f"{[results.get((lbl,o,1)) for o in OFFSETS]}  -> {verdict}")
    out.close()
    print(f"\nDONE. {log}\nCompare LOCAL vs STAGING probe files to confirm determinism.")


if __name__ == "__main__":
    asyncio.run(main())
