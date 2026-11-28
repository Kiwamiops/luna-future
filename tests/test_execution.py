import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from luna_futures import config
from luna_futures.execution import PaperBroker
from luna_futures.risk import Intent


START = config.PAPER_START_EQUITY  # modal awal paper (kini $50, dulu $1000)


def intent(symbol="BTCUSDT", side="long", qty=2.0, sl=95.0, tp=110.0):
    return Intent("TF_EMA_CROSS", symbol, side, qty, qty * 100.0, 100.0,
                  sl, tp, "test")


class TestPaperBroker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.b = PaperBroker(data_dir=self.tmp)

    def test_open_long_fill_and_fee(self):
        fill = self.b.open_position(intent(), best_bid=99.9, best_ask=100.0)
        slip = config.SLIPPAGE_BPS / 10000.0
        self.assertAlmostEqual(fill.price, 100.0 * (1 + slip))
        fee = 2.0 * fill.price * config.TAKER_FEE_RATE
        self.assertAlmostEqual(fill.fee, fee)
        self.assertAlmostEqual(self.b.cash, START - fee)
        self.assertEqual(len(self.b.positions), 1)

    def test_open_short_fill_at_bid(self):
        fill = self.b.open_position(intent(side="short", sl=105.0, tp=90.0),
                                    best_bid=100.0, best_ask=100.1)
        slip = config.SLIPPAGE_BPS / 10000.0
        self.assertAlmostEqual(fill.price, 100.0 * (1 - slip))

    def test_tp_close_long_accounting(self):
        self.b.open_position(intent(), best_bid=99.9, best_ask=100.0)
        closed = self.b.monitor({"BTCUSDT": 111.0})
        self.assertEqual(len(closed), 1)
        f = closed[0]
        self.assertEqual(f.reason, "TP")
        self.assertGreater(f.pnl, 0)
        # kas = modal awal - fee masuk + (gross - fee keluar); pnl bersih konsisten
        self.assertAlmostEqual(self.b.cash, START + f.pnl, places=6)
        self.assertAlmostEqual(self.b.realized_pnl, f.pnl)
        self.assertEqual(len(self.b.positions), 0)

    def test_sl_close_short(self):
        self.b.open_position(intent(side="short", sl=105.0, tp=90.0),
                             best_bid=100.0, best_ask=100.1)
        closed = self.b.monitor({"BTCUSDT": 106.0})
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].reason, "SL")
        self.assertLess(closed[0].pnl, 0)

    def test_no_trigger_inside_range(self):
        self.b.open_position(intent(), best_bid=99.9, best_ask=100.0)
        self.assertEqual(self.b.monitor({"BTCUSDT": 102.0}), [])
        self.assertEqual(len(self.b.positions), 1)

    def test_unrealized_signs(self):
        self.b.open_position(intent(), best_bid=99.9, best_ask=100.0)
        eq_up = self.b.equity({"BTCUSDT": 105.0})
        eq_dn = self.b.equity({"BTCUSDT": 95.0})
        self.assertGreater(eq_up, START - 1.0)
        self.assertLess(eq_dn, START)

    def test_reconcile_after_trades(self):
        self.b.open_position(intent(), best_bid=99.9, best_ask=100.0)
        self.b.open_position(intent(symbol="ETHUSDT"),
                             best_bid=49.9, best_ask=50.0)
        self.b.monitor({"BTCUSDT": 111.0})
        rec = self.b.reconcile()
        self.assertTrue(rec["ok"], rec)
        self.assertTrue(rec["positions_match"])

    def test_persistence_roundtrip(self):
        self.b.open_position(intent(), best_bid=99.9, best_ask=100.0)
        self.b.monitor({"BTCUSDT": 111.0})
        self.b.open_position(intent(symbol="SOLUSDT"),
                             best_bid=19.9, best_ask=20.0)
        self.b.save()
        b2 = PaperBroker(data_dir=self.tmp)
        self.assertAlmostEqual(b2.cash, self.b.cash)
        self.assertEqual(len(b2.positions), 1)
        self.assertTrue(b2.reconcile()["ok"])


if __name__ == "__main__":
    unittest.main()
