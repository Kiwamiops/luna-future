import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from luna_futures import analysis
from luna_futures.wsclient import encode_text_frame


def candles_from_closes(closes, spread=0.5):
    return [{"o": c, "h": c + spread, "l": c - spread, "c": c, "v": 1.0}
            for c in closes]


class TestIndicators(unittest.TestCase):
    def test_ema_sma(self):
        vals = [float(i) for i in range(1, 101)]
        self.assertAlmostEqual(analysis.sma(vals, 10), 95.5)
        e = analysis.ema(vals, 10)
        self.assertTrue(90 < e < 100)

    def test_rsi_extremes(self):
        up = [100.0 + i for i in range(40)]
        self.assertEqual(analysis.rsi(up, 14), 100.0)
        flat = [100.0] * 40
        self.assertIsNotNone(analysis.rsi(flat, 14))

    def test_atr_positive(self):
        cs = candles_from_closes([100.0] * 30, spread=1.0)
        self.assertGreater(analysis.atr(cs, 14), 0)

    def test_regime_trend_up(self):
        closes = [100.0 + i * 0.8 for i in range(80)]
        snap = analysis.analyze("X", candles_from_closes(closes),
                                candles_from_closes(closes))
        self.assertEqual(snap.trend, "up")
        self.assertEqual(snap.regime, "TREND_UP")

    def test_regime_range(self):
        closes = [100.0 + (0.3 if i % 2 else -0.3) for i in range(80)]
        snap = analysis.analyze("X", candles_from_closes(closes),
                                candles_from_closes(closes))
        self.assertEqual(snap.regime, "RANGE")


class TestWSFrame(unittest.TestCase):
    def _decode_client_frame(self, raw):
        b0, b1 = raw[0], raw[1]
        self.assertEqual(b0, 0x81)
        self.assertTrue(b1 & 0x80)  # klien wajib mask
        length = b1 & 0x7F
        idx = 2
        if length == 126:
            length = int.from_bytes(raw[2:4], "big")
            idx = 4
        elif length == 127:
            length = int.from_bytes(raw[2:10], "big")
            idx = 10
        mask = raw[idx:idx + 4]
        payload = bytes(b ^ mask[i % 4]
                        for i, b in enumerate(raw[idx + 4:idx + 4 + length]))
        return payload.decode()

    def test_small_frame(self):
        raw = encode_text_frame('{"method":"SUBSCRIBE"}',
                                mask_key=b"\x01\x02\x03\x04")
        self.assertEqual(self._decode_client_frame(raw),
                         '{"method":"SUBSCRIBE"}')

    def test_large_frame(self):
        text = "x" * 1000
        raw = encode_text_frame(text, mask_key=b"\xAA\xBB\xCC\xDD")
        self.assertEqual(self._decode_client_frame(raw), text)


if __name__ == "__main__":
    unittest.main()
