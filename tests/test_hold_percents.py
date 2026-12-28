"""hold_percents — stated percentages of the portfolio."""

from __future__ import annotations

import unittest

from nexustrade.portfolio import hold_percents, stock_asset


def _hold(*percents):
    return hold_percents(
        [{"asset": stock_asset(f"T{index}"), "percent": percent} for index, percent in enumerate(percents)]
    )


class HoldPercentsTests(unittest.TestCase):
    def test_the_total_is_what_the_book_deploys(self) -> None:
        for percents, total in (((50, 15, 15), 80), ((30, 0), 30), ((100 / 7,) * 7, 100), ((27.3, 18.4, 25.6, 28.7), 100)):
            self.assertEqual(_hold(*percents)["deploymentPercent"]["value"], total)

    def test_percents_no_book_can_hold_are_refused(self) -> None:
        for percents in ((), (0, 0), (60, 60), (50, -10), (float("nan"),)):
            with self.assertRaises(ValueError):
                _hold(*percents)


if __name__ == "__main__":
    unittest.main()
