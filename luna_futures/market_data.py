"""Lapis 1 — Market Data Engine (Binance USD-M, data publik, tanpa kunci).

Universe = SELURUH perpetual USD-M. Umpan bertingkat:
- Stream ringan gabungan (!miniTicker@arr) memantau semua simbol: harga
  terakhir + volume 24 jam — bahan saringan aktivitas.
- Umpan penuh (klines 1m/15m/1h, depth20, aggTrade, markPrice/funding,
  open interest via REST) hanya untuk simbol yang lolos ambang likuiditas
  config.QUOTE_VOLUME_MIN_24H. Ini gerbang mutu data, bukan pengecilan
  universe: simbol lain tetap dipantau dan bisa naik kelas kapan pun.

Endpoint websocket Binance terpisah (lihat config): stream pasar
(kline/mark/agg/mini) di /market/stream, depth di /public/stream —
karena itu umpan penuh memakai DUA koneksi. Payload depth memakai
kunci ringkas "b"/"a" (bukan "bids"/"asks" ala REST).
"""
import asyncio
import json
import time
from collections import deque

from . import config, rest
from .wsclient import WSClient


class SymbolBook:
    __slots__ = ("symbol", "candles", "bids", "asks", "last_price",
                 "mark_price", "funding_rate", "open_interest", "oi_hist",
                 "agg_trades", "agg_quote", "flow", "bootstrapped", "updated")

    def __init__(self, symbol):
        self.symbol = symbol
        self.candles = {tf: deque(maxlen=config.CANDLE_LIMIT)
                        for tf in config.FULL_FEED_TIMEFRAMES}
        self.bids = []
        self.asks = []
        self.last_price = 0.0
        self.mark_price = 0.0
        self.funding_rate = 0.0
        self.open_interest = 0.0
        self.oi_hist = deque(maxlen=180)   # (ts, OI) hasil polling
        self.agg_trades = 0
        self.agg_quote = 0.0
        self.flow = {}      # menit-epoch -> [taker_buy_quote, taker_sell_quote]
        self.bootstrapped = False
        self.updated = 0.0

    def best_bid(self):
        return self.bids[0][0] if self.bids else (self.last_price or self.mark_price)

    def best_ask(self):
        return self.asks[0][0] if self.asks else (self.last_price or self.mark_price)

    def price(self):
        return self.mark_price or self.last_price

    def record_oi(self, oi, ts=None):
        self.open_interest = oi
        self.oi_hist.append((ts if ts is not None else time.time(), oi))

    def oi_change_pct(self, window_sec=3600, now=None):
        """Perubahan open interest (%) selama ~window_sec; None bila riwayat
        belum cukup (butuh sampel berumur 0,6x-1,5x jendela)."""
        now = now if now is not None else time.time()
        if not self.oi_hist or self.open_interest <= 0:
            return None
        best = None
        for ts, oi in self.oi_hist:
            age = now - ts
            if 0.6 * window_sec <= age <= 1.5 * window_sec and oi > 0:
                if best is None or abs(age - window_sec) < abs(best[0] - window_sec):
                    best = (age, oi)
        if best is None:
            return None
        return (self.open_interest - best[1]) / best[1] * 100.0

    def add_trade(self, price, qty, ts_ms, buyer_is_maker):
        """Catat aggTrade ke bucket per menit. buyer_is_maker=True berarti
        penjual yang agresif (taker sell)."""
        minute = int(ts_ms // 60000)
        b = self.flow.get(minute)
        if b is None:
            b = self.flow[minute] = [0.0, 0.0]
            for k in [k for k in self.flow if k < minute - 40]:
                del self.flow[k]
        b[1 if buyer_is_maker else 0] += price * qty

    def flow_delta(self, window_min=15, now=None):
        """(delta_ratio, menit_tercakup, total_quote) taker buy vs sell.

        delta_ratio = (buy - sell) / (buy + sell); None bila belum ada data.
        """
        now = now if now is not None else time.time()
        cur = int(now // 60)
        buy = sell = 0.0
        minutes = 0
        for m, (b, s_) in self.flow.items():
            if cur - window_min < m <= cur:
                buy += b
                sell += s_
                minutes += 1
        total = buy + sell
        if total <= 0:
            return None, 0, 0.0
        return (buy - sell) / total, minutes, total

    def depth_imbalance(self, levels=10):
        """(bid - ask) / (bid + ask) notional di N level teratas; None bila kosong."""
        bid = sum(p * q for p, q in self.bids[:levels])
        ask = sum(p * q for p, q in self.asks[:levels])
        if bid + ask <= 0:
            return None
        return (bid - ask) / (bid + ask)


class MarketDataEngine:
    def __init__(self, on_kline_closed=None):
        self.on_kline_closed = on_kline_closed or (lambda s, tf: None)
        self.universe = {}          # symbol -> {status, contractType}
        self.light = {}             # symbol -> {price, quote_vol, ts}
        self.candidates = []        # simbol umpan penuh, urut volume desc
        self.books = {}             # symbol -> SymbolBook (kandidat saja)
        self.ws_light_ok = False
        self.ws_market_ok = False
        self.ws_public_ok = False
        self.msg_count = 0
        self.started_at = time.time()
        self._market_client = None
        self._public_client = None
        self._tasks = []
        self._running = False

    @property
    def ws_full_ok(self):
        """Umpan penuh sehat = koneksi pasar DAN koneksi depth hidup."""
        return bool(self.ws_market_ok and self.ws_public_ok)

    # ------------------------------------------------------------------
    # Universe & saringan
    # ------------------------------------------------------------------
    async def refresh_universe(self):
        info = await rest.exchange_info()
        uni = {}
        for s in info.get("symbols", []):
            if (s.get("contractType") == "PERPETUAL"
                    and s.get("quoteAsset") == "USDT"
                    and s.get("status") == "TRADING"):
                uni[s["symbol"]] = {"status": s["status"]}
        self.universe = uni
        return len(uni)

    async def seed_screen_from_rest(self):
        rows = await rest.ticker_24h_all()
        for r in rows:
            sym = r.get("symbol")
            if sym in self.universe:
                try:
                    self.light[sym] = {
                        "price": float(r["lastPrice"]),
                        "open": float(r["openPrice"]),
                        "quote_vol": float(r["quoteVolume"]),
                        "high": float(r.get("highPrice") or 0.0),
                        "low": float(r.get("lowPrice") or 0.0),
                        "ts": time.time(),
                    }
                except (KeyError, ValueError):
                    continue

    def screen(self):
        """Terapkan saringan likuiditas ke data ringan terkini."""
        ranked = sorted(
            ((s, d["quote_vol"]) for s, d in self.light.items()
             if s in self.universe),
            key=lambda x: x[1], reverse=True)
        passed = [s for s, qv in ranked
                  if qv >= config.QUOTE_VOLUME_MIN_24H
                  and s not in config.SCREEN_BLACKLIST
                  and self._range_ok(self.light[s])]
        return passed[:config.MAX_FULL_FEED_SYMBOLS]

    @staticmethod
    def _range_ok(d):
        """Rentang 24 jam cukup lebar. Tanpa data high/low -> lolos."""
        hi, lo, px = d.get("high"), d.get("low"), d.get("price")
        if not hi or not lo or not px:
            return True
        return (hi - lo) / px * 100.0 >= config.SCREEN_MIN_RANGE_24H_PCT

    # ------------------------------------------------------------------
    # Stream ringan — seluruh universe
    # ------------------------------------------------------------------
    def _on_light_message(self, text):
        self.msg_count += 1
        try:
            msg = json.loads(text)
        except ValueError:
            return
        data = msg.get("data")
        if not isinstance(data, list):
            return
        now = time.time()
        for d in data:
            sym = d.get("s")
            if sym in self.universe:
                try:
                    self.light[sym] = {"price": float(d["c"]),
                                       "open": float(d["o"]),
                                       "quote_vol": float(d["q"]),
                                       "high": float(d.get("h") or 0.0),
                                       "low": float(d.get("l") or 0.0),
                                       "ts": now}
                except (KeyError, ValueError, TypeError):
                    continue

    async def _light_ws_loop(self):
        while self._running:
            client = WSClient(config.BINANCE_WS_MARKET, self._on_light_message,
                              on_disconnect=lambda: setattr(
                                  self, "ws_light_ok", False))
            try:
                await client.connect()
                await client.send_text(json.dumps(
                    {"method": "SUBSCRIBE", "params": ["!miniTicker@arr"],
                     "id": 1}))
                self.ws_light_ok = True
                await client.run()
            except Exception:
                self.ws_light_ok = False
            if self._running:
                await asyncio.sleep(3)

    # ------------------------------------------------------------------
    # Umpan penuh — kandidat saja, langganan dinamis
    # ------------------------------------------------------------------
    @staticmethod
    def _market_streams_for(symbol):
        """Stream data pasar — koneksi /market/stream."""
        s = symbol.lower()
        return [f"{s}@kline_1m", f"{s}@kline_15m", f"{s}@kline_1h",
                f"{s}@aggTrade", f"{s}@markPrice@1s"]

    @staticmethod
    def _public_streams_for(symbol):
        """Stream publik — koneksi /public/stream (order book saja)."""
        return [f"{symbol.lower()}@depth20@500ms"]

    async def _ws_send(self, client, method, streams):
        # Binance: maks ~10 pesan/detik per koneksi; kirim per kelompok.
        for i in range(0, len(streams), 40):
            chunk = streams[i:i + 40]
            await client.send_text(json.dumps(
                {"method": method, "params": chunk, "id": int(time.time()) % 100000}))
            await asyncio.sleep(0.25)

    async def _apply_candidate_diff(self, new_candidates):
        old = set(self.candidates)
        new = set(new_candidates)
        self.candidates = list(new_candidates)
        for sym in new - old:
            self.books[sym] = SymbolBook(sym)
            asyncio.ensure_future(self._bootstrap(sym))
        for sym in old - new:
            self.books.pop(sym, None)
        for client, streams_of in (
                (self._market_client, self._market_streams_for),
                (self._public_client, self._public_streams_for)):
            if client and client.connected:
                add = [st for sym in new - old for st in streams_of(sym)]
                rem = [st for sym in old - new for st in streams_of(sym)]
                if add:
                    await self._ws_send(client, "SUBSCRIBE", add)
                if rem:
                    await self._ws_send(client, "UNSUBSCRIBE", rem)

    async def _bootstrap(self, symbol):
        book = self.books.get(symbol)
        if book is None:
            return
        try:
            for tf, lim in (("15m", 200), ("1h", 200), ("1m", 100)):
                rows = await rest.klines(symbol, tf, lim)
                dq = book.candles[tf]
                for r in rows:
                    dq.append({"t": int(r[0]), "o": float(r[1]),
                               "h": float(r[2]), "l": float(r[3]),
                               "c": float(r[4]), "v": float(r[5])})
                await asyncio.sleep(0.05)
            book.bootstrapped = True
        except Exception:
            book.bootstrapped = False

    def _on_full_message(self, text):
        self.msg_count += 1
        try:
            msg = json.loads(text)
        except ValueError:
            return
        stream = msg.get("stream", "")
        data = msg.get("data")
        if not isinstance(data, dict):
            return
        symbol = stream.split("@")[0].upper()
        book = self.books.get(symbol)
        if book is None:
            return
        book.updated = time.time()
        try:
            if "@kline_" in stream:
                k = data["k"]
                tf = k["i"]
                dq = book.candles[tf]
                candle = {"t": int(k["t"]), "o": float(k["o"]),
                          "h": float(k["h"]), "l": float(k["l"]),
                          "c": float(k["c"]), "v": float(k["v"])}
                if dq and dq[-1]["t"] == candle["t"]:
                    dq[-1] = candle
                else:
                    dq.append(candle)
                book.last_price = candle["c"]
                if k["x"]:  # candle tutup
                    self.on_kline_closed(symbol, tf)
            elif "@depth" in stream:
                # Payload depth websocket memakai kunci ringkas "b"/"a";
                # "bids"/"asks" hanya ada di REST — terima keduanya.
                bids = data.get("b") or data.get("bids") or []
                asks = data.get("a") or data.get("asks") or []
                book.bids = [(float(p), float(q)) for p, q in bids[:20]]
                book.asks = [(float(p), float(q)) for p, q in asks[:20]]
            elif "@aggTrade" in stream:
                book.last_price = float(data["p"])
                book.agg_trades += 1
                book.agg_quote += float(data["p"]) * float(data["q"])
                book.add_trade(float(data["p"]), float(data["q"]),
                               float(data.get("T") or time.time() * 1000),
                               bool(data.get("m")))
            elif "@markPrice" in stream:
                book.mark_price = float(data["p"])
                book.funding_rate = float(data["r"])
        except (KeyError, ValueError, TypeError):
            return

    def _feed_down(self, kind):
        if kind == "market":
            self.ws_market_ok = False
        else:
            self.ws_public_ok = False

    async def _feed_loop(self, kind):
        """Satu koneksi umpan penuh. kind="market": kline/agg/mark di
        /market/stream. kind="public": depth di /public/stream."""
        if kind == "market":
            url, streams_of = (config.BINANCE_WS_MARKET,
                               self._market_streams_for)
        else:
            url, streams_of = (config.BINANCE_WS_PUBLIC,
                               self._public_streams_for)
        while self._running:
            client = WSClient(url, self._on_full_message,
                              on_disconnect=lambda k=kind: self._feed_down(k))
            if kind == "market":
                self._market_client = client
            else:
                self._public_client = client
            try:
                await client.connect()
                if kind == "market":
                    self.ws_market_ok = True
                else:
                    self.ws_public_ok = True
                streams = [st for sym in self.candidates
                           for st in streams_of(sym)]
                if streams:
                    await self._ws_send(client, "SUBSCRIBE", streams)
                await client.run()
            except Exception:
                pass
            self._feed_down(kind)
            if self._running:
                await asyncio.sleep(3)

    # ------------------------------------------------------------------
    # Poller OI + loop pemeliharaan
    # ------------------------------------------------------------------
    async def _oi_loop(self):
        while self._running:
            for sym in list(self.candidates):
                if not self._running:
                    break
                try:
                    d = await rest.open_interest(sym)
                    book = self.books.get(sym)
                    if book is not None:
                        book.record_oi(float(d["openInterest"]))
                except Exception:
                    pass
                await asyncio.sleep(0.1)
            await asyncio.sleep(config.OI_POLL_INTERVAL_SEC)

    async def _maintenance_loop(self):
        last_universe = time.time()
        while self._running:
            await asyncio.sleep(10)
            try:
                new_candidates = self.screen()
                if new_candidates != self.candidates:
                    await self._apply_candidate_diff(new_candidates)
            except Exception:
                pass
            if time.time() - last_universe > config.UNIVERSE_REFRESH_SEC:
                last_universe = time.time()
                try:
                    await self.refresh_universe()
                except Exception:
                    pass

    # ------------------------------------------------------------------
    async def start(self):
        self._running = True
        await self.refresh_universe()
        try:
            await self.seed_screen_from_rest()
        except Exception:
            pass
        self.candidates = self.screen()
        for sym in self.candidates:
            self.books[sym] = SymbolBook(sym)
        self._tasks = [
            asyncio.ensure_future(self._light_ws_loop()),
            asyncio.ensure_future(self._feed_loop("market")),
            asyncio.ensure_future(self._feed_loop("public")),
            asyncio.ensure_future(self._oi_loop()),
            asyncio.ensure_future(self._maintenance_loop()),
        ]
        for sym in self.candidates:
            asyncio.ensure_future(self._bootstrap(sym))

    async def stop(self):
        self._running = False
        for t in self._tasks:
            t.cancel()
        self._tasks = []
