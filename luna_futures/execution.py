"""Lapis 6 — Execution Engine: PAPER SIMULATOR SAJA.

KUNCI KERAS FASE 1: kelas satu-satunya di sini adalah PaperBroker.
Tidak ada jalur order ke exchange, tidak ada kredensial, dan modul ini
tidak mengimpor apa pun yang bisa mengirim order riil.

Model simulator:
- Fill pasar memakai sisi buku berjalan: long beli di ask, short jual di
  bid, ditambah slippage adverse config.SLIPPAGE_BPS.
- Fee taker config.TAKER_FEE_RATE dipotong saat buka dan tutup.
- SL/TP dipantau pada mark price; fill tutup memakai mark + slippage.
- Akuntansi dapat direkonsiliasi dari ledger fill kapan pun (reconcile()).
"""
import json
import os
import time
from dataclasses import dataclass, field

from . import config


@dataclass
class Position:
    id: int
    strategy: str
    symbol: str
    side: str               # long | short
    qty: float
    entry_price: float
    notional: float
    sl_price: float
    tp_price: float
    entry_fee: float
    opened_ts: float
    trailing_atr_mult: float = 0.0   # >0: trailing stop x ATR (mis. BO_DONCHIAN)
    trail_peak: float = 0.0          # mark ekstrem searah posisi (utk trailing)

    def unrealized(self, mark):
        d = 1.0 if self.side == "long" else -1.0
        return (mark - self.entry_price) * self.qty * d


@dataclass
class Fill:
    ts: float
    kind: str               # OPEN | CLOSE
    position_id: int
    strategy: str
    symbol: str
    side: str
    qty: float
    price: float
    fee: float
    reason: str
    pnl: float = 0.0        # khusus CLOSE: PnL bersih trade (termasuk fee)


class PaperBroker:
    def __init__(self, data_dir=None):
        self.data_dir = data_dir or config.DATA_DIR
        self.start_equity = config.PAPER_START_EQUITY
        self.cash = self.start_equity
        self.positions = {}          # id -> Position
        self.fills = []              # ledger semua fill (sesi ini + muatan)
        self.events = []             # fill baru yang belum dikonsumsi engine
        self.realized_pnl = 0.0
        self.total_fees = 0.0
        self._next_id = 1
        self._load()

    # ------------------------------------------------------------------
    # Persistensi paper (state.json + trades.jsonl)
    # ------------------------------------------------------------------
    def _state_path(self):
        return os.path.join(self.data_dir, "paper_state.json")

    def _trades_path(self):
        return os.path.join(self.data_dir, "paper_trades.jsonl")

    def _load(self):
        try:
            with open(self._state_path()) as f:
                s = json.load(f)
            self.cash = s["cash"]
            self.realized_pnl = s["realized_pnl"]
            self.total_fees = s["total_fees"]
            self._next_id = s["next_id"]
            for p in s["positions"]:
                pos = Position(**p)
                self.positions[pos.id] = pos
        except Exception:
            pass
        # Muat ledger fill lama agar reconcile() valid lintas restart.
        try:
            with open(self._trades_path()) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        self.fills.append(Fill(**json.loads(line)))
        except Exception:
            pass

    def save(self):
        os.makedirs(self.data_dir, exist_ok=True)
        s = {"cash": self.cash, "realized_pnl": self.realized_pnl,
             "total_fees": self.total_fees, "next_id": self._next_id,
             "positions": [vars(p) for p in self.positions.values()],
             "saved_ts": time.time()}
        tmp = self._state_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(s, f)
        os.replace(tmp, self._state_path())

    def _record(self, fill):
        self.fills.append(fill)
        self.events.append(fill)
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            with open(self._trades_path(), "a") as f:
                f.write(json.dumps(vars(fill)) + "\n")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Eksekusi paper
    # ------------------------------------------------------------------
    def open_position(self, intent, best_bid, best_ask):
        slip = config.SLIPPAGE_BPS / 10000.0
        if intent.side == "long":
            price = best_ask * (1 + slip)
        else:
            price = best_bid * (1 - slip)
        if price <= 0:
            return None
        notional = intent.qty * price
        fee = notional * config.TAKER_FEE_RATE
        pos = Position(id=self._next_id, strategy=intent.strategy,
                       symbol=intent.symbol, side=intent.side,
                       qty=intent.qty, entry_price=price, notional=notional,
                       sl_price=intent.sl_price, tp_price=intent.tp_price,
                       entry_fee=fee, opened_ts=time.time(),
                       trailing_atr_mult=getattr(
                           intent, "trailing_atr_mult", 0.0),
                       trail_peak=price)
        self._next_id += 1
        self.cash -= fee
        self.total_fees += fee
        self.positions[pos.id] = pos
        fill = Fill(time.time(), "OPEN", pos.id, pos.strategy, pos.symbol,
                    pos.side, pos.qty, price, fee, intent.reason)
        self._record(fill)
        return fill

    def close_position(self, pos, mark, reason):
        slip = config.SLIPPAGE_BPS / 10000.0
        if pos.side == "long":
            price = mark * (1 - slip)
        else:
            price = mark * (1 + slip)
        d = 1.0 if pos.side == "long" else -1.0
        gross = (price - pos.entry_price) * pos.qty * d
        exit_fee = pos.qty * price * config.TAKER_FEE_RATE
        trade_pnl = gross - pos.entry_fee - exit_fee
        self.cash += gross - exit_fee
        self.total_fees += exit_fee
        self.realized_pnl += trade_pnl
        del self.positions[pos.id]
        fill = Fill(time.time(), "CLOSE", pos.id, pos.strategy, pos.symbol,
                    pos.side, pos.qty, price, exit_fee, reason, trade_pnl)
        self._record(fill)
        return fill

    def monitor(self, marks, atrs=None):
        """Periksa SL/TP/trailing semua posisi.

        marks: symbol -> mark price. atrs (opsional): symbol -> ATR saat
        ini, wajib ada agar trailing stop posisi trailing_atr_mult > 0
        bergerak; tanpa ATR, posisi trailing hanya memakai SL awal.
        Trailing hanya mengetatkan SL, tidak pernah melonggarkan.
        """
        closed = []
        for pos in list(self.positions.values()):
            mark = marks.get(pos.symbol)
            if not mark:
                continue
            eff_sl = pos.sl_price
            if pos.trailing_atr_mult > 0 and atrs:
                atr = atrs.get(pos.symbol)
                if atr:
                    dist = pos.trailing_atr_mult * atr
                    if pos.side == "long":
                        pos.trail_peak = max(pos.trail_peak or mark, mark)
                        eff_sl = max(eff_sl, pos.trail_peak - dist)
                    else:
                        pos.trail_peak = min(pos.trail_peak or mark, mark)
                        eff_sl = min(eff_sl, pos.trail_peak + dist)
            hit = None
            if pos.side == "long":
                if mark <= eff_sl:
                    hit = "TRAIL" if eff_sl > pos.sl_price else "SL"
                elif mark >= pos.tp_price:
                    hit = "TP"
            else:
                if mark >= eff_sl:
                    hit = "TRAIL" if eff_sl < pos.sl_price else "SL"
                elif mark <= pos.tp_price:
                    hit = "TP"
            if hit:
                closed.append(self.close_position(pos, mark, hit))
        return closed

    # ------------------------------------------------------------------
    # Akuntansi
    # ------------------------------------------------------------------
    def equity(self, marks):
        eq = self.cash
        for pos in self.positions.values():
            mark = marks.get(pos.symbol)
            if mark:
                eq += pos.unrealized(mark)
        return eq

    def reconcile(self):
        """Putar ulang ledger fill dari awal; cocokkan kas & posisi.

        Matematika kas: buka -> kas -= fee masuk.
        Tutup -> pnl bersih fill = gross - fee masuk - fee keluar,
        jadi kontribusi kas saat tutup = gross - fee keluar
        = pnl bersih + fee masuk.
        """
        cash = self.start_equity
        entry_fees = {}
        open_ids = {}
        for f in self.fills:
            if f.kind == "OPEN":
                cash -= f.fee
                entry_fees[f.position_id] = f.fee
                open_ids[f.position_id] = f.qty
            else:
                cash += f.pnl + entry_fees.get(f.position_id, 0.0)
                open_ids.pop(f.position_id, None)
        ok_cash = abs(cash - self.cash) < 1e-6
        ok_pos = set(open_ids) == set(self.positions)
        return {"ok": bool(ok_cash and ok_pos),
                "cash_recomputed": cash, "cash_actual": self.cash,
                "positions_match": bool(ok_pos)}
