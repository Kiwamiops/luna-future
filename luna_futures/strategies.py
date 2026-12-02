"""Lapis 3 — Multi-Strategy Engine (CORE).

Antarmuka plug-in: setiap strategi adalah kelas turunan StrategyBase dengan
method evaluate(symbol, snapshot, candles15m, candles1h) -> Signal | None.

FASE 1: dua strategi pembuka, keduanya berlabel UNPROVEN (belum teruji di
meja backtest; parameter konservatif). Jangan percaya angka paper-nya
sebagai bukti apa pun.

25 Nov 2026: +4 strategi dari spek user (BO_DONCHIAN, LS_SWEEP, MOM_ROC,
VOL_SQUEEZE) — SEMUA juga UNPROVEN. Semua parameter ada di config.py.
Aturan murni, tanpa LLM.
"""
import math
import time
from collections import Counter
from dataclasses import dataclass

from . import analysis, config


@dataclass
class Signal:
    strategy: str
    symbol: str
    side: str            # "long" | "short"
    entry_ref: float     # harga referensi (mark/last saat sinyal)
    sl_price: float
    tp_price: float
    reason: str
    ts: float = 0.0
    trailing_atr_mult: float = 0.0   # >0: trailing stop sebesar ini x ATR
    group: str = ""                  # id pair (STAT_ARB): kaki harus masuk bersamaan


@dataclass
class CloseRequest:
    """Permintaan tutup posisi dari strategi portofolio (MOM_ROC)."""
    strategy: str
    symbol: str
    reason: str


class StrategyBase:
    name = "base"
    family = "-"
    proven = False       # Fase 1: SEMUA strategi UNPROVEN

    def evaluate(self, symbol, snap, c15, c1h):
        raise NotImplementedError


class MeanReversion(StrategyBase):
    """RSI ekstrem + sentuh Bollinger di rezim RANGE. TP ke mean (SMA20)."""
    name = "MR_RSI_BB"
    family = "Mean Reversion"

    def evaluate(self, symbol, snap, c15, c1h):
        if len(c15) < 60 or snap.atr14 is None or snap.bb is None:
            return None
        if snap.regime != "RANGE" or snap.rsi14 is None:
            return None
        lower, mid, upper = snap.bb
        price = snap.price
        atr = snap.atr14
        if snap.rsi14 <= 30 and price <= lower * 1.001:
            tp = mid
            if tp - price < 0.5 * atr:
                return None
            return Signal(self.name, symbol, "long", price,
                          price - 1.0 * atr, tp,
                          "RSI<=30 + sentuh BB bawah (range)", time.time())
        if snap.rsi14 >= 70 and price >= upper * 0.999:
            tp = mid
            if price - tp < 0.5 * atr:
                return None
            return Signal(self.name, symbol, "short", price,
                          price + 1.0 * atr, tp,
                          "RSI>=70 + sentuh BB atas (range)", time.time())
        return None


class DonchianBreakout(StrategyBase):
    """Breakout Donchian 20 (15m) + volume > 1,5x rata-rata 20.

    SL: sisi lain channel ATAU 1,5x ATR(14) — dipilih yang lebih dekat.
    Keluar utama: trailing stop 2x ATR (TP jauh hanya pengaman).
    """
    name = "BO_DONCHIAN"
    family = "Breakout"

    def evaluate(self, symbol, snap, c15, c1h):
        p = config.BO_CHANNEL_PERIOD
        vp = config.BO_VOLUME_PERIOD
        if len(c15) < max(p, vp) + 2 or snap.atr14 is None:
            return None
        window = c15[-(p + 1):-1]           # 20 candle sebelum candle terakhir
        vols = [c["v"] for c in window[-vp:]]
        vavg = sum(vols) / len(vols) if vols else 0.0
        last = c15[-1]
        if vavg <= 0 or last["v"] <= config.BO_VOLUME_MULT * vavg:
            return None
        hh = max(c["h"] for c in window)
        ll = min(c["l"] for c in window)
        price = snap.price
        atr = snap.atr14
        trail = config.BO_TRAIL_ATR_MULT
        if last["c"] > hh:
            sl = max(ll, price - config.BO_SL_ATR_MULT * atr)  # yang terdekat
            return Signal(self.name, symbol, "long", price, sl,
                          price + config.BO_TP_ATR_MULT * atr,
                          f"breakout Donchian{p} atas + vol "
                          f"{last['v'] / vavg:.1f}x rata-rata",
                          time.time(), trail)
        if last["c"] < ll:
            sl = min(hh, price + config.BO_SL_ATR_MULT * atr)  # yang terdekat
            return Signal(self.name, symbol, "short", price, sl,
                          price - config.BO_TP_ATR_MULT * atr,
                          f"breakout Donchian{p} bawah + vol "
                          f"{last['v'] / vavg:.1f}x rata-rata",
                          time.time(), trail)
        return None


class MomentumROC(StrategyBase):
    """Momentum lintas-simbol: ROC 24 jam (candle 1h), rebalance tiap 1 jam.

    Long 3 ROC tertinggi, short 3 terendah, wajib volume naik. Keluar saat
    simbol jatuh dari 6 besar, arah ROC berbalik, atau ROC melemah ke
    bawah config.MOM_EXIT_WEAKEN_RATIO x ROC saat masuk. Strategi
    portofolio: evaluate() per simbol selalu None; engine memanggil
    evaluate_portfolio() saat rebalance.

    Filter entry (keputusan user 26 Nov 2026): sebelum ranking, simbol
    dengan ATR 15m > config.MOM_MAX_ATR_PCT% dari harga disaring keluar
    ranking — di modal kecil sinyalnya pasti ditolak gerbang notional
    minimum, jadi slot diisi simbol berikutnya yang lolos. Posisi yang
    sudah terbuka TIDAK disaring: logika keluarnya tetap persis seperti
    tanpa filter.
    """
    name = "MOM_ROC"
    family = "Momentum"

    def __init__(self):
        self.last_rebalance = 0.0
        self.entry_roc = {}      # symbol -> ROC saat sinyal masuk diterbitkan
        self.last_roc = {}       # symbol -> ROC hitungan terakhir
        self.last_atr_filtered = 0   # simbol tersaring filter ATR, rebalance terakhir

    def evaluate(self, symbol, snap, c15, c1h):
        return None

    @staticmethod
    def _roc(c1h):
        p = config.MOM_ROC_PERIOD_H
        if len(c1h) < p + 1:
            return None
        base = c1h[-(p + 1)]["c"]
        if base <= 0:
            return None
        return c1h[-1]["c"] / base - 1.0

    @staticmethod
    def _volume_rising(c1h):
        n = config.MOM_VOLUME_LOOKBACK
        if len(c1h) < 2 * n:
            return False
        vols = [c["v"] for c in c1h]
        return sum(vols[-n:]) > sum(vols[-2 * n:-n])

    def evaluate_portfolio(self, snaps, candles_by_symbol, open_positions):
        """-> (entries: [Signal], exits: [CloseRequest])."""
        held_syms = {p.symbol for p in open_positions
                     if p.strategy == self.name}
        rocs = {}
        n_filtered = 0
        for sym, (c15, c1h) in candles_by_symbol.items():
            r = self._roc(c1h)
            if r is None:
                continue
            if sym not in held_syms:
                snap = snaps.get(sym)
                if snap is not None and snap.atr14 is not None \
                        and snap.price > 0 \
                        and snap.atr14 / snap.price * 100.0 \
                        > config.MOM_MAX_ATR_PCT:
                    n_filtered += 1
                    continue    # tersaring: tidak masuk ranking sama sekali
            rocs[sym] = r
        self.last_atr_filtered = n_filtered
        self.last_roc = rocs
        if len(rocs) < config.MOM_TOP_N + config.MOM_BOTTOM_N:
            return [], []
        ranked = sorted(rocs.items(), key=lambda kv: kv[1], reverse=True)
        desired = {}
        for sym, _ in ranked[:config.MOM_TOP_N]:
            desired[sym] = "long"
        for sym, _ in ranked[-config.MOM_BOTTOM_N:]:
            desired[sym] = "short"
        # Histeresis keluar (audit 28 Nov): posisi yang sudah terbuka baru
        # dianggap keluar ranking bila jatuh di luar TOP_N+buffer.
        buf = config.MOM_EXIT_RANK_BUFFER
        keep_long = {s for s, _ in ranked[:config.MOM_TOP_N + buf]}
        keep_short = {s for s, _ in ranked[-(config.MOM_BOTTOM_N + buf):]}

        mine = [p for p in open_positions if p.strategy == self.name]
        exits = []
        held = {}
        for pos in mine:
            held[pos.symbol] = pos
            roc = rocs.get(pos.symbol)
            if pos.side == "long" and pos.symbol in keep_long:
                want = "long"
            elif pos.side == "short" and pos.symbol in keep_short:
                want = "short"
            else:
                want = desired.get(pos.symbol)
            if want is None:
                exits.append(CloseRequest(
                    self.name, pos.symbol, "keluar dari 6 besar ROC"))
            elif want != pos.side:
                exits.append(CloseRequest(
                    self.name, pos.symbol, "arah ROC berbalik"))
            elif roc is not None and pos.side == "long" and roc <= 0:
                exits.append(CloseRequest(
                    self.name, pos.symbol, "ROC long berbalik negatif"))
            elif roc is not None and pos.side == "short" and roc >= 0:
                exits.append(CloseRequest(
                    self.name, pos.symbol, "ROC short berbalik positif"))
            else:
                entry_roc = self.entry_roc.get(pos.symbol)
                if entry_roc is not None and roc is not None:
                    if pos.side == "long" and roc < entry_roc * \
                            config.MOM_EXIT_WEAKEN_RATIO:
                        exits.append(CloseRequest(
                            self.name, pos.symbol,
                            f"ROC melemah {roc * 100:+.1f}% dari "
                            f"{entry_roc * 100:+.1f}% saat masuk"))
                    elif pos.side == "short" and roc > entry_roc * \
                            config.MOM_EXIT_WEAKEN_RATIO:
                        exits.append(CloseRequest(
                            self.name, pos.symbol,
                            f"ROC melemah {roc * 100:+.1f}% dari "
                            f"{entry_roc * 100:+.1f}% saat masuk"))
        exit_syms = {c.symbol for c in exits}

        entries = []
        for sym, side in desired.items():
            if sym in held and sym not in exit_syms:
                continue
            c15, c1h = candles_by_symbol[sym]
            if not self._volume_rising(c1h):
                continue
            snap = snaps.get(sym)
            if snap is None or snap.atr14 is None or snap.price <= 0:
                continue
            # SL dari ATR 1h agar horizon cocok dengan ROC 24h (audit 28 Nov);
            # cadangan ke ATR 15m bila candle 1h kurang.
            price = snap.price
            atr = analysis.atr(c1h, 14) or snap.atr14
            if side == "long":
                sl = price - config.MOM_SL_ATR_MULT * atr
                tp = price + config.MOM_TP_ATR_MULT * atr
            else:
                sl = price + config.MOM_SL_ATR_MULT * atr
                tp = price - config.MOM_TP_ATR_MULT * atr
            self.entry_roc[sym] = rocs[sym]
            entries.append(Signal(
                self.name, sym, side, price, sl, tp,
                f"ROC24 {rocs[sym] * 100:+.1f}% — "
                f"{'3 tertinggi' if side == 'long' else '3 terendah'}"
                f" + volume naik", time.time()))
        return entries, exits


class VolatilitySqueeze(StrategyBase):
    """Squeeze: Bollinger(20,2) di dalam Keltner(20,1.5).

    Entry searah breakout saat squeeze lepas (candle sebelumnya squeeze,
    candle terakhir tidak) DAN ATR naik. SL 1,5x ATR.
    """
    name = "VOL_SQUEEZE"
    family = "Volatility"

    @staticmethod
    def _squeeze_series(c15):
        """Daftar bool sejajar c15: True bila BB di dalam KC pada candle itu."""
        closes = [c["c"] for c in c15]
        kp = config.VOL_KC_PERIOD
        # ema_series terkompaksi (mulai di indeks period-1): sejajarkan dulu
        ema_s = [None] * (kp - 1) + analysis.ema_series(closes, kp)
        atr_s = analysis.atr_series(c15, kp)
        out = []
        bp, bm = config.VOL_BB_PERIOD, config.VOL_BB_MULT
        for i in range(len(c15)):
            if i < bp - 1 or ema_s[i] is None or atr_s[i] is None:
                out.append(False)
                continue
            win = closes[i - bp + 1:i + 1]
            m = sum(win) / bp
            var = sum((x - m) ** 2 for x in win) / bp
            sd = var ** 0.5
            bb_up, bb_lo = m + bm * sd, m - bm * sd
            kc_up = ema_s[i] + config.VOL_KC_MULT * atr_s[i]
            kc_lo = ema_s[i] - config.VOL_KC_MULT * atr_s[i]
            out.append(bb_up < kc_up and bb_lo > kc_lo)
        return out

    def evaluate(self, symbol, snap, c15, c1h):
        need = max(config.VOL_BB_PERIOD, config.VOL_KC_PERIOD) + 2
        if len(c15) < need:
            return None
        sq = self._squeeze_series(c15)
        if not sq[-2] or sq[-1]:
            return None                     # hanya saat squeeze BARU lepas
        atr_s = analysis.atr_series(c15, config.VOL_KC_PERIOD)
        if atr_s[-1] is None or atr_s[-2] is None or atr_s[-1] <= atr_s[-2]:
            return None                     # ATR wajib naik
        closes = [c["c"] for c in c15]
        mid = analysis.ema(closes, config.VOL_KC_PERIOD)
        if mid is None:
            return None
        price = snap.price
        atr = atr_s[-1]
        if closes[-1] > mid:
            return Signal(self.name, symbol, "long", price,
                          price - config.VOL_SL_ATR_MULT * atr,
                          price + config.VOL_TP_ATR_MULT * atr,
                          "squeeze lepas ke atas + ATR naik", time.time())
        if closes[-1] < mid:
            return Signal(self.name, symbol, "short", price,
                          price + config.VOL_SL_ATR_MULT * atr,
                          price - config.VOL_TP_ATR_MULT * atr,
                          "squeeze lepas ke bawah + ATR naik", time.time())
        return None


class OrderFlow(StrategyBase):
    """Order book + aliran trade: imbalance depth DAN delta taker searah.

    Long: bid notional jauh > ask di 10 level teratas, taker buy dominan di
    15 menit terakhir, candle 15m terakhir naik & di atas EMA20, tren 1h
    tidak melawan. Short = cermin. Data aliran hanya ada sejak bot menyala,
    jadi wajib >= OF_MIN_FLOW_MINUTES menit data (tanpa itu: tidak ada sinyal).
    """
    name = "ORDER_FLOW"
    family = "Order Flow"

    def evaluate(self, symbol, snap, c15, c1h):
        ex = snap.extra
        imb, delta = ex.get("imbalance"), ex.get("delta")
        if imb is None or delta is None or snap.atr14 is None or not c15:
            return None
        if ex.get("flow_minutes", 0) < config.OF_MIN_FLOW_MINUTES \
                or ex.get("flow_quote", 0.0) < config.OF_MIN_FLOW_QUOTE:
            return None
        if snap.regime == "HIGH_VOL" or snap.ema_fast is None:
            return None
        last = c15[-1]
        price, atr = snap.price, snap.atr14
        if (imb >= config.OF_IMBALANCE_MIN and delta >= config.OF_DELTA_MIN
                and last["c"] > last["o"] and price > snap.ema_fast
                and snap.htf_trend != "down"):
            return Signal(self.name, symbol, "long", price,
                          price - config.OF_SL_ATR_MULT * atr,
                          price + config.OF_TP_ATR_MULT * atr,
                          f"bid dominan {imb:+.2f} + taker buy {delta:+.2f}",
                          time.time())
        if (imb <= -config.OF_IMBALANCE_MIN and delta <= -config.OF_DELTA_MIN
                and last["c"] < last["o"] and price < snap.ema_fast
                and snap.htf_trend != "up"):
            return Signal(self.name, symbol, "short", price,
                          price + config.OF_SL_ATR_MULT * atr,
                          price - config.OF_TP_ATR_MULT * atr,
                          f"ask dominan {imb:+.2f} + taker sell {delta:+.2f}",
                          time.time())
        return None


class FundingFade(StrategyBase):
    """Fade funding ekstrem: pihak yang ramai dibayar mahal, rawan likuidasi.

    Funding sangat positif (long ramai) -> short HANYA setelah momentum
    retak (candle 15m turun & harga di bawah EMA20). Funding sangat negatif
    -> long dengan syarat cermin. Tanpa konfirmasi harga tidak masuk, karena
    funding ekstrem bisa bertahan lama di tren kuat.
    """
    name = "FUNDING"
    family = "Funding Rate"

    def evaluate(self, symbol, snap, c15, c1h):
        fr = snap.extra.get("funding")
        if fr is None or snap.atr14 is None or not c15 \
                or snap.ema_fast is None:
            return None
        if abs(fr) < config.FR_EXTREME:
            return None
        last = c15[-1]
        price, atr = snap.price, snap.atr14
        if fr > 0 and last["c"] < last["o"] and price < snap.ema_fast:
            return Signal(self.name, symbol, "short", price,
                          price + config.FR_SL_ATR_MULT * atr,
                          price - config.FR_TP_ATR_MULT * atr,
                          f"funding {fr * 100:+.3f}% (long ramai) + momentum retak",
                          time.time())
        if fr < 0 and last["c"] > last["o"] and price > snap.ema_fast:
            return Signal(self.name, symbol, "long", price,
                          price - config.FR_SL_ATR_MULT * atr,
                          price + config.FR_TP_ATR_MULT * atr,
                          f"funding {fr * 100:+.3f}% (short ramai) + momentum pulih",
                          time.time())
        return None


class OIMomentum(StrategyBase):
    """Open interest + harga: pergerakan searah yang didukung posisi BARU.

    Long: candle 15m terakhir naik >= 1x ATR, harga di atas EMA20, open
    interest naik >= 2% dalam 1 jam (uang baru masuk, bukan sekadar short
    covering), tren 1h tidak melawan. Short = cermin (harga turun + OI naik).
    Tanpa riwayat OI >= ~40 menit (setelah restart) tidak ada sinyal.
    """
    name = "OI_MOMENTUM"
    family = "Open Interest"

    def evaluate(self, symbol, snap, c15, c1h):
        oi = snap.extra.get("oi_change")
        if oi is None or snap.atr14 is None or not c15 \
                or snap.ema_fast is None or snap.regime == "HIGH_VOL":
            return None
        if oi < config.OI_MIN_CHANGE_PCT:
            return None
        last = c15[-1]
        price, atr = snap.price, snap.atr14
        move = last["c"] - last["o"]
        if move >= config.OI_MIN_MOVE_ATR * atr and price > snap.ema_fast \
                and snap.htf_trend != "down":
            return Signal(self.name, symbol, "long", price,
                          price - config.OI_SL_ATR_MULT * atr,
                          price + config.OI_TP_ATR_MULT * atr,
                          f"harga naik {move / atr:.1f}xATR + OI {oi:+.1f}%/jam",
                          time.time())
        if -move >= config.OI_MIN_MOVE_ATR * atr and price < snap.ema_fast \
                and snap.htf_trend != "up":
            return Signal(self.name, symbol, "short", price,
                          price + config.OI_SL_ATR_MULT * atr,
                          price - config.OI_TP_ATR_MULT * atr,
                          f"harga turun {-move / atr:.1f}xATR + OI {oi:+.1f}%/jam",
                          time.time())
        return None


class Capitulation(StrategyBase):
    """Reversal setelah kapitulasi: lonjakan volume + candle ekstrem + wick tolak.

    Long: candle 15m terakhir rentangnya >= 2x ATR, volume >= 3x rata-rata,
    wick bawah >= 55% rentang (harga ditolak dari bawah) dan RSI <= 30.
    Short = cermin (wick atas, RSI >= 70). SL di bawah TENGAH wick penolakan
    (bila separuh wick hilang, penolakan gagal), TP = pantulan 0,8x rentang;
    sinyal dilewati bila RR < 1,2. Hanya jalan di candle besar, sehingga
    jarak SL umumnya lolos gerbang biaya.
    """
    name = "CAPITULATION"
    family = "Reversal"

    def evaluate(self, symbol, snap, c15, c1h):
        if len(c15) < 22 or snap.atr14 is None or snap.rsi14 is None:
            return None
        last = c15[-1]
        vols = [c["v"] for c in c15[-21:-1]]
        vavg = sum(vols) / len(vols)
        rng = last["h"] - last["l"]
        atr = snap.atr14
        if vavg <= 0 or rng <= 0 or last["v"] < config.CAP_VOL_MULT * vavg \
                or rng < config.CAP_RANGE_ATR * atr:
            return None
        price = snap.price
        lower_wick = min(last["o"], last["c"]) - last["l"]
        upper_wick = last["h"] - max(last["o"], last["c"])
        pad = config.CAP_SL_ATR_PAD * atr
        if lower_wick >= config.CAP_WICK_FRAC * rng \
                and snap.rsi14 <= config.CAP_RSI_OVERSOLD:
            sl = last["l"] + config.CAP_SL_WICK_FRAC * lower_wick - pad
            tp = price + config.CAP_TP_RANGE_FRAC * rng
            if price > sl and (tp - price) >= config.CAP_MIN_RR * (price - sl):
                return Signal(self.name, symbol, "long", price, sl, tp,
                              f"kapitulasi: vol {last['v'] / vavg:.1f}x, wick bawah "
                              f"{lower_wick / rng * 100:.0f}%, RSI {snap.rsi14:.0f}",
                              time.time())
        if upper_wick >= config.CAP_WICK_FRAC * rng \
                and snap.rsi14 >= config.CAP_RSI_OVERBOUGHT:
            sl = last["h"] - config.CAP_SL_WICK_FRAC * upper_wick + pad
            tp = price - config.CAP_TP_RANGE_FRAC * rng
            if price < sl and (price - tp) >= config.CAP_MIN_RR * (sl - price):
                return Signal(self.name, symbol, "short", price, sl, tp,
                              f"euforia: vol {last['v'] / vavg:.1f}x, wick atas "
                              f"{upper_wick / rng * 100:.0f}%, RSI {snap.rsi14:.0f}",
                              time.time())
        return None


class StatArb(StrategyBase):
    """Arbitrase statistik: pasangan koin berkorelasi tinggi, dollar-neutral.

    Tiap jam: cari pasangan dengan korelasi return 1h >= SA_CORR_MIN dalam
    72 jam; hitung z-score log-rasio harga. |z| >= 2 DAN simpangan >= 1,2%:
    short sisi yang mahal, long sisi yang murah (dua kaki, masuk bersamaan
    atau tidak sama sekali). Keluar saat |z| <= 0,5, |z| >= 3,5, batas
    tahan 48 jam, atau pasangan tidak lengkap. Strategi portofolio:
    evaluate() per simbol selalu None; engine memanggil evaluate_portfolio().
    """
    name = "STAT_ARB"
    family = "Statistical Arbitrage"

    def __init__(self):
        self.last_rebalance = 0.0
        self.pairs = {}          # simbol -> pasangan (dua arah); hilang saat restart
        self.last_pairs_scanned = 0

    def evaluate(self, symbol, snap, c15, c1h):
        return None

    @staticmethod
    def _corr(x, y):
        n = len(x)
        if n < 3 or n != len(y):
            return None
        mx, my = sum(x) / n, sum(y) / n
        sxx = sum((a - mx) ** 2 for a in x)
        syy = sum((b - my) ** 2 for b in y)
        if sxx <= 0 or syy <= 0:
            return None
        sxy = sum((a - mx) * (b - my) for a, b in zip(x, y))
        return sxy / math.sqrt(sxx * syy)

    @staticmethod
    def spread_z(ca, cb):
        """(z, simpangan) log-rasio ca/cb terhadap rata-ratanya; None bila datar."""
        s = [math.log(a / b) for a, b in zip(ca, cb)]
        m = sum(s) / len(s)
        sd = math.sqrt(sum((v - m) ** 2 for v in s) / len(s))
        if sd <= 0:
            return None
        return (s[-1] - m) / sd, s[-1] - m

    def evaluate_portfolio(self, snaps, candles_by_symbol, open_positions):
        """-> (entries: [Signal], exits: [CloseRequest])."""
        n = config.SA_LOOKBACK_H
        closes = {}
        for sym, (_c15, c1h) in candles_by_symbol.items():
            if len(c1h) < n + 1:
                continue
            cl = [c["c"] for c in c1h[-(n + 1):]]
            if min(cl) > 0:
                closes[sym] = (c1h[-1]["t"], cl)
        if not closes:
            return [], []
        modal_t = Counter(t for t, _ in closes.values()).most_common(1)[0][0]
        closes = {s: cl for s, (t, cl) in closes.items() if t == modal_t}

        held = {p.symbol: p for p in open_positions if p.strategy == self.name}
        now = time.time()
        exits, seen = [], set()
        for sym, pos in held.items():
            if sym in seen:
                continue
            partner = self.pairs.get(sym)
            ppos = held.get(partner) if partner else None
            if ppos is None:
                exits.append(CloseRequest(
                    self.name, sym, "pair tidak lengkap/tidak dikenal"))
                seen.add(sym)
                continue
            seen.update((sym, partner))
            reason = None
            if now - min(pos.opened_ts, ppos.opened_ts) > config.SA_MAX_HOLD_SEC:
                reason = "batas waktu tahan pair"
            else:
                a, b = sorted((sym, partner))
                if a in closes and b in closes:
                    r = self.spread_z(closes[a], closes[b])
                    if r is not None:
                        z = r[0]
                        if abs(z) <= config.SA_Z_EXIT:
                            reason = f"spread kembali normal z={z:+.1f}"
                        elif abs(z) >= config.SA_Z_STOP:
                            reason = f"spread ekstrem z={z:+.1f}"
            if reason:
                exits.append(CloseRequest(self.name, sym, reason))
                exits.append(CloseRequest(self.name, partner, reason))
        exit_syms = {c.symbol for c in exits}
        remaining = config.SA_MAX_PAIRS - len(
            [s for s in held if s not in exit_syms]) // 2
        if remaining <= 0:
            return [], exits

        syms = sorted(s for s in closes if s not in held)
        # Korelasi dari return 1h SEBELUM jam-jam terakhir: dislokasi yang
        # sedang terbentuk tidak boleh merusak ukuran korelasinya sendiri.
        m = n - config.SA_CORR_SKIP_H
        rets = {s: [math.log(closes[s][i + 1] / closes[s][i]) for i in range(m)]
                for s in syms}
        cands = []
        for i, a in enumerate(syms):
            for b in syms[i + 1:]:
                c = self._corr(rets[a], rets[b])
                if c is None or c < config.SA_CORR_MIN:
                    continue
                r = self.spread_z(closes[a], closes[b])
                if r is None:
                    continue
                z, dev = r
                if abs(z) < config.SA_Z_ENTRY \
                        or abs(dev) * 100.0 < config.SA_MIN_DEV_PCT:
                    continue
                cands.append((abs(z), a, b, z, c))
        self.last_pairs_scanned = len(syms) * (len(syms) - 1) // 2
        cands.sort(reverse=True)

        entries, used = [], set()
        for _az, a, b, z, c in cands:
            if remaining <= 0:
                break
            if a in used or b in used:
                continue
            atr_a = analysis.atr(candles_by_symbol[a][1], 14)
            atr_b = analysis.atr(candles_by_symbol[b][1], 14)
            if not atr_a or not atr_b:
                continue
            rich, cheap = (a, b) if z > 0 else (b, a)
            gid = f"{a}/{b}"
            for sym, side in ((rich, "short"), (cheap, "long")):
                atr = atr_a if sym == a else atr_b
                snap = snaps.get(sym)
                price = snap.price if snap is not None and snap.price > 0 \
                    else closes[sym][-1]
                d = 1.0 if side == "long" else -1.0
                entries.append(Signal(
                    self.name, sym, side, price,
                    price - d * config.SA_SL_ATR_MULT * atr,
                    price + d * config.SA_TP_ATR_MULT * atr,
                    f"pair {gid} z={z:+.1f} korelasi {c:.2f}: "
                    f"{rich} mahal / {cheap} murah",
                    time.time(), group=gid))
            self.pairs[a], self.pairs[b] = b, a
            used.update((a, b))
            remaining -= 1
        return entries, exits


class HybridConsensus(StrategyBase):
    """Konsensus: >= 2 strategi BERBEDA searah pada simbol yang sama dalam 1 jam.

    Tidak punya aturan sendiri; engine mengumpulkan sinyal strategi lain per
    simbol lalu memanggil evaluate_ensemble(). Ada sinyal berlawanan di
    jendela itu -> tidak masuk. SL = jarak SL terlebar, TP = median jarak
    TP, diterapkan ke harga sekarang. Sinyal yang dipakai dikonsumsi engine.
    """
    name = "HYBRID"
    family = "Hybrid"

    def evaluate(self, symbol, snap, c15, c1h):
        return None

    def evaluate_ensemble(self, symbol, snap, recent, now=None):
        now = now if now is not None else time.time()
        recent = [s for s in recent if now - s.ts <= config.HYB_WINDOW_SEC
                  and s.strategy != self.name]
        if not recent:
            return None
        latest = {}
        for s in sorted(recent, key=lambda x: x.ts):
            latest[s.strategy] = s
        sigs = list(latest.values())
        sides = {s.side for s in sigs}
        if len(sides) != 1 or len(sigs) < config.HYB_MIN_AGREE:
            return None
        side = sigs[0].side
        if (side == "long" and snap.htf_trend == "down") or \
                (side == "short" and snap.htf_trend == "up"):
            return None
        sl_dist = max(abs(s.entry_ref - s.sl_price) for s in sigs)
        tps = sorted(abs(s.tp_price - s.entry_ref) for s in sigs)
        tp_dist = tps[len(tps) // 2]
        if sl_dist <= 0 or tp_dist < config.HYB_MIN_RR * sl_dist:
            return None
        price = snap.price
        d = 1.0 if side == "long" else -1.0
        names = "+".join(sorted(latest))
        return Signal(self.name, symbol, side, price,
                      price - d * sl_dist, price + d * tp_dist,
                      f"konsensus {len(sigs)} strategi ({names}) {side}",
                      now)


def default_strategies():
    return [MeanReversion(), DonchianBreakout(),
            MomentumROC(), VolatilitySqueeze(),
            OrderFlow(), FundingFade(), OIMomentum(), Capitulation(),
            StatArb(), HybridConsensus()]
