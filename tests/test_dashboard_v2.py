"""Tes dashboard v2: kontrol operator, rem yang dapat diatur, ambang
PROVEN, riwayat ekuitas, dan gerbang HTTP dashboard (kunci + kontrol)."""
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from luna_futures import config, dashboard
from luna_futures.engine import Engine
from luna_futures.execution import Fill
from luna_futures.market_data import SymbolBook
from luna_futures.risk import RiskEngine
from luna_futures.selection import PerformanceBook
from luna_futures.strategies import Signal


class FakeStrat:
    def __init__(self, name):
        self.name = name
        self.family = "Uji"


class TestRiskBrakeV2(unittest.TestCase):
    def test_set_daily_brake_changes_threshold(self):
        r = RiskEngine()
        r.update_day(100.0, now=1_700_000_000)
        r.set_daily_brake(0.03)
        # -4% hari ini: di bawah batas baru 3% -> rem aktif
        r.update_day(96.0, now=1_700_000_100)
        self.assertTrue(r.brake_active)

    def test_default_threshold_unchanged(self):
        r = RiskEngine()
        self.assertAlmostEqual(r.daily_brake_pct,
                               config.DAILY_DRAWDOWN_BRAKE)
        r.update_day(100.0, now=1_700_000_000)
        r.update_day(96.0, now=1_700_000_100)  # -4% > -5% default: aman
        self.assertFalse(r.brake_active)

    def test_set_daily_brake_validates_range(self):
        r = RiskEngine()
        with self.assertRaises(ValueError):
            r.set_daily_brake(0.9)
        with self.assertRaises(ValueError):
            r.set_daily_brake(0.0)

    def test_reset_brake_reanchors_day(self):
        r = RiskEngine()
        r.update_day(100.0, now=1_700_000_000)
        r.update_day(94.0, now=1_700_000_100)
        self.assertTrue(r.brake_active)
        r.reset_brake(94.0)
        self.assertFalse(r.brake_active)
        # dari jangkar baru, -1% tidak menyalakan rem lagi
        r.update_day(93.0, now=1_700_000_200)
        self.assertFalse(r.brake_active)


class TestSelectionProven(unittest.TestCase):
    def test_proven_at_30_trades(self):
        book = PerformanceBook([FakeStrat("TF_EMA_CROSS")])
        st = book.stats["TF_EMA_CROSS"]
        self.assertFalse(st.as_dict()["proven"])
        for i in range(29):
            book.record_close(Fill(time.time(), "CLOSE", i, "TF_EMA_CROSS",
                                   "BTCUSDT", "long", 1.0, 100.0, 0.0,
                                   "TP", 1.0))
        self.assertEqual(st.trades, 29)
        self.assertFalse(st.as_dict()["proven"])
        book.record_close(Fill(time.time(), "CLOSE", 99, "TF_EMA_CROSS",
                               "BTCUSDT", "long", 1.0, 100.0, 0.0, "TP", 1.0))
        self.assertEqual(st.trades, 30)
        self.assertTrue(st.as_dict()["proven"])


class TestProvenProfitability(unittest.TestCase):
    def _book(self, pnls):
        book = PerformanceBook([FakeStrat("TF_EMA_CROSS")])
        for i, p in enumerate(pnls):
            book.record_close(Fill(time.time(), "CLOSE", i, "TF_EMA_CROSS",
                                   "BTCUSDT", "long", 1.0, 100.0, 0.0,
                                   "TP", p))
        return book.stats["TF_EMA_CROSS"]

    def test_losing_strategy_not_proven(self):
        st = self._book([-1.0] * 30)
        self.assertEqual(st.trades, 30)
        self.assertFalse(st.proven)

    def test_low_profit_factor_not_proven(self):
        # PF = 10.5/10 = 1,05 < 1,1 meski expectancy > 0
        st = self._book([0.7] * 15 + [-1.0] * 10 + [0.0] * 5)
        self.assertGreater(st.expectancy, 0)
        self.assertFalse(st.proven)

    def test_profitable_strategy_proven(self):
        st = self._book([2.0] * 15 + [-1.0] * 15)
        self.assertTrue(st.proven)


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_dir = config.DATA_DIR
        config.DATA_DIR = self.tmp
        self.eng = Engine()

    def tearDown(self):
        config.DATA_DIR = self._old_dir


class TestEngineControl(EngineCase):
    def test_pause_toggle_and_persistence(self):
        res = self.eng._apply_control("pause", {"paused": True})
        self.assertTrue(res["ok"])
        self.assertTrue(self.eng.paused)
        self.assertTrue(os.path.exists(
            os.path.join(self.tmp, "control.json")))
        eng2 = Engine()
        self.assertTrue(eng2.paused)

    def test_submit_control_roundtrip(self):
        stop = threading.Event()

        def drain():
            while not stop.is_set():
                self.eng._drain_controls()
                time.sleep(0.02)

        t = threading.Thread(target=drain, daemon=True)
        t.start()
        try:
            res = self.eng.submit_control("pause", {"paused": True})
        finally:
            stop.set()
        self.assertTrue(res["ok"])
        self.assertTrue(self.eng.paused)

    def test_strategy_guard_last_active(self):
        names = list(self.eng.strategy_on)
        for n in names[:-1]:
            res = self.eng._apply_control("strategy",
                                          {"name": n, "on": False})
            self.assertTrue(res["ok"], res)
        res = self.eng._apply_control(
            "strategy", {"name": names[-1], "on": False})
        self.assertFalse(res["ok"])
        self.assertTrue(self.eng.strategy_on[names[-1]])
        res = self.eng._apply_control("strategy",
                                      {"name": "TIDAK_ADA", "on": True})
        self.assertFalse(res["ok"])

    def test_limit_control(self):
        res = self.eng._apply_control("limit", {"pct": 3})
        self.assertTrue(res["ok"])
        self.assertAlmostEqual(self.eng.risk.daily_brake_pct, 0.03)
        res = self.eng._apply_control("limit", {"pct": 42})
        self.assertFalse(res["ok"])

    def test_breaker_reset_control(self):
        self.eng.risk.brake_active = True
        res = self.eng._apply_control("breaker_reset", {})
        self.assertTrue(res["ok"])
        self.assertFalse(self.eng.risk.brake_active)

    def _book(self):
        book = SymbolBook("BTCUSDT")
        book.bids = [(99.9, 1.0)]
        book.asks = [(100.0, 1.0)]
        book.mark_price = 100.0
        return book

    def test_paused_blocks_entries(self):
        book = self._book()
        sig = Signal("TF_EMA_CROSS", "BTCUSDT", "long", 100.0, 95.0,
                     110.0, "uji")
        self.eng._process_signal(sig, book)
        self.assertEqual(len(self.eng.broker.positions), 1)
        # tutup dulu, lalu jeda: sinyal berikutnya tidak membuka posisi
        self.eng._apply_control("kill", {})
        self.eng._apply_control("pause", {"paused": True})
        self.eng._process_signal(sig, book)
        self.assertEqual(len(self.eng.broker.positions), 0)

    def test_strategy_off_blocks_entries(self):
        self.eng._apply_control("strategy",
                                {"name": "TF_EMA_CROSS", "on": False})
        sig = Signal("TF_EMA_CROSS", "BTCUSDT", "long", 100.0, 95.0,
                     110.0, "uji")
        self.eng._process_signal(sig, self._book())
        self.assertEqual(len(self.eng.broker.positions), 0)

    def test_close_and_kill_controls(self):
        book = self._book()
        sig = Signal("TF_EMA_CROSS", "BTCUSDT", "long", 100.0, 95.0,
                     110.0, "uji")
        self.eng._process_signal(sig, book)
        self.assertEqual(len(self.eng.broker.positions), 1)
        pid = next(iter(self.eng.broker.positions))
        res = self.eng._apply_control("close", {"id": pid})
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(self.eng.broker.positions), 0)
        res = self.eng._apply_control("close", {"id": 99999})
        self.assertFalse(res["ok"])
        # kill dalam keadaan datar: 0 tertutup, bot terjeda + terkunci
        res = self.eng._apply_control("kill", {})
        self.assertTrue(res["ok"])
        self.assertEqual(res["closed_count"], 0)
        self.assertTrue(self.eng.paused)
        self.assertTrue(self.eng.killed)
        # lanjut lagi membersihkan status killed
        self.eng._apply_control("pause", {"paused": False})
        self.assertFalse(self.eng.killed)

    def test_equity_history_roundtrip(self):
        self.eng._snapshot_equity(51.25)
        self.eng._snapshot_equity(49.5)
        self.assertEqual(len(self.eng.eq_hist), 2)
        self.assertAlmostEqual(self.eng.peak_equity, 51.25)
        eng2 = Engine()
        self.assertEqual(len(eng2.eq_hist), 2)
        self.assertAlmostEqual(eng2.eq_hist[-1][1], 49.5)

    def test_state_v2_fields(self):
        self.eng._build_state({}, self.eng.broker.cash)
        s = self.eng.state
        for key in ("start_equity", "peak_equity", "drawdown_pct",
                    "floating", "day_realized", "day_pnl", "wins", "losses",
                    "total_trades", "total_notional", "eff_leverage",
                    "exposure_pct", "max_positions", "paused", "killed",
                    "daily_limit_pct", "regime", "trades", "books",
                    "equity_hist", "engines", "exchanges"):
            self.assertIn(key, s, key)
        self.assertEqual(len(s["engines"]), 6)
        self.assertEqual(len(s["exchanges"]), 3)
        self.assertAlmostEqual(s["start_equity"],
                               config.PAPER_START_EQUITY)
        st = s["strategies"][0]
        self.assertIn("on", st)
        self.assertIn("proven", st)


class TestDashboardHTTP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        key_file = Path(self.tmp) / "dashboard.key"
        key_file.write_text("kunci-uji-123\n")
        self._old_key_file = dashboard.KEY_FILE
        self._old_cache = dashboard._key_cache
        dashboard.KEY_FILE = key_file
        dashboard._key_cache = None
        self.calls = []

        def handler(action, data):
            self.calls.append((action, data))
            return {"ok": True, "echo": action}

        self.server = dashboard.make_server(
            "127.0.0.1", 0, lambda: {"equity": 50.0}, handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        dashboard.KEY_FILE = self._old_key_file
        dashboard._key_cache = self._old_cache

    def _req(self, method, path, body=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body)
        if cookie:
            headers["Cookie"] = cookie
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        out = (resp.status, dict(resp.getheaders()), data)
        conn.close()
        return out

    def _login_cookie(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/login", body="k=kunci-uji-123",
                     headers={"Content-Type":
                              "application/x-www-form-urlencoded"})
        resp = conn.getresponse()
        resp.read()
        cookie = resp.getheader("Set-Cookie")
        conn.close()
        self.assertEqual(resp.status, 302)
        return cookie.split(";")[0]

    def test_gate_and_control_flow(self):
        # tanpa cookie: semua tertutup
        self.assertEqual(self._req("GET", "/api/state")[0], 401)
        self.assertEqual(self._req("GET", "/")[0], 401)
        self.assertEqual(
            self._req("POST", "/api/control/pause", {"paused": True})[0],
            401)
        # login salah -> 401
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/login", body="k=salah",
                     headers={"Content-Type":
                              "application/x-www-form-urlencoded"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 401)
        # login benar -> cookie membuka baca + kontrol
        cookie = self._login_cookie()
        status, _, data = self._req("GET", "/api/state", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["equity"], 50.0)
        status, _, data = self._req("POST", "/api/control/pause",
                                    {"paused": True}, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)["ok"])
        self.assertEqual(self.calls, [("pause", {"paused": True})])
        # bootstrap ?k= juga menanam cookie
        status, headers, _ = self._req("GET", "/?k=kunci-uji-123")
        self.assertEqual(status, 302)
        self.assertIn("Set-Cookie", headers)


if __name__ == "__main__":
    unittest.main()
