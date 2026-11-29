"""Lapis 4 — Strategy Selection Engine.

Fase 1 berjalan dalam MODE BAYANGAN (SHADOW): lapis ini mencatat kinerja
setiap strategi (sinyal, trade, winrate, PnL bersih) dan menyusun ranking,
tetapi TIDAK memilih/mematikan strategi secara otomatis. Pemilihan
otomatis adalah keputusan fase berikutnya, setelah ada bukti paper.
"""
from . import config


class StrategyStats:
    def __init__(self, name, family):
        self.name = name
        self.family = family
        self.signals = 0
        self.trades = 0
        self.wins = 0
        self.losses = 0
        self.net_pnl = 0.0
        self.gross_win = 0.0
        self.gross_loss = 0.0

    @property
    def winrate(self):
        if self.trades == 0:
            return 0.0
        return self.wins / self.trades * 100.0

    @property
    def expectancy(self):
        """PnL bersih rata-rata per trade (USD)."""
        return self.net_pnl / self.trades if self.trades else 0.0

    @property
    def profit_factor(self):
        """Gross win / |gross loss|; None bila belum ada kerugian."""
        if self.gross_loss < 0:
            return self.gross_win / -self.gross_loss
        return None

    @property
    def proven(self):
        """PROVEN: >= PROVEN_TRADES trade tertutup DAN expectancy bersih > 0
        DAN profit factor >= PROVEN_MIN_PROFIT_FACTOR (audit 28 Nov 2026:
        jumlah trade saja tidak membuktikan apa pun)."""
        if self.trades < config.PROVEN_TRADES or self.expectancy <= 0:
            return False
        pf = self.profit_factor
        return pf is None or pf >= config.PROVEN_MIN_PROFIT_FACTOR

    def as_dict(self):
        pf = self.profit_factor
        return {"name": self.name, "family": self.family,
                "proven": self.proven,
                "expectancy": round(self.expectancy, 4),
                "profit_factor": round(pf, 2) if pf is not None else None,
                "signals": self.signals, "trades": self.trades,
                "wins": self.wins, "losses": self.losses,
                "winrate": round(self.winrate, 1),
                "net_pnl": round(self.net_pnl, 2)}


class PerformanceBook:
    MODE = "SHADOW"  # ranking saja; tidak ada seleksi otomatis di Fase 1

    def __init__(self, strategies):
        self.stats = {s.name: StrategyStats(s.name, s.family)
                      for s in strategies}

    def record_signal(self, strategy_name):
        st = self.stats.get(strategy_name)
        if st:
            st.signals += 1

    def record_close(self, fill):
        st = self.stats.get(fill.strategy)
        if not st:
            return
        st.trades += 1
        st.net_pnl += fill.pnl
        if fill.pnl > 0:
            st.wins += 1
            st.gross_win += fill.pnl
        else:
            st.losses += 1
            st.gross_loss += fill.pnl

    def ranking(self):
        """Urutan ranking bayangan: PnL bersih desc, lalu jumlah trade desc."""
        return sorted(self.stats.values(),
                      key=lambda s: (s.net_pnl, s.trades), reverse=True)
