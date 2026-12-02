"""Tes 4 strategi tambahan (2 Des 2026): ORDER_FLOW, FUNDING, STAT_ARB, HYBRID,
plus helper aliran order di SymbolBook."""
import math
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from luna_futures import analysis, config
from luna_futures.engine import Engine
from luna_futures.market_data import SymbolBook
from luna_futures.strategies import (Capitulation, FundingFade,
                                     HybridConsensus, OIMomentum, OrderFlow,
                                     Signal, StatArb, default_strategies)


def candles(n=80, base=100.0, up=True, step=0.0):
    out = []
    for i in range(n):
        c = base + i * step
        out.append({"t": i * 900_000, "o": c - 0.1 if up else c + 0.1,
                    "h": c + 0.5, "l": c - 0.5, "c": c, "v": 10.0})
    return out


def snap_for(c15, **extra):
    s = analysis.analyze("TESTUSDT", c15)
    s.extra.update(extra)
    return s


class TestFlowHelpers(unittest.TestCase):
    def test_flow_delta_and_imbalance(self):
        b = SymbolBook("X")
        now = 1_700_000_000.0
        ms = now * 1000
        b.add_trade(100.0, 3.0, ms, False)       # taker buy 300
        b.add_trade(100.0, 1.0, ms, True)        # taker sell 100
        d, minutes, total = b.flow_delta(15, now=now)
        self.assertAlmostEqual(d, 0.5)
        self.assertEqual(minutes, 1)
        self.assertAlmostEqual(total, 400.0)
        b.bids = [(100.0, 3.0)]
        b.asks = [(101.0, 1.0)]
        self.assertAlmostEqual(b.depth_imbalance(10),
                               (300 - 101) / (300 + 101))

    def test_empty(self):
        b = SymbolBook("X")
        self.assertEqual(b.flow_delta(15), (None, 0, 0.0))
        self.assertIsNone(b.depth_imbalance())


class TestOrderFlow(unittest.TestCase):
    def setUp(self):
        self.c = candles(80, up=True, step=0.05)
        self.good = dict(imbalance=0.4, delta=0.3, flow_minutes=14,
                         flow_quote=500_000.0)

    def test_long(self):
        sig = OrderFlow().evaluate("X", snap_for(self.c, **self.good),
                                   self.c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "long")
        self.assertLess(sig.sl_price, sig.entry_ref)

    def test_no_signal_without_flow_history(self):
        ex = dict(self.good, flow_minutes=3)
        self.assertIsNone(OrderFlow().evaluate(
            "X", snap_for(self.c, **ex), self.c, []))

    def test_no_signal_when_delta_disagrees(self):
        ex = dict(self.good, delta=-0.3)
        self.assertIsNone(OrderFlow().evaluate(
            "X", snap_for(self.c, **ex), self.c, []))

    def test_short(self):
        c = candles(80, up=False, step=-0.05)
        ex = dict(imbalance=-0.4, delta=-0.3, flow_minutes=14,
                  flow_quote=500_000.0)
        sig = OrderFlow().evaluate("X", snap_for(c, **ex), c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "short")


class TestFunding(unittest.TestCase):
    def test_short_on_crowded_longs_after_crack(self):
        c = candles(80, up=False, step=-0.05)     # candle turun, harga < EMA20
        sig = FundingFade().evaluate(
            "X", snap_for(c, funding=0.0006), c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "short")

    def test_long_on_crowded_shorts_after_recovery(self):
        c = candles(80, up=True, step=0.05)
        sig = FundingFade().evaluate(
            "X", snap_for(c, funding=-0.0006), c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "long")

    def test_normal_funding_ignored(self):
        c = candles(80, up=False, step=-0.05)
        self.assertIsNone(FundingFade().evaluate(
            "X", snap_for(c, funding=0.0001), c, []))

    def test_no_entry_without_price_confirmation(self):
        c = candles(80, up=True, step=0.05)       # naik: jangan fade dulu
        self.assertIsNone(FundingFade().evaluate(
            "X", snap_for(c, funding=0.0006), c, []))


def spike_candles(kind):
    """40 candle tenang lalu satu candle kapitulasi (kind: 'long' | 'short')."""
    c = []
    for i in range(40):
        p = 100.0 + (i % 3) * 0.1
        c.append({"t": i * 900_000, "o": p, "h": p + 0.3, "l": p - 0.3,
                  "c": p + 0.05, "v": 10.0})
    if kind == "long":    # turun tajam, ditolak dari bawah
        c.append({"t": 40 * 900_000, "o": 100.0, "h": 100.2, "l": 96.0,
                  "c": 99.6, "v": 80.0})
    else:                 # naik tajam, ditolak dari atas
        c.append({"t": 40 * 900_000, "o": 100.0, "h": 104.0, "l": 99.8,
                  "c": 100.4, "v": 80.0})
    return c


class TestCapitulation(unittest.TestCase):
    def _snap(self, c, rsi):
        s = analysis.analyze("X", c)
        s.rsi14 = rsi
        s.price = c[-1]["c"]
        return s

    def test_long_after_capitulation(self):
        c = spike_candles("long")
        sig = Capitulation().evaluate("X", self._snap(c, 22.0), c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "long")
        self.assertLess(sig.sl_price, sig.entry_ref)
        self.assertGreater(sig.sl_price, 96.0)     # di tengah wick, bukan di ujung
        self.assertGreater(sig.tp_price, sig.entry_ref)

    def test_short_after_euphoria(self):
        c = spike_candles("short")
        sig = Capitulation().evaluate("X", self._snap(c, 80.0), c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "short")

    def test_requires_volume_and_rsi(self):
        c = spike_candles("long")
        self.assertIsNone(Capitulation().evaluate(
            "X", self._snap(c, 55.0), c, []))           # RSI netral
        c[-1]["v"] = 12.0
        self.assertIsNone(Capitulation().evaluate(
            "X", self._snap(c, 22.0), c, []))           # volume biasa


class TestOIMomentum(unittest.TestCase):
    def _c(self, up=True):
        c = candles(80, up=up, step=0.05 if up else -0.05)
        last = c[-1]
        if up:
            last["o"], last["c"], last["h"] = last["c"] - 1.2, last["c"], last["c"] + 0.1
        else:
            last["o"], last["c"], last["l"] = last["c"] + 1.2, last["c"], last["c"] - 0.1
        return c

    def test_long_with_oi_surge(self):
        c = self._c(True)
        sig = OIMomentum().evaluate("X", snap_for(c, oi_change=3.5), c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "long")

    def test_short_with_oi_surge(self):
        c = self._c(False)
        sig = OIMomentum().evaluate("X", snap_for(c, oi_change=3.5), c, [])
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "short")

    def test_no_signal_without_oi_growth_or_history(self):
        c = self._c(True)
        self.assertIsNone(OIMomentum().evaluate(
            "X", snap_for(c, oi_change=0.5), c, []))
        self.assertIsNone(OIMomentum().evaluate(
            "X", snap_for(c, oi_change=None), c, []))


class TestOIHistory(unittest.TestCase):
    def test_oi_change_pct(self):
        b = SymbolBook("X")
        now = 1_700_000_000.0
        b.record_oi(1000.0, now - 3600)
        b.record_oi(1030.0, now - 1800)
        b.record_oi(1050.0, now)
        self.assertAlmostEqual(b.oi_change_pct(3600, now=now), 5.0)

    def test_none_when_history_too_short(self):
        b = SymbolBook("X")
        now = 1_700_000_000.0
        b.record_oi(1000.0, now - 60)
        b.record_oi(1010.0, now)
        self.assertIsNone(b.oi_change_pct(3600, now=now))


def mk(strategy, side, ts, entry=100.0, sl=98.0, tp=104.0):
    return Signal(strategy, "X", side, entry, sl, tp, "t", ts)


class TestHybrid(unittest.TestCase):
    def setUp(self):
        self.h = HybridConsensus()
        self.snap = SimpleNamespace(price=100.0, htf_trend="flat")
        self.now = 1_700_000_000.0

    def test_consensus_fires(self):
        r = [mk("TF_EMA_CROSS", "long", self.now - 600),
             mk("BO_DONCHIAN", "long", self.now - 60, sl=97.0, tp=106.0)]
        sig = self.h.evaluate_ensemble("X", self.snap, r, self.now)
        self.assertIsNotNone(sig)
        self.assertEqual(sig.side, "long")
        self.assertAlmostEqual(100.0 - sig.sl_price, 3.0)   # SL terlebar

    def test_single_strategy_not_enough(self):
        r = [mk("TF_EMA_CROSS", "long", self.now - 60),
             mk("TF_EMA_CROSS", "long", self.now - 30)]
        self.assertIsNone(self.h.evaluate_ensemble("X", self.snap, r, self.now))

    def test_conflict_blocks(self):
        r = [mk("TF_EMA_CROSS", "long", self.now - 60),
             mk("BO_DONCHIAN", "long", self.now - 50),
             mk("MR_RSI_BB", "short", self.now - 40)]
        self.assertIsNone(self.h.evaluate_ensemble("X", self.snap, r, self.now))

    def test_stale_ignored_and_htf_filter(self):
        old = [mk("TF_EMA_CROSS", "long", self.now - 7200),
               mk("BO_DONCHIAN", "long", self.now - 7000)]
        self.assertIsNone(self.h.evaluate_ensemble("X", self.snap, old, self.now))
        fresh = [mk("TF_EMA_CROSS", "long", self.now - 60),
                 mk("BO_DONCHIAN", "long", self.now - 50)]
        down = SimpleNamespace(price=100.0, htf_trend="down")
        self.assertIsNone(self.h.evaluate_ensemble("X", down, fresh, self.now))


def series(n, f):
    return [{"t": i * 3_600_000, "o": f(i), "h": f(i) * 1.004,
             "l": f(i) * 0.996, "c": f(i), "v": 1.0} for i in range(n)]


class TestStatArb(unittest.TestCase):
    def build(self, last_jump):
        n = config.SA_LOOKBACK_H + 2
        base = lambda i: 100 * math.exp(0.02 * math.sin(i / 3.0))
        a = series(n, lambda i: base(i) * (1.0 + (last_jump if i == n - 1 else 0.0)))
        b = series(n, lambda i: 50 * math.exp(0.02 * math.sin(i / 3.0)
                                              + 0.003 * math.sin(i * 1.7)))
        # dua simbol pengisi tak berkorelasi agar jumlah simbol memadai
        c = series(n, lambda i: 10 + (i % 7) * 0.3)
        d = series(n, lambda i: 20 + (i % 5) * 0.5)
        return {"AAAUSDT": ([], a), "BBBUSDT": ([], b),
                "CCCUSDT": ([], c), "DDDUSDT": ([], d)}

    def test_entry_two_legs_opposite_sides(self):
        sa = StatArb()
        entries, exits = sa.evaluate_portfolio({}, self.build(0.05), [])
        self.assertEqual(exits, [])
        self.assertEqual(len(entries), 2)
        sides = {e.symbol: e.side for e in entries}
        self.assertEqual(sides["AAAUSDT"], "short")   # A mahal
        self.assertEqual(sides["BBBUSDT"], "long")
        self.assertEqual(entries[0].group, entries[1].group)
        for e in entries:
            self.assertNotEqual(e.sl_price, e.entry_ref)

    def test_no_entry_when_spread_normal(self):
        entries, _ = StatArb().evaluate_portfolio({}, self.build(0.0), [])
        self.assertEqual(entries, [])

    def _held(self, ts=None):
        ts = ts or time.time()
        pa = SimpleNamespace(symbol="AAAUSDT", strategy="STAT_ARB",
                             side="short", opened_ts=ts)
        pb = SimpleNamespace(symbol="BBBUSDT", strategy="STAT_ARB",
                             side="long", opened_ts=ts)
        return [pa, pb]

    def test_exit_when_converged(self):
        sa = StatArb()
        sa.pairs = {"AAAUSDT": "BBBUSDT", "BBBUSDT": "AAAUSDT"}
        sa.spread_z = lambda ca, cb: (0.1, 0.0)
        _, exits = sa.evaluate_portfolio({}, self.build(0.0), self._held())
        self.assertEqual({e.symbol for e in exits}, {"AAAUSDT", "BBBUSDT"})
        self.assertIn("normal", exits[0].reason)

    def test_exit_on_extreme_spread(self):
        sa = StatArb()
        sa.pairs = {"AAAUSDT": "BBBUSDT", "BBBUSDT": "AAAUSDT"}
        _, exits = sa.evaluate_portfolio({}, self.build(0.05), self._held())
        self.assertEqual({e.symbol for e in exits}, {"AAAUSDT", "BBBUSDT"})
        self.assertIn("ekstrem", exits[0].reason)

    def test_orphan_pair_closed(self):
        # pair tidak dikenal (mis. setelah restart) -> ditutup
        _, exits = StatArb().evaluate_portfolio(
            {}, self.build(0.0), self._held())
        self.assertEqual({e.symbol for e in exits}, {"AAAUSDT", "BBBUSDT"})

    def test_max_hold(self):
        sa = StatArb()
        sa.pairs = {"AAAUSDT": "BBBUSDT", "BBBUSDT": "AAAUSDT"}
        old = time.time() - config.SA_MAX_HOLD_SEC - 10
        pa = SimpleNamespace(symbol="AAAUSDT", strategy="STAT_ARB",
                             side="short", opened_ts=old)
        pb = SimpleNamespace(symbol="BBBUSDT", strategy="STAT_ARB",
                             side="long", opened_ts=old)
        _, exits = sa.evaluate_portfolio({}, self.build(0.03), [pa, pb])
        self.assertTrue(any("tahan" in e.reason for e in exits))


class TestEngineWiring(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = config.DATA_DIR
        config.DATA_DIR = self.tmp
        self.eng = Engine()

    def tearDown(self):
        config.DATA_DIR = self._old

    def test_ten_strategies_registered(self):
        names = [s.name for s in default_strategies()]
        self.assertEqual(len(names), 10)
        for n in ("ORDER_FLOW", "FUNDING", "OI_MOMENTUM", "CAPITULATION",
                  "STAT_ARB", "HYBRID"):
            self.assertIn(n, self.eng.strategy_on)
            self.assertIn(n, config.STRATEGY_RISK_PCT)
            self.assertIn(n, config.STRATEGY_MAX_POSITIONS)

    def _book(self, sym, price):
        b = SymbolBook(sym)
        b.last_price = b.mark_price = price
        b.bids = [(price * 0.9995, 100.0)]
        b.asks = [(price * 1.0005, 100.0)]
        self.eng.md.books[sym] = b
        return b

    def test_pair_opens_both_legs_or_none(self):
        self._book("AAAUSDT", 100.0)
        self._book("BBBUSDT", 50.0)
        sigs = [Signal("STAT_ARB", "AAAUSDT", "short", 100.0, 103.0, 94.0,
                       "t", group="AAAUSDT/BBBUSDT"),
                Signal("STAT_ARB", "BBBUSDT", "long", 50.0, 47.0, 56.0,
                       "t", group="AAAUSDT/BBBUSDT")]
        self.eng._process_group(sigs)
        syms = {p.symbol for p in self.eng.broker.positions.values()}
        self.assertEqual(syms, {"AAAUSDT", "BBBUSDT"})

    def test_pair_rejected_leg_blocks_both(self):
        self._book("AAAUSDT", 100.0)
        self._book("BBBUSDT", 50.0)
        sigs = [Signal("STAT_ARB", "AAAUSDT", "short", 100.0, 103.0, 94.0,
                       "t", group="g"),
                Signal("STAT_ARB", "BBBUSDT", "long", 50.0, 49.9, 56.0,
                       "t", group="g")]   # SL 0,2% -> gerbang biaya menolak
        self.eng._process_group(sigs)
        self.assertEqual(len(self.eng.broker.positions), 0)


if __name__ == "__main__":
    unittest.main()
