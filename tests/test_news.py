"""Tes pemantau berita kripto: parsing RSS/Atom, dedupe, skor MAJOR
berbasis kata kunci, mekanisme ack (tandai sudah terbaca), dan
ketahanan kolektor terhadap feed mati. Tanpa jaringan (fetch dipalsukan).
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from luna_futures import news_collector as nc

RSS_SAMPLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>Contoh RSS</title>
<item><title>SEC sues Binance over alleged violations</title>
<link>https://example.com/a</link>
<pubDate>Wed, 26 Nov 2026 02:00:00 GMT</pubDate></item>
<item><title>Bitcoin price analysis: key levels to watch</title>
<link>https://example.com/b</link>
<pubDate>Wed, 26 Nov 2026 01:00:00 GMT</pubDate></item>
</channel></rss>"""

ATOM_SAMPLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<title>Contoh Atom</title>
<entry><title>Ethereum ETF approved by regulators</title>
<link rel="alternate" href="https://example.com/c"/>
<published>2026-11-26T03:00:00Z</published></entry>
<entry><title>Market wrap: quiet day for alts</title>
<link href="https://example.com/d"/>
<updated>2026-11-26T02:30:00Z</updated></entry>
</feed>"""


class TestParseFeed(unittest.TestCase):
    def test_rss_items(self):
        items = nc.parse_feed(RSS_SAMPLE)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["title"],
                         "SEC sues Binance over alleged violations")
        self.assertEqual(items[0]["url"], "https://example.com/a")
        self.assertIsNotNone(items[0]["published"])
        self.assertGreater(items[0]["published"],
                           items[1]["published"])

    def test_atom_items(self):
        items = nc.parse_feed(ATOM_SAMPLE)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["url"], "https://example.com/c")
        self.assertIsNotNone(items[0]["published"])
        self.assertEqual(items[1]["title"],
                         "Market wrap: quiet day for alts")

    def test_broken_xml_raises(self):
        with self.assertRaises(Exception):
            nc.parse_feed(b"bukan xml sama sekali")


class TestScore(unittest.TestCase):
    def test_major_keywords(self):
        major, matched = nc.is_major(
            "SEC sues Binance over alleged violations")
        self.assertTrue(major)
        self.assertIn("sec sues", matched)

    def test_major_case_insensitive(self):
        major, _ = nc.is_major("BITCOIN ETF APPROVED IN LANDMARK VOTE")
        self.assertTrue(major)

    def test_major_hack(self):
        major, matched = nc.is_major(
            "Bridge exploited for $120M as funds drained")
        self.assertTrue(major)
        self.assertTrue(matched)

    def test_normal_headline(self):
        major, matched = nc.is_major(
            "Bitcoin price analysis: key levels to watch")
        self.assertFalse(major)
        self.assertEqual(matched, [])


class TestClassify(unittest.TestCase):
    def test_category_exchange(self):
        self.assertEqual(
            nc.classify_category("Binance lists new perpetual contracts"),
            "EXCHANGE")
        self.assertEqual(
            nc.classify_category("SEC sues Binance over alleged violations"),
            "EXCHANGE")

    def test_category_macro(self):
        self.assertEqual(
            nc.classify_category("Federal Reserve holds interest rate steady"),
            "MAKRO")
        self.assertEqual(
            nc.classify_category("Spot bitcoin ETF approved by SEC"),
            "MAKRO")

    def test_category_kripto_default(self):
        self.assertEqual(
            nc.classify_category("Bitcoin price analysis: levels to watch"),
            "KRIPTO")

    def test_sentiment_bullish(self):
        self.assertEqual(
            nc.classify_sentiment("Bitcoin surges to a record high"),
            "bullish")

    def test_sentiment_bearish(self):
        self.assertEqual(
            nc.classify_sentiment("Crypto market crashes amid liquidations"),
            "bearish")

    def test_sentiment_netral(self):
        self.assertEqual(
            nc.classify_sentiment("Bitcoin price analysis: levels to watch"),
            "netral")


class CollectorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.col = nc.NewsCollector(
            self.tmp,
            feeds=[{"name": "Uji", "url": "https://example.com/rss"}],
            poll_interval=60)

    def _poll_with(self, payload):
        with mock.patch.object(nc, "fetch", return_value=payload):
            return self.col.poll_once(now=1_800_000_000)


class TestCollector(CollectorCase):
    def test_poll_collects_and_classifies(self):
        new = self._poll_with(RSS_SAMPLE)
        self.assertEqual(len(new), 2)
        self.assertEqual(len(self.col.latest), 2)
        self.assertEqual(len(self.col.unread_major), 1)
        top = self.col.unread_major[0]
        self.assertEqual(top["source"], "Uji")
        self.assertIs(top["major"], True)
        self.assertEqual(top["category"], "EXCHANGE")
        self.assertEqual(top["sentiment"], "bearish")
        plain = [r for r in self.col.latest if not r["major"]][0]
        self.assertEqual(plain["category"], "KRIPTO")
        self.assertEqual(plain["sentiment"], "netral")
        for rec in self.col.latest:  # kontrak final selalu lengkap
            for key in ("ts", "source", "title", "url", "major",
                        "category", "sentiment"):
                self.assertIn(key, rec, key)
        # JSONL arsip tertulis 2 baris
        with open(os.path.join(self.tmp, "news_headlines.jsonl"),
                  encoding="utf-8") as fh:
            lines = [json.loads(x) for x in fh.read().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["title"],
                         "SEC sues Binance over alleged violations")
        # state ringkas tertulis & konsisten
        with open(os.path.join(self.tmp, "news_state.json"),
                  encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["total_seen"], 2)
        self.assertEqual(len(state["latest"]), 2)
        self.assertEqual(len(state["unread_major"]), 1)
        self.assertTrue(state["feeds"]["Uji"]["ok"])

    def test_dedupe_second_poll(self):
        self.assertEqual(len(self._poll_with(RSS_SAMPLE)), 2)
        self.assertEqual(self._poll_with(RSS_SAMPLE), [])
        self.assertEqual(self.col.total_seen, 2)
        with open(os.path.join(self.tmp, "news_headlines.jsonl"),
                  encoding="utf-8") as fh:
            self.assertEqual(len(fh.read().splitlines()), 2)

    def test_dedupe_survives_restart(self):
        self._poll_with(RSS_SAMPLE)
        col2 = nc.NewsCollector(
            self.tmp,
            feeds=[{"name": "Uji", "url": "https://example.com/rss"}],
            poll_interval=60)
        self.assertEqual(col2.total_seen, 2)
        self.assertEqual(len(col2.latest), 2)
        self.assertEqual(len(col2.unread_major), 1)
        with mock.patch.object(nc, "fetch", return_value=RSS_SAMPLE):
            self.assertEqual(col2.poll_once(now=1_800_000_100), [])

    def test_ack_marks_major_read(self):
        self._poll_with(RSS_SAMPLE)
        mid = self.col.unread_major[0]["id"]
        ack_path = os.path.join(self.tmp, "news_ack.json")
        with open(ack_path, "w", encoding="utf-8") as fh:
            json.dump({"acked_ids": [mid]}, fh)
        self._poll_with(RSS_SAMPLE)
        self.assertEqual(self.col.unread_major, [])
        self.assertFalse(os.path.exists(ack_path))
        # headline-nya sendiri tetap di arsip & latest
        self.assertEqual(len(self.col.latest), 2)

    def test_dead_feed_does_not_break_cycle(self):
        with mock.patch.object(nc, "fetch",
                               side_effect=OSError("koneksi putus")):
            new = self.col.poll_once(now=1_800_000_000)
        self.assertEqual(new, [])
        status = self.col.feed_status["Uji"]
        self.assertFalse(status["ok"])
        self.assertIn("koneksi putus", status["last_error"])
        # state tetap tertulis walau feed mati
        self.assertTrue(os.path.exists(
            os.path.join(self.tmp, "news_state.json")))


if __name__ == "__main__":
    unittest.main()
