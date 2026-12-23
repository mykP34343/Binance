import unittest

from aetherforge.portfolio import IsolatedPortfolio


class PortfolioTests(unittest.TestCase):
    def test_strategies_get_fixed_isolated_allocations(self):
        portfolio = IsolatedPortfolio(
            10_000,
            [("strategy-a", 0.6), ("strategy-b", 0.3)],
        )
        portfolio.record_pnl("strategy-a", 100)

        snapshot = portfolio.snapshot()
        self.assertEqual(snapshot["strategies"]["strategy-a"]["equity"], 6_100)
        self.assertEqual(snapshot["strategies"]["strategy-b"]["equity"], 3_000)
        self.assertEqual(snapshot["unallocated_equity"], 1_000)

    def test_reservation_cannot_borrow_from_another_strategy(self):
        portfolio = IsolatedPortfolio(1_000, [("small", 0.2), ("large", 0.8)])

        with self.assertRaisesRegex(ValueError, "available equity"):
            portfolio.reserve("small", 201)
        portfolio.reserve("small", 200)
        with self.assertRaisesRegex(ValueError, "reserved capital"):
            portfolio.record_pnl("small", -1)

    def test_allocations_reject_overcommit_and_duplicate_ids(self):
        with self.assertRaisesRegex(ValueError, "cannot exceed"):
            IsolatedPortfolio(100, [("a", 0.7), ("b", 0.4)])
        with self.assertRaisesRegex(ValueError, "unique"):
            IsolatedPortfolio(100, [("a", 0.2), ("a", 0.3)])

    def test_reserved_capital_must_be_released_before_loss_consumes_it(self):
        portfolio = IsolatedPortfolio(1_000, [("a", 1.0)])
        portfolio.reserve("a", 400)
        with self.assertRaisesRegex(ValueError, "reserved capital"):
            portfolio.record_pnl("a", -700)
        portfolio.release("a", 400)
        portfolio.record_pnl("a", -700)

        self.assertEqual(portfolio.wallet("a").equity, 300)


if __name__ == "__main__":
    unittest.main()
