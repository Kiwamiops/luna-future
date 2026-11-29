"""Lapis 5 — Portfolio & Risk Engine.

Gerbang tunggal sebelum order paper dibuat:
- position sizing berbasis risiko % ekuitas / jarak SL
- plafon leverage total, plafon exposure per simbol
- plafon jumlah posisi bersamaan & per simbol
- rem drawdown harian (berbasis ekuitas awal hari UTC)
Semua keputusan tercatat (diterima / ditolak + alasan) untuk log eksekusi.
"""
import time
from dataclasses import dataclass

from . import config


@dataclass
class Intent:
    strategy: str
    symbol: str
    side: str
    qty: float
    notional: float
    entry_ref: float
    sl_price: float
    tp_price: float
    reason: str
    trailing_atr_mult: float = 0.0   # diteruskan dari Signal ke posisi


@dataclass
class Decision:
    ok: bool
    reason: str
    intent: Intent = None


class RiskEngine:
    def __init__(self):
        self.day_key = None        # "YYYY-MM-DD" UTC
        self.day_start_equity = None
        self.brake_active = False
        # Batas rugi harian AKTIF (fraksi). Default dari config; dapat
        # diubah operator lewat dashboard (hot, persisten di control.json).
        self.daily_brake_pct = config.DAILY_DRAWDOWN_BRAKE
        self.rejections = []       # riwayat penolakan terakhir (ringkas)

    # ------------------------------------------------------------------
    def update_day(self, equity, now=None):
        """Rollover hari UTC + evaluasi rem drawdown harian."""
        now = now if now is not None else time.time()
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if self.day_key != day:
            self.day_key = day
            self.day_start_equity = equity
            self.brake_active = False
        if self.day_start_equity and equity is not None:
            dd = equity / self.day_start_equity - 1.0
            if dd <= -self.daily_brake_pct:
                self.brake_active = True
        return self.brake_active

    def set_daily_brake(self, pct):
        """Ubah batas rugi harian aktif (fraksi, mis. 0.05 = 5%).

        Hot: berlaku pada evaluasi update_day berikutnya, tanpa restart.
        """
        pct = float(pct)
        if not (0.001 <= pct <= 0.5):
            raise ValueError("batas rugi harian di luar rentang 0,1%–50%")
        self.daily_brake_pct = pct
        return self.daily_brake_pct

    def reset_brake(self, equity):
        """Reset manual circuit breaker oleh operator.

        Rem dimatikan dan jangkar ekuitas awal hari dihitung ulang dari
        ekuitas saat ini — operator mengakui kerugian hari ini; rem akan
        menakar ulang dari titik ini.
        """
        self.brake_active = False
        if equity:
            self.day_start_equity = equity
        return self.brake_active

    def day_pnl_pct(self, equity):
        if not self.day_start_equity:
            return 0.0
        return (equity / self.day_start_equity - 1.0) * 100.0

    # ------------------------------------------------------------------
    def evaluate(self, signal, equity, positions):
        """positions: daftar posisi terbuka (objek dengan .symbol/.notional)."""
        def reject(why):
            self.rejections.append(
                {"ts": time.time(), "symbol": signal.symbol,
                 "strategy": signal.strategy, "reason": why})
            self.rejections = self.rejections[-50:]
            return Decision(False, why)

        if self.brake_active:
            return reject("rem drawdown harian aktif")
        if equity <= 0:
            return reject("ekuitas habis")

        open_positions = list(positions)
        if len(open_positions) >= config.MAX_CONCURRENT_POSITIONS:
            return reject(f"plafon posisi bersamaan ({config.MAX_CONCURRENT_POSITIONS})")

        # Aturan umum: larangan posisi berlawanan di simbol yang sama
        # (lintas strategi) — diperiksa sebelum plafon per simbol agar
        # alasan penolakan di log jelas.
        if config.SYMBOL_CONFLICT_GUARD:
            for p in open_positions:
                p_side = getattr(p, "side", None)
                if p.symbol == signal.symbol and p_side is not None \
                        and p_side != signal.side:
                    return reject(
                        f"konflik arah di {signal.symbol}: posisi {p_side} "
                        f"terbuka oleh {getattr(p, 'strategy', '?')}")

        same_symbol = [p for p in open_positions if p.symbol == signal.symbol]
        if len(same_symbol) >= config.MAX_POSITIONS_PER_SYMBOL:
            return reject("sudah ada posisi terbuka di simbol ini")

        # Batas posisi per strategi (config.STRATEGY_MAX_POSITIONS)
        max_strat = config.STRATEGY_MAX_POSITIONS.get(signal.strategy)
        if max_strat is not None:
            n_strat = sum(1 for p in open_positions
                          if getattr(p, "strategy", None) == signal.strategy)
            if n_strat >= max_strat:
                return reject(
                    f"plafon posisi strategi {signal.strategy} ({max_strat})")

        entry = signal.entry_ref
        sl_dist = abs(entry - signal.sl_price)
        if sl_dist <= 0 or entry <= 0:
            return reject("jarak SL tidak sah")

        # Gerbang biaya: biaya round-trip vs jarak SL (audit 28 Nov 2026)
        cost_pct = 2.0 * (config.TAKER_FEE_RATE
                          + config.SLIPPAGE_BPS / 10000.0)
        ratio = cost_pct / (sl_dist / entry)
        if ratio > config.MAX_COST_TO_SL_RATIO:
            return reject(
                f"biaya {ratio:.2f}R > batas {config.MAX_COST_TO_SL_RATIO:.2f}R "
                f"(SL {sl_dist / entry * 100:.2f}% terlalu dekat)")

        # Sizing berbasis risiko — % risiko per strategi bila terdaftar
        risk_pct = config.STRATEGY_RISK_PCT.get(
            signal.strategy, config.RISK_PCT_PER_TRADE)
        risk_amount = equity * risk_pct
        qty = risk_amount / sl_dist
        notional = qty * entry

        # Plafon per simbol
        cap_symbol = equity * config.PER_SYMBOL_EXPOSURE_CAP
        if notional > cap_symbol:
            notional = cap_symbol
            qty = notional / entry

        # Plafon leverage total
        used = sum(p.notional for p in open_positions)
        room = equity * config.MAX_TOTAL_LEVERAGE - used
        if room <= 0:
            return reject("plafon leverage total tercapai")
        if notional > room:
            notional = room
            qty = notional / entry

        if notional < config.MIN_NOTIONAL:
            return reject(f"notional di bawah minimum ({config.MIN_NOTIONAL})")

        intent = Intent(signal.strategy, signal.symbol, signal.side,
                        qty, notional, entry, signal.sl_price,
                        signal.tp_price, signal.reason,
                        getattr(signal, "trailing_atr_mult", 0.0))
        return Decision(True, "ok", intent)
