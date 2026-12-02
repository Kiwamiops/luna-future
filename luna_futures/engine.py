"""Orkestrator: mengikat 6 lapis menjadi satu proses asyncio.

Alur: MarketData (kline 15m tutup) -> Analysis -> Strategies -> Selection
(catat sinyal) -> Risk (gerbang) -> PaperBroker (eksekusi paper) ->
Selection (catat hasil). Monitor 1 detik: SL/TP, rem harian, rekonsiliasi.
"""
import asyncio
import json
import os
import queue
import threading
import time
from collections import Counter, deque

from . import analysis, config
from .execution import PaperBroker
from .market_data import MarketDataEngine
from .risk import RiskEngine
from .selection import PerformanceBook
from .strategies import default_strategies

TF_MS = {"1m": 60_000, "15m": 900_000, "1h": 3_600_000}


def closed_only(candles, tf, now_ms):
    """Buang candle terakhir bila masih terbentuk."""
    if not candles:
        return []
    last = candles[-1]
    if last["t"] + TF_MS[tf] > now_ms:
        return list(candles[:-1])
    return list(candles)


class Engine:
    def __init__(self):
        config.assert_phase1_locks()
        self.md = MarketDataEngine(on_kline_closed=self._on_kline_closed)
        self.risk = RiskEngine()
        self.broker = PaperBroker()
        self.strategies = default_strategies()
        self.momentum = next(
            (s for s in self.strategies if s.name == "MOM_ROC"), None)
        self.statarb = next(
            (s for s in self.strategies if s.name == "STAT_ARB"), None)
        self.hybrid = next(
            (s for s in self.strategies if s.name == "HYBRID"), None)
        self._recent = {}            # symbol -> [Signal] untuk konsensus HYBRID
        self.selection = PerformanceBook(self.strategies)
        self._queue = asyncio.Queue()
        self._cooldowns = {}
        self._bootstrapped_seen = set()
        self.snaps = {}              # symbol -> Snapshot analisis terakhir
        self.exec_log = deque(maxlen=60)
        self.state = {}
        self.reconcile_status = {"ok": None}
        self.started_at = time.time()
        self._running = False
        # --- Dashboard v2: kontrol operator + riwayat ekuitas ---
        self.paused = False
        self.killed = False
        self.strategy_on = {s.name: True for s in self.strategies}
        self._control_q = queue.Queue()
        self.eq_hist = deque(maxlen=config.EQUITY_HISTORY_MAX)
        self.peak_equity = self.broker.start_equity
        self._load_control()
        self._load_equity_history()
        # Statistik strategi dibangun ulang dari ledger fill agar ambang
        # PROVEN (30 trade) bersifat kumulatif lintas restart.
        for f in self.broker.fills:
            if f.kind == "CLOSE":
                self.selection.record_close(f)
        self._log("engine init — mode PAPER, live terkunci mati")

    # ------------------------------------------------------------------
    def _log(self, text):
        self.exec_log.appendleft({"ts": time.time(), "text": text})

    # ------------------------------------------------------------------
    # Kontrol operator (dashboard v2) — persisten di data/control.json.
    # Perintah dari thread dashboard dimasukkan ke antrean dan dieksekusi
    # di thread loop utama (monitor) agar tidak balapan dengan eksekusi.
    # ------------------------------------------------------------------
    def _control_path(self):
        return os.path.join(config.DATA_DIR, "control.json")

    def _load_control(self):
        try:
            with open(self._control_path()) as f:
                c = json.load(f)
        except Exception:
            return
        self.paused = bool(c.get("paused", False))
        self.killed = bool(c.get("killed", False))
        for name, on in (c.get("strategies") or {}).items():
            if name in self.strategy_on:
                self.strategy_on[name] = bool(on)
        pct = c.get("daily_brake_pct")
        if pct:
            try:
                self.risk.set_daily_brake(float(pct))
            except (TypeError, ValueError):
                pass

    def _save_control(self):
        try:
            os.makedirs(config.DATA_DIR, exist_ok=True)
            data = {"paused": self.paused, "killed": self.killed,
                    "strategies": dict(self.strategy_on),
                    "daily_brake_pct": self.risk.daily_brake_pct}
            tmp = self._control_path() + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, self._control_path())
        except Exception:
            pass

    def submit_control(self, action, data):
        """Dipanggil thread dashboard; menunggu hasil dari loop utama."""
        box = {}
        done = threading.Event()
        self._control_q.put((action, data or {}, box, done))
        if not done.wait(timeout=8):
            return {"ok": False, "error": "timeout: engine sibuk"}
        return box.get("result", {"ok": False, "error": "tanpa hasil"})

    def _drain_controls(self):
        while True:
            try:
                action, data, box, done = self._control_q.get_nowait()
            except queue.Empty:
                return
            try:
                box["result"] = self._apply_control(action, data)
            except Exception as e:  # kontrol buruk tidak boleh membunuh loop
                box["result"] = {"ok": False, "error": str(e)}
            done.set()

    def _apply_control(self, action, data):
        marks = self._marks()
        if action == "pause":
            self.paused = bool(data.get("paused"))
            if not self.paused:
                self.killed = False
            self._save_control()
            self._log("SYS jeda " + ("AKTIF — entry baru dihentikan"
                                     if self.paused
                                     else "MATI — bot jalan lagi"))
            return {"ok": True, "paused": self.paused}
        if action == "strategy":
            name = data.get("name")
            if name not in self.strategy_on:
                return {"ok": False, "error": f"strategi tak dikenal: {name}"}
            on = bool(data.get("on"))
            if not on and self.strategy_on[name] and \
                    sum(1 for v in self.strategy_on.values() if v) <= 1:
                return {"ok": False,
                        "error": "minimal 1 strategi harus aktif"}
            self.strategy_on[name] = on
            self._save_control()
            self._log(f"SYS strategi {name} "
                      f"{'ON' if on else 'OFF'} (operator)")
            return {"ok": True, "name": name, "on": on}
        if action == "close":
            pos = self.broker.positions.get(data.get("id"))
            if pos is None:
                return {"ok": False, "error": "posisi tidak ditemukan"}
            mark = marks.get(pos.symbol) or pos.entry_price
            fill = self.broker.close_position(pos, mark, "MANUAL")
            self.selection.record_close(fill)
            self.broker.save()
            self._log(f"PAPER CLOSE {fill.symbol} MANUAL @ {fill.price:.4f} "
                      f"pnl {fill.pnl:+.2f} ({fill.strategy})")
            return {"ok": True, "closed": fill.symbol,
                    "pnl": round(fill.pnl, 2)}
        if action == "kill":
            n = 0
            for pos in list(self.broker.positions.values()):
                mark = marks.get(pos.symbol) or pos.entry_price
                fill = self.broker.close_position(pos, mark, "KILL")
                self.selection.record_close(fill)
                n += 1
                self._log(f"PAPER CLOSE {fill.symbol} KILL "
                          f"@ {fill.price:.4f} pnl {fill.pnl:+.2f} "
                          f"({fill.strategy})")
            self.paused = True
            self.killed = True
            self._save_control()
            self.broker.save()
            self._log(f"RISK KILL SWITCH — {n} posisi ditutup, bot dijeda")
            return {"ok": True, "closed_count": n}
        if action == "limit":
            try:
                pct = float(data.get("pct", 0))
            except (TypeError, ValueError):
                return {"ok": False, "error": "batas tidak sah"}
            if not (1.0 <= pct <= 10.0):
                return {"ok": False, "error": "batas harus 1–10%"}
            self.risk.set_daily_brake(pct / 100.0)
            self._save_control()
            self._log(f"RISK batas rugi harian -> {pct:g}% (operator)")
            return {"ok": True, "daily_limit_pct": pct}
        if action == "breaker_reset":
            equity = self.broker.equity(marks)
            self.risk.reset_brake(equity)
            self._log("RISK circuit breaker di-reset operator "
                      "(jangkar hari dihitung ulang)")
            return {"ok": True, "brake": self.risk.brake_active}
        return {"ok": False, "error": f"aksi tak dikenal: {action}"}

    # ------------------------------------------------------------------
    # Riwayat ekuitas untuk grafik dashboard (snapshot berkala, persisten
    # di data/equity_history.jsonl agar grafik tidak mulai dari nol tiap
    # restart).
    # ------------------------------------------------------------------
    def _eq_hist_path(self):
        return os.path.join(config.DATA_DIR, "equity_history.jsonl")

    def _load_equity_history(self):
        try:
            with open(self._eq_hist_path()) as f:
                lines = f.readlines()[-config.EQUITY_HISTORY_MAX:]
        except Exception:
            return
        for line in lines:
            try:
                d = json.loads(line)
                self.eq_hist.append((float(d["ts"]), float(d["equity"])))
            except Exception:
                continue
        if self.eq_hist:
            self.peak_equity = max(self.peak_equity,
                                   max(e for _, e in self.eq_hist))

    def _snapshot_equity(self, equity):
        ts = time.time()
        self.eq_hist.append((ts, round(equity, 2)))
        if equity > self.peak_equity:
            self.peak_equity = equity
        try:
            os.makedirs(config.DATA_DIR, exist_ok=True)
            with open(self._eq_hist_path(), "a") as f:
                f.write(json.dumps({"ts": ts,
                                    "equity": round(equity, 2)}) + "\n")
        except Exception:
            pass

    def _on_kline_closed(self, symbol, tf):
        if tf == "15m":
            try:
                self._queue.put_nowait(symbol)
            except asyncio.QueueFull:
                pass

    # ------------------------------------------------------------------
    def _marks(self):
        marks = {}
        for sym, book in self.md.books.items():
            p = book.price()
            if p:
                marks[sym] = p
        return marks

    def _evaluate_symbol(self, symbol):
        book = self.md.books.get(symbol)
        if book is None or not book.bootstrapped:
            return
        now_ms = int(time.time() * 1000)
        c15 = closed_only(list(book.candles["15m"]), "15m", now_ms)
        c1h = closed_only(list(book.candles["1h"]), "1h", now_ms)
        if len(c15) < 60:
            return
        snap = analysis.analyze(symbol, c15, c1h)
        self._enrich(snap, book)
        self.snaps[symbol] = snap

        batch = []
        for strat in self.strategies:
            if not self.strategy_on.get(strat.name, True):
                continue  # strategi dimatikan operator (dashboard)
            key = (strat.name, symbol)
            last = self._cooldowns.get(key, 0)
            if time.time() - last < config.SIGNAL_COOLDOWN_SEC:
                continue
            try:
                sig = strat.evaluate(symbol, snap, c15, c1h)
            except Exception as e:
                self._log(f"{strat.name} {symbol}: error {e}")
                continue
            if sig is None:
                continue
            self._cooldowns[key] = time.time()
            batch.append(sig)
            self._recent.setdefault(symbol, []).append(sig)
        # HYBRID diproses lebih dulu: konsensus mendapat prioritas atas
        # sinyal komponennya (satu posisi per simbol).
        hyb = self._hybrid_signal(symbol, snap)
        if hyb is not None:
            self._process_signal(hyb, book)
        for sig in batch:
            self._process_signal(sig, book)

    @staticmethod
    def _enrich(snap, book):
        """Isi snap.extra dengan data umpan penuh (funding, OI, order flow)."""
        snap.extra["funding"] = book.funding_rate
        snap.extra["oi"] = book.open_interest
        snap.extra["oi_change"] = book.oi_change_pct(config.OI_WINDOW_SEC)
        snap.extra["imbalance"] = book.depth_imbalance(config.OF_DEPTH_LEVELS)
        delta, minutes, quote = book.flow_delta(config.OF_FLOW_WINDOW_MIN)
        snap.extra["delta"] = delta
        snap.extra["flow_minutes"] = minutes
        snap.extra["flow_quote"] = quote

    def _hybrid_signal(self, symbol, snap):
        """Konsensus HYBRID dari sinyal strategi lain; konsumsi bila terbit."""
        hs = self.hybrid
        now = time.time()
        recent = [s for s in self._recent.get(symbol, [])
                  if now - s.ts <= config.HYB_WINDOW_SEC]
        if recent:
            self._recent[symbol] = recent
        else:
            self._recent.pop(symbol, None)
        if hs is None or not self.strategy_on.get(hs.name, True):
            return None
        key = (hs.name, symbol)
        if now - self._cooldowns.get(key, 0) < config.SIGNAL_COOLDOWN_SEC:
            return None
        try:
            sig = hs.evaluate_ensemble(symbol, snap, recent, now)
        except Exception as e:
            self._log(f"HYBRID {symbol}: error {e}")
            return None
        if sig is not None:
            self._cooldowns[key] = now
            self._recent.pop(symbol, None)   # sinyal dikonsumsi
        return sig

    def _process_signal(self, sig, book):
        """Jalur bersama: catat sinyal -> gerbang risk -> order paper."""
        if self.paused:
            self._log(f"sinyal {sig.strategy} {sig.symbol} diabaikan "
                      f"— bot dijeda")
            return False
        if not self.strategy_on.get(sig.strategy, True):
            self._log(f"sinyal {sig.strategy} {sig.symbol} diabaikan "
                      f"— strategi OFF")
            return False
        self.selection.record_signal(sig.strategy)
        self._log(f"sinyal {sig.strategy} {sig.symbol} {sig.side} "
                  f"@ {sig.entry_ref:.4f} — {sig.reason}")
        marks = self._marks()
        equity = self.broker.equity(marks)
        decision = self.risk.evaluate(sig, equity,
                                      list(self.broker.positions.values()))
        if not decision.ok:
            self._log(f"risk tolak {sig.symbol}: {decision.reason}")
            return False
        fill = self.broker.open_position(decision.intent,
                                         book.best_bid(), book.best_ask())
        if fill:
            self._log(f"PAPER OPEN {sig.symbol} {fill.side} "
                      f"qty={fill.qty:.5f} @ {fill.price:.4f} "
                      f"({fill.strategy})")
            return True
        return False

    def _process_group(self, sigs):
        """Kaki pair (STAT_ARB) masuk bersamaan atau tidak sama sekali."""
        if self.paused or not all(self.strategy_on.get(s.strategy, True)
                                  for s in sigs):
            return
        marks = self._marks()
        equity = self.broker.equity(marks)
        positions = list(self.broker.positions.values())
        for s in sigs:
            self.selection.record_signal(s.strategy)
            if self.md.books.get(s.symbol) is None:
                self._log(f"pair {s.group} batal: data {s.symbol} tidak ada")
                return
        for s in sigs:
            d = self.risk.evaluate(s, equity, positions)
            if not d.ok:
                self._log(f"pair {s.group} batal: risk tolak {s.symbol} "
                          f"— {d.reason}")
                return
        opened = []
        for s in sigs:
            self._log(f"sinyal {s.strategy} {s.symbol} {s.side} "
                      f"@ {s.entry_ref:.4f} — {s.reason}")
            ok = self._process_signal_no_record(s, self.md.books[s.symbol])
            if not ok:
                # kaki kedua gagal: tutup kaki pertama agar tidak telanjang
                for pos in opened:
                    mark = marks.get(pos.symbol) or pos.entry_price
                    fill = self.broker.close_position(
                        pos, mark, "PAIR_BROKEN: kaki lawan gagal terbuka")
                    self.selection.record_close(fill)
                self._log(f"pair {s.group} dibatalkan: kaki {s.symbol} gagal")
                return
            opened.extend(p for p in self.broker.positions.values()
                          if p.symbol == s.symbol
                          and p.strategy == s.strategy)

    def _process_signal_no_record(self, sig, book):
        """Seperti _process_signal tetapi sinyal sudah dicatat pemanggil."""
        marks = self._marks()
        equity = self.broker.equity(marks)
        decision = self.risk.evaluate(sig, equity,
                                      list(self.broker.positions.values()))
        if not decision.ok:
            self._log(f"risk tolak {sig.symbol}: {decision.reason}")
            return False
        fill = self.broker.open_position(decision.intent,
                                         book.best_bid(), book.best_ask())
        if fill:
            self._log(f"PAPER OPEN {sig.symbol} {fill.side} "
                      f"qty={fill.qty:.5f} @ {fill.price:.4f} "
                      f"({fill.strategy})")
            return True
        return False

    def _apply_exits(self, exits, prefix):
        for cr in exits:
            pos = next((p for p in self.broker.positions.values()
                        if p.strategy == cr.strategy
                        and p.symbol == cr.symbol), None)
            book = self.md.books.get(cr.symbol)
            if pos is None:
                continue
            mark = book.price() if book is not None else pos.entry_price
            fill = self.broker.close_position(pos, mark,
                                              f"{prefix}: {cr.reason}")
            self.selection.record_close(fill)
            self._log(f"PAPER CLOSE {fill.symbol} {prefix}: {cr.reason} "
                      f"@ {fill.price:.4f} pnl {fill.pnl:+.2f} "
                      f"({fill.strategy})")

    def _maybe_rebalance_statarb(self):
        """Pindai pair STAT_ARB tiap config.SA_REBALANCE_SEC (portofolio)."""
        strat = self.statarb
        if strat is None:
            return
        now = time.time()
        if now - strat.last_rebalance < config.SA_REBALANCE_SEC:
            return
        now_ms = int(now * 1000)
        candles_by_symbol = {}
        for sym, book in self.md.books.items():
            if not book.bootstrapped:
                continue
            c1h = closed_only(list(book.candles["1h"]), "1h", now_ms)
            if len(c1h) >= config.SA_LOOKBACK_H + 1:
                candles_by_symbol[sym] = ([], c1h)
        if len(candles_by_symbol) < 4:
            return  # data belum cukup; coba lagi pada putaran berikut
        strat.last_rebalance = now
        try:
            entries, exits = strat.evaluate_portfolio(
                self.snaps, candles_by_symbol,
                list(self.broker.positions.values()))
        except Exception as e:
            self._log(f"STAT_ARB scan error: {e}")
            return
        self._apply_exits(exits, "SA_EXIT")
        if not self.strategy_on.get(strat.name, True):
            return
        groups = {}
        for sig in entries:
            groups.setdefault(sig.group, []).append(sig)
        for sigs in groups.values():
            self._process_group(sigs)

    def _maybe_rebalance_momentum(self):
        """Rebalance MOM_ROC tiap config.MOM_REBALANCE_SEC (portofolio)."""
        strat = self.momentum
        if strat is None:
            return
        now = time.time()
        if now - strat.last_rebalance < config.MOM_REBALANCE_SEC:
            return
        now_ms = int(now * 1000)
        candles_by_symbol = {}
        for sym, book in self.md.books.items():
            if not book.bootstrapped:
                continue
            c15 = closed_only(list(book.candles["15m"]), "15m", now_ms)
            c1h = closed_only(list(book.candles["1h"]), "1h", now_ms)
            if len(c1h) >= 2 * config.MOM_VOLUME_LOOKBACK + 1:
                candles_by_symbol[sym] = (c15, c1h)
        need = config.MOM_TOP_N + config.MOM_BOTTOM_N
        if len(candles_by_symbol) < need:
            return  # data belum cukup; coba lagi pada putaran berikut
        strat.last_rebalance = now
        try:
            entries, exits = strat.evaluate_portfolio(
                self.snaps, candles_by_symbol,
                list(self.broker.positions.values()))
        except Exception as e:
            self._log(f"MOM_ROC rebalance error: {e}")
            return
        if strat.last_atr_filtered:
            self._log(f"MOM_ROC: {strat.last_atr_filtered} simbol tersaring "
                      f"filter ATR (> {config.MOM_MAX_ATR_PCT}%)")
        self._apply_exits(exits, "MOM_EXIT")
        for sig in entries:
            book = self.md.books.get(sig.symbol)
            if book is not None:
                self._process_signal(sig, book)

    # ------------------------------------------------------------------
    async def _strategy_loop(self):
        while self._running:
            try:
                symbol = await asyncio.wait_for(self._queue.get(), timeout=5)
                self._evaluate_symbol(symbol)
            except asyncio.TimeoutError:
                pass
            # evaluasi sekali tepat setelah bootstrap selesai
            for sym, book in self.md.books.items():
                if book.bootstrapped and sym not in self._bootstrapped_seen:
                    self._bootstrapped_seen.add(sym)
                    self._evaluate_symbol(sym)
            self._maybe_rebalance_momentum()
            self._maybe_rebalance_statarb()

    async def _monitor_loop(self):
        last_reconcile = 0.0
        last_save = 0.0
        last_snap = 0.0
        last_eq_snap = 0.0
        while self._running:
            await asyncio.sleep(1)
            try:
                self._drain_controls()
                marks = self._marks()
                equity = self.broker.equity(marks)
                self.risk.update_day(equity)
                atrs = {s: sn.atr14 for s, sn in self.snaps.items()
                        if sn.atr14}
                for fill in self.broker.monitor(marks, atrs):
                    self.selection.record_close(fill)
                    self._log(f"PAPER CLOSE {fill.symbol} {fill.reason} "
                              f"@ {fill.price:.4f} pnl {fill.pnl:+.2f} "
                              f"({fill.strategy})")
                now = time.time()
                if now - last_reconcile > config.RECONCILE_INTERVAL_SEC:
                    last_reconcile = now
                    self.reconcile_status = self.broker.reconcile()
                    if not self.reconcile_status["ok"]:
                        self._log("REKONSILIASI GAGAL — periksa ledger")
                if now - last_save > config.STATE_SAVE_INTERVAL_SEC:
                    last_save = now
                    self.broker.save()
                if now - last_snap > 15:
                    last_snap = now
                    self._refresh_snapshots()
                if now - last_eq_snap > config.EQUITY_SNAPSHOT_SEC:
                    last_eq_snap = now
                    self._snapshot_equity(equity)
                self._build_state(marks, equity)
            except Exception as e:
                self._log(f"monitor error: {e}")

    def _refresh_snapshots(self):
        now_ms = int(time.time() * 1000)
        for sym, book in self.md.books.items():
            if not book.bootstrapped:
                continue
            c15 = closed_only(list(book.candles["15m"]), "15m", now_ms)
            c1h = closed_only(list(book.candles["1h"]), "1h", now_ms)
            if len(c15) >= 60:
                snap = analysis.analyze(sym, c15, c1h)
                self._enrich(snap, book)
                self.snaps[sym] = snap

    # ------------------------------------------------------------------
    def _build_state(self, marks, equity):
        positions = []
        for pos in self.broker.positions.values():
            mark = marks.get(pos.symbol, pos.entry_price)
            # Sparkline dashboard v3: deretan close candle 15m terakhir
            # simbol posisi ini dari umpan penuh (data nyata; kosong
            # bila book belum tersedia — tidak pernah dikarang).
            book = self.md.books.get(pos.symbol)
            spark = []
            if book is not None:
                spark = [c["c"] for c in list(book.candles["15m"])[-48:]]
                if mark:
                    spark.append(mark)
            positions.append({
                "id": pos.id, "strategy": pos.strategy, "symbol": pos.symbol,
                "side": pos.side, "qty": pos.qty,
                "entry": pos.entry_price, "mark": mark,
                "upnl": round(pos.unrealized(mark), 2),
                "sl": pos.sl_price, "tp": pos.tp_price,
                "notional": round(pos.notional, 2),
                "opened_ts": pos.opened_ts,
                "spark": spark})
        candidates = []
        for sym in self.md.candidates:
            book = self.md.books.get(sym)
            light = self.md.light.get(sym, {})
            snap = self.snaps.get(sym)
            price = book.price() if book else light.get("price", 0)
            open24 = light.get("open") or 0
            chg_pct = ((price - open24) / open24 * 100.0) if open24 else 0.0
            candidates.append({
                "symbol": sym,
                "price": price,
                "chg_pct": round(chg_pct, 2),
                "quote_vol": light.get("quote_vol", 0),
                "funding": book.funding_rate if book else 0,
                "oi": book.open_interest if book else 0,
                "regime": snap.regime if snap else "-"})
        # --- Dashboard v2: statistik dari ledger fill (persisten) ---
        floating = round(sum(p["upnl"] for p in positions), 2)
        closes = [f for f in self.broker.fills if f.kind == "CLOSE"]
        wins = sum(1 for f in closes if f.pnl > 0)
        day_start_ts = int(time.time()) // 86400 * 86400  # tengah malam UTC
        day_realized = round(
            sum(f.pnl for f in closes if f.ts >= day_start_ts), 2)
        total_notional = round(sum(p["notional"] for p in positions), 2)
        eff_lev = (total_notional / equity) if equity > 0 else 0.0
        peak = max(self.peak_equity, equity)
        dd_peak = ((peak - equity) / peak * 100.0) if peak > 0 else 0.0
        regimes = Counter(self.snaps[s].regime for s in self.md.candidates
                          if s in self.snaps)
        regime = regimes.most_common(1)[0][0] if regimes else "-"
        strat_list = []
        for s in self.selection.ranking():
            d = s.as_dict()
            d["on"] = self.strategy_on.get(s.name, True)
            strat_list.append(d)
        on_count = sum(1 for v in self.strategy_on.values() if v)
        books = {}
        for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
            book = self.md.books.get(sym)
            if book:
                books[sym] = {
                    "mid": book.price(),
                    "bids": [[p, q] for p, q in book.bids[:7]],
                    "asks": [[p, q] for p, q in book.asks[:7]]}
        hist = list(self.eq_hist)
        if len(hist) > 600:
            step = len(hist) / 600.0
            hist = [hist[int(i * step)] for i in range(600)] + [hist[-1]]
        self.state = {
            "ts": time.time(),
            "mode": "PAPER",
            "live_trading": False,
            "uptime_sec": int(time.time() - self.started_at),
            "ws_light": self.md.ws_light_ok,
            "ws_full": self.md.ws_full_ok,
            "msg_count": self.md.msg_count,
            "universe_count": len(self.md.universe),
            "monitored_count": len(self.md.light),
            "passed_count": len(self.md.candidates),
            "candidates": candidates,
            "equity": round(equity, 2),
            "cash": round(self.broker.cash, 2),
            "realized_pnl": round(self.broker.realized_pnl, 2),
            "total_fees": round(self.broker.total_fees, 2),
            "day_pnl_pct": round(self.risk.day_pnl_pct(equity), 2),
            "brake": self.risk.brake_active,
            "reconcile_ok": self.reconcile_status.get("ok"),
            "selection_mode": self.selection.MODE,
            "ranking": [s.name for s in self.selection.ranking()],
            "strategies": strat_list,
            "positions": positions,
            "log": list(self.exec_log)[:40],
            # --- field dashboard v2 ---
            "start_equity": self.broker.start_equity,
            "peak_equity": round(peak, 2),
            "drawdown_pct": round(dd_peak, 2),
            "floating": floating,
            "day_realized": day_realized,
            "day_pnl": round(day_realized + floating, 2),
            "wins": wins,
            "losses": len(closes) - wins,
            "total_trades": len(closes),
            "total_notional": total_notional,
            "eff_leverage": round(eff_lev, 2),
            "exposure_pct": round(eff_lev * 100.0, 1),
            "max_total_leverage": config.MAX_TOTAL_LEVERAGE,
            "max_positions": config.MAX_CONCURRENT_POSITIONS,
            "paused": self.paused,
            "killed": self.killed,
            "daily_limit_pct": round(self.risk.daily_brake_pct * 100.0, 2),
            "regime": regime,
            "trades": [{"symbol": f.symbol, "side": f.side,
                        "pnl": round(f.pnl, 2), "strategy": f.strategy,
                        "ts": f.ts, "reason": f.reason}
                       for f in reversed(closes[-12:])],
            "books": books,
            "equity_hist": [[ts, eq] for ts, eq in hist],
            "engines": [
                {"m": f"{len(self.md.light)} simbol · "
                      f"{len(self.md.candidates)} umpan penuh"},
                {"m": f"rezim dominan: {regime}"},
                {"m": f"{on_count}/{len(self.strategies)} strategi aktif · "
                      f"{len(positions)} posisi"},
                {"m": f"mode SHADOW · top: "
                      f"{strat_list[0]['name'] if strat_list else '—'}"},
                {"m": f"exposure {eff_lev * 100:.0f}% ekuitas · "
                      f"DD {dd_peak:.1f}%"},
                {"m": f"{len(self.broker.fills)} fill · rekonsiliasi "
                      f"{'OK' if self.reconcile_status.get('ok') else '…'} · "
                      f"{'JEDA' if self.paused else 'jalan'}"},
            ],
            "exchanges": [
                {"name": "Binance",
                 "status": "AKTIF" if self.md.ws_full_ok else "PUTUS"},
                {"name": "Bybit", "status": "BELUM ADA"},
                {"name": "OKX", "status": "BELUM ADA"}],
        }

    # ------------------------------------------------------------------
    async def run(self):
        self._running = True
        await self.md.start()
        self._log(f"data engine jalan — universe {len(self.md.universe)} "
                  f"simbol, lolos saringan {len(self.md.candidates)}")
        self._snapshot_equity(self.broker.equity({}))
        self._build_state({}, self.broker.cash)
        await asyncio.gather(self._strategy_loop(), self._monitor_loop())

    async def stop(self):
        self._running = False
        await self.md.stop()
        self.broker.save()
