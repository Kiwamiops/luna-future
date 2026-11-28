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
    def proven(self):
        """PROVEN setelah >= config.PROVEN_TRADES trade tertutup."""
        return self.trades >= config.PROVEN_TRADES

    def as_dict(self):
        return {"name": self.name, "family": self.family,
                "proven": self.proven,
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
