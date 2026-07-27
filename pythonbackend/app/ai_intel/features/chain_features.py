"""Chain features (PR-4 / M1): per-strike OI/ΔOI, PCR, Max Pain, ATM IV, delta.

Design §4.1 point 2: "Compute chain features: per-strike OI, ΔOI vs the pack
stored the previous day, PCR (OI and volume), Max Pain (full-chain scan —
cheap, done once here even if the stored pack is windowed), ATM IV via
existing calc_implied_volatility, Greeks via existing calc_delta."

DATA-SOURCE HISTORY (kept because it explains the shape of this module):
PR-4 recorded that `fyers_model.fetch_fyers_option_chain` surfaced no open
interest, which made every OI-dependent feature (ΔOI, PCR-by-OI, Max Pain)
depend on scraping NSE. That was a limitation of the WRAPPER, not of Fyers:
the raw v3 `optionchain` response carries `oi`, `oich` and `prev_oi` per leg
(verified against the live API 2026-07-27). The wrapper now preserves them.

Consequence: the authenticated broker is the PRIMARY chain source and NSE is
a fallback only. This matters operationally — NSE blocks datacenter IPs, and
on the production VPS `fetch_nifty_chain()` returns an HTML block page, so an
NSE-primary design silently lost PCR and Max Pain (2 of the 3 direction
components) in production while looking healthy.

This module still normalizes BOTH shapes into one common per-strike record so
either source, or a merge of the two, flows through identical downstream code.
Missing fields still degrade to None with the source tagged, never fabricated.

All compute_* functions are pure — no fetching, no network (PR-4's AC).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.models.indicator_model import calc_delta, calc_implied_volatility


# ── Normalizers: raw provider shape -> common per-strike record ─────────────

def _empty_leg() -> dict[str, float | None]:
    return {"oi": None, "oi_chg": None, "volume": None, "iv": None, "ltp": None}


def normalize_fyers_chain(result: dict[str, Any] | None) -> list[dict[str, Any]]:
    """`fyers_model.fetch_fyers_option_chain()`'s already-reformatted return
    shape -> common per-strike records.

    Now carries OI: the wrapper emits openInterest/changeinOpenInterest using
    the same key names as NSE, so this and normalize_nse_chain differ only in
    which provider produced the dict. A leg genuinely missing OI still yields
    None (never 0 — a fabricated zero would silently skew PCR and Max Pain)."""
    if not result or not isinstance(result.get("data"), list):
        return []
    rows: list[dict[str, Any]] = []
    for row in result["data"]:
        strike = row.get("strikePrice")
        if strike is None:
            continue
        ce_raw, pe_raw = row.get("CE") or {}, row.get("PE") or {}
        ce = _empty_leg()
        ce["oi"] = ce_raw.get("openInterest")
        ce["oi_chg"] = ce_raw.get("changeinOpenInterest")
        ce["volume"] = ce_raw.get("totalTradedVolume")
        ce["iv"] = ce_raw.get("impliedVolatility")
        ce["ltp"] = ce_raw.get("lastPrice")
        pe = _empty_leg()
        pe["oi"] = pe_raw.get("openInterest")
        pe["oi_chg"] = pe_raw.get("changeinOpenInterest")
        pe["volume"] = pe_raw.get("totalTradedVolume")
        pe["iv"] = pe_raw.get("impliedVolatility")
        pe["ltp"] = pe_raw.get("lastPrice")
        rows.append({"strike": float(strike), "ce": ce, "pe": pe, "source": "FYERS"})
    return rows


def normalize_nse_chain(records: dict[str, Any] | None) -> list[dict[str, Any]]:
    """`market_model.fetch_nifty_chain()`'s return (NSE's `records` object,
    per the public option-chain-indices schema) -> common per-strike records.
    This IS the OI source (NSE reports openInterest + changeinOpenInterest
    per leg)."""
    if not records or not isinstance(records.get("data"), list):
        return []
    rows: list[dict[str, Any]] = []
    for row in records["data"]:
        strike = row.get("strikePrice")
        if strike is None:
            continue
        ce_raw, pe_raw = row.get("CE") or {}, row.get("PE") or {}
        ce = _empty_leg()
        ce["oi"] = ce_raw.get("openInterest")
        ce["oi_chg"] = ce_raw.get("changeinOpenInterest")
        ce["volume"] = ce_raw.get("totalTradedVolume")
        ce["iv"] = ce_raw.get("impliedVolatility")
        ce["ltp"] = ce_raw.get("lastPrice")
        pe = _empty_leg()
        pe["oi"] = pe_raw.get("openInterest")
        pe["oi_chg"] = pe_raw.get("changeinOpenInterest")
        pe["volume"] = pe_raw.get("totalTradedVolume")
        pe["iv"] = pe_raw.get("impliedVolatility")
        pe["ltp"] = pe_raw.get("lastPrice")
        rows.append({"strike": float(strike), "ce": ce, "pe": pe, "source": "NSE"})
    return rows


def merge_chain_sources(
    fyers_rows: list[dict[str, Any]], nse_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge by strike, BROKER-PRIMARY.

    Inverted from the original NSE-primary merge now that Fyers carries OI:
    the authenticated broker is the base, and NSE only FILLS FIELDS THE BROKER
    LEFT NULL (in practice `iv`, which the Fyers chain never returns). NSE
    never overwrites a broker value.

    Why the direction matters: NSE blocks datacenter IPs, so on production
    `nse_rows` is routinely empty. With NSE as the base, an empty NSE response
    used to strip the OI-bearing rows out of the merge; broker-primary makes
    an absent NSE a genuine no-op instead of a data loss.

    A strike present in only one source keeps that source's values. Missing
    fields stay None — never fabricated."""
    by_strike: dict[float, dict[str, Any]] = {}
    for row in fyers_rows:
        by_strike[row["strike"]] = {
            "strike": row["strike"], "ce": dict(row["ce"]), "pe": dict(row["pe"]),
            "source": "FYERS",
        }
    for row in nse_rows:
        existing = by_strike.get(row["strike"])
        if existing is None:
            by_strike[row["strike"]] = {
                "strike": row["strike"], "ce": dict(row["ce"]), "pe": dict(row["pe"]),
                "source": "NSE",
            }
            continue
        filled = False
        for leg in ("ce", "pe"):
            for k in ("oi", "oi_chg", "volume", "iv", "ltp"):
                if existing[leg].get(k) is None and row[leg].get(k) is not None:
                    existing[leg][k] = row[leg][k]
                    filled = True
        if filled:
            existing["source"] = "MERGED"
    return [by_strike[s] for s in sorted(by_strike)]


# ── Per-strike OI + ΔOI vs the previous day's stored pack ───────────────────

@dataclass(frozen=True)
class StrikeOi:
    strike: float
    ce_oi: float | None
    pe_oi: float | None
    ce_oi_chg_reported: float | None   # the exchange's own delta (NSE only)
    pe_oi_chg_reported: float | None
    ce_oi_chg_vs_prev_pack: float | None  # design's "ΔOI vs the pack stored the previous day"
    pe_oi_chg_vs_prev_pack: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "strike": self.strike, "ceOi": self.ce_oi, "peOi": self.pe_oi,
            "ceOiChgReported": self.ce_oi_chg_reported,
            "peOiChgReported": self.pe_oi_chg_reported,
            "ceOiChgVsPrevPack": self.ce_oi_chg_vs_prev_pack,
            "peOiChgVsPrevPack": self.pe_oi_chg_vs_prev_pack,
        }


def compute_strike_oi(
    chain: list[dict[str, Any]],
    previous_day_oi_by_strike: dict[float, dict[str, float]] | None = None,
) -> list[StrikeOi]:
    """Per-strike OI + both delta flavors. `previous_day_oi_by_strike` is
    {strike: {"ceOi": ..., "peOi": ...}} extracted by the caller from
    yesterday's ai_context_packs payload — None on cold start (day 1, no
    prior pack), in which case the pack-based delta is None for every strike
    (honest cold-start degradation, not a fabricated zero)."""
    prev = previous_day_oi_by_strike or {}
    out: list[StrikeOi] = []
    for row in chain:
        strike = row["strike"]
        ce, pe = row["ce"], row["pe"]
        prev_row = prev.get(strike)
        ce_vs_prev = (
            ce["oi"] - prev_row["ceOi"]
            if ce["oi"] is not None and prev_row and prev_row.get("ceOi") is not None
            else None
        )
        pe_vs_prev = (
            pe["oi"] - prev_row["peOi"]
            if pe["oi"] is not None and prev_row and prev_row.get("peOi") is not None
            else None
        )
        out.append(StrikeOi(
            strike=strike, ce_oi=ce["oi"], pe_oi=pe["oi"],
            ce_oi_chg_reported=ce["oi_chg"], pe_oi_chg_reported=pe["oi_chg"],
            ce_oi_chg_vs_prev_pack=ce_vs_prev, pe_oi_chg_vs_prev_pack=pe_vs_prev,
        ))
    return out


# ── PCR (put-call ratio) — OI and volume ────────────────────────────────────

@dataclass(frozen=True)
class PcrResult:
    pcr_oi: float | None
    pcr_volume: float | None
    strikes_with_oi: int
    strikes_with_volume: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "pcrOi": self.pcr_oi, "pcrVolume": self.pcr_volume,
            "strikesWithOi": self.strikes_with_oi,
            "strikesWithVolume": self.strikes_with_volume,
        }


def compute_pcr(chain: list[dict[str, Any]]) -> PcrResult:
    """PCR over WHATEVER strikes are in `chain` — full-chain if the caller
    passes the full chain, windowed if it passes a window slice (unlike Max
    Pain, design does not require PCR to be full-chain; see module docstring
    in window.py / design §4.5 for the Max-Pain-specific full-chain rule)."""
    ce_oi_sum = pe_oi_sum = 0.0
    ce_vol_sum = pe_vol_sum = 0.0
    n_oi = n_vol = 0
    for row in chain:
        ce, pe = row["ce"], row["pe"]
        if ce["oi"] is not None and pe["oi"] is not None:
            ce_oi_sum += ce["oi"]
            pe_oi_sum += pe["oi"]
            n_oi += 1
        if ce["volume"] is not None and pe["volume"] is not None:
            ce_vol_sum += ce["volume"]
            pe_vol_sum += pe["volume"]
            n_vol += 1
    return PcrResult(
        pcr_oi=(pe_oi_sum / ce_oi_sum) if n_oi and ce_oi_sum > 0 else None,
        pcr_volume=(pe_vol_sum / ce_vol_sum) if n_vol and ce_vol_sum > 0 else None,
        strikes_with_oi=n_oi, strikes_with_volume=n_vol,
    )


# ── Max Pain (design §4.5: full-chain argmin, computed once from one snapshot) ─

def compute_max_pain(chain: list[dict[str, Any]]) -> float | None:
    """The settlement strike that minimizes total option-writer payout —
    equivalently, where the most contracts expire worthless. MUST be given
    the FULL chain (not a window) to be meaningful — a windowed chain would
    silently exclude OI concentrations at the tails and mis-locate the
    minimum. Returns None if no strike in `chain` has OI on either leg."""
    candidates = [row["strike"] for row in chain]
    oi_rows = [row for row in chain if row["ce"]["oi"] is not None or row["pe"]["oi"] is not None]
    if not candidates or not oi_rows:
        return None

    best_strike: float | None = None
    best_pain = float("inf")
    for k in candidates:
        pain = 0.0
        for row in oi_rows:
            s = row["strike"]
            ce_oi = row["ce"]["oi"] or 0.0
            pe_oi = row["pe"]["oi"] or 0.0
            pain += ce_oi * max(k - s, 0.0) + pe_oi * max(s - k, 0.0)
        if pain < best_pain:
            best_pain = pain
            best_strike = k
    return best_strike


# ── ATM IV + delta (reuses calc_implied_volatility / calc_delta exactly) ────

@dataclass(frozen=True)
class AtmIvResult:
    ce_iv: float | None
    pe_iv: float | None
    atm_iv: float | None   # average of ce_iv/pe_iv when both present

    def to_dict(self) -> dict[str, Any]:
        return {"ceIv": self.ce_iv, "peIv": self.pe_iv, "atmIv": self.atm_iv}


def compute_atm_iv(
    chain: list[dict[str, Any]], spot_price: float, atm_strike: float,
    days_to_expiry: int,
) -> AtmIvResult:
    """ATM IV via calc_implied_volatility (BS inversion from the ATM strike's
    own traded LTP) rather than trusting a provider-reported IV field — more
    robust across sources (Fyers doesn't even report IV reliably for all
    strikes) and consistent regardless of which provider supplied the chain."""
    row = next((r for r in chain if r["strike"] == atm_strike), None)
    if row is None:
        return AtmIvResult(ce_iv=None, pe_iv=None, atm_iv=None)

    ce_ltp, pe_ltp = row["ce"]["ltp"], row["pe"]["ltp"]
    ce_iv = (
        calc_implied_volatility(spot_price, atm_strike, ce_ltp, days_to_expiry, "CE")
        if ce_ltp else None
    )
    pe_iv = (
        calc_implied_volatility(spot_price, atm_strike, pe_ltp, days_to_expiry, "PE")
        if pe_ltp else None
    )
    ce_iv = ce_iv or None  # calc_implied_volatility returns 0 (falsy) on failure
    pe_iv = pe_iv or None
    if ce_iv is not None and pe_iv is not None:
        atm_iv = (ce_iv + pe_iv) / 2
    else:
        atm_iv = ce_iv if ce_iv is not None else pe_iv
    return AtmIvResult(ce_iv=ce_iv, pe_iv=pe_iv, atm_iv=atm_iv)


def compute_strike_delta(
    spot_price: float, strike: float, iv: float, days_to_expiry: int,
    option_type: str,
) -> float:
    """Wraps calc_delta (always the CALL delta formula) and applies put-call
    parity (delta_put = delta_call - 1) for PE — calc_delta itself is not
    modified, has no option_type branch, and this PR does not touch it."""
    call_delta = calc_delta(spot_price, strike, iv, days_to_expiry)
    return call_delta if option_type == "CE" else call_delta - 1
