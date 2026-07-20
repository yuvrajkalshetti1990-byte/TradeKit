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
