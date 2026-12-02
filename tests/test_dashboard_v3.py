"""Tes dashboard v3: agregasi kalender PnL dari ledger (bucket hari
Asia/Jayapura), kalender event makro (tampilan saja), panel berita
kontrak final kolektor, sparkline posisi, dan isi halaman v3."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from luna_futures import config, dashboard, macro_calendar

WIT = ZoneInfo("Asia/Jayapura")


def _ts(y, mo, d, h, mi=0):
    """Epoch detik untuk waktu UTC tertentu."""
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp()


def _fill(ts, pnl, kind="CLOSE", strategy="BO_DONCHIAN", symbol="ADAUSDT",
          side="short", reason="TP"):
    return {"ts": ts, "kind": kind, "position_id": 1, "strategy": strategy,
            "symbol": symbol, "side": side, "qty": 1.0, "price": 1.0,
            "fee": 0.01, "reason": reason, "pnl": pnl}


class TestCalendarAggregation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_dir = config.DATA_DIR
        config.DATA_DIR = self.tmp.name
        dashboard._cal_cache.update(sig=None, data=None)

    def tearDown(self):
        config.DATA_DIR = self.old_dir
        dashboard._cal_cache.update(sig=None, data=None)
        self.tmp.cleanup()

    def _write(self, rows):
        p = Path(self.tmp.name) / "paper_trades.jsonl"
        p.write_text("".join(json.dumps(r) + "\n" for r in rows),
                     encoding="utf-8")

    def test_buckets_by_jayapura_day(self):
        # 25 Nov 16:30 UTC = 26 Nov 01:30 WIT -> bucket hari 26 Nov.
        self._write([
            _fill(_ts(2026, 11, 25, 16, 30), 1.50),
            _fill(_ts(2026, 11, 25, 10, 0), -0.50),   # 25 Nov 19:00 WIT
            _fill(_ts(2026, 11, 25, 14, 59), 2.00),   # 25 Nov 23:59 WIT
            _fill(_ts(2026, 11, 25, 15, 0), 0.25),    # 26 Nov 00:00 WIT
        ])
        out = dashboard._calendar_payload()
        self.assertEqual(out["first"], "2026-11-25")
        self.assertEqual(out["total_closes"], 4)
        d25 = out["days"]["2026-11-25"]
        self.assertEqual(d25["n"], 2)
        self.assertAlmostEqual(d25["pnl"], 1.50)
        self.assertEqual(d25["w"], 1)
        d26 = out["days"]["2026-11-26"]
        self.assertEqual(d26["n"], 2)
        self.assertAlmostEqual(d26["pnl"], 1.75)
        self.assertEqual(d26["w"], 2)

    def test_open_fills_ignored_and_strategy_aggregation(self):
        self._write([
            _fill(_ts(2026, 11, 26, 2, 0), 99.0, kind="OPEN"),
            _fill(_ts(2026, 11, 26, 3, 0), 1.00, strategy="MOM_ROC",
                  symbol="BTCUSDT", side="long", reason="MOM_EXIT: x"),
            _fill(_ts(2026, 11, 26, 4, 0), -0.40, strategy="MOM_ROC",
                  symbol="ETHUSDT", side="long"),
            _fill(_ts(2026, 11, 26, 5, 0), 0.30, strategy="MR_RSI_BB",
                  symbol="XRPUSDT", side="short"),
        ])
        out = dashboard._calendar_payload()
        self.assertEqual(out["total_closes"], 3)
        day = out["days"]["2026-11-26"]
        self.assertAlmostEqual(day["ag"]["MOM_ROC"], 0.60)
        self.assertAlmostEqual(day["ag"]["MR_RSI_BB"], 0.30)
        self.assertEqual(day["best"]["sym"], "BTCUSDT")
        self.assertAlmostEqual(day["best"]["pnl"], 1.00)
        self.assertEqual(day["best"]["id"], "MOM_ROC")
        self.assertEqual(len(day["trades"]), 3)
        # trades terurut terbaru di depan
        self.assertGreater(day["trades"][0]["ts"], day["trades"][-1]["ts"])

    def test_missing_ledger_is_honest_empty(self):
        out = dashboard._calendar_payload()
        self.assertEqual(out["days"], {})
        self.assertIsNone(out["first"])
        self.assertEqual(out["total_closes"], 0)

    def test_bad_lines_skipped(self):
        p = Path(self.tmp.name) / "paper_trades.jsonl"
        p.write_text("{bukan json\n\n" + json.dumps(
            _fill(_ts(2026, 11, 26, 1, 0), 0.5)) + "\n", encoding="utf-8")
        out = dashboard._calendar_payload()
        self.assertEqual(out["total_closes"], 1)


class TestMacroCalendar(unittest.TestCase):
    def test_next_event_after_26nov_is_nfp(self):
        now = _ts(2026, 11, 26, 2, 0)  # 26 Nov 2026 pagi UTC
        evs = macro_calendar.upcoming(now=now)
        self.assertTrue(evs)
        self.assertEqual(evs[0]["name"], "NFP")
        # NFP 4 Des 2026 08:30 ET (EST = UTC-5) = 13:30 UTC.
        expect = datetime(2026, 12, 4, 13, 30,
                          tzinfo=timezone.utc).timestamp()
        self.assertAlmostEqual(evs[0]["ts"], expect, delta=1)
        self.assertEqual(evs[0]["imp"], 3)

    def test_sorted_and_limited(self):
        evs = macro_calendar.upcoming(now=_ts(2026, 11, 26, 0, 0), limit=4)
        self.assertEqual(len(evs), 4)
        tss = [e["ts"] for e in evs]
        self.assertEqual(tss, sorted(tss))
        names = [e["name"] for e in evs]
        self.assertEqual(names, ["NFP", "FOMC", "CPI", "NFP"])

    def test_grace_keeps_just_released_event(self):
        fomc = datetime(2026, 12, 9, 19, 0,
                        tzinfo=timezone.utc).timestamp()  # 14:00 EST
        evs = macro_calendar.upcoming(now=fomc + 1800, limit=4)
        self.assertEqual(evs[0]["name"], "FOMC")


class TestNewsPayloadContract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_dir = config.DATA_DIR
        config.DATA_DIR = self.tmp.name
        dashboard._news_cache.update(mtime=None, data=None)

    def tearDown(self):
        config.DATA_DIR = self.old_dir
        dashboard._news_cache.update(mtime=None, data=None)
        self.tmp.cleanup()

    def test_unread_major_key_and_record_fields(self):
        rec = {"id": "x1", "ts": 100, "published": 90, "source": "Decrypt",
               "title": "SEC sues major exchange", "url": "https://x",
               "major": True, "category": "EXCHANGE",
               "sentiment": "bearish", "matched": ["sec sues"]}
        state = {"updated_ts": 100, "poll_interval_sec": 300,
                 "feeds": {}, "total_seen": 7, "latest": [rec],
                 "unread_major": [rec]}
        (Path(self.tmp.name) / "news_state.json").write_text(
            json.dumps(state), encoding="utf-8")
        out = dashboard._news_payload()
        self.assertIsNotNone(out)
        self.assertEqual(out["major_unread_count"], 1)
        item = out["latest"][0]
        self.assertTrue(item["major"])
        self.assertEqual(item["category"], "EXCHANGE")
        self.assertEqual(item["sentiment"], "bearish")


class TestPageV3(unittest.TestCase):
    def test_six_tabs_and_new_features(self):
        page = dashboard.PAGE
        for tab in ("home", "pos", "str", "cal", "mkt", "risk"):
            self.assertIn(f'data-t="{tab}"', page)
        self.assertIn('id="t-cal"', page)
        self.assertIn('id="moonpx"', page)
        self.assertIn("MOON_happy", page)
        self.assertIn("Robi", page)          # maskot MR
        self.assertIn("Bobo", page)          # maskot VOL_SQUEEZE
        self.assertIn('class="spark"', page.replace("spark", "spark", 1))
        self.assertIn('id="newsf"', page)    # chip filter berita
        self.assertIn('id="evlist"', page)   # kartu event
        self.assertIn("GUARD NONAKTIF", page)

    def test_no_fake_data_engine(self):
        page = dashboard.PAGE
        self.assertNotIn("simulasi", page.lower())
        self.assertNotIn("pushNews", page)
        self.assertNotIn("NEWSX", page)
        self.assertNotIn("guardHit", page)
        # News guard tidak menegakkan apa pun: saklar hanya toast.
        self.assertIn("keputusan tuan 26 Nov", page)


if __name__ == "__main__":
    unittest.main()
