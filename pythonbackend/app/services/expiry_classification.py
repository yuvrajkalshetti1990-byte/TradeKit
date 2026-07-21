"""Expiry classification — the single weekly/monthly staleness authority.

Leaf module (issue #86): these symbols were defined in
app/routes/auto_strike_routes.py and imported by app/services/
symbol_master_autorefresh.py — a services→routes layer violation (a lazy-import
cycle, since the route imports the service back for kick_background_refresh).
Moving the shared symbols HERE inverts the dependency: both the route and the
service now import from this leaf, which imports nothing from the app.

Definitions are verbatim moves — classification behavior is contract-identical
(same rule as the beca06b STALE_MASTER_SUSPECTED warning: one staleness
authority, imported not duplicated).
"""
from __future__ import annotations

from datetime import date

# Supported indices for the auto-strike preview (mirrors IndexType but kept
# local to keep the route read-only and decoupled from engine enums).
_SUPPORTED_INDICES: frozenset[str] = frozenset({"NIFTY", "BANKNIFTY", "SENSEX"})

# Structurally monthly-only indices (FYERS-confirmed; mirrors the refresh
# script constant). Missing weeklies here is expected, never staleness.
_MONTHLY_ONLY_INDICES = {"BANKNIFTY"}


def _classify_expiries(all_expiries: list[date]) -> tuple[set[date], set[date]]:
    """Split expiry dates into (weeklies, monthlies).

    Monthly = the latest expiry within its (year, month). All earlier expiries
    in that month are weeklies. This matches the Fyers monthly convention
    (last weekly of the month becomes the monthly contract). Classification is
    done over the full master set (past + future) so labels stay correct even
    when an earlier expiry in the month has already passed.
    """
    by_month: dict[tuple[int, int], list[date]] = {}
    for d in all_expiries:
        by_month.setdefault((d.year, d.month), []).append(d)
    monthlies = {max(group) for group in by_month.values()}
    weeklies = {d for d in all_expiries if d not in monthlies}
    return weeklies, monthlies


def resolve_expiry_trio(all_expiries: list[date], today: date) -> dict[str, date | None]:
    """Single-authority resolver for CURRENT_WEEKLY / NEXT_WEEKLY / MONTHLY.

    Both /api/v1/broker/expiries (display labels) and the auto-strikes preview
    resolver (/api/v1/strategy/auto-strikes/preview, the path Preview -> Apply
    to Settings -> Save actually persists) call this so the two can never
    disagree (Architecture Law #2 — no dual pipelines).

    currentWeekly: nearest future expiry regardless of classification
    (trading-expiry semantics, EXP-ROLL 2026-07-08) — in the monthly-expiry
    week this legitimately IS the monthly contract. Unchanged by this function
    relative to prior behavior.

    monthly: current-month monthly if not yet passed, else the next monthly.
    Unchanged.

    nextWeekly: the nearest date classified as a genuine WEEKLY (never a
    monthly-classified date) strictly after currentWeekly — so Next Weekly can
    never silently collide with Monthly. When no genuine weekly remains after
    currentWeekly (structurally monthly-only indices such as BANKNIFTY, or a
    master temporarily short on upcoming weeklies), falls back to the next
    monthly after currentWeekly rather than erroring — preserving the old
    "next distinct expiry on the calendar" behavior for that case.
    """
    weeklies, monthlies = _classify_expiries(all_expiries)
    future_all = sorted(d for d in all_expiries if d >= today)
    current_weekly = future_all[0] if future_all else None

    future_monthlies = sorted(d for d in monthlies if d >= today)
    current_month_monthly = next(
        (d for d in future_monthlies if d.year == today.year and d.month == today.month), None
    )
    monthly = current_month_monthly or (future_monthlies[0] if future_monthlies else None)

    next_weekly: date | None = None
    if current_weekly is not None:
        weekly_candidates = sorted(d for d in weeklies if d > current_weekly)
        if weekly_candidates:
            next_weekly = weekly_candidates[0]
        else:
            monthly_candidates = sorted(d for d in monthlies if d > current_weekly)
            if monthly_candidates:
                next_weekly = monthly_candidates[0]

    return {"currentWeekly": current_weekly, "nextWeekly": next_weekly, "monthly": monthly}
