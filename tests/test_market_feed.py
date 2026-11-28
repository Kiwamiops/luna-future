"""Regresi umpan pasar (temuan live 25 Nov saat verifikasi dashboard v2):
endpoint websocket Binance terpisah /market vs /public, dan payload
depth memakai kunci "b"/"a". Tes ini mengunci handler pesan terhadap
payload asli Binance agar book benar-benar terisi."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from luna_futures import config
from luna_futures.market_data import MarketDataEngine, SymbolBook


class TestFeedPayloads(unittest.TestCase):
    def setUp(self):
        self.md = MarketDataEngine()
        self.md.universe = {"BTCUSDT": {"status": "TRADING"}}
        self.md.candidates = ["BTCUSDT"]
        self.md.books["BTCUSDT"] = SymbolBook("BTCUSDT")

    def feed(self, stream, data):
        self.md._on_full_message(json.dumps({"stream": stream, "data": data}))

    def test_endpoints_split(self):
        self.assertIn("/market/stream", config.BINANCE_WS_MARKET)
        self.assertIn("/public/stream", config.BINANCE_WS_PUBLIC)
        market = MarketDataEngine._market_streams_for("BTCUSDT")
        public = MarketDataEngine._public_streams_for("BTCUSDT")
        self.assertTrue(any("@kline_15m" in s for s in market))
        self.assertTrue(any("@markPrice" in s for s in market))
        self.assertFalse(any("@depth" in s for s in market))
        self.assertEqual(public, ["btcusdt@depth20@500ms"])

    def test_depth_compact_keys_fill_book(self):
        self.feed("btcusdt@depth20@500ms", {
            "b": [["100.0", "1.5"], ["99.9", "2.0"]],
            "a": [["100.1", "1.0"], ["100.2", "3.0"]]})
        book = self.md.books["BTCUSDT"]
        self.assertEqual(book.best_bid(), 100.0)
        self.assertEqual(book.best_ask(), 100.1)
        self.assertEqual(len(book.bids), 2)
        self.assertEqual(len(book.asks), 2)

    def test_kline_sets_last_price(self):
        self.feed("btcusdt@kline_15m", {"k": {
            "t": 1700000000000, "i": "15m", "o": "100", "h": "101",
            "l": "99", "c": "100.5", "v": "12", "x": False}})
        book = self.md.books["BTCUSDT"]
        self.assertEqual(book.last_price, 100.5)
        self.assertEqual(book.price(), 100.5)

    def test_mark_price_and_funding(self):
        self.feed("btcusdt@markPrice@1s", {"p": "100.7", "r": "0.0001"})
        book = self.md.books["BTCUSDT"]
        self.assertEqual(book.mark_price, 100.7)
        self.assertAlmostEqual(book.funding_rate, 0.0001)
        self.assertEqual(book.price(), 100.7)

    def test_light_message_open_price(self):
        self.md._on_light_message(json.dumps({"data": [
            {"s": "BTCUSDT", "c": "101.0", "o": "100.0", "q": "50000000"}]}))
        light = self.md.light["BTCUSDT"]
        self.assertEqual(light["price"], 101.0)
        self.assertEqual(light["open"], 100.0)


if __name__ == "__main__":
    unittest.main()
