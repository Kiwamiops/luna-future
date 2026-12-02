"""Konfigurasi terpusat Luna Futures Fase 1.

KUNCI KERAS FASE 1:
- LIVE_TRADING = False dan TIDAK bisa dinyalakan lewat env/argumen.
  Execution Engine hanya punya PaperBroker; tidak ada kode order riil
  dan tidak ada kredensial exchange di mana pun dalam proyek ini.
"""
import os

# ---------------------------------------------------------------------------
# KUNCI KERAS — jangan ubah di Fase 1.
# ---------------------------------------------------------------------------
LIVE_TRADING = False  # paper only. Sengaja BUKAN env var: tidak bisa di-flip.
PAPER_START_EQUITY = 50.0  # USD simulasi

# ---------------------------------------------------------------------------
# Exchange (adapter pluggable — Fase 1 hanya Binance USD-M, data publik)
# ---------------------------------------------------------------------------
EXCHANGE = "binance_usdm"
BINANCE_REST = "https://fapi.binance.com"
# Binance USD-M membagi endpoint websocket (terverifikasi live 25 Nov):
# - /market/stream : kline, markPrice/funding, aggTrade, miniTicker
# - /public/stream : depth (order book)
# Endpoint legacy /stream hanya melayani depth — kline/mark/agg/mini
# TIDAK mengalir di sana (bug laten Fase 1: bot sempat berjalan hanya
# dari bootstrap REST). Jangan gabung kembali.
BINANCE_WS_MARKET = "wss://fstream.binance.com/market/stream"
BINANCE_WS_PUBLIC = "wss://fstream.binance.com/public/stream"
BINANCE_WS = BINANCE_WS_MARKET  # kompat: jangan pakai untuk depth

# ---------------------------------------------------------------------------
# Universe & umpan bertingkat (gerbang mutu data — BUKAN pengecilan universe)
# Seluruh perpetual USD-M dipantau lewat stream ringan. Umpan penuh hanya
# untuk simbol yang lolos ambang likuiditas/aktivitas di bawah ini, karena
# hanya di simbol itulah data cukup rapat untuk eksekusi paper yang jujur.
# Simbol di bawah ambang tetap dipantau dan bisa naik kelas kapan pun.
# ---------------------------------------------------------------------------
QUOTE_VOLUME_MIN_24H = 10_000_000.0  # USDT volume 24 jam minimum (umpan penuh)
MAX_FULL_FEED_SYMBOLS = 60           # plafon simbol umpan penuh (jaga RAM/CPU)
# Saringan volatilitas (audit 28 Nov 2026): volume besar != gerak besar.
# Rentang 24 jam ((high-low)/harga) minimal sekian persen; simbol tanpa data
# high/low tidak disaring (kompatibilitas). Blacklist: komoditas ter-token
# yang nyaris tidak bergerak.
SCREEN_MIN_RANGE_24H_PCT = 4.0
SCREEN_BLACKLIST = ("PAXGUSDT", "XAUTUSDT")
FULL_FEED_TIMEFRAMES = ("1m", "15m", "1h")
CANDLE_LIMIT = 300                   # candle per simbol per TF yang disimpan
SCREEN_INTERVAL_SEC = 300            # evaluasi ulang saringan tiap 5 menit
UNIVERSE_REFRESH_SEC = 6 * 3600      # segarkan daftar perpetual tiap 6 jam
OI_POLL_INTERVAL_SEC = 60            # poll open interest simbol umpan penuh

# ---------------------------------------------------------------------------
# Portfolio & Risk Engine
# ---------------------------------------------------------------------------
RISK_PCT_PER_TRADE = 0.01        # risiko 1% ekuitas per trade (jarak SL)
MAX_TOTAL_LEVERAGE = 125.0       # MAKS (perintah user 3 Des 2026): plafon
                                 # praktis tidak lagi menahan entry; penjaga
                                 # utama = risiko % per trade & rem DD harian
PER_SYMBOL_EXPOSURE_CAP = 125.0  # MAKS (perintah user 3 Des 2026): idem —
                                 # notional per simbol tidak lagi dijepit
MAX_CONCURRENT_POSITIONS = 20    # plafon global posisi bersamaan — dinaikkan
                                 # dari 5 (25 Nov) agar batas per strategi
                                 # (STRATEGY_MAX_POSITIONS, MOM_ROC=6) benar-
                                 # benar berlaku; penjaga utama tetap plafon
                                 # leverage total & exposure per simbol.
MAX_POSITIONS_PER_SYMBOL = 1     # satu posisi terbuka per simbol (Fase 1)
# Gerbang biaya (audit 28 Nov 2026): biaya round-trip (fee + slippage, 2 sisi)
# dibagi jarak SL tidak boleh melebihi rasio ini. 0,14% / 0,20 -> SL minimal
# ±0,70% dari harga. Di bawah itu biaya memakan terlalu banyak "R" sehingga
# winrate impas tak realistis.
MAX_COST_TO_SL_RATIO = 0.20
DAILY_DRAWDOWN_BRAKE = 0.05      # rem: hentikan entri baru saat DD harian -5%
MIN_NOTIONAL = 5.0               # notional minimum (meniru minimum Binance)

# ---------------------------------------------------------------------------
# Paper simulator
# ---------------------------------------------------------------------------
TAKER_FEE_RATE = 0.0005          # 0.05% per sisi (fee taker USD-M tipikal)
SLIPPAGE_BPS = 2.0               # 2 bps adverse slippage pada fill pasar

# ---------------------------------------------------------------------------
# Strategi (SEMUA UNPROVEN — belum teruji; label tampil di dashboard)
# ---------------------------------------------------------------------------
SIGNAL_COOLDOWN_SEC = 1800       # jeda sinyal per strategi+simbol

# Batas posisi & risiko per trade PER STRATEGI (aturan umum user 25 Nov).
# Risk Engine membaca tabel ini; strategi di luar tabel jatuh ke default
# global (RISK_PCT_PER_TRADE / MAX_CONCURRENT_POSITIONS).
STRATEGY_RISK_PCT = {
    "MR_RSI_BB": 0.01,
    "BO_DONCHIAN": 0.01,
    "MOM_ROC": 0.005,   # portofolio 6 posisi: risiko per trade setengah
    "VOL_SQUEEZE": 0.01,
    "ORDER_FLOW": 0.01,
    "FUNDING": 0.01,
    "STAT_ARB": 0.01,   # per kaki (SL hanya pengaman; keluar utama = z-score)
    "HYBRID": 0.01,
    "OI_MOMENTUM": 0.01,
    "CAPITULATION": 0.01,
}
STRATEGY_MAX_POSITIONS = {
    "MR_RSI_BB": 5,
    "BO_DONCHIAN": 5,
    "MOM_ROC": 6,       # minimal 6: 3 long + 3 short
    "VOL_SQUEEZE": 5,
    "ORDER_FLOW": 5,
    "FUNDING": 5,
    "STAT_ARB": 4,      # 2 pair x 2 kaki
    "HYBRID": 5,
    "OI_MOMENTUM": 5,
    "CAPITULATION": 5,
}
# Aturan umum: DILARANG posisi berlawanan di simbol yang sama dari strategi
# berbeda — ditegakkan Risk Engine sebelum order paper diterima.
SYMBOL_CONFLICT_GUARD = True

# --- BO_DONCHIAN (Breakout) -------------------------------------------------
BO_CHANNEL_PERIOD = 20       # panjang channel Donchian (candle 15m)
BO_VOLUME_PERIOD = 20        # rata-rata volume pembanding
BO_VOLUME_MULT = 1.5         # volume breakout > 1,5x rata-rata
BO_ATR_PERIOD = 14
BO_SL_ATR_MULT = 1.5         # kandidat SL berbasis ATR (dipilih yang dekat)
BO_TRAIL_ATR_MULT = 2.0      # trailing stop 2x ATR
BO_TP_ATR_MULT = 6.0         # TP jauh: jalan keluar utama = trailing stop

# --- MOM_ROC (Momentum lintas-simbol) ---------------------------------------
MOM_ROC_PERIOD_H = 24        # ROC 24 jam dari candle 1h
MOM_TOP_N = 3                # long 3 ROC tertinggi
MOM_BOTTOM_N = 3             # short 3 ROC terendah
MOM_VOLUME_LOOKBACK = 24     # volume naik: 24 candle 1h terakhir vs 24 sebelumnya
MOM_REBALANCE_SEC = 3600     # rebalance tiap 1 jam
MOM_EXIT_WEAKEN_RATIO = 0.5  # keluar bila ROC tinggal < 50% dari ROC saat masuk
MOM_SL_ATR_MULT = 2.0        # SL = 2x ATR 1h (audit 28 Nov: sebelumnya ATR 15m,
                             # horizon tak cocok dengan ROC 24h & rebalance 1h)
MOM_EXIT_RANK_BUFFER = 2     # histeresis: posisi baru keluar bila jatuh di luar
                             # TOP_N+2 / BOTTOM_N+2 (kurangi churn & biaya)
MOM_TP_ATR_MULT = 6.0        # TP jauh pengaman
MOM_MAX_ATR_PCT = 2.5        # filter entry: ATR 15m > 2,5% harga -> tersaring
                             # dari ranking (risiko 0,5% x SL 2xATR pasti
                             # ditolak gerbang notional minimum); posisi yang
                             # sudah terbuka TIDAK ikut disaring

# --- VOL_SQUEEZE (Volatility) ------------------------------------------------
VOL_BB_PERIOD = 20
VOL_BB_MULT = 2.0            # Bollinger(20, 2)
VOL_KC_PERIOD = 20
VOL_KC_MULT = 1.5            # Keltner(20, 1,5)
VOL_SL_ATR_MULT = 1.5        # SL 1,5x ATR
VOL_TP_ATR_MULT = 4.5        # TP 4,5x ATR (RR 1:3 dari SL)

# --- ORDER_FLOW (order book + aliran trade, 2 Des 2026) --------------------
OF_DEPTH_LEVELS = 10         # level order book yang dihitung
OF_IMBALANCE_MIN = 0.25      # |(bid-ask)/(bid+ask)| notional minimal
OF_FLOW_WINDOW_MIN = 15      # jendela delta taker (menit)
OF_DELTA_MIN = 0.15          # |(buy-sell)/(buy+sell)| taker minimal
OF_MIN_FLOW_MINUTES = 10     # data aliran minimal (menit) sebelum boleh sinyal
OF_MIN_FLOW_QUOTE = 100_000.0  # volume taker minimal di jendela (USDT)
OF_SL_ATR_MULT = 1.5
OF_TP_ATR_MULT = 3.0         # RR 1:2

# --- FUNDING (fade funding ekstrem) -----------------------------------------
FR_EXTREME = 0.0003          # |funding| >= 0,03% per periode dianggap ekstrem
FR_SL_ATR_MULT = 2.0
FR_TP_ATR_MULT = 3.0         # RR 1:1,5

# --- STAT_ARB (pasangan koin berkorelasi, portofolio, rebalance 1 jam) -------
SA_LOOKBACK_H = 72           # jendela korelasi & z-score (candle 1h)
SA_CORR_MIN = 0.80           # korelasi return 1h minimal
SA_Z_ENTRY = 2.0             # masuk saat |z| spread >= 2
SA_Z_EXIT = 0.5              # keluar saat |z| <= 0,5 (spread kembali normal)
SA_Z_STOP = 3.5              # keluar paksa saat |z| >= 3,5
SA_MIN_DEV_PCT = 1.2         # simpangan spread minimal (%) agar menutup biaya 4 sisi
SA_MAX_PAIRS = 2
SA_MAX_HOLD_SEC = 48 * 3600
SA_REBALANCE_SEC = 3600
SA_CORR_SKIP_H = 6           # korelasi dihitung tanpa 6 jam terakhir (agar
                             # dislokasi yang sedang terbentuk tak merusak korelasi)
SA_SL_ATR_MULT = 2.5         # SL per kaki = 2,5x ATR 1h (pengaman; keluar utama = z)
SA_TP_ATR_MULT = 6.0

# --- OI_MOMENTUM (open interest + harga, 3 Des 2026) ---------------------------
OI_WINDOW_SEC = 3600         # jendela perubahan open interest
OI_MIN_CHANGE_PCT = 2.0      # OI naik >= 2% dalam jendela = posisi baru masuk
OI_MIN_MOVE_ATR = 1.0        # candle 15m terakhir bergerak >= 1x ATR searah
OI_SL_ATR_MULT = 1.5
OI_TP_ATR_MULT = 3.0         # RR 1:2

# --- CAPITULATION (reversal setelah panik/euforia) -----------------------------
CAP_VOL_MULT = 3.0           # volume candle >= 3x rata-rata 20
CAP_RANGE_ATR = 2.0          # rentang candle >= 2x ATR
CAP_WICK_FRAC = 0.55         # wick penolakan >= 55% rentang candle
CAP_RSI_OVERSOLD = 30.0
CAP_RSI_OVERBOUGHT = 70.0
CAP_SL_WICK_FRAC = 0.5       # SL di tengah wick penolakan (0,5 = separuh wick)
CAP_SL_ATR_PAD = 0.25        # + cadangan 0,25x ATR di luar titik itu
CAP_TP_RANGE_FRAC = 0.8      # TP = close +/- 0,8x rentang candle
CAP_MIN_RR = 1.2

# --- HYBRID (konsensus beberapa strategi) -------------------------------------
HYB_MIN_AGREE = 2            # minimal strategi BERBEDA yang searah
HYB_WINDOW_SEC = 3600        # jendela sinyal yang dihitung
HYB_MIN_RR = 1.2

# ---------------------------------------------------------------------------
# Dashboard v2 — riwayat ekuitas, ambang PROVEN, kontrol operator
# ---------------------------------------------------------------------------
PROVEN_TRADES = 30               # strategi berstatus PROVEN setelah >= 30
                                 # trade tertutup (kumulatif, lintas restart)
                                 # DAN expectancy bersih > 0 DAN profit factor
                                 # >= PROVEN_MIN_PROFIT_FACTOR (audit 28 Nov)
PROVEN_MIN_PROFIT_FACTOR = 1.1
EQUITY_SNAPSHOT_SEC = 30         # interval snapshot ekuitas untuk grafik
EQUITY_HISTORY_MAX = 6000        # titik maks riwayat disimpan (±50 jam)

# ---------------------------------------------------------------------------
# Pemantau berita kripto (service TERPISAH luna-futures-news, 26 Nov 2026)
# Kolektor RSS yang TERISOLASI PENUH dari engine trading: engine tidak
# membaca berkas berita; kolektor mati tidak memengaruhi trading.
# Hasil dibaca dashboard (panel Berita) & Luna (laporan headline MAJOR).
# ---------------------------------------------------------------------------
NEWS_POLL_INTERVAL_SEC = 300     # polling RSS tiap ±5 menit
NEWS_FETCH_TIMEOUT_SEC = 20
NEWS_USER_AGENT = "LunaFuturesNews/1.0 (paper research; RSS reader)"
NEWS_FEEDS = [
    # CoinDesk: URL kanonik tanpa garis miring akhir (menghindari 308).
    {"name": "CoinDesk",
     "url": "https://www.coindesk.com/arc/outboundfeeds/rss"},
    {"name": "Cointelegraph", "url": "https://cointelegraph.com/rss"},
    {"name": "Decrypt", "url": "https://decrypt.co/feed"},
    {"name": "The Block", "url": "https://www.theblock.co/rss.xml"},
    # Pengumuman Binance: TIDAK ada RSS publik resmi (dicek 26 Nov 2026:
    # /en/blog/rss menjawab 202 non-RSS, RSS announcement 405) — tidak
    # dimasukkan sampai Binance menyediakan feed publik.
]
# Skor kepentingan: headline berlevel MAJOR bila JUDUL memuat >= 1 frasa
# berikut (tidak peka huruf besar/kecil); selain itu "normal".
NEWS_MAJOR_KEYWORDS = [
    # keputusan ETF / regulator atas produk besar
    "etf approved", "etf approval", "approves etf", "sec approves",
    "sec rejects", "spot bitcoin etf", "spot ethereum etf",
    # gugatan & penegakan hukum ke bursa/protokol besar
    "sec sues", "sec charges", "cftc sues", "doj charges",
    "sues binance", "sues coinbase", "indicted", "pleads guilty",
    # peretasan / eksploitasi besar
    "hacked", "exploit", "exploited", "drained", "security breach",
    # kebangkrutan / kolaps / pembekuan penarikan bursa
    "bankruptcy", "bankrupt", "insolvent", "halts withdrawals",
    "suspends withdrawals", "freezes withdrawals", "shuts down",
    # kejutan makro besar
    "emergency rate", "fed cuts rates", "fed raises rates",
    "inflation surges", "cpi surges",
]
NEWS_LATEST_MAX = 25             # headline terbaru di berkas state
NEWS_MAJOR_UNREAD_MAX = 100      # plafon MAJOR belum terbaca di state
NEWS_SEEN_REBUILD_MAX = 20000    # ekor JSONL untuk membangun ulang dedupe
# Kategori headline (heuristik kata kunci judul, urutan cek:
# EXCHANGE -> MAKRO -> KRIPTO). Daftar di sini agar transparan & disetel.
NEWS_EXCHANGE_KEYWORDS = [
    "binance", "coinbase", "kraken", "bybit", "okx", "bitfinex",
    "bitstamp", "gemini", "kucoin", "crypto exchange",
]
NEWS_MACRO_KEYWORDS = [
    "federal reserve", "fomc", "central bank", "ecb", "bank of england",
    "interest rate", "rate cut", "rate hike", "inflation", "cpi",
    "sec ", "sec's", "cftc", "regulator", "regulation", "senate",
    "congress", "treasury", "tariff",
]
# Sentimen headline (heuristik hitung kata kunci judul: lebih banyak
# bullish -> "bullish", lebih banyak bearish -> "bearish", seri -> "netral").
NEWS_BULLISH_KEYWORDS = [
    "surges", "soars", "rally", "rallies", "jumps", "gains", "rises",
    "climbs", "bullish", "all-time high", "record high", "approves",
    "approved", "approval", "adoption", "inflows", "tops",
]
NEWS_BEARISH_KEYWORDS = [
    "plunges", "crashes", "crash", "falls", "drops", "slides", "tumbles",
    "bearish", "lawsuit", "sues", "hacked", "exploit", "bankruptcy",
    "fraud", "scam", "ban ", "crackdown", "outflows", "liquidations",
    "sell-off", "sells off",
]

# ---------------------------------------------------------------------------
# Runtime
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("LF_DATA_DIR", os.path.join(BASE_DIR, "data"))
DASHBOARD_HOST = os.environ.get("LF_DASH_HOST", "0.0.0.0")
DASHBOARD_PORT = int(os.environ.get("LF_DASH_PORT", "8790"))
RECONCILE_INTERVAL_SEC = 300
STATE_SAVE_INTERVAL_SEC = 10


def assert_phase1_locks():
    """Dipanggil saat start: gagal keras bila kunci Fase 1 dilanggar."""
    if LIVE_TRADING is not False:
        raise RuntimeError("FATAL: LIVE_TRADING harus False di Fase 1.")
