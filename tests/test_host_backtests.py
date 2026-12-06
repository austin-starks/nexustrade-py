import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import nexustrade as nt
from nexustrade import host

BOOK = {"name": "Book", "strategies": [{"name": "s"}]}
BTC = {"type": "Cryptocurrency", "symbol": "BTC-USD", "name": "BTC-USD"}


class BrokeredBacktestBaselineTests(unittest.TestCase):
    def test_baseline_asset_reaches_the_host_request(self):
        spec = host._normalize_backtest_spec(
            nt.backtest(
                BOOK, start_date="2024-01-01", end_date="2024-12-31", baseline_asset=BTC
            )
        )
        self.assertEqual(spec["baseline_asset"], BTC)
        with patch.object(host, "_pending_requests", []) as pending, patch.object(
            host, "_preflight_portfolio"
        ):
            host.queue_backtest("bt:1", spec)
        self.assertEqual(pending[0]["baselineAsset"], BTC)
        self.assertNotIn("baseline", pending[0])

    def test_baseline_asset_distinguishes_ids_and_leaves_existing_ids_unchanged(self):
        plain = host._normalize_backtest_spec(
            nt.backtest(BOOK, start_date="2024-01-01", end_date="2024-12-31")
        )
        typed = host._normalize_backtest_spec(
            nt.backtest(
                BOOK, start_date="2024-01-01", end_date="2024-12-31", baseline_asset=BTC
            )
        )
        self.assertNotIn("baseline_asset", plain)
        self.assertNotEqual(host._stable_backtest_id(plain), host._stable_backtest_id(typed))
        # An unset baseline_asset must not change the id of a spec without one.
        self.assertEqual(
            host._stable_backtest_id(plain),
            host._stable_backtest_id({**plain, "baseline_asset": None}),
        )

    def test_dividend_policy_preserved_forwarded_and_hashed(self):
        plain = host._normalize_backtest_spec(
            nt.backtest(BOOK, start_date="2024-01-01", end_date="2024-12-31")
        )
        cash = host._normalize_backtest_spec(
            nt.backtest(
                BOOK,
                start_date="2024-01-01",
                end_date="2024-12-31",
                dividend_policy="cash",
            )
        )
        reinvest = host._normalize_backtest_spec(
            nt.backtest(
                BOOK,
                start_date="2024-01-01",
                end_date="2024-12-31",
                dividend_policy="reinvest",
            )
        )
        self.assertNotIn("dividend_policy", plain)
        self.assertEqual(cash["dividend_policy"], "cash")
        self.assertEqual(reinvest["dividend_policy"], "reinvest")
        self.assertNotEqual(
            host._stable_backtest_id(cash),
            host._stable_backtest_id(reinvest),
        )
        self.assertNotEqual(
            host._stable_backtest_id(plain),
            host._stable_backtest_id(reinvest),
        )
        self.assertEqual(
            host._stable_backtest_id(plain),
            host._stable_backtest_id({**plain, "dividend_policy": None}),
        )

        with patch.object(host, "_pending_requests", []) as pending, patch.object(
            host, "_preflight_portfolio"
        ):
            host.queue_backtest("bt:reinvest", reinvest)
        self.assertEqual(pending[0]["dividendPolicy"], "reinvest")

        fake_client = MagicMock()
        fake_client.create_backtests.return_value = [
            {
                "id": "bt-api-1",
                "status": "completed",
                "result": {"backtestId": "bt-api-1", "status": "COMPLETE"},
            }
        ]
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(
            host,
            "BACKTESTS_RECORD_PATH",
            os.path.join(tmpdir, "backtests.json"),
        ), patch.object(host, "_sdk_api_enabled", return_value=True), patch.object(
            host, "_sdk_client", return_value=fake_client
        ):
            host.submit_backtests(
                [
                    nt.backtest(
                        BOOK,
                        start_date="2024-01-01",
                        end_date="2024-12-31",
                        dividend_policy="reinvest",
                    )
                ],
                _exit=False,
            )
        sent_inputs = fake_client.create_backtests.call_args.args[0]
        self.assertEqual(sent_inputs[0]["dividendPolicy"], "reinvest")

    def test_rejects_preview_only_force_new_run_and_unknown_args(self):
        for bad in (
            nt.backtest(
                BOOK,
                start_date="2024-01-01",
                end_date="2024-12-31",
                preview_only=True,
            ),
            nt.backtest(
                BOOK,
                start_date="2024-01-01",
                end_date="2024-12-31",
                force_new_run=True,
            ),
            {
                "tool": "backtest_portfolio",
                "portfolio": BOOK,
                "args": {
                    "start_date": "2024-01-01",
                    "end_date": "2024-12-31",
                    "unknown_future_flag": True,
                },
            },
        ):
            with self.assertRaises(nt.UnsupportedBacktestOptionError) as raised:
                host._normalize_backtest_spec(bad)
            self.assertIsInstance(raised.exception, ValueError)

    def test_record_ran_backtests_and_portfolio_jobs_write_atomically(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bt_path = os.path.join(tmpdir, "backtests.json")
            wf_path = os.path.join(tmpdir, "walk_forwards.json")
            with patch.object(host, "BACKTESTS_RECORD_PATH", bt_path), patch.object(
                host, "STUDIES_RECORD_PATH", wf_path
            ), patch.object(host.os, "replace", wraps=os.replace) as mock_replace:
                host._record_ran_backtests(
                    [{"backtestId": "bt-1", "status": "COMPLETE"}]
                )
                host._record_portfolio_job(
                    "run_walk_forward_study",
                    {"studyId": "wf-1", "status": "RUNNING"},
                )
            self.assertEqual(mock_replace.call_count, 2)
            with open(bt_path, encoding="utf-8") as handle:
                self.assertEqual(
                    json.load(handle),
                    [{"backtestId": "bt-1", "status": "COMPLETE"}],
                )
            with open(wf_path, encoding="utf-8") as handle:
                self.assertEqual(
                    json.load(handle),
                    [{"studyId": "wf-1", "status": "RUNNING"}],
                )
            self.assertEqual(
                sorted(os.listdir(tmpdir)),
                ["backtests.json", "walk_forwards.json"],
            )


if __name__ == "__main__":
    unittest.main()
