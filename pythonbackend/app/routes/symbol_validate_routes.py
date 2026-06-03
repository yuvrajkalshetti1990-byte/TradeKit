"""
Read-only Fyers symbol validation endpoint.

GET /api/v1/broker/symbols/validate?index=NIFTY

Validates the config-generated Fyers option symbols against the downloaded
symbol master CSV.

Does NOT mutate any runtime state.
Does NOT trigger subscriptions, entries, exits, or indicators.
Does NOT call validate_token() or any broker API.

Response shape:
  {
    "status": "success",
    "data": {
      "index": "NIFTY",
      "masterStatus": "LOADED" | "MISSING" | "ERROR",
      "masterInfo": { loaded, rowCount, pathUsed, loadError },
      "configExpiry": "26-06-09",
      "symbols": [
        {
          "label":     "S1",
          "symbol":    "NSE:NIFTY2660923450CE",
          "optType":   "CE",
          "found":     true,
          "lotSize":   65,
          "tickSize":  0.05,
          "expiryInMaster": "09-Jun-2026",
          "strikeInMaster": 23450.0
        },
        ...
      ],
      "missingSymbols": ["NSE:NIFTY2660923450PE"],
      "foundCount":   N,
      "missingCount": N,
      "totalExpected": N
    }
  }
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.exceptions import HTTPException

from app.strategy.types import IndexType

router = APIRouter(prefix="/api/v1/broker/symbols", tags=["symbol-validate"])


@router.get("/validate")
async def validate_symbols(index: str = "NIFTY") -> dict[str, Any]:
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    from app.strategy.strategy_runner import get_runner
    from app.strategy.config import StrategyConfig
    from app.strategy.data_engine import build_fyers_symbol
    import app.models.symbol_master as sm

    # ── Load config ───────────────────────────────────────────────────────────
    runner = get_runner(idx)
    if runner is not None:
        cfg = runner.config
    else:
        try:
            cfg = StrategyConfig.load_from_disk(idx)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Config load failed: {exc}")

    # ── Ensure master is loaded ───────────────────────────────────────────────
    ok, load_err = sm.ensure_loaded()
    info = sm.master_info()
    if ok:
        master_status = "LOADED"
    elif load_err and "NOT_FOUND" in load_err:
        master_status = "MISSING"
    else:
        master_status = "ERROR"

    # ── Build expected symbols from config ────────────────────────────────────
    expiry_label = f"{cfg.expiry_yy:02d}-{cfg.expiry_mm:02d}-{cfg.expiry_dd:02d}"

    symbol_rows: list[dict[str, Any]] = []
    missing: list[str] = []

    for sc in cfg.strikes:
        if not sc.enabled or sc.price <= 0:
            continue
        for opt in ("CE", "PE"):
            full_sym = build_fyers_symbol(
                cfg.index.value,
                sc.price,
                opt,
                cfg.expiry_yy,
                cfg.expiry_mm,
                cfg.expiry_dd,
            )
            # Strip exchange prefix to form the master lookup key
            # e.g. "NSE:NIFTY2660923450CE" → "NIFTY2660923450CE"
            if ":" in full_sym:
                lookup_key = full_sym.split(":", 1)[1]
            else:
                lookup_key = full_sym

            row_entry: dict[str, Any] = {
                "label": sc.label,
                "symbol": full_sym,
                "optType": opt,
                "found": False,
                "lotSize": None,
                "tickSize": None,
                "expiryInMaster": None,
                "strikeInMaster": None,
            }

            if ok:
                master_row = sm.lookup(lookup_key)
                if master_row is not None:
                    row_entry["found"] = True
                    row_entry["lotSize"] = master_row.lot_size
                    row_entry["tickSize"] = master_row.tick_size
                    row_entry["expiryInMaster"] = master_row.expiry
                    row_entry["strikeInMaster"] = master_row.strike
                else:
                    missing.append(full_sym)
            else:
                # Master not available — cannot validate, mark as unknown
                row_entry["found"] = None  # None = "unknown" (master unavailable)

            symbol_rows.append(row_entry)

    found_count = sum(1 for r in symbol_rows if r["found"] is True)
    missing_count = sum(1 for r in symbol_rows if r["found"] is False)

    return {
        "status": "success",
        "data": {
            "index": idx.value,
            "masterStatus": master_status,
            "masterInfo": info,
            "configExpiry": expiry_label,
            "symbols": symbol_rows,
            "missingSymbols": missing,
            "foundCount": found_count,
            "missingCount": missing_count,
            "totalExpected": len(symbol_rows),
        },
    }
