"""Lapis 2 — Market Analysis Engine.

Indikator murni (tanpa dependensi) + classifier rezim pasar.
Input: daftar candle (dict dengan o/h/l/c). Output: Snapshot analisis.
"""
import math
from dataclasses import dataclass, field


def ema(values, period):
    """EMA terakhir dari deret nilai. None bila data kurang."""
    if len(values) < period:
        return None
    k = 2.0 / (period + 1)
    e = sum(values[:period]) / period
    for v in values[period:]:
        e = v * k + e * (1 - k)
    return e


def ema_series(values, period):
    out = []
    if len(values) < period:
        return out
    k = 2.0 / (period + 1)
    e = sum(values[:period]) / period
    out.append(e)
    for v in values[period:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def sma(values, period):
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def rsi(closes, period=14):
    if len(closes) < period + 1:
        return None
    gains, losses = 0.0, 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    avg_g, avg_l = gains / period, losses / period
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (period - 1) + max(d, 0.0)) / period
        avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / period
    if avg_l == 0:
        return 100.0
    rs = avg_g / avg_l
    return 100.0 - 100.0 / (1.0 + rs)


def atr(candles, period=14):
    if len(candles) < period + 1:
        return None
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    a = sum(trs[:period]) / period
    for tr in trs[period:]:
        a = (a * (period - 1) + tr) / period
    return a


def atr_series(candles, period=14):
    """ATR Wilder per candle, sejajar indeks candles (None sebelum matang).

    Nilai terakhir identik dengan atr(candles, period).
    """
    out = [None] * len(candles)
    if len(candles) < period + 1:
        return out
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    a = sum(trs[:period]) / period
    out[period] = a
    for i in range(period, len(trs)):
        a = (a * (period - 1) + trs[i]) / period
        out[i + 1] = a
    return out


def keltner(candles, period=20, mult=1.5):
    """Keltner Channel candle terakhir: (lower, mid EMA, upper)."""
    if len(candles) < period + 1:
        return None
    closes = [c["c"] for c in candles]
    mid = ema(closes, period)
    a = atr(candles, period)
    if mid is None or a is None:
        return None
    return (mid - mult * a, mid, mid + mult * a)


def bollinger(closes, period=20, mult=2.0):
    if len(closes) < period:
        return None
    m = sma(closes, period)
    var = sum((c - m) ** 2 for c in closes[-period:]) / period
    sd = math.sqrt(var)
    return (m - mult * sd, m, m + mult * sd)


@dataclass
class Snapshot:
    symbol: str
    price: float = 0.0
    trend: str = "flat"            # up | down | flat
    regime: str = "UNKNOWN"        # TREND_UP | TREND_DOWN | RANGE | HIGH_VOL
    rsi14: float = None
    atr14: float = None
    atr_pct: float = None          # ATR sebagai % harga
    ema_fast: float = None
    ema_slow: float = None
    bb: tuple = None               # (lower, mid, upper)
    htf_trend: str = "flat"        # tren timeframe tinggi (1h)
    extra: dict = field(default_factory=dict)


def analyze(symbol, candles_tf_main, candles_tf_htf=None):
    """Bangun Snapshot dari candle TF utama (15m) + filter HTF (1h)."""
    snap = Snapshot(symbol=symbol)
    if not candles_tf_main:
        return snap
    closes = [c["c"] for c in candles_tf_main]
    snap.price = closes[-1]
    snap.ema_fast = ema(closes, 20)
    snap.ema_slow = ema(closes, 50)
    snap.rsi14 = rsi(closes, 14)
    snap.atr14 = atr(candles_tf_main, 14)
    if snap.atr14 and snap.price:
        snap.atr_pct = snap.atr14 / snap.price * 100.0
    snap.bb = bollinger(closes, 20, 2.0)

    if snap.ema_fast is not None and snap.ema_slow is not None:
        if snap.ema_fast > snap.ema_slow * 1.0005 and snap.price > snap.ema_fast:
            snap.trend = "up"
        elif snap.ema_fast < snap.ema_slow * 0.9995 and snap.price < snap.ema_fast:
            snap.trend = "down"
        else:
            snap.trend = "flat"

    if candles_tf_htf and len(candles_tf_htf) >= 50:
        hc = [c["c"] for c in candles_tf_htf]
        ef, es = ema(hc, 20), ema(hc, 50)
        if ef is not None and es is not None:
            if ef > es * 1.0005:
                snap.htf_trend = "up"
            elif ef < es * 0.9995:
                snap.htf_trend = "down"

    # Classifier rezim
    if snap.atr_pct is not None and snap.atr_pct > 2.5:
        snap.regime = "HIGH_VOL"
    elif snap.trend == "up" and snap.htf_trend != "down":
        snap.regime = "TREND_UP"
    elif snap.trend == "down" and snap.htf_trend != "up":
        snap.regime = "TREND_DOWN"
    else:
        snap.regime = "RANGE"
    return snap
