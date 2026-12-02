import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from luna_futures import config
from luna_futures.risk import RiskEngine
from luna_futures.strategies import Signal


def sig(symbol="BTCUSDT", side="long", entry=100.0, sl=98.0, tp=106.0):
    return Signal("TF_EMA_CROSS", symbol, side, entry, sl, tp, "test")


def pos(symbol="ETHUSDT", notional=100.0):
    return SimpleNamespace(symbol=symbol, notional=notional)


class TestRisk(unittest.TestCase):
    def setUp(self):
        self.r = RiskEngine()
        self.r.update_day(1000.0)

    def test_sizing_by_risk(self):
        d = self.r.evaluate(sig(), 1000.0, [])
        self.assertTrue(d.ok)
        # risiko $10 (1% dari 1000), jarak SL 2 -> qty 5, notional 500
        self.assertAlmostEqual(d.intent.qty, 5.0)
        self.assertAlmostEqual(d.intent.notional, 500.0)

    def test_per_symbol_cap(self):
        # Plafon produksi kini MAKS (125x, perintah user 3 Des 2026) —
        # mekanisme jepit diuji dengan plafon kecil khusus tes ini.
        old = config.PER_SYMBOL_EXPOSURE_CAP
        config.PER_SYMBOL_EXPOSURE_CAP = 0.6
        try:
            # SL 0,8% lolos gerbang biaya; ukuran risiko 1250 > plafon 600
            d = self.r.evaluate(sig(sl=99.2), 1000.0, [])
            self.assertTrue(d.ok)
            self.assertAlmostEqual(d.intent.notional,
                                   1000.0 * config.PER_SYMBOL_EXPOSURE_CAP)
        finally:
            config.PER_SYMBOL_EXPOSURE_CAP = old

    def test_cost_gate_rejects_tight_sl(self):
        # SL 0,3%: biaya 0,14% / 0,3% = 0,47R > 0,20R -> ditolak
        d = self.r.evaluate(sig(sl=99.7), 1000.0, [])
        self.assertFalse(d.ok)
        self.assertIn("biaya", d.reason)

    def test_cost_gate_accepts_wide_sl(self):
        d = self.r.evaluate(sig(sl=99.0), 1000.0, [])   # SL 1% -> 0,14R
        self.assertTrue(d.ok)

    def test_total_leverage_cap(self):
        # Plafon produksi kini MAKS (125x, perintah user 3 Des 2026) —
        # mekanisme diuji dengan plafon 3x khusus tes ini.
        old = config.MAX_TOTAL_LEVERAGE
        config.MAX_TOTAL_LEVERAGE = 3.0
        try:
            existing = [pos("ETHUSDT", 2900.0)]
            d = self.r.evaluate(sig(), 1000.0, existing)
            self.assertTrue(d.ok)
            self.assertAlmostEqual(d.intent.notional, 100.0)  # sisa ruang 3000-2900
        finally:
            config.MAX_TOTAL_LEVERAGE = old

    def test_max_concurrent_positions(self):
        existing = [pos(f"S{i}", 10.0) for i in range(
            config.MAX_CONCURRENT_POSITIONS)]
        d = self.r.evaluate(sig(), 1000.0, existing)
        self.assertFalse(d.ok)

    def test_one_position_per_symbol(self):
        d = self.r.evaluate(sig(), 1000.0, [pos("BTCUSDT", 50.0)])
        self.assertFalse(d.ok)

    def test_min_notional_reject(self):
        d = self.r.evaluate(sig(entry=100.0, sl=50.0, tp=400.0), 100.0, [])
        self.assertFalse(d.ok)  # qty 0.02 -> notional 2 < 5

    def test_daily_drawdown_brake(self):
        self.r.update_day(1000.0)
        self.assertFalse(self.r.brake_active)
        self.r.update_day(949.0)  # -5.1%
        self.assertTrue(self.r.brake_active)
        d = self.r.evaluate(sig(), 949.0, [])
        self.assertFalse(d.ok)

    def test_brake_resets_next_day(self):
        t1 = 1_700_000_000  # 2023-11-14 22:13 UTC
        self.r.update_day(1000.0, now=t1)
        self.r.update_day(940.0, now=t1 + 600)   # hari sama, -6%
        self.assertTrue(self.r.brake_active)
        self.r.update_day(940.0, now=t1 + 90000)  # hari berikutnya
        self.assertFalse(self.r.brake_active)


if __name__ == "__main__":
    unittest.main()
