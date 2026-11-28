"""Uji 4 strategi baru (BO_DONCHIAN, LS_SWEEP, MOM_ROC, VOL_SQUEEZE),
aturan umum (konflik arah lintas strategi, batas & risiko per strategi),
dan trailing stop PaperBroker. Data candle sintetis deterministik.
"""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from luna_futures import analysis, config
from luna_futures.execution import PaperBroker
from luna_futures.risk import Intent, RiskEngine
from luna_futures.strategies import (DonchianBreakout, LiquiditySweep,
                                     MomentumROC, Signal, VolatilitySqueeze)

TF = 900_000  # 15m dalam ms


def mk(closes, highs=None, lows=None, vols=None, opens=None):
    out = []
    for i, c in enumerate(closes):
        out.append({
            "t": i * TF,
            "o": opens[i] if opens else (closes[i - 1] if i else c),
            "h": highs[i] if highs else c * 1.001,
            "l": lows[i] if lows else c * 0.999,
            "c": c,
            "v": vols[i] if vols else 100.0,
        })
    return out


def snap(symbol, c15, price=None):
    return analysis.Snapshot(
        symbol=symbol,
        price=price if price is not None else c15[-1]["c"],
        atr14=analysis.atr(c15, 14))


class TestDonchian(unittest.TestCase):
    def setUp(self):
        self.s = DonchianBreakout()
        base = mk([100.0] * 45, highs=[101.0] * 45, lows=[99.0] * 45)

    def _series(self, last_close, last_vol, last_high=None, last_low=None):
        c = mk([100.0] * 45, highs=[101.0] * 45, lows=[99.0] * 45)
        c.append({"t": 45 * TF, "o": 100.0,
                  "h": last_high if last_high else last_close * 1.005,
                  "l": last_low if last_low else last_close * 0.995,
                  "c": last_close, "v": last_vol})
        return c

    def test_long_breakout_with_volume(self):
        c = self._series(103.0, 400.0)
        sig = self.s.evaluate("BTCUSDT", snap("BTCUSDT", c), c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "long")
        self.assertEqual(sig.strategy, "BO_DONCHIAN")
        self.assertLess(sig.sl_price, 103.0)
        # SL terdekat: 1,5xATR (~100) mengalahkan sisi channel (99)
        self.assertGreater(sig.sl_price, 99.0)
        self.assertEqual(sig.trailing_atr_mult, config.BO_TRAIL_ATR_MULT)

    def test_no_volume_no_signal(self):
        c = self._series(103.0, 100.0)
        self.assertIsNone(self.s.evaluate("BTCUSDT", snap("BTCUSDT", c), c, []))

    def test_short_breakout(self):
        c = self._series(97.0, 400.0)
        sig = self.s.evaluate("BTCUSDT", snap("BTCUSDT", c), c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "short")
        self.assertGreater(sig.sl_price, 97.0)
        self.assertLess(sig.sl_price, 101.0)


class TestLiquiditySweep(unittest.TestCase):
    def setUp(self):
        self.s = LiquiditySweep()

    def _base(self):
        closes = [100.0] * 31
        highs = [101.0] * 31
        lows = [99.0] * 31
        opens = [100.0] * 31
        highs[10] = 110.0          # pivot high (5 kiri/kanan lebih rendah)
        lows[20] = 90.0            # pivot low
        return closes, highs, lows, opens

    def test_sweep_up_gives_short(self):
        closes, highs, lows, opens = self._base()
        closes[30], highs[30], lows[30], opens[30] = 105.0, 112.0, 103.0, 104.0
        c = mk(closes, highs, lows, opens=opens)
        sig = self.s.evaluate("ETHUSDT", snap("ETHUSDT", c), c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "short")
        self.assertGreater(sig.sl_price, 112.0)      # di luar ujung wick
        self.assertAlmostEqual(sig.tp_price, 90.0)   # sisi range berlawanan

    def test_close_stays_above_no_signal(self):
        closes, highs, lows, opens = self._base()
        closes[30], highs[30], lows[30], opens[30] = 111.0, 112.0, 103.0, 104.0
        c = mk(closes, highs, lows, opens=opens)
        self.assertIsNone(self.s.evaluate("ETHUSDT", snap("ETHUSDT", c), c, []))

    def test_sweep_down_gives_long(self):
        closes, highs, lows, opens = self._base()
        closes[30], highs[30], lows[30], opens[30] = 95.0, 97.0, 88.0, 96.0
        c = mk(closes, highs, lows, opens=opens)
        sig = self.s.evaluate("ETHUSDT", snap("ETHUSDT", c), c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "long")
        self.assertLess(sig.sl_price, 88.0)
        self.assertAlmostEqual(sig.tp_price, 110.0)


def _h1(start, slope, n=60):
    closes = [start + slope * i for i in range(n)]
    vols = [100.0 + 10.0 * i for i in range(n)]   # volume naik
    return mk(closes, vols=vols)


class TestMomentumROC(unittest.TestCase):
    def setUp(self):
        self.s = MomentumROC()
        self.series = {
            "AAA": (None, _h1(100.0, 1.0)),    # ROC24 ~ +17,8%
            "BBB": (None, _h1(100.0, 0.6)),    # ~ +11,9%
            "CCC": (None, _h1(100.0, 0.3)),    # ~ +6,5%
            "DDD": (None, _h1(200.0, -0.3)),   # ~ -3,8%
            "EEE": (None, _h1(200.0, -0.6)),   # ~ -8,0%
            "FFF": (None, _h1(200.0, -1.0)),   # ~ -14,5%
        }
        self.snaps = {sym: analysis.Snapshot(symbol=sym, price=h[-1]["c"],
                                             atr14=1.0)
                      for sym, (_, h) in self.series.items()}

    def test_entries_top3_bottom3(self):
        entries, exits = self.s.evaluate_portfolio(self.snaps, self.series, [])
        got = {e.symbol: e.side for e in entries}
        self.assertEqual(got, {"AAA": "long", "BBB": "long", "CCC": "long",
                               "DDD": "short", "EEE": "short",
                               "FFF": "short"})
        self.assertEqual(exits, [])
        for e in entries:
            self.assertEqual(e.strategy, "MOM_ROC")
            if e.side == "long":
                self.assertLess(e.sl_price, e.entry_ref)
            else:
                self.assertGreater(e.sl_price, e.entry_ref)

    def test_exit_when_out_of_top6(self):
        series = dict(self.series)
        series["GGG"] = (None, _h1(100.0, 0.0))     # ROC 0 — di luar 6 besar
        snaps = dict(self.snaps)
        snaps["GGG"] = analysis.Snapshot(symbol="GGG", price=100.0, atr14=1.0)
        pos = [SimpleNamespace(strategy="MOM_ROC", symbol="GGG",
                               side="long", notional=10.0)]
        entries, exits = self.s.evaluate_portfolio(snaps, series, pos)
        self.assertEqual([c.symbol for c in exits], ["GGG"])

    def test_exit_when_roc_weakens(self):
        # AAA tetap peringkat 1, tapi ROC-nya tinggal ~10% dari 30% saat masuk
        series = {
            "AAA": (None, _h1(100.0, 0.4878)),   # ROC24 ~ +10%
            "BBB": (None, _h1(100.0, 0.25)),
            "CCC": (None, _h1(100.0, 0.1)),
            "DDD": (None, _h1(200.0, -0.1)),
            "EEE": (None, _h1(200.0, -0.25)),
            "FFF": (None, _h1(200.0, -0.4)),
        }
        snaps = {sym: analysis.Snapshot(symbol=sym, price=h[-1]["c"],
                                        atr14=1.0)
                 for sym, (_, h) in series.items()}
        self.s.entry_roc["AAA"] = 0.30
        pos = [SimpleNamespace(strategy="MOM_ROC", symbol="AAA",
                               side="long", notional=10.0)]
        entries, exits = self.s.evaluate_portfolio(snaps, series, pos)
        self.assertEqual([c.symbol for c in exits], ["AAA"])
        self.assertIn("melemah", exits[0].reason)

    def test_atr_filter_skips_top_and_fills_next(self):
        # AAA peringkat 1 ROC tapi ATR 3% harga (> 2,5%): tersaring dari
        # ranking, slot long ketiga diisi GGG (peringkat berikutnya).
        series = dict(self.series)
        series["GGG"] = (None, _h1(100.0, 0.15))    # ROC24 ~ +3,2%
        snaps = {sym: analysis.Snapshot(symbol=sym, price=h[-1]["c"],
                                        atr14=1.0)
                 for sym, (_, h) in series.items()}
        price_aaa = series["AAA"][1][-1]["c"]
        snaps["AAA"] = analysis.Snapshot(symbol="AAA", price=price_aaa,
                                         atr14=0.03 * price_aaa)
        entries, exits = self.s.evaluate_portfolio(snaps, series, [])
        got = {e.symbol: e.side for e in entries}
        self.assertEqual(got, {"BBB": "long", "CCC": "long", "GGG": "long",
                               "DDD": "short", "EEE": "short",
                               "FFF": "short"})
        self.assertEqual(exits, [])
        self.assertEqual(self.s.last_atr_filtered, 1)

    def test_atr_filter_keeps_open_position(self):
        # Posisi terbuka di AAA (ATR tinggi, tetap peringkat 1 ROC):
        # filter TIDAK menutupnya dan tidak menerbitkan entry duplikat.
        snaps = dict(self.snaps)
        price_aaa = self.series["AAA"][1][-1]["c"]
        snaps["AAA"] = analysis.Snapshot(symbol="AAA", price=price_aaa,
                                         atr14=0.03 * price_aaa)
        pos = [SimpleNamespace(strategy="MOM_ROC", symbol="AAA",
                               side="long", notional=10.0)]
        entries, exits = self.s.evaluate_portfolio(snaps, self.series, pos)
        self.assertEqual(exits, [])
        self.assertNotIn("AAA", {e.symbol for e in entries})
        self.assertEqual(self.s.last_atr_filtered, 0)


class TestVolSqueeze(unittest.TestCase):
    def setUp(self):
        self.s = VolatilitySqueeze()

    def _flat(self, n=45):
        return mk([100.0] * n, highs=[100.3] * n, lows=[99.7] * n)

    def test_release_up_gives_long(self):
        c = self._flat()
        c.append({"t": 45 * TF, "o": 100.0, "h": 106.0, "l": 99.8,
                  "c": 105.0, "v": 500.0})
        sig = self.s.evaluate("SOLUSDT", snap("SOLUSDT", c), c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "long")
        self.assertLess(sig.sl_price, 105.0)

    def test_still_squeezed_no_signal(self):
        c = self._flat(46)
        self.assertIsNone(self.s.evaluate("SOLUSDT", snap("SOLUSDT", c), c, []))


class TestRiskGuardsBaru(unittest.TestCase):
    def setUp(self):
        self.r = RiskEngine()
        self.r.update_day(1000.0)

    @staticmethod
    def _pos(symbol, strategy, side, notional=10.0):
        return SimpleNamespace(symbol=symbol, strategy=strategy,
                               side=side, notional=notional)

    def test_konflik_arah_lintas_strategi(self):
        existing = [self._pos("BTCUSDT", "TF_EMA_CROSS", "long")]
        s = Signal("BO_DONCHIAN", "BTCUSDT", "short", 100.0, 105.0, 90.0, "t")
        d = self.r.evaluate(s, 1000.0, existing)
        self.assertFalse(d.ok)
        self.assertIn("konflik arah", d.reason)

    def test_satu_simbol_satu_posisi_tetap_berlaku(self):
        existing = [self._pos("BTCUSDT", "TF_EMA_CROSS", "long")]
        s = Signal("BO_DONCHIAN", "BTCUSDT", "long", 100.0, 95.0, 115.0, "t")
        d = self.r.evaluate(s, 1000.0, existing)
        self.assertFalse(d.ok)

    def test_plafon_posisi_per_strategi(self):
        old = config.MAX_CONCURRENT_POSITIONS
        config.MAX_CONCURRENT_POSITIONS = 99   # isolasi dari plafon global
        try:
            existing = [self._pos(f"S{i}USDT", "MOM_ROC", "long")
                        for i in range(config.STRATEGY_MAX_POSITIONS["MOM_ROC"])]
            s = Signal("MOM_ROC", "NEWUSDT", "long", 100.0, 95.0, 130.0, "t")
            d = self.r.evaluate(s, 1000.0, existing)
            self.assertFalse(d.ok)
            self.assertIn("MOM_ROC", d.reason)
        finally:
            config.MAX_CONCURRENT_POSITIONS = old

    def test_risiko_per_strategi_dan_trailing_terus(self):
        s = Signal("MOM_ROC", "BTCUSDT", "long", 100.0, 98.0, 112.0, "t")
        d = self.r.evaluate(s, 1000.0, [])
        self.assertTrue(d.ok)
        # risiko MOM 0,5% (setengah global): $5 / jarak SL 2 -> qty 2,5
        self.assertAlmostEqual(d.intent.qty, 2.5)
        s2 = Signal("BO_DONCHIAN", "BTCUSDT", "long", 100.0, 95.0, 130.0,
                    "t", 0.0, config.BO_TRAIL_ATR_MULT)
        d2 = self.r.evaluate(s2, 1000.0, [])
        self.assertTrue(d2.ok)
        self.assertEqual(d2.intent.trailing_atr_mult,
                         config.BO_TRAIL_ATR_MULT)


class TestTrailingStop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.b = PaperBroker(data_dir=self.tmp)

    def _open(self, trail):
        it = Intent("BO_DONCHIAN", "BTCUSDT", "long", 1.0, 100.0, 100.0,
                    95.0, 200.0, "test", trailing_atr_mult=trail)
        return self.b.open_position(it, best_bid=99.9, best_ask=100.0)

    def test_trailing_mengunci_profit(self):
        self._open(2.0)
        atrs = {"BTCUSDT": 2.0}   # jarak trailing 4
        self.assertEqual(self.b.monitor({"BTCUSDT": 110.0}, atrs), [])
        closed = self.b.monitor({"BTCUSDT": 105.0}, atrs)  # di bawah 110-4
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].reason, "TRAIL")
        self.assertGreater(closed[0].pnl, 0)

    def test_sl_asli_bila_trailing_lebih_longgar(self):
        self._open(10.0)          # jarak trailing 20 -> SL asli 95 yang aktif
        closed = self.b.monitor({"BTCUSDT": 94.0}, {"BTCUSDT": 2.0})
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].reason, "SL")

    def test_tanpa_atr_trailing_diam(self):
        self._open(2.0)
        self.assertEqual(self.b.monitor({"BTCUSDT": 105.0}), [])
        self.assertEqual(len(self.b.positions), 1)


if __name__ == "__main__":
    unittest.main()
