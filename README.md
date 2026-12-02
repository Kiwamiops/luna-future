# Luna Futures — Bot Futures Kripto (Fase 1)

Bot futures kripto modular milik user, dibangun dari arsitektur pada
tangkapan layar user (25 Nov 2026). **Status: Fase 1 — PAPER SIMULATOR
di atas data live. Belum ada jalur order riil, belum ada kunci API.**

## Arsitektur terkunci (6 lapis)

| # | Lapis | Modul | Isi |
|---|-------|-------|-----|
| 1 | Market Data Engine | `market_data.py` | Candles multi-TF, order book, trades, funding rate, open interest (Binance USD-M publik: websocket fstream + REST) |
| 2 | Market Analysis Engine | `analysis.py` | Tren, volatilitas, momentum, classifier rezim (TREND_UP / TREND_DOWN / RANGE / HIGH_VOL) |
| 3 | Multi-Strategy Engine (CORE) | `strategies.py` | Antarmuka plug-in; 10 strategi, **SEMUA UNPROVEN**: `MR_RSI_BB` (Mean Reversion), `BO_DONCHIAN` (Breakout Donchian + trailing 2×ATR), `MOM_ROC` (Momentum ROC 24 jam lintas-simbol, rebalance 1 jam), `VOL_SQUEEZE` (Volatility: BB di dalam Keltner), `ORDER_FLOW` (imbalance depth + delta taker), `FUNDING` (fade funding ekstrem), `STAT_ARB` (pair berkorelasi, z-score, dollar-neutral), `OI_MOMENTUM` (harga + lonjakan open interest), `CAPITULATION` (reversal volume ekstrem + wick tolak), `HYBRID` (konsensus >=2 strategi) |
| 4 | Strategy Selection Engine | `selection.py` | Pencatatan kinerja per strategi + ranking, **mode bayangan (SHADOW)** — belum memilih otomatis |
| 5 | Portfolio & Risk Engine | `risk.py` | Position sizing, plafon exposure total & per simbol, plafon posisi bersamaan, rem drawdown harian, plafon leverage |
| 6 | Execution Engine | `execution.py` | **Paper simulator saja**: fill vs order book berjalan, SL/TP, rekonsiliasi ledger. Flag live terkunci mati di `config.py` |

Adapter exchange dirancang pluggable (`config.EXCHANGE`); Fase 1 hanya
Binance USD-M. Bybit & OKX menyusul di fase berikutnya — antarmuka
disisakan, belum dibangun.

## Universe: SEMUA koin futures (perintah user 25 Nov 2026)

Universe bot ini adalah **seluruh perpetual USD-M Binance** (daftar dari
`exchangeInfo`, disegarkan berkala; simbol baru/delist otomatis ikut).
Demi batas RAM VPS dan mutu data, umpannya **bertingkat**:

- **Stream ringan** (`!miniTicker@arr`) memantau seluruh universe:
  harga + volume 24 jam, untuk penyaringan aktivitas.
- **Umpan penuh** (klines 1m/15m/1h + depth20 + aggTrade + funding +
  open interest) hanya untuk simbol yang lolos **ambang likuiditas:
  volume quote 24 jam ≥ 10.000.000 USDT**, maks 60 simbol teratas.

Simbol di bawah ambang **tetap dipantau** (bisa naik kelas kapan pun
saat volumenya lolos), hanya tidak ditradingkan selama datanya tidak
layak eksekusi. **Ini gerbang mutu data, bukan pengecilan universe.**

## Pengaman risiko (default Fase 1, di `config.py`)

- Saldo paper awal: **$50** (diubah user dari $1.000, 25 Nov 2026)
- Risiko per trade: 1% ekuitas (berbasis jarak SL); **per strategi** dapat
  berbeda (`STRATEGY_RISK_PCT` — MOM_ROC 0,5%)
- Total notional terbuka ≤ 3× ekuitas; per simbol ≤ 0,6× ekuitas
- Maks 12 posisi bersamaan (global); **batas posisi per strategi** di
  `STRATEGY_MAX_POSITIONS` (MOM_ROC 6 = 3 long + 3 short); maks 1 posisi
  per simbol
- **Larangan konflik arah**: posisi berlawanan di simbol yang sama dari
  strategi berbeda ditolak Risk Engine (`SYMBOL_CONFLICT_GUARD`)
- Rem drawdown harian: entri baru berhenti saat ekuitas hari itu −5%
- Fee simulator: taker 0,05%/sisi; slippage 2 bps
- PaperBroker mendukung **trailing stop per posisi** (× ATR, dipakai
  BO_DONCHIAN); trailing hanya mengetatkan SL

## Dashboard v2 (desain mockup user, data nyata)

Dashboard mengikuti mockup monokrom user (mascot bulan, 5 tab:
HOME/POSISI/STRATEGI/PASAR/RISIKO) dan **seluruhnya diumpan data bot
nyata** lewat `/api/state` — tidak ada angka simulasi di browser:

- Grafik ekuitas dari snapshot berkala bot (`data/equity_history.jsonl`,
  tiap 30 detik, persisten lintas restart); PnL hari ini dari ledger
  fill (realized hari berjalan UTC + floating).
- Statistik strategi dibangun ulang dari ledger `paper_trades.jsonl`
  tiap start: status **PROVEN setelah ≥ 30 trade tertutup** kumulatif.
- Heatmap memakai kandidat lolos saringan + perubahan 24 jam dari
  stream ringan (harga open 24 jam Binance); order book BTC/ETH/SOL
  dari depth20 umpan penuh; funding ekstrem dari markPrice kandidat.
- Kontrol operator **berfungsi nyata** (POST `/api/control/<aksi>`,
  gerbang kunci yang sama, dieksekusi Engine lewat antrean internal):
  jeda/lanjut entry, saklar on/off per strategi (minimal 1 aktif),
  tutup posisi manual, kill switch (tutup semua + jeda), slider batas
  rugi harian (hot, menulis `RiskEngine.daily_brake_pct`), reset
  circuit breaker (jangkar hari dihitung ulang). Status kontrol
  persisten di `data/control.json`. Slider "kecepatan" mockup dipetakan
  ke interval refresh tampilan saja.
- Penyesuaian jujur dari mockup: bot tidak mengenal margin/leverage
  per posisi (sizing berbasis risiko + plafon notional), jadi label
  "margin" diganti **notional**; gauge leverage = leverage efektif
  portofolio (total notional ÷ ekuitas, plafon 3×); Bybit/OKX tampil
  "BELUM ADA" (belum ada adapter), bukan ping karangan.
- **Perbaikan umpan (ditemukan saat verifikasi v2, 25 Nov):** endpoint
  websocket Binance ternyata terpisah — data pasar (kline/mark/agg/
  miniTicker) hanya mengalir di `/market/stream`, depth hanya di
  `/public/stream`; endpoint legacy `/stream` yang dipakai sejak
  Fase 1 hanya melayani depth, dan payload depth memakai kunci
  `"b"/"a"` (handler lama membaca `"bids"/"asks"` ala REST). Akibatnya
  bot sebelumnya berjalan praktis dari bootstrap REST saja. Sekarang
  umpan penuh memakai dua koneksi dan book/harga/mark terisi live;
  tes regresi di `tests/test_market_feed.py`.

### Pembaruan v3 (26 Nov 2026, desain pembaruan user)

- **Maskot pixel-art**: bulan hero 3 varian mood (happy/ok/sad mengikuti
  PnL hari, logika mood v2) + maskot per strategi di kartu strategi &
  feed (TF=Kiko/CAT, MR=Robi/ROBOT, BO_DONCHIAN=Boo/GHOST,
  MOM_ROC=Kodi/FROG, VOL_SQUEEZE=Bobo/BEAR;
  terkunci: Rubi/FOX, Bati/BAT, Tako/OCTO, Zorp/ALIEN) + bulan kecil
  di kartu berita. Sprite disalin dari mockup user.
- **Sparkline kartu posisi**: deretan close candle 15m terakhir simbol
  posisi dari umpan penuh (field `spark` di `/api/state`, ditambah
  mark terakhir) + garis entry/SL/TP. Kosong jujur bila book belum ada.
- **Tab KALENDER** (nav 6 tab): kalender PnL bulanan dari ledger
  `paper_trades.jsonl` via `/api/calendar` — agregasi per hari
  **Asia/Jayapura**, hanya fill CLOSE (PnL terealisasi; posisi terbuka
  tidak dihitung): PnL harian, jumlah trade, win, total mingguan
  (MGG), statistik bulan (PnL bulan, hari menang/kalah, streak hari
  bertrade menang beruntun, terbaik/terburuk, rata-rata), grafik
  batang mini, kartu detail hari (trade hari itu + rincian per
  strategi + trade terbaik). Navigasi bulan dibatasi data nyata
  (bot hidup sejak 25 Nov 2026; hari tanpa trade tampil kosong).
- **Panel Pemantau Berita** (tab Pasar): meter **indeks sentimen
  berita** (agregasi field `sentiment` headline terbaru kolektor,
  bobot MAJOR ×3 — heuristik kata kunci, dilabeli apa adanya), chip
  filter kategori SEMUA/KRIPTO/MAKRO/EXCHANGE (field `category`
  kolektor), badge MAJOR dari field `major`, tag koin yang disebut
  judul, sorotan **POSISIMU** untuk simbol posisi terbuka.
  **Perbaikan kontrak**: state kolektor memakai kunci `unread_major`
  & field `major`; payload dashboard v3 membacanya dengan benar
  (di v2 badge MAJOR tidak pernah menyala — dashboard membaca
  kunci/field format lama).
- **Kartu Event Mendatang** (tab Pasar): event FOMC/CPI/NFP berikutnya
  + hitung mundur live dari `macro_calendar.py` — tanggal **disalin
  dari kalender bot XAU, untuk TAMPILAN saja**. Saklar **NEWS GUARD
  tampil OFF terkunci**: user membatalkan filter berita untuk futures
  (26 Nov 2026, "filter nya ga usah") — tidak ada logika pemblokiran
  entry apa pun di engine maupun dashboard.

## Pemantau berita kripto (service terpisah `luna-futures-news`)

Ditambahkan 26 Nov 2026 atas perintah user (pemantau saja — **bukan**
filter trading; engine tidak membaca berita dan tidak terpengaruh
bila komponen ini mati). Kolektor RSS berjalan sebagai proses &
service systemd sendiri (`luna-futures-news`, modul
`luna_futures/news_collector.py`), terisolasi penuh dari engine:

- **Sumber** (gratis, tanpa kunci API; daftar di `config.NEWS_FEEDS`):
  CoinDesk, Cointelegraph, Decrypt, The Block — polling tiap
  `NEWS_POLL_INTERVAL_SEC` (300 detik). Feed mati = dicatat di log &
  status, dicoba lagi siklus berikut. Pengumuman Binance **tidak**
  dimasukkan: tidak ada RSS publik resmi (dicek 26 Nov 2026 —
  `/en/blog/rss` menjawab 202 non-RSS, RSS announcement 405).
- **Dedupe**: id = sha1(judul ternormalisasi + URL); set id dibangun
  ulang dari arsip JSONL setiap start, jadi restart tidak mengulang
  headline lama.
- **Klasifikasi** (semua heuristik kata kunci pada JUDUL, daftar di
  config — transparan & dapat disetel):
  - `major` (bool): `true` bila judul memuat ≥ 1 frasa
    `config.NEWS_MAJOR_KEYWORDS` (keputusan ETF, gugatan regulator ke
    bursa/protokol besar, peretasan/eksploitasi besar, kebangkrutan/
    pembekuan penarikan bursa, kejutan makro besar).
  - `category`: `"EXCHANGE"` bila judul menyebut bursa
    (`NEWS_EXCHANGE_KEYWORDS`: Binance, Coinbase, Kraken, Bybit, OKX,
    …), else `"MAKRO"` bila memuat kata kunci bank sentral/regulator/
    makro (`NEWS_MACRO_KEYWORDS`: Federal Reserve, FOMC, SEC, CPI,
    inflation, …), else `"KRIPTO"`. Urutan cek: EXCHANGE → MAKRO →
    KRIPTO.
  - `sentiment`: hitung frasa `NEWS_BULLISH_KEYWORDS` vs
    `NEWS_BEARISH_KEYWORDS` di judul — lebih banyak bullish →
    `"bullish"`, lebih banyak bearish → `"bearish"`, seri (termasuk
    0–0) → `"netral"`.

### Kontrak berkas state kolektor (FINAL — untuk dashboard & Luna)

Path: **`data/news_state.json`** (ditulis atomik oleh kolektor tiap
siklus; konsumen hanya membaca). Skema:

```json
{
  "updated_ts": 1764148800,
  "poll_interval_sec": 300,
  "feeds": {"CoinDesk": {"ok": true, "last_ts": 1764148800,
             "last_error": null, "items": 25, "new": 3}},
  "total_seen": 113,
  "latest": [ <record headline>, ... ],
  "unread_major": [ <record headline>, ... ]
}
```

- `latest`: maks `NEWS_LATEST_MAX` (25) record, **terbaru di depan**.
- `unread_major`: record dengan `major == true` yang belum ditandai
  terbaca, maks `NEWS_MAJOR_UNREAD_MAX` (100), terbaru di depan.

**Skema record headline** (sama di `latest`, `unread_major`, dan tiap
baris arsip `data/news_headlines.jsonl`):

```json
{
  "id": "<sha1 hex — kunci dedupe & ack>",
  "ts": 1764148800,
  "published": 1764145200,
  "source": "CoinDesk",
  "title": "SEC sues Binance over alleged violations",
  "url": "https://...",
  "major": true,
  "category": "EXCHANGE",
  "sentiment": "bearish",
  "matched": ["sec sues"]
}
```

- `ts`: epoch detik saat headline tertangkap kolektor.
- `published`: epoch detik waktu terbit menurut feed, atau `null`.
- `category` ∈ `"KRIPTO" | "MAKRO" | "EXCHANGE"`;
  `sentiment` ∈ `"bullish" | "bearish" | "netral"`.
- `matched`: daftar frasa MAJOR yang cocok (kosong bila `major`
  false).

**Menandai MAJOR sudah terbaca**: tulis `{"acked_ids": ["<id>", ...]}`
ke **`data/news_ack.json`**; kolektor mengonsumsinya di awal siklus
berikutnya (id dibuang dari `unread_major`, berkas ack dihapus).
Jangan edit `news_state.json` langsung saat kolektor berjalan. Luna
membaca `unread_major` dari `news_state.json` lewat cek terjadwal
untuk melaporkan MAJOR ke user — tidak ada mekanisme kirim pesan dari
VPS. (Baris JSONL dari jam pertama 26 Nov memakai format interim
`level`; kolektor menormalkannya ke skema final saat memuat ulang.)

- **Dashboard**: panel "Berita Kripto" di tab PASAR membaca
  `news_state.json` lewat `/api/state` (kunci `news`): judul (tautan),
  sumber, waktu relatif, badge **MAJOR**; header panel menampilkan
  jumlah MAJOR yang belum terbaca. Panel tampil jujur
  "kolektor berita belum aktif" bila berkas state belum ada.

## Menjalankan

```bash
python3 -m unittest discover -s tests   # 92 unit test
python3 -m luna_futures.main            # bot + dashboard (port 8790)
python3 -m luna_futures.news_collector  # kolektor berita (service terpisah)
```

Di VPS berjalan sebagai service systemd `luna-futures`
(`/home/ubuntu/luna-futures`), dashboard di port tailnet **8790**.
Murni Python 3.12 stdlib — tanpa pip, tanpa dependensi luar.

## Batas jujur Fase 1

- Paper saja: tidak ada uang riil, tidak ada kunci API, tidak ada kode
  yang dapat mengirim order ke exchange mana pun.
- Keenam strategi berlabel **UNPROVEN**: parameter konservatif,
  belum melewati meja backtest; angka paper bukan bukti profit.
- Adaptasi spek yang dicatat jujur: BO_DONCHIAN memakai TP jauh (6× ATR)
  sebagai pengaman karena jalan keluar utamanya trailing stop;
  MOM_ROC memakai SL/TP berbasis ATR (2×/6×) karena keluar utamanya
  logika ROC saat rebalance; plafon posisi global dinaikkan 5 → 12 agar
  batas per strategi (khususnya MOM_ROC = 6) benar-benar berlaku.
- Strategy Selection masih bayangan: ranking ditampilkan, tidak ada
  strategi yang dinyalakan/dimatikan otomatis.
- Simulator memakai fill di best bid/ask + slippage tetap; bukan
  simulasi antrean order book.
- Satu-satunya exchange yang terhubung: Binance USD-M (data publik).
