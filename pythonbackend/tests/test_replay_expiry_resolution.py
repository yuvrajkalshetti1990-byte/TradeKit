import asyncio
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

import app.replay.daily_moneyness_resolver as resolver
import app.replay.weekly_replay as weekly_replay


EXPIRIES = [
    date(2026, 6, 9),
    date(2026, 6, 16),
    date(2026, 6, 23),
    date(2026, 6, 30),
    date(2026, 7, 7),
    date(2026, 7, 28),
]


class ReplayExpiryResolutionTests(unittest.TestCase):
    def test_weekly_expiry_resolution_is_anchored_on_trade_date(self):
        cases = {
            date(2026, 6, 8): date(2026, 6, 9),
            date(2026, 6, 10): date(2026, 6, 16),
            date(2026, 6, 17): date(2026, 6, 23),
        }
        with patch.object(resolver.sm, "list_expiry_dates", return_value=EXPIRIES):
            for trade_date, expected in cases.items():
                with self.subTest(trade_date=trade_date):
                    expiry, error = resolver.resolve_expiry_for_date(
                        "NIFTY", trade_date, "CURRENT_WEEKLY"
                    )
                    self.assertIsNone(error)
                    self.assertEqual(expiry, expected)

    def test_daily_resolution_exposes_expiry_evidence(self):
        async def fake_reference(*_args, **_kwargs):
            return 23340.0, "REST_INDEX_QUOTE_HISTORY", None

        with (
            patch.object(resolver.sm, "ensure_loaded", return_value=(True, None)),
            patch.object(resolver.sm, "list_expiry_dates", return_value=EXPIRIES),
            patch.object(resolver, "resolve_reference_price", side_effect=fake_reference),
            patch.object(resolver, "_validate_ladder", return_value=(10, 10, [])),
        ):
            resolution = asyncio.run(
                resolver.resolve_daily_moneyness(
                    index="NIFTY",
                    trade_date=date(2026, 6, 10),
                    expiry_mode="CURRENT_WEEKLY",
                )
            )
        payload = resolution.to_dict()

        self.assertTrue(resolution.ok)
        self.assertEqual(payload["expiry"], "2026-06-16")
        self.assertEqual(payload["resolvedExpiry"], "2026-06-16")
        self.assertEqual(payload["expiryMode"], "CURRENT_WEEKLY")
        self.assertEqual(payload["expirySource"], "FYERS_SYMBOL_MASTER")
        self.assertEqual(payload["expiryAnchoredOn"], "trade_date")
        self.assertEqual(
            payload["availableExpiriesConsidered"],
            ["2026-06-16", "2026-06-23", "2026-07-07"],
        )

    def test_missing_or_out_of_coverage_expiry_fails_closed(self):
        with patch.object(resolver.sm, "list_expiry_dates", return_value=[]):
            expiry, error = resolver.resolve_expiry_for_date(
                "NIFTY", date(2026, 6, 4), "CURRENT_WEEKLY"
            )
        self.assertIsNone(expiry)
        self.assertEqual(error, "REPLAY_EXPIRY_UNAVAILABLE")

        with patch.object(resolver.sm, "list_expiry_dates", return_value=EXPIRIES):
            expiry, error = resolver.resolve_expiry_for_date(
                "NIFTY", date(2026, 5, 27), "CURRENT_WEEKLY"
            )
        self.assertIsNone(expiry)
        self.assertEqual(error, "REPLAY_EXPIRY_UNAVAILABLE")

    def test_weekly_expiry_failure_skips_one_day_replay(self):
        resolution = resolver.DailyMoneynessResolution(
            date="2026-06-10",
            index="NIFTY",
            exchange="NSE",
            expiry_mode="CURRENT_WEEKLY",
            expiry_source="FYERS_SYMBOL_MASTER",
            expiry_anchored_on="trade_date",
            available_expiries_considered=[],
            error_code="REPLAY_EXPIRY_UNAVAILABLE",
            error_message="Expiry resolution failed for 2026-06-10 (CURRENT_WEEKLY).",
        )
        replay_called = False

        async def fake_resolution(**_kwargs):
            return resolution

        async def fail_if_replay_called(**_kwargs):
            nonlocal replay_called
            replay_called = True
            raise AssertionError("one-day replay must not run when expiry resolution fails")

        with tempfile.TemporaryDirectory() as out_root:
            with (
                patch.object(weekly_replay, "_classify_session", return_value=("TRADING_DAY", None)),
                patch.object(weekly_replay, "resolve_daily_moneyness", side_effect=fake_resolution),
                patch.object(weekly_replay, "run_replay", side_effect=fail_if_replay_called),
            ):
                report = asyncio.run(
                    weekly_replay.run_weekly_diagnostic_replay(
                        index="NIFTY",
                        start_date="2026-06-10",
                        end_date="2026-06-10",
                        out_root=out_root,
                    )
                )
        day = report["days"][0]

        self.assertFalse(replay_called)
        self.assertIsNone(day["resolvedExpiry"])
        self.assertEqual(day["expiryMode"], "CURRENT_WEEKLY")
        self.assertEqual(day["expirySource"], "FYERS_SYMBOL_MASTER")
        self.assertEqual(day["expiryAnchoredOn"], "trade_date")
        self.assertEqual(day["moneynessStatus"], "FAIL")
        self.assertEqual(day["replayStatus"], "SKIPPED")
        self.assertEqual(day["skipReason"], "REPLAY_EXPIRY_UNAVAILABLE")
        self.assertIn("REPLAY_EXPIRY_UNAVAILABLE", day["errors"])
        self.assertFalse(report["tradeSimulationTrusted"])
        self.assertIsNone(report["headlinePnl"])

    def test_non_trading_day_still_exposes_expiry_contract(self):
        with tempfile.TemporaryDirectory() as out_root:
            report = asyncio.run(
                weekly_replay.run_weekly_diagnostic_replay(
                    index="NIFTY",
                    start_date="2026-06-13",
                    end_date="2026-06-13",
                    out_root=out_root,
                )
            )
        day = report["days"][0]

        self.assertEqual(day["sessionStatus"], "WEEKEND")
        self.assertIsNone(day["resolvedExpiry"])
        self.assertEqual(day["expiryMode"], "CURRENT_WEEKLY")
        self.assertEqual(day["expirySource"], "FYERS_SYMBOL_MASTER")
        self.assertEqual(day["expiryAnchoredOn"], "trade_date")
        self.assertEqual(day["availableExpiriesConsidered"], [])


if __name__ == "__main__":
    unittest.main()
