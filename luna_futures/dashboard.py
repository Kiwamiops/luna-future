"""Dashboard web ramah HP — desain monokrom sesuai mockup user.

v3 (26 Nov 2026): desain pembaruan user — maskot pixel per strategi,
sparkline posisi, tab KALENDER PnL, panel Pemantau Berita (sentimen +
kategori dari kolektor), kartu Event Mendatang (tampilan saja; News
Guard NONAKTIF permanen sesuai keputusan user 26 Nov — tidak ada
logika pemblokiran entry di dashboard maupun engine dari modul ini).

Server HTTP stdlib dalam thread terpisah. Endpoint:
- /                  halaman (JS mengambil /api/state berkala)
- /api/state         snapshot JSON dari Engine.state (+ news + events)
- /api/calendar      agregasi kalender PnL dari ledger paper_trades.jsonl
                     per hari Asia/Jayapura (hanya fill CLOSE)
- /api/control/<aksi>  POST kontrol operator (pause/strategy/close/kill/
                     limit/breaker_reset) — diteruskan ke Engine lewat
                     control_handler; WAJIB cookie kunci yang sama.

Gerbang kunci akses (pola sama seperti dashboard bot XAU): dashboard
dibuka ke internet lewat Tailscale Funnel (untuk APK), jadi SEMUA route
wajib cookie `lf_key` yang cocok dengan token di berkas kunci
(~/.config/luna-futures/dashboard.key, chmod 600, dibuat sekali secara
acak, tidak pernah masuk kode/log). Bootstrap: GET /?k=<token> menanam
cookie lalu redirect; POST /login dari halaman kunci. Tanpa cookie sah
semua endpoint menjawab 401.
"""
import hmac
import json
import os
import secrets
import threading
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from . import config as _config
from . import macro_calendar as _macro

# Zona waktu kalender PnL (keputusan desain v3): hari dibucket menurut
# Asia/Jayapura (WIT, UTC+9), zona waktu user.
CAL_TZ = ZoneInfo("Asia/Jayapura")

KEY_FILE = Path(os.environ.get(
    "LF_DASHBOARD_KEY_FILE",
    str(Path.home() / ".config" / "luna-futures" / "dashboard.key")))
COOKIE_NAME = "lf_key"
COOKIE_MAX_AGE = 180 * 24 * 3600  # 180 hari
_key_lock = threading.Lock()
_key_cache = None  # tuple (mtime, key)


def _access_key() -> str:
    """Token akses dari KEY_FILE; dibuat sekali (acak kuat) bila belum ada."""
    global _key_cache
    try:
        mt = KEY_FILE.stat().st_mtime
    except OSError:
        mt = None
    with _key_lock:
        if _key_cache is not None and mt is not None and _key_cache[0] == mt:
            return _key_cache[1]
        key = ""
        if mt is not None:
            try:
                key = KEY_FILE.read_text(encoding="utf-8").strip()
            except OSError:
                key = ""
        if not key:
            key = secrets.token_urlsafe(32)
            try:
                KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(KEY_FILE,
                             os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(key + "\n")
                mt = KEY_FILE.stat().st_mtime
            except OSError:
                mt = 0.0
        _key_cache = (mt or 0.0, key)
        return key


_news_cache = {"mtime": None, "data": None}


def _news_payload():
    """Panel Berita: baca state kolektor berita (service luna-futures-news).

    Kolektor TERPISAH dari engine; dashboard hanya MEMBACA berkas
    state-nya (data/news_state.json, ditulis kolektor secara atomik).
    Berkas hilang/rusak -> None (panel tampil jujur "belum aktif").
    Kegagalan di sini TIDAK boleh mengganggu penyajian state trading.
    """
    try:
        path = Path(_config.DATA_DIR) / "news_state.json"
        mt = path.stat().st_mtime
        if _news_cache["mtime"] == mt and _news_cache["data"] is not None:
            return _news_cache["data"]
        data = json.loads(path.read_text(encoding="utf-8"))
        # Kontrak final kolektor: kunci state "unread_major", record
        # memakai field "major" (bool) + category + sentiment.
        # ("major_unread" diterima sebagai fallback format lama.)
        unread = data.get("unread_major") or data.get("major_unread", [])
        payload = {
            "updated_ts": data.get("updated_ts"),
            "poll_interval_sec": data.get("poll_interval_sec"),
            "feeds": data.get("feeds", {}),
            "total_seen": data.get("total_seen", 0),
            "latest": data.get("latest", [])[:15],
            "major_unread": unread[:15],
            "major_unread_count": len(unread),
        }
        _news_cache.update(mtime=mt, data=payload)
        return payload
    except Exception:
        return None


_cal_cache = {"sig": None, "data": None}


def _calendar_payload():
    """Kalender PnL (dashboard v3): agregasi ledger paper_trades.jsonl
    per hari menurut Asia/Jayapura. Hanya fill CLOSE yang dihitung
    (PnL terealisasi per trade tertutup). Cache berdasar (mtime, size)
    berkas. Berkas hilang -> payload kosong yang jujur."""
    try:
        path = Path(_config.DATA_DIR) / "paper_trades.jsonl"
        st = path.stat()
        sig = (st.st_mtime, st.st_size)
        if _cal_cache["sig"] == sig and _cal_cache["data"] is not None:
            return _cal_cache["data"]
        days = {}
        total = 0
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("kind") != "CLOSE":
                    continue
                try:
                    ts = float(rec["ts"])
                    pnl = float(rec.get("pnl") or 0.0)
                except (KeyError, TypeError, ValueError):
                    continue
                key = datetime.fromtimestamp(ts, CAL_TZ).strftime("%Y-%m-%d")
                day = days.setdefault(key, {"pnl": 0.0, "n": 0, "w": 0,
                                            "ag": {}, "best": None,
                                            "trades": []})
                strat = str(rec.get("strategy") or "-")
                day["pnl"] += pnl
                day["n"] += 1
                total += 1
                if pnl > 0:
                    day["w"] += 1
                day["ag"][strat] = day["ag"].get(strat, 0.0) + pnl
                if day["best"] is None or pnl > day["best"]["pnl"]:
                    day["best"] = {"sym": str(rec.get("symbol") or "-"),
                                   "pnl": round(pnl, 2), "id": strat}
                if len(day["trades"]) < 60:
                    day["trades"].append({
                        "ts": ts, "symbol": str(rec.get("symbol") or "-"),
                        "side": str(rec.get("side") or ""),
                        "pnl": round(pnl, 2), "strategy": strat,
                        "reason": str(rec.get("reason") or "")})
        for day in days.values():
            day["pnl"] = round(day["pnl"], 2)
            day["ag"] = {k: round(v, 2) for k, v in day["ag"].items()}
            day["trades"].sort(key=lambda t: -t["ts"])
        payload = {"days": days,
                   "first": min(days) if days else None,
                   "total_closes": total}
        _cal_cache.update(sig=sig, data=payload)
        return payload
    except Exception:
        return {"days": {}, "first": None, "total_closes": 0}


def _login_page(err: bool = False) -> bytes:
    """Halaman kunci minimal (401) — form POST /login, tanpa petunjuk token."""
    note = ('<p style="color:#ff5c7a;margin:0 0 12px">Kunci salah — coba lagi.</p>'
            if err else "")
    page = f"""<!DOCTYPE html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Luna Futures — Kunci</title>
<style>body{{background:#000;color:#f4f4f4;font-family:system-ui,sans-serif;
display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}}
form{{background:#0a0a0a;border:1px solid #1c1c1c;border-radius:16px;padding:20px;width:280px}}
input{{width:100%;box-sizing:border-box;padding:10px;margin:0 0 10px;border-radius:10px;
border:1px solid #1c1c1c;background:#000;color:#f4f4f4}}
button{{width:100%;padding:10px;border:0;border-radius:10px;background:#fff;
color:#000;font-weight:700}}</style></head><body>
<form method="post" action="/login"><div style="font-weight:700;margin:0 0 12px">LUNA FUTURES</div>
{note}<input type="password" name="k" placeholder="Kunci akses" autocomplete="off">
<button type="submit">Masuk</button></form></body></html>"""
    return page.encode()


PAGE = """<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#000000">
<title>LUNA FUTURES</title>
<style>
:root{--bg:#000;--fg:#f4f4f4;--dim:#8c8c8c;--mute:#4a4a4a;--line:#1c1c1c;--card:#0a0a0a;--card2:#121212;--r:20px;
--mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace;--sans:ui-rounded,"SF Pro Rounded",system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;background:#000;color:var(--fg);font-family:var(--sans);overscroll-behavior:none}
body{min-height:100vh;padding-bottom:92px}
#bg{position:fixed;inset:0;z-index:0;pointer-events:none}
header.top,.marquee,main,nav{position:relative;z-index:2}
.wrap{max-width:760px;margin:0 auto;padding:0 14px}
header.top{display:flex;align-items:center;justify-content:space-between;padding:calc(env(safe-area-inset-top) + 14px) 16px 10px;max-width:760px;margin:0 auto}
.brand{display:flex;align-items:center;gap:10px;font-weight:800;letter-spacing:.14em;font-size:15px}
.brand svg{animation:spin 24s linear infinite}
.chips{display:flex;gap:6px}
.chip{font:700 10px var(--mono);letter-spacing:.1em;padding:5px 9px;border:1px solid var(--mute);border-radius:99px;color:var(--fg);display:inline-flex;align-items:center;gap:6px;background:#000a}
.chip.live{border-color:#fff}
.dot{width:6px;height:6px;border-radius:50%;background:#fff;display:inline-block;animation:pulse 1.4s infinite}
.marquee{overflow:hidden;border-block:1px solid var(--line);background:#000c;margin:6px 0 14px;white-space:nowrap}
.mq{display:inline-block;padding:7px 0;animation:mq 60s linear infinite;font:600 11px var(--mono);color:var(--dim)}
.mq span{margin:0 18px}.mq b{color:var(--fg)}
main{max-width:760px;margin:0 auto;padding:0 14px}
.tab{display:none}.tab.on{display:block}
.card{background:linear-gradient(180deg,var(--card2),var(--card));border:1px solid var(--line);border-radius:var(--r);padding:16px;margin-bottom:12px;position:relative;overflow:hidden;animation:fadeUp .6s both;animation-delay:calc(var(--i,0)*70ms)}
.card h3{margin:0 0 12px;font:700 11px var(--mono);letter-spacing:.16em;color:var(--dim);text-transform:uppercase;display:flex;justify-content:space-between;align-items:center}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
@media(min-width:900px){body{padding-bottom:40px}}
.mono{font-family:var(--mono)}
.dim{color:var(--dim)}
/* hero */
.hero{display:flex;gap:14px;align-items:center}
#moonwrap{position:relative;flex:none;animation:float 4s ease-in-out infinite}
#moonwrap canvas{filter:drop-shadow(0 0 14px #ffffff55)}
.bubble{position:relative;font-size:12px;color:var(--dim);border:1px solid var(--line);border-radius:14px;padding:8px 10px;background:#000a;line-height:1.35}
.eq{font:800 34px var(--mono);letter-spacing:-.02em;margin:2px 0}
.eq.flash{animation:flash .7s}
.sub{font:600 12px var(--mono)}
.floatup{position:absolute;right:18px;top:60px;font:800 16px var(--mono);animation:floatup 1.6s forwards;pointer-events:none;z-index:5}
.seg{display:flex;gap:6px;margin:12px 0 4px}
.seg button,.fchip{font:700 10px var(--mono);letter-spacing:.08em;background:transparent;color:var(--dim);border:1px solid var(--line);border-radius:99px;padding:6px 11px;cursor:pointer;transition:.25s}
.seg button.on,.fchip.on{background:#fff;color:#000;border-color:#fff}
#chart{width:100%;height:180px;display:block}
/* kpi */
.kpi{display:flex;flex-direction:column;gap:4px;min-height:92px;justify-content:space-between}
.kpi .l{font:700 10px var(--mono);letter-spacing:.14em;color:var(--dim)}
.kpi .v{font:800 24px var(--mono)}
.kpi .s{font:600 11px var(--mono);color:var(--dim)}
.ringbox{position:relative;width:66px;height:66px;flex:none}
.ringbox svg{width:100%;height:100%}
.ringbox .c{position:absolute;inset:0;display:grid;place-items:center;font:800 13px var(--mono)}
.rbg{stroke:#1d1d1d;stroke-width:6;fill:none}
.rfg{stroke:#fff;stroke-width:6;fill:none;stroke-dasharray:213.6;stroke-dashoffset:213.6;stroke-linecap:round;transition:stroke-dashoffset 1.1s cubic-bezier(.2,.8,.2,1)}
/* pipeline */
.pipe{display:flex;flex-direction:column;align-items:stretch}
.node{border:1px solid var(--line);border-radius:16px;padding:11px 13px;background:#000a;position:relative;cursor:pointer;transition:.3s}
.node:active{transform:scale(.98)}
.node.core{border-color:#fff6;background:#101010}
.node .n{font:800 12px var(--mono);letter-spacing:.06em;display:flex;justify-content:space-between;align-items:center;gap:8px}
.node .d{font-size:11px;color:var(--dim);margin-top:3px}
.node .m{font:700 11px var(--mono);margin-top:7px;display:flex;align-items:center;gap:7px}
.node.hot{animation:nodehot .9s}
.link{height:22px;position:relative;margin:0 auto;width:2px;background:repeating-linear-gradient(#333 0 4px,transparent 4px 8px)}
.link i{position:absolute;left:-3px;width:8px;height:8px;border-radius:50%;background:#fff;box-shadow:0 0 10px #fff;animation:packet 1.2s linear infinite}
.link i:nth-child(2){animation-delay:.6s}
.ex{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:6px}
.ex div{border:1px solid var(--line);border-radius:14px;padding:10px;text-align:center;font:800 12px var(--mono);background:#000a}
.ex small{display:block;font:600 10px var(--mono);color:var(--dim);margin-top:3px}
.ex .act{border-color:#fff8}
/* feed */
.feed .row,.term .ln{animation:slideIn .5s both}
.row{display:flex;justify-content:space-between;align-items:center;padding:9px 0;border-bottom:1px dashed var(--line);font:600 12px var(--mono)}
.row:last-child{border:0}
.badge{font:800 9px var(--mono);letter-spacing:.1em;padding:3px 7px;border-radius:6px;border:1px solid #fff}
.badge.s{background:#fff;color:#000}
.badge.u{border-style:dashed;border-color:var(--dim);color:var(--dim);position:relative;overflow:hidden}
.badge.u::after{content:"";position:absolute;inset:0;background:linear-gradient(100deg,transparent 30%,#fff5 50%,transparent 70%);animation:shimmer 2.2s infinite}
.term{font:500 11px/1.65 var(--mono);height:190px;overflow:hidden;color:#bdbdbd;display:flex;flex-direction:column;justify-content:flex-end}
.term .ln b{color:#fff}.term .t{color:var(--mute)}
.cursor{display:inline-block;width:7px;height:12px;background:#fff;vertical-align:-2px;animation:blinkc 1s steps(1) infinite}
/* positions */
.pos{padding:14px}
.spark{width:100%;height:72px;display:block;margin-top:10px;border-radius:10px;background:#050505;border:1px solid var(--line)}
.pos.in{animation:popIn .6s cubic-bezier(.2,1.4,.4,1) both}
.pos.out{animation:popOut .5s forwards}
.pos .hd{display:flex;justify-content:space-between;align-items:center;gap:8px}
.pos .sy{font:800 16px var(--mono)}
.pos .pn{font:800 26px var(--mono);margin:8px 0 2px}
.pos .pn.tick{animation:tick .35s}
.bar{height:8px;border-radius:99px;background:#161616;position:relative;margin:14px 0 6px}
.bar .e{position:absolute;top:-3px;width:2px;height:14px;background:var(--dim)}
.bar .mk{position:absolute;top:-4px;width:16px;height:16px;border-radius:50%;background:#fff;transform:translateX(-50%);transition:left .6s;box-shadow:0 0 14px #fff}
.bar .fill{position:absolute;left:0;top:0;bottom:0;border-radius:99px;background:linear-gradient(90deg,#fff2,#fff);transition:width .6s}
.pos .ft{display:flex;justify-content:space-between;font:600 10px var(--mono);color:var(--dim)}
.btn{font:800 11px var(--mono);letter-spacing:.1em;background:transparent;color:#fff;border:1px solid #fff5;border-radius:12px;padding:8px 12px;cursor:pointer;transition:.2s}
.btn:active{transform:scale(.95);background:#fff;color:#000}
.empty{text-align:center;color:var(--dim);padding:30px 10px;font-size:13px}
.empty .mo{font-size:40px;display:block;animation:float 3s ease-in-out infinite}
/* strategies */
.st{display:flex;gap:12px;align-items:center}
.st .info{flex:1;min-width:0}
.st .nm{font:800 13px var(--mono);display:flex;gap:7px;align-items:center;flex-wrap:wrap}
.st .ty{font-size:11px;color:var(--dim);margin:2px 0 8px}
.pbar{height:5px;background:#161616;border-radius:9px;overflow:hidden}
.pbar i{display:block;height:100%;background:#fff;border-radius:9px;transition:width 1s;width:0}
.st .nums{display:flex;gap:14px;font:600 11px var(--mono);color:var(--dim);margin-top:7px}
.st.lock{opacity:.5;cursor:pointer}
.st.lock.shake{animation:shake .5s}
.sw{width:46px;height:26px;border-radius:99px;border:1px solid #fff6;position:relative;cursor:pointer;flex:none;transition:.3s}
.sw::after{content:"";position:absolute;top:3px;left:3px;width:18px;height:18px;border-radius:50%;background:#fff;transition:.3s}
.sw.on{background:#fff}.sw.on::after{left:23px;background:#000}
/* market */
.heat{display:grid;grid-template-columns:repeat(6,1fr);gap:5px}
.tile{aspect-ratio:1;border-radius:10px;display:flex;flex-direction:column;align-items:center;justify-content:center;font:700 9px var(--mono);transition:background .6s,color .6s;border:1px solid var(--line)}
.tile b{font-size:10px}
.tile.fl{animation:tileflash .5s}
.ob{font:600 11px var(--mono)}
.ob .r{display:grid;grid-template-columns:1fr 1fr;position:relative;height:20px;align-items:center;padding:0 6px}
.ob .r i{position:absolute;right:0;top:2px;bottom:2px;background:#ffffff1c;transition:width .5s}
.ob .r.a i{background:#ffffff0d;border-right:2px solid #fff4}
.ob .r span{position:relative;z-index:1}
.ob .mid{text-align:center;font:800 16px var(--mono);padding:8px 0;border-block:1px solid var(--line);margin:3px 0}
.mv{display:flex;justify-content:space-between;padding:8px 0;border-bottom:1px dashed var(--line);font:700 12px var(--mono)}
.mv:last-child{border:0}
/* risk */
.gauge{text-align:center}
.gauge .ringbox{margin:0 auto 6px;width:78px;height:78px}
.gauge small{display:block;font:700 9px var(--mono);letter-spacing:.12em;color:var(--dim)}
input[type=range]{-webkit-appearance:none;width:100%;height:6px;border-radius:9px;background:#1a1a1a;outline:0}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:22px;height:22px;border-radius:50%;background:#fff;box-shadow:0 0 12px #fff8}
.stack{display:flex;height:14px;border-radius:9px;overflow:hidden;background:#141414}
.stack i{display:block;height:100%;transition:width .8s}
.breaker{display:flex;align-items:center;justify-content:space-between;gap:10px}
.breaker.on{border-color:#fff;animation:alarm 1s infinite}
.kill{width:100%;position:relative;overflow:hidden;border:1px solid #fff;border-radius:16px;background:#000;color:#fff;padding:18px;font:800 12px var(--mono);letter-spacing:.14em;cursor:pointer;touch-action:none;user-select:none}
.kill .kf{position:absolute;inset:0;background:#fff;transform:scaleX(0);transform-origin:left}
.kill span{position:relative;mix-blend-mode:difference;color:#fff}
.kill.dead{background:#fff;color:#000}
/* nav */
nav{position:fixed;left:50%;bottom:calc(env(safe-area-inset-bottom) + 12px);transform:translateX(-50%);width:min(430px,calc(100% - 24px));display:grid;grid-template-columns:repeat(6,1fr);background:#0b0b0bee;border:1px solid #262626;border-radius:24px;padding:6px;backdrop-filter:blur(14px);z-index:20}
nav .pill{position:absolute;top:6px;bottom:6px;left:6px;width:calc((100% - 12px)/6);background:#fff;border-radius:18px;transition:transform .45s cubic-bezier(.3,1.3,.5,1)}
nav button{position:relative;background:none;border:0;color:var(--dim);font:700 9px var(--mono);letter-spacing:.06em;padding:9px 0 7px;display:flex;flex-direction:column;align-items:center;gap:3px;cursor:pointer;transition:color .3s}
nav button b{font-size:17px;line-height:1}
nav button.on{color:#000}
.toast{position:fixed;top:calc(env(safe-area-inset-top) + 14px);left:50%;transform:translate(-50%,-80px);background:#fff;color:#000;font:700 12px var(--mono);padding:10px 16px;border-radius:99px;z-index:50;transition:transform .45s cubic-bezier(.3,1.4,.5,1);max-width:90%;text-align:center}
.toast.show{transform:translate(-50%,0)}
.pl{color:#fff}.mn{color:#9a9a9a}
canvas.px{image-rendering:pixelated;image-rendering:crisp-edges;display:block;flex:none}
.mas{width:58px;height:58px;border:1px solid var(--line);border-radius:14px;background:#000a;display:grid;place-items:center;flex:none;position:relative}
.mas.lk::after{content:"?";position:absolute;right:5px;bottom:1px;font:800 11px var(--mono);color:#555}
.agrow{display:flex;gap:5px;flex-wrap:wrap;margin-top:9px}
.qt{font-size:11px;color:#bdbdbd;font-style:italic;margin:-4px 0 8px}
.calhd{display:flex;align-items:center;justify-content:space-between;text-align:center}
.calhd .btn{width:42px;padding:8px 0;font-size:16px}
#calbars{width:100%;height:84px;display:block;margin:12px 0 8px}
.calgrid{display:grid;grid-template-columns:repeat(7,1fr) 1.2fr;gap:5px}
.dow{font:700 9px var(--mono);letter-spacing:.08em;color:var(--dim);text-align:center;padding:4px 0}
.cd{aspect-ratio:1/1.05;border:1px solid var(--line);border-radius:11px;padding:4px 2px 3px;display:flex;flex-direction:column;justify-content:space-between;align-items:center;cursor:pointer;animation:popIn .45s cubic-bezier(.2,1.4,.4,1) backwards;animation-delay:calc(var(--d,0)*16ms);transition:transform .15s,box-shadow .3s;min-width:0}
.cd i{font:600 9px var(--mono);font-style:normal;opacity:.75;align-self:flex-start;padding-left:2px}
.cd b{font:800 9px var(--mono);white-space:nowrap}
.cd:active{transform:scale(.92)}
.cd.empty{border:0;cursor:default;animation:none;visibility:hidden}
.cd.fut,.cd.off{opacity:.28}
.cd.sel{box-shadow:0 0 0 2px #ffffff90;transform:scale(1.07)}
.cd.today{outline:2px solid #fff;outline-offset:1px;animation:popIn .45s cubic-bezier(.2,1.4,.4,1) backwards,todayglow 2s infinite;animation-delay:calc(var(--d,0)*16ms),0s}
.cw{display:flex;align-items:center;justify-content:center;font:800 10px var(--mono);color:var(--dim);border-radius:11px;border:1px dashed var(--line)}
.ani{animation:swapIn .45s both}
@keyframes swapIn{from{opacity:0;transform:translateY(10px) scale(.98)}to{opacity:1;transform:none}}
@keyframes todayglow{50%{box-shadow:0 0 16px #fff9}}
.sentbar{height:8px;border-radius:99px;background:linear-gradient(90deg,#1e1e1e,#6a6a6a,#fff);position:relative;margin:9px 0 6px}
.sentbar i{position:absolute;top:-4px;width:14px;height:16px;border-radius:5px;background:#fff;transform:translateX(-50%);left:50%;transition:left .9s cubic-bezier(.3,1.4,.5,1);box-shadow:0 0 12px #fff}
.nw{padding:11px 0 11px;border-bottom:1px dashed var(--line)}
.nw:last-child{border:0}
.nw.hi{border-left:2px solid #fff;padding-left:10px}
.nw .nt{font-size:13px;line-height:1.4}
.nw .nt a{color:inherit;text-decoration:none}
.nw.hi .nt{font-weight:800}
.nm2{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:7px;font:600 10px var(--mono);color:var(--dim)}
.tg{border:1px solid #2a2a2a;border-radius:6px;padding:2px 6px;color:#ddd}
.tg.me{background:#fff;color:#000;border-color:#fff;font-weight:800;animation:mepulse 1.4s infinite}
.dots{letter-spacing:2px;color:#fff;font-size:8px}
.dots u{text-decoration:none;color:#333}
.nm2 .ts{margin-left:auto}
.nm2 .src{opacity:.45}
.ev{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 0;border-bottom:1px dashed var(--line);font:600 12px var(--mono)}
.ev:last-child{border:0}
.ev .cd2{font:800 14px var(--mono);letter-spacing:.04em}
.ev.soon .cd2{animation:pulse 1s infinite}
@keyframes mepulse{50%{box-shadow:0 0 12px #fff9}}
@keyframes fadeUp{from{opacity:0;transform:translateY(18px)}to{opacity:1;transform:none}}
@keyframes spin{to{transform:rotate(360deg)}}
@keyframes pulse{50%{opacity:.25;transform:scale(.7)}}
@keyframes float{50%{transform:translateY(-6px)}}
@keyframes blink{0%,94%,100%{transform:scaleY(1)}97%{transform:scaleY(.1)}}
@keyframes mq{to{transform:translateX(-50%)}}
@keyframes flash{30%{text-shadow:0 0 24px #fff;transform:scale(1.04)}}
@keyframes floatup{from{opacity:1;transform:translateY(0)}to{opacity:0;transform:translateY(-50px)}}
@keyframes shimmer{to{transform:translateX(120%)}}
@keyframes packet{from{top:-4px;opacity:0}20%{opacity:1}to{top:20px;opacity:0}}
@keyframes nodehot{40%{box-shadow:0 0 26px #fff6;border-color:#fff}}
@keyframes slideIn{from{opacity:0;transform:translateX(-20px)}to{opacity:1;transform:none}}
@keyframes popIn{from{opacity:0;transform:scale(.8) translateY(20px)}to{opacity:1;transform:none}}
@keyframes popOut{to{opacity:0;transform:scale(.85) translateX(60px);height:0;padding:0;margin:0;border:0}}
@keyframes tick{40%{transform:scale(1.06)}}
@keyframes tileflash{30%{box-shadow:0 0 14px #fff8}}
@keyframes shake{20%,60%{transform:translateX(-7px)}40%,80%{transform:translateX(7px)}}
@keyframes alarm{50%{box-shadow:0 0 30px #fff5}}
@keyframes blinkc{50%{opacity:0}}
@media(prefers-reduced-motion:reduce){*{animation-duration:.01ms!important}}
</style>
</head>
<body>
<canvas id="bg"></canvas>

<header class="top">
  <div class="brand">
    <svg width="26" height="26" viewBox="0 0 100 100"><circle cx="50" cy="50" r="44" fill="#fff"/><circle cx="64" cy="38" r="38" fill="#000"/></svg>
    LUNA FUTURES
  </div>
  <div class="chips"><span class="chip" id="modechip">PAPER</span><span class="chip live"><i class="dot"></i><span id="clock">--:--:--</span></span></div>
</header>
<div class="marquee"><div class="mq" id="mq"></div></div>

<main>
<!-- HOME -->
<section class="tab on" id="t-home">
  <div class="card" style="--i:0">
    <div class="hero">
      <div id="moonwrap"><canvas class="px" id="moonpx" data-sp="MOON_ok" data-sc="7"></canvas></div>
      <div class="bubble" id="bubble">Luna lagi ngintip pasar 👀</div>
    </div>
    <div style="margin-top:14px" class="dim mono"><span style="font-size:10px;letter-spacing:.16em">EKUITAS</span></div>
    <div class="eq" id="eq">$0.00</div>
    <div class="sub" id="eqsub">—</div>
    <div class="seg" id="range"><button data-r="40">LIVE</button><button data-r="120" class="on">1J</button><button data-r="1000000">SEMUA</button></div>
    <canvas id="chart"></canvas>
  </div>

  <div class="grid2">
    <div class="card kpi" style="--i:1"><div class="l">PnL HARI INI</div><div class="v" id="k-pnl">0.00</div><div class="s" id="k-pnl2">real 0 · float 0</div></div>
    <div class="card kpi" style="--i:2"><div class="l">WIN RATE</div>
      <div style="display:flex;align-items:center;gap:10px"><div class="ringbox"><svg viewBox="0 0 80 80"><circle class="rbg" cx="40" cy="40" r="34"/><circle class="rfg" id="r-win" cx="40" cy="40" r="34" transform="rotate(-90 40 40)"/></svg><div class="c" id="k-win">0%</div></div><div class="s" id="k-win2">0W · 0L</div></div></div>
    <div class="card kpi" style="--i:3"><div class="l">POSISI TERBUKA</div><div class="v" id="k-open">0</div><div class="s" id="k-open2">notional $0</div></div>
    <div class="card kpi" style="--i:4"><div class="l">TOTAL TRADE</div><div class="v" id="k-trades">0</div><div class="s" id="k-trades2">watch 0 · lolos 0</div></div>
  </div>

  <div class="card" style="--i:5">
    <h3>Alur 6 Engine <span class="chip" id="engchip"><i class="dot"></i>AKTIF</span></h3>
    <div class="pipe" id="pipe"></div>
    <div class="ex" id="ex"></div>
  </div>

  <div class="card feed" style="--i:6"><h3>Trade Terakhir <span id="feedcount" class="dim">0</span></h3><div id="feed"></div></div>
  <div class="card" style="--i:7"><h3>Konsol Bot</h3><div class="term" id="term"><div id="termin"></div></div><div style="margin-top:6px" class="mono dim">&gt; <span class="cursor"></span></div></div>
</section>

<!-- POSISI -->
<section class="tab" id="t-pos">
  <div class="card" style="--i:0">
    <h3>Ringkasan Posisi</h3>
    <div class="grid3">
      <div class="kpi"><div class="l">FLOATING</div><div class="v" style="font-size:19px" id="p-float">0</div></div>
      <div class="kpi"><div class="l">NOTIONAL</div><div class="v" style="font-size:19px" id="p-margin">0</div></div>
      <div class="kpi"><div class="l">POSISI</div><div class="v" style="font-size:19px" id="p-n">0/0</div></div>
    </div>
    <div class="seg" id="sidef" style="margin-bottom:0"><button data-f="all" class="on">SEMUA</button><button data-f="long">LONG</button><button data-f="short">SHORT</button></div>
  </div>
  <div id="poslist"></div>
  <div class="card empty" id="nopos"><span class="mo">🌙</span>Luna lagi nunggu sinyal…<br><small>posisi baru akan muncul otomatis</small></div>
</section>

<!-- STRATEGI -->
<section class="tab" id="t-str">
  <div class="card" style="--i:0">
    <h3>Multi-Strategy Engine <span id="strcount">0/10</span></h3>
    <div class="pbar"><i id="strprog" style="width:0%"></i></div>
    <div class="dim" style="font-size:11px;margin-top:8px">Strategi “UNPROVEN” baru dipercaya setelah 30 trade. Strategi terkunci belum dibuat.</div>
  </div>
  <div id="strlist"></div>
</section>

<!-- KALENDER -->
<section class="tab" id="t-cal">
  <div class="card" style="--i:0">
    <div class="calhd"><button class="btn" id="cal-prev">‹</button>
      <div><div class="mono" id="cal-title" style="font-weight:800;letter-spacing:.12em;font-size:15px">—</div><div class="dim mono" style="font-size:10px;letter-spacing:.14em;margin-top:2px">KALENDER PnL</div></div>
      <button class="btn" id="cal-next">›</button></div>
    <canvas id="calbars"></canvas>
    <div class="grid3" style="gap:8px">
      <div class="kpi" style="min-height:0"><div class="l">PnL BULAN</div><div class="v" style="font-size:16px" id="cs-pnl">0</div></div>
      <div class="kpi" style="min-height:0"><div class="l">HARI</div><div class="v" style="font-size:16px" id="cs-wl">—</div></div>
      <div class="kpi" style="min-height:0"><div class="l">STREAK</div><div class="v" style="font-size:16px" id="cs-streak">0</div></div>
      <div class="kpi" style="min-height:0"><div class="l">TERBAIK</div><div class="v" style="font-size:16px" id="cs-best">—</div><div class="s" id="cs-best-d"></div></div>
      <div class="kpi" style="min-height:0"><div class="l">TERBURUK</div><div class="v" style="font-size:16px" id="cs-worst">—</div><div class="s" id="cs-worst-d"></div></div>
      <div class="kpi" style="min-height:0"><div class="l">RATA-RATA</div><div class="v" style="font-size:16px" id="cs-avg">—</div></div>
    </div>
  </div>
  <div class="card" style="--i:1">
    <div class="calgrid" style="margin-bottom:4px"><div class="dow">SEN</div><div class="dow">SEL</div><div class="dow">RAB</div><div class="dow">KAM</div><div class="dow">JUM</div><div class="dow">SAB</div><div class="dow">MIN</div><div class="dow">MGG</div></div>
    <div class="calgrid" id="calgrid"></div>
  </div>
  <div class="card" id="calday" style="--i:2"></div>
</section>

<!-- PASAR -->
<section class="tab" id="t-mkt">
  <div class="card" id="newscard" style="--i:0">
    <h3>Pemantau Berita <span class="chip" id="newschip"><i class="dot"></i>LIVE</span></h3>
    <div style="display:flex;gap:12px;align-items:center">
      <canvas class="px" data-sp="MOON_ok" data-sc="4"></canvas>
      <div style="flex:1;min-width:0"><div class="mono dim" style="font-size:10px;letter-spacing:.14em">SENTIMEN BERITA</div>
        <div class="sentbar"><i id="sentmk"></i></div>
        <div class="ft mono dim" style="display:flex;justify-content:space-between;font-size:10px"><span>TAKUT</span><b id="sentv" style="color:#fff">NETRAL</b><span>SERAKAH</span></div>
        <div class="dim" style="font-size:10px;margin-top:4px">Indeks sentimen berita · heuristik kata kunci judul</div></div>
    </div>
    <div class="seg" id="newsf"><button data-f="ALL" class="on">SEMUA</button><button data-f="KRIPTO">KRIPTO</button><button data-f="MAKRO">MAKRO</button><button data-f="EXCHANGE">EXCHANGE</button></div>
    <div id="newslist"></div>
    <div class="dim mono" style="font-size:10px;margin-top:8px">RSS: CoinDesk · Cointelegraph · Decrypt · The Block · diperbarui <span id="newsupd">—</span><span id="majorunread"></span></div>
  </div>
  <div class="card" style="--i:1">
    <h3>Event Mendatang <span class="badge" id="guardst">GUARD NONAKTIF</span></h3>
    <div id="evlist"></div>
    <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-top:12px">
      <div><div class="mono" style="font-size:12px;font-weight:800">NEWS GUARD</div><div class="dim" style="font-size:11px;margin-top:2px">Nonaktif — keputusan tuan 26 Nov 2026. Event hanya ditampilkan; tidak memblokir entry.</div></div>
      <div class="sw" id="sw-guard" style="opacity:.45"></div></div>
  </div>
  <div class="card" style="--i:2"><h3>Heatmap 60 Simbol Lolos <span class="dim">tap tile</span></h3><div class="heat" id="heat"></div></div>
  <div class="grid2">
    <div class="card" style="--i:3"><h3>Top Naik</h3><div id="gain"></div></div>
    <div class="card" style="--i:4"><h3>Top Turun</h3><div id="lose"></div></div>
  </div>
  <div class="card" style="--i:5"><h3>Order Book <span id="obsym" class="dim">BTC</span></h3>
    <div class="seg" id="obsel" style="margin-top:0"><button data-s="BTCUSDT" class="on">BTC</button><button data-s="ETHUSDT">ETH</button><button data-s="SOLUSDT">SOL</button></div>
    <div class="ob" id="ob"></div></div>
  <div class="card" style="--i:6"><h3>Funding Rate Ekstrem</h3><div id="fund"></div></div>
</section>

<!-- RISIKO -->
<section class="tab" id="t-risk">
  <div class="card" style="--i:0"><h3>Meter Risiko</h3>
    <div class="grid3">
      <div class="gauge"><div class="ringbox"><svg viewBox="0 0 80 80"><circle class="rbg" cx="40" cy="40" r="34"/><circle class="rfg" id="g-dd" cx="40" cy="40" r="34" transform="rotate(-90 40 40)"/></svg><div class="c" id="g-dd-v">0%</div></div><small>DRAWDOWN</small></div>
      <div class="gauge"><div class="ringbox"><svg viewBox="0 0 80 80"><circle class="rbg" cx="40" cy="40" r="34"/><circle class="rfg" id="g-lev" cx="40" cy="40" r="34" transform="rotate(-90 40 40)"/></svg><div class="c" id="g-lev-v">0x</div></div><small>LEVERAGE</small></div>
      <div class="gauge"><div class="ringbox"><svg viewBox="0 0 80 80"><circle class="rbg" cx="40" cy="40" r="34"/><circle class="rfg" id="g-exp" cx="40" cy="40" r="34" transform="rotate(-90 40 40)"/></svg><div class="c" id="g-exp-v">0%</div></div><small>EXPOSURE</small></div>
    </div>
  </div>
  <div class="card" style="--i:1"><h3>Eksposur per Strategi</h3><div class="stack" id="stack"></div><div id="stackleg" class="mono dim" style="font-size:11px;margin-top:8px"></div></div>
  <div class="card breaker" id="breaker" style="--i:2">
    <div><div class="mono" style="font-weight:800;font-size:13px" id="brk-t">CIRCUIT BREAKER: AMAN</div><div class="dim" style="font-size:11px;margin-top:3px">Stop entry baru kalau rugi harian melewati batas</div></div>
    <button class="btn" id="brk-reset" style="display:none">RESET</button>
  </div>
  <div class="card" style="--i:3"><h3>Batas Rugi Harian <span id="lim-v">5%</span></h3><input type="range" id="lim" min="1" max="10" step="0.5" value="5"></div>
  <div class="card" style="--i:4"><h3>Kontrol</h3>
    <div style="display:flex;gap:10px;align-items:center;justify-content:space-between;margin-bottom:14px"><span class="mono" style="font-size:12px;font-weight:700">JEDA BOT</span><div class="sw" id="sw-pause"></div></div>
    <div class="mono dim" style="font-size:11px;margin-bottom:8px">KECEPATAN REFRESH <span id="spd-v" style="color:#fff">1x</span> <span style="color:#4a4a4a">(tampilan saja)</span></div>
    <input type="range" id="spd" min="0.5" max="4" step="0.5" value="1">
  </div>
  <div class="card" style="--i:5"><h3>Kill Switch</h3>
    <button class="kill" id="kill"><div class="kf" id="kf"></div><span id="kill-t">TAHAN 1.5 DETIK · TUTUP SEMUA</span></button>
  </div>
</section>
</main>

<nav id="nav">
  <div class="pill" id="pill"></div>
  <button data-t="home" class="on"><b>◉</b>HOME</button>
  <button data-t="pos"><b>⇅</b>POSISI</button>
  <button data-t="str"><b>✧</b>STRATEGI</button>
  <button data-t="cal"><b>▤</b>KALENDER</button>
  <button data-t="mkt"><b>▦</b>PASAR</button>
  <button data-t="risk"><b>⛨</b>RISIKO</button>
</nav>
<div class="toast" id="toast"></div>

<script>
'use strict';
/* ====== util ====== */
const $=(s,r=document)=>r.querySelector(s),$$=(s,r=document)=>[...r.querySelectorAll(s)];
const clamp=(v,a,b)=>Math.max(a,Math.min(b,v));
const fmt=(n,d=2)=>(+n).toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d});
const sgn=(n,d=2)=>(n>=0?'+':'−')+fmt(Math.abs(n),d);
const pad=n=>String(n).padStart(2,'0');
const hms=()=>{const d=new Date();return pad(d.getHours())+':'+pad(d.getMinutes())+':'+pad(d.getSeconds())};
const tmOf=ts=>{const d=new Date(ts*1000);return pad(d.getHours())+':'+pad(d.getMinutes())+':'+pad(d.getSeconds())};
const tmWit=ts=>new Date(ts*1000).toLocaleTimeString('id-ID',{timeZone:'Asia/Jayapura',hour12:false,hour:'2-digit',minute:'2-digit'});
const fp=p=>p>=1000?fmt(p,1):p>=1?fmt(p,3):p>=.01?fmt(p,4):(+p).toExponential(2);
const esc=s=>String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
const pick=a=>a[Math.random()*a.length|0];
function tween(el,to,o={}){const{d=2,pre='',suf='',dur=700,sign=false}=o;const from=+el._v||0;el._v=to;const t0=performance.now();cancelAnimationFrame(el._r);
 (function f(t){const k=clamp((t-t0)/dur,0,1),e=1-Math.pow(1-k,3),v=from+(to-from)*e;el.textContent=pre+(sign?sgn(v,d):fmt(v,d))+suf;if(k<1)el._r=requestAnimationFrame(f)})(t0)}
function toast(t){const e=$('#toast');e.textContent=t;e.classList.add('show');clearTimeout(toast._t);toast._t=setTimeout(()=>e.classList.remove('show'),2200)}

/* ====== maskot pixel (sprite disalin dari desain user) ====== */
const PAL={W:'#f4f4f4',G:'#8a8a8a',D:'#3a3a3a',e:'#000',m:'#000'};
const SP={
CAT:['.W........W.','.WW......WW.','.WWWWWWWWWW.','WWWWWWWWWWWW','WWWeWWWWeWWW','WWWeWWWWeWWW','GWWWWmmWWWWG','GGWWWWWWWWGG','.WWWWWWWWWW.','..WWWWWWWW..','..WW.WW.WW..','............'],
ROBOT:['.....GG.....','......G.....','.GGGGGGGGGG.','.GWWWWWWWWG.','.GWeeWWeeWG.','.GWeeWWeeWG.','.GWWWWWWWWG.','.GWmmmmmmWG.','.GGGGGGGGGG.','..GG....GG..','.WWWW..WWWW.','.WWWW..WWWW.'],
GHOST:['...WWWWWW...','..WWWWWWWW..','.WWWWWWWWWW.','.WWeeWWeeWW.','.WWeeWWeeWW.','.WWWWWWWWWW.','.WWWWmmWWWW.','.WWWWWWWWWW.','.WWWWWWWWWW.','.WWWWWWWWWW.','.WW.WWWW.WW.','..W..WW..W..'],
FROG:['.WW......WW.','WeeW....WeeW','WWWWWWWWWWWW','WWWWWWWWWWWW','WWWWWWWWWWWW','WGWWWWWWWWGW','.WmWWWWWWmW.','..WmmmmmmW..','.WWWWWWWWWW.','.WWW.WW.WWW.','WWW......WWW','WW........WW'],
OWL:['.WW......WW.','.WWW....WWW.','.WWWWWWWWWW.','WWGGGWWGGGWW','WGGeGWWGeGGW','WGGeGWWGeGGW','WWGGGWWGGGWW','WWWWWGGWWWWW','.WWWWGGWWWW.','.WWGWWWWGWW.','.WWWWWWWWWW.','..GG....GG..'],
FOX:['WW........WW','WWW......WWW','WWWWWWWWWWWW','WWeeWWWWeeWW','WWeeWWWWeeWW','GWWWWWWWWWWG','.GWWWWWWWWG.','..GWWmmWWG..','...GWWWWG...','....GWWG....','.....GG.....','............'],
BAT:['............','G..W....W..G','GG.WW..WW.GG','GGGWWWWWWGGG','GGGWeWWeWGGG','GGGWWWWWWGGG','GGGGWmmWGGGG','.GGGWWWWGGG.','..GG.WW.GG..','...G....G...','............','............'],
OCTO:['...WWWWWW...','..WWWWWWWW..','.WWWWWWWWWW.','.WWWWWWWWWW.','.WWeeWWeeWW.','.WWeeWWeeWW.','.WWWWWWWWWW.','.WWWWmmWWWW.','.WWWWWWWWWW.','WW.WW..WW.WW','W..W....W..W','.W..W..W..W.'],
BEAR:['.WW......WW.','WWWW....WWWW','WWWWWWWWWWWW','.WWWWWWWWWW.','.WWeWWWWeWW.','.WWWWWWWWWW.','.WWWWGGWWWW.','.WWWGGGGWWW.','.WWWGmmGWWW.','..WWWWWWWW..','.WWWWWWWWWW.','.WW..WW..WW.'],
ALIEN:['.....WW.....','...WWWWWW...','..WWWWWWWW..','.WWWWWWWWWW.','.WeeeWWeeeW.','.WeeeWWeeeW.','.WWeWWWWeWW.','..WWWWWWWW..','...WWmmWW...','....WWWW....','...W.WW.W...','..W..WW..W..']
};
const MH=['...WWWWWW...','..WWWWWWWW..','.WWWWWWGGWW.','.WWGGWWGGWW.','WWWWWWWWWWWW','WWeWWWWWWeWW','WWeWWWWWWeWW','WWWmWWWWmWWW','WWWWmmmmWWWW','.WWWWWWWWWW.','..WWWWWWWW..','...WWWWWW...'];
const mkMoon=(a,b)=>{const r=[...MH];r[7]=a;r[8]=b;return r};
SP.MOON_happy=MH;
SP.MOON_ok=mkMoon('WWWWWWWWWWWW','WWWWmmmmWWWW');
SP.MOON_sad=mkMoon('WWWWmmmmWWWW','WWWmWWWWmWWW');
const MAS={
 MR_RSI_BB:{sp:'ROBOT',nm:'Robi',q:'Semua pasti balik ke rata-rata.'},
 BO_DONCHIAN:{sp:'GHOST',nm:'Boo',q:'Nembus tembok, wuuu!'},
 MOM_ROC:{sp:'FROG',nm:'Kodi',q:'Lompat selagi kencang!'},
 VOL_SQUEEZE:{sp:'BEAR',nm:'Bobo',q:'Pasar goyang? Aku peluk.'},
 OI_MOMENTUM:{sp:'OWL',nm:'Hoot',q:'Aku lihat semua posisi baru masuk.'},
 CAPITULATION:{sp:'CAT',nm:'Miko',q:'Panik massal? Aku beli, meong~'},
 ORDER_FLOW:{sp:'FOX',nm:'Rubi',q:'Ngendus aliran order…'},
 FUNDING:{sp:'BAT',nm:'Bati',q:'Funding ekstrem? Gelap-gelapan.'},
 STAT_ARB:{sp:'OCTO',nm:'Tako',q:'Delapan tangan, delapan pasangan.'},
 HYBRID:{sp:'ALIEN',nm:'Zorp',q:'Gabungan semua jurus.'}
};
function paint(c){const rows=SP[c.dataset.sp];if(!rows)return;const sc=+c.dataset.sc||4,lock=c.dataset.lock==='1';
 const W0=12*sc,H0=13*sc;if(c.width!==W0){c.width=W0;c.height=H0;c.style.width=W0+'px';c.style.height=H0+'px'}
 const x=c.getContext('2d');x.clearRect(0,0,W0,H0);
 const f=c._f=(c._f===undefined?(Math.random()*9|0):c._f)+1,bob=(f%2&&!lock)?1:0,blink=f%9===0;
 for(let y=0;y<12;y++){const r=rows[y];for(let i=0;i<12;i++){let ch=r[i];if(ch==='.')continue;
  if(ch==='e'&&blink){let j=i;while(j>0&&r[j]==='e')j--;ch=r[j]==='e'?'W':r[j]}
  x.fillStyle=lock?(ch==='e'?'#6a6a6a':'#1c1c1c'):PAL[ch];x.fillRect(i*sc,(y+bob)*sc,sc,sc)}}}
const paintAll=()=>$$('canvas.px').forEach(paint);

/* ====== state nyata dari /api/state + /api/calendar ====== */
let S=null,curTab='home',speed=1,rangeN=120;
let prevTrades=-1,prevFeedKey='',prevLogKey='',prevHeatKey='',prevMqKey='',prevNewsKey='',prevEvKey='',limDrag=false;
const shortSym=s=>String(s).replace(/USDT$/,'');
const stratByName=n=>S?(S.strategies||[]).find(x=>x.name===n):null;
function histNums(){if(!S)return[];const h=(S.equity_hist||[]).map(p=>p[1]);if(h.length===1)h.push(S.equity);return h}

/* ====== kontrol (POST di balik gerbang kunci yang sama) ====== */
async function ctl(action,data){
 try{
  const r=await fetch('/api/control/'+action,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data||{})});
  const j=await r.json().catch(()=>({ok:false,error:'respons tidak valid'}));
  if(!j.ok)toast('Gagal: '+(j.error||action));
  return j;
 }catch(e){toast('Gagal: koneksi ke bot');return{ok:false,error:'koneksi'}}
}
async function pull(){
 try{
  const r=await fetch('/api/state',{cache:'no-store'});
  if(r.status===401){location.reload();return}
  S=await r.json();render();
 }catch(e){}
 setTimeout(pull,2000/speed);
}
let CALD={days:{},first:null,total_closes:0};
async function pullCal(){
 try{
  const r=await fetch('/api/calendar',{cache:'no-store'});
  if(r.ok){CALD=await r.json();if(curTab==='cal')buildCal()}
 }catch(e){}
 setTimeout(pullCal,30000);
}

/* ====== background (visual murni, dari mockup) ====== */
const bg=$('#bg'),bx=bg.getContext('2d');let W,H,stars=[],shoot=[];
function rs(){W=bg.width=innerWidth;H=bg.height=innerHeight;stars=Array.from({length:Math.min(130,W*H/8000|0)},()=>({x:Math.random()*W,y:Math.random()*H,r:Math.random()*1.2+.2,p:Math.random()*6.3,s:Math.random()*.025+.005}))}
addEventListener('resize',rs);rs();
const rnd0=(a,b)=>a+Math.random()*(b-a);
function bgLoop(){bx.clearRect(0,0,W,H);bx.fillStyle='#fff';
 for(const s of stars){s.p+=s.s;bx.globalAlpha=.15+.7*Math.abs(Math.sin(s.p));bx.beginPath();bx.arc(s.x,s.y,s.r,0,6.3);bx.fill()}
 if(Math.random()<.01)shoot.push({x:rnd0(0,W),y:rnd0(0,H*.4),l:1});
 for(const s of shoot){s.x+=9;s.y+=4.5;s.l-=.02;bx.globalAlpha=Math.max(0,s.l);bx.strokeStyle='#fff';bx.lineWidth=1.5;bx.beginPath();bx.moveTo(s.x,s.y);bx.lineTo(s.x-50,s.y-25);bx.stroke()}
 shoot=shoot.filter(s=>s.l>0);bx.globalAlpha=1;requestAnimationFrame(bgLoop)}
bgLoop();

/* ====== chart ekuitas (data nyata: S.equity_hist) ====== */
let chartP=0;
function drawChart(){
 if(!S)return;
 const c=$('#chart'),x=c.getContext('2d'),dpr=devicePixelRatio||1,w=c.clientWidth,h=c.clientHeight;if(!w)return;
 if(c.width!==Math.round(w*dpr)){c.width=Math.round(w*dpr);c.height=Math.round(h*dpr)}
 x.setTransform(dpr,0,0,dpr,0,0);x.clearRect(0,0,w,h);
 const all=histNums(),d=all.slice(-rangeN),n=d.length,base=S.start_equity||50;
 x.setLineDash([3,6]);x.strokeStyle='#1d1d1d';x.lineWidth=1;
 for(let i=0;i<4;i++){const y=12+i*(h-24)/3;x.beginPath();x.moveTo(0,y);x.lineTo(w,y);x.stroke()}
 x.setLineDash([]);
 if(n<2){x.font='600 11px ui-monospace,Menlo,monospace';x.fillStyle='#7a7a7a';x.fillText('mengumpulkan riwayat ekuitas…',6,h/2);return}
 const mn=Math.min(...d,base)-1.5,mx=Math.max(...d,base)+1.5,px=i=>4+i/(n-1)*(w-8),py=v=>h-12-(v-mn)/(mx-mn)*(h-24);
 x.strokeStyle='#5a5a5a';const by=py(base);x.beginPath();x.moveTo(0,by);x.lineTo(w,by);x.stroke();
 chartP=Math.min(1,chartP+.025);const lim=Math.max(2,Math.floor(n*(1-Math.pow(1-chartP,3))));
 const g=x.createLinearGradient(0,0,0,h);g.addColorStop(0,'rgba(255,255,255,.3)');g.addColorStop(1,'rgba(255,255,255,0)');
 x.beginPath();for(let i=0;i<lim;i++)i?x.lineTo(px(i),py(d[i])):x.moveTo(px(i),py(d[i]));
 x.lineTo(px(lim-1),h);x.lineTo(px(0),h);x.closePath();x.fillStyle=g;x.fill();
 x.beginPath();for(let i=0;i<lim;i++)i?x.lineTo(px(i),py(d[i])):x.moveTo(px(i),py(d[i]));
 x.strokeStyle='#fff';x.lineWidth=2;x.lineJoin='round';x.shadowColor='#fff';x.shadowBlur=8;x.stroke();x.shadowBlur=0;
 const tx=px(lim-1),ty=py(d[lim-1]),pr=5+4*Math.abs(Math.sin(performance.now()/450));
 x.fillStyle='rgba(255,255,255,.22)';x.beginPath();x.arc(tx,ty,pr+3,0,6.3);x.fill();x.fillStyle='#fff';x.beginPath();x.arc(tx,ty,3.6,0,6.3);x.fill();
 x.font='600 10px ui-monospace,Menlo,monospace';x.fillStyle='#7a7a7a';x.fillText('$'+fmt(Math.max(...d),1),6,10);x.fillText('$'+fmt(Math.min(...d),1),6,h-2);
}
function chartLoop(){if(curTab==='home')drawChart();requestAnimationFrame(chartLoop)}
chartLoop();
$('#range').onclick=e=>{const b=e.target.closest('button');if(!b)return;$$('#range button').forEach(x=>x.classList.remove('on'));b.classList.add('on');rangeN=+b.dataset.r;chartP=0};

/* ====== pipeline (struktur dari mockup, metrik dari bot) ====== */
const ENG=[
 {n:'1. MARKET DATA ENGINE',d:'Candles • Order Book • Trades • Funding • OI'},
 {n:'2. MARKET ANALYSIS ENGINE',d:'Trend • Volatility • Momentum • Regime'},
 {n:'3. MULTI-STRATEGY ENGINE',d:'10 strategi pembangkit sinyal',core:1},
 {n:'4. STRATEGY SELECTION ENGINE',d:'Ranking • Korelasi • Pilih Regime'},
 {n:'5. PORTFOLIO & RISK ENGINE',d:'Sizing • Exposure • Drawdown • Leverage'},
 {n:'6. EXECUTION ENGINE',d:'Order • Stop Loss • Take Profit • Rekonsiliasi'}];
const AGORDER=['MR_RSI_BB','BO_DONCHIAN','MOM_ROC','VOL_SQUEEZE','ORDER_FLOW','FUNDING','OI_MOMENTUM','CAPITULATION','STAT_ARB','HYBRID'];
(function(){const p=$('#pipe');
 ENG.forEach((e,i)=>{p.insertAdjacentHTML('beforeend',`<div class="node ${e.core?'core':''}" id="nd${i}"><div class="n"><span>${e.n}</span>${e.core?'<span class="badge s">CORE</span>':''}</div><div class="d">${e.d}</div><div class="m"><i class="dot"></i><span id="nm${i}">—</span></div>${i===2?'<div class="agrow" id="agrow"></div>':''}</div>`);
  if(i<5)p.insertAdjacentHTML('beforeend','<div class="link"><i></i><i></i></div>')});
 $('#agrow').innerHTML=AGORDER.map(id=>`<canvas class="px" data-sp="${MAS[id].sp}" data-sc="2" data-id="${id}" data-lock="1"></canvas>`).join('');
 $$('.node').forEach((n,i)=>n.onclick=()=>{n.classList.remove('hot');void n.offsetWidth;n.classList.add('hot');if(S&&S.engines&&S.engines[i])toast(ENG[i].n.slice(3)+' · '+S.engines[i].m)})})();

/* ====== render utama ====== */
const MQ={happy:['Cuan cuan cuan 🌕','Luna lagi happy nih','Bulan terang, dompet terang'],ok:['Luna nunggu sinyal…','Lagi ngintip pasar 👀','Sabar, entry bagus itu langka'],sad:['Aduh floating minus…','Tenang, ini cuma paper 🥲','Luna butuh pelukan 🌑']};
let lastMood='';
function render(){
 if(!S||S.equity===undefined)return;
 const eq=S.equity,pnl=S.day_pnl||0,pct=S.start_equity?pnl/S.start_equity*100:0;
 tween($('#eq'),eq,{pre:'$',dur:500});
 $('#eqsub').textContent=(pnl>=0?'▲ ':'▼ ')+sgn(pnl)+' ('+sgn(pct)+'%) hari ini';
 const m=pct>.4?'happy':pct<-.4?'sad':'ok';
 if(m!==lastMood){lastMood=m;$('#moonpx').dataset.sp='MOON_'+m;$('#bubble').textContent=pick(MQ[m])}
 else if(Math.random()<.03)$('#bubble').textContent=pick(MQ[m]);
 const tr=S.total_trades||0,wr=tr?S.wins/tr*100:0;
 tween($('#k-pnl'),pnl,{sign:true});$('#k-pnl2').textContent=`real ${sgn(S.day_realized||0,1)} · float ${sgn(S.floating||0,1)}`;
 $('#k-win').textContent=Math.round(wr)+'%';$('#r-win').style.strokeDashoffset=213.6*(1-wr/100);$('#k-win2').textContent=`${S.wins||0}W · ${S.losses||0}L`;
 $('#k-open').textContent=S.positions.length;$('#k-open2').textContent='notional $'+fmt(S.total_notional||0,0);
 $('#k-trades').textContent=tr;$('#k-trades2').textContent=`watch ${S.monitored_count||0} · lolos ${S.passed_count||0}`;
 $('#clock').textContent=hms();
 $('#modechip').textContent=S.paused?'JEDA':'PAPER';
 $('#engchip').innerHTML='<i class="dot"></i>'+(S.brake?'REM AKTIF':S.paused?'JEDA':'AKTIF');
 (S.engines||[]).forEach((e,i)=>{const el=$('#nm'+i);if(el)el.textContent=e.m});
 $('#ex').innerHTML=(S.exchanges||[]).map(e=>`<div class="${e.status==='AKTIF'?'act':''}">${esc(e.name)}<small>${esc(e.status)}</small></div>`).join('');
 $$('#agrow canvas').forEach(c=>{const st=stratByName(c.dataset.id);c.dataset.lock=(st&&st.on)?'0':'1'});
 renderFeed();renderTerm();mq();
 if(prevTrades>=0&&tr>prevTrades&&S.trades&&S.trades[0]){
  const f=document.createElement('div');f.className='floatup';f.textContent=sgn(S.trades[0].pnl)+'$';$('#t-home .card').appendChild(f);setTimeout(()=>f.remove(),1700);
  $('#eq').classList.remove('flash');void $('#eq').offsetWidth;$('#eq').classList.add('flash');
 }
 prevTrades=tr;
 if(curTab==='pos')renderPos();
 if(curTab==='str')renderStr();
 if(curTab==='cal')updCal();
 if(curTab==='mkt')renderMkt();
 if(curTab==='risk')renderRisk();
}
/* feed trade tertutup */
function feedRow(t){const L=t.side==='long',M=MAS[t.strategy]||{sp:'GHOST',nm:t.strategy};
 return `<div class="row"><span style="display:flex;gap:7px;align-items:center"><canvas class="px" data-sp="${M.sp}" data-sc="2"></canvas>${shortSym(t.symbol)} <span class="badge ${L?'s':''}">${L?'LONG':'SHORT'}</span></span><span class="dim">${M.nm} · ${esc(String(t.reason).split(':')[0])}</span><b class="${t.pnl>=0?'pl':'mn'}">${sgn(t.pnl)}</b></div>`}
function renderFeed(){
 const key=(S.trades||[]).length+'|'+(S.trades&&S.trades[0]?S.trades[0].ts:'');
 if(key===prevFeedKey)return;prevFeedKey=key;
 $('#feed').innerHTML=(S.trades||[]).length?(S.trades||[]).slice(0,6).map(feedRow).join(''):'<div class="row"><span class="dim">belum ada trade tertutup</span></div>';
 $('#feedcount').textContent=(S.total_trades||0)+' total';
}
/* konsol bot */
function logTag(t){
 if(t.startsWith('sinyal'))return 'SIGNAL';
 if(t.startsWith('PAPER OPEN'))return 'ORDER';
 if(t.startsWith('PAPER CLOSE')){const p=t.split(' ');return (p[3]||'CLOSE').replace(/:$/,'')}
 if(t.startsWith('risk tolak')||t.startsWith('RISK')||t.indexOf('REKONSILIASI')>=0)return 'RISK';
 if(t.startsWith('data engine'))return 'DATA';
 return 'SYS';
}
function renderTerm(){
 const key=(S.log||[]).length+'|'+(S.log&&S.log[0]?S.log[0].ts+'|'+S.log[0].text:'');
 if(key===prevLogKey)return;prevLogKey=key;
 const lines=[...(S.log||[])].reverse();
 $('#termin').innerHTML=lines.map(l=>`<div class="ln"><span class="t">${tmOf(l.ts)}</span> <b>${logTag(l.text)}</b> ${esc(l.text.replace(/^(SYS|RISK)\\s+/,""))}</div>`).join('');
}
/* marquee harga kandidat teratas */
function mq(){
 const top=(S.candidates||[]).slice(0,12),key=top.map(c=>c.symbol).join(',');
 if(key===prevMqKey)return;prevMqKey=key;
 const items=top.map(c=>`<span><b>${shortSym(c.symbol)}</b> ${fp(c.price)} <i style="font-style:normal">${c.chg_pct>=0?'▲':'▼'}${Math.abs(c.chg_pct).toFixed(2)}%</i></span>`).join('');
 $('#mq').innerHTML=items+items;
}

/* ====== posisi ====== */
let sideF='all';
$('#sidef').onclick=e=>{const b=e.target.closest('button');if(!b)return;$$('#sidef button').forEach(x=>x.classList.remove('on'));b.classList.add('on');sideF=b.dataset.f;$('#poslist').innerHTML='';renderPos()};
function renderPos(){
 if(!S)return;
 const box=$('#poslist'),list=S.positions.filter(p=>sideF==='all'||p.side===sideF),ids=new Set(list.map(p=>String(p.id)));
 $$('.pos',box).forEach(el=>{if(!ids.has(el.dataset.id)&&!el.classList.contains('out')){el.classList.add('out');setTimeout(()=>el.remove(),520)}});
 list.forEach(p=>{let el=box.querySelector(`[data-id="${p.id}"]`);
  if(!el){el=document.createElement('div');el.className='card pos in';el.dataset.id=p.id;const M=MAS[p.strategy]||{sp:'GHOST'};
   el.innerHTML=`<div class="hd"><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><canvas class="px" data-sp="${M.sp}" data-sc="3"></canvas><span class="sy">${shortSym(p.symbol)}</span> <span class="badge ${p.side==='long'?'s':''}">${p.side==='long'?'LONG':'SHORT'}</span> <span class="badge">$${fmt(p.notional,1)}</span></div><button class="btn" data-x="${p.id}">TUTUP</button></div>
   <div class="pn" data-f="pn">0</div><div class="mono dim" style="font-size:11px" data-f="px"></div>
   <canvas class="spark" data-f="sp"></canvas>
   <div class="bar"><div class="fill" data-f="fill"></div><div class="e" data-f="e"></div><div class="mk" data-f="mk"></div></div>
   <div class="ft"><span>SL ${fp(p.sl)}</span><span>${esc(p.strategy)}</span><span>TP ${fp(p.tp)}</span></div>`;
   box.prepend(el)}
  const q=s=>el.querySelector(`[data-f="${s}"]`),k=clamp((p.mark-p.sl)/(p.tp-p.sl),0,1),ke=clamp((p.entry-p.sl)/(p.tp-p.sl),0,1);
  const pn=q('pn'),txt=sgn(p.upnl)+' USDT';if(pn.textContent!==txt){pn.textContent=txt;pn.classList.remove('tick');void pn.offsetWidth;pn.classList.add('tick')}
  pn.style.color=p.upnl>=0?'#fff':'#8a8a8a';
  q('px').textContent=`entry ${fp(p.entry)} → mark ${fp(p.mark)} · qty ${fmt(p.qty,p.qty<1?4:2)}`;
  q('mk').style.left=(k*100)+'%';q('fill').style.width=(k*100)+'%';q('e').style.left=(ke*100)+'%'});
 $('#nopos').style.display=S.positions.length?'none':'block';
 $('#p-float').textContent=sgn(S.floating||0,2);$('#p-margin').textContent='$'+fmt(S.total_notional||0,0);$('#p-n').textContent=S.positions.length+'/'+(S.max_positions||0);
}
$('#poslist').onclick=async e=>{const b=e.target.closest('[data-x]');if(!b)return;const j=await ctl('close',{id:+b.dataset.x});if(j.ok){toast('Posisi '+j.closed+' ditutup '+sgn(j.pnl||0));pull()}};
/* sparkline posisi: deretan close 15m nyata dari bot (p.spark) */
function drawSpark(c,p){
 const x=c.getContext('2d'),dpr=devicePixelRatio||1,w=c.clientWidth,h=c.clientHeight;if(!w||!p)return;
 if(c.width!==Math.round(w*dpr)){c.width=Math.round(w*dpr);c.height=Math.round(h*dpr)}
 x.setTransform(dpr,0,0,dpr,0,0);x.clearRect(0,0,w,h);
 const d=(p.spark&&p.spark.length)?p.spark:[p.entry],n=d.length;
 const lo=Math.min(...d,p.sl,p.entry),hi=Math.max(...d,p.tp,p.entry),pd2=(hi-lo)*.08||1,mn=lo-pd2,mx=hi+pd2;
 const px=i=>6+i/(Math.max(n-1,1))*(w-12),py=v=>h-5-(v-mn)/(mx-mn)*(h-10);
 const line=(v,dash,col,lab)=>{const y=py(v);x.setLineDash(dash);x.strokeStyle=col;x.lineWidth=1;x.beginPath();x.moveTo(0,y);x.lineTo(w,y);x.stroke();x.setLineDash([]);
  if(lab){x.font='700 8px ui-monospace,Menlo,monospace';x.fillStyle=col;x.fillText(lab,w-18,y-3)}};
 line(p.tp,[2,4],'#9a9a9a','TP');line(p.sl,[2,4],'#555','SL');line(p.entry,[5,4],'#6a6a6a','');
 if(n<2){x.font='600 10px ui-monospace,Menlo,monospace';x.fillStyle='#7a7a7a';x.fillText('menunggu data harga…',6,h/2);return}
 const up=p.upnl>=0,g=x.createLinearGradient(0,0,0,h);g.addColorStop(0,up?'rgba(255,255,255,.28)':'rgba(255,255,255,.10)');g.addColorStop(1,'rgba(255,255,255,0)');
 x.beginPath();d.forEach((v,i)=>i?x.lineTo(px(i),py(v)):x.moveTo(px(i),py(v)));x.lineTo(px(n-1),h);x.lineTo(px(0),h);x.closePath();x.fillStyle=g;x.fill();
 x.beginPath();d.forEach((v,i)=>i?x.lineTo(px(i),py(v)):x.moveTo(px(i),py(v)));x.strokeStyle=up?'#fff':'#8a8a8a';x.lineWidth=1.8;x.lineJoin='round';
 if(!up)x.setLineDash([4,3]);x.stroke();x.setLineDash([]);
 const tx=px(n-1),ty=py(d[n-1]),r=3+2.5*Math.abs(Math.sin(performance.now()/380));
 x.fillStyle='rgba(255,255,255,.2)';x.beginPath();x.arc(tx,ty,r+2,0,6.3);x.fill();x.fillStyle=up?'#fff':'#9a9a9a';x.beginPath();x.arc(tx,ty,3,0,6.3);x.fill();
 x.fillStyle='#fff';x.beginPath();x.arc(px(0),py(p.entry),2.5,0,6.3);x.fill()}
function sparkLoop(){if(curTab==='pos'&&S)$$('#poslist .pos:not(.out)').forEach(el=>{const c=el.querySelector('canvas.spark'),p=S.positions.find(q=>String(q.id)===el.dataset.id);if(c&&p)drawSpark(c,p)});requestAnimationFrame(sparkLoop)}
sparkLoop();

/* ====== strategi ====== */
const CANON=['MR_RSI_BB','BO_DONCHIAN','MOM_ROC','VOL_SQUEEZE','ORDER_FLOW','FUNDING','OI_MOMENTUM','CAPITULATION','STAT_ARB','HYBRID'];
const STR_META={
 MR_RSI_BB:{t:'Mean Reversion',d:'RSI + Bollinger · balik ke rata-rata'},
 BO_DONCHIAN:{t:'Breakout',d:'Donchian 20 + volume · trailing 2x ATR'},
 MOM_ROC:{t:'Momentum',d:'ROC 24 jam · 3 long / 3 short · rebalance 1 jam'},
 VOL_SQUEEZE:{t:'Volatility',d:'Squeeze BB di dalam Keltner · ATR naik'},
 OI_MOMENTUM:{t:'Open Interest',d:'Harga + lonjakan OI · uang baru masuk'},
 CAPITULATION:{t:'Capitulation',d:'Reversal volume ekstrem + wick tolak'},
 ORDER_FLOW:{t:'Order Flow',d:'Order book + aliran trade'},
 FUNDING:{t:'Funding Rate',d:'Fade funding ekstrem'},
 STAT_ARB:{t:'Statistical Arbitrage',d:'Pasangan koin berkorelasi'},
 HYBRID:{t:'Hybrid Strategy',d:'Konsensus 2+ strategi'}};
const LOCKED=[];
let strBuilt=false;
function buildStr(){
 const real=CANON.map((n,i)=>{const m=STR_META[n],M=MAS[n];return `<div class="card st" style="--i:${i}" data-name="${n}">
  <div class="mas" data-f="mas"><canvas class="px" data-sp="${M.sp}" data-sc="4"></canvas></div>
  <div class="info"><div class="nm">${m.t} <span class="badge u" data-f="b">UNPROVEN</span></div>
  <div class="ty">${M.nm} · ${m.d}</div>
  <div class="qt">“${M.q}”</div>
  <div class="pbar"><i data-f="p"></i></div><div class="nums"><span data-f="t"></span><span data-f="w"></span><span data-f="n"></span></div></div>
  <div class="sw" data-sw="${n}"></div></div>`}).join('');
 const lock=LOCKED.map((s,i)=>{const M=MAS[s.id];return `<div class="card st lock" style="--i:${i}">
  <div class="mas lk"><canvas class="px" data-sp="${M.sp}" data-sc="4" data-lock="1"></canvas></div>
  <div class="info"><div class="nm">${s.t} <span class="badge" style="border-color:#555;color:#777">BELUM ADA</span></div>
  <div class="ty">${M.nm} · ${s.d}</div>
  <div class="qt">“zzz… belum bangun”</div></div></div>`}).join('');
 $('#strlist').innerHTML=real+lock;strBuilt=true;paintAll();
}
function renderStr(){
 if(!S)return;
 if(!strBuilt)buildStr();
 CANON.forEach(n=>{const st=stratByName(n),el=$(`#strlist [data-name="${n}"]`);if(!st||!el)return;const q=f=>el.querySelector(`[data-f="${f}"]`);
  q('p').style.width=clamp(st.trades/30*100,0,100)+'%';q('t').textContent=`${st.trades}/30 trade`;q('w').textContent=`WR ${fmt(st.winrate,0)}%`;q('n').textContent=`PnL ${sgn(st.net_pnl)}`;
  const b=q('b');if(st.proven){b.textContent='PROVEN';b.className='badge s'}else{b.textContent='UNPROVEN';b.className='badge u'}
  el.querySelector('[data-sw]').classList.toggle('on',!!st.on);
  const cv=el.querySelector('canvas.px');if(cv)cv.dataset.lock=st.on?'0':'1';
  q('mas').classList.toggle('lk',!st.on)});
 $('#strcount').textContent=(S.strategies||[]).length+'/'+CANON.length;$('#strprog').style.width=((S.strategies||[]).length/CANON.length*100)+'%';
}
$('#strlist').onclick=async e=>{const sw=e.target.closest('[data-sw]');
 if(sw){const st=stratByName(sw.dataset.sw);if(!st)return;const j=await ctl('strategy',{name:st.name,on:!st.on});if(j.ok){toast(st.name+(!st.on?' dinyalakan':' dimatikan'));pull()}return}
 const c=e.target.closest('.lock');if(c){c.classList.remove('shake');void c.offsetWidth;c.classList.add('shake');toast('Belum dibuat — minta Claude tambahin 😼')}};

/* ====== kalender PnL (data nyata: /api/calendar dari ledger) ====== */
const MON=['JANUARI','FEBRUARI','MARET','APRIL','MEI','JUNI','JULI','AGUSTUS','SEPTEMBER','OKTOBER','NOVEMBER','DESEMBER'],MONT=['Jan','Feb','Mar','Apr','Mei','Jun','Jul','Agu','Sep','Okt','Nov','Des'],DOWL=['Senin','Selasa','Rabu','Kamis','Jumat','Sabtu','Minggu'];
const NOWD=new Date(),dkey=(y,m,d)=>y+'-'+pad(m+1)+'-'+pad(d),todayKey=dkey(NOWD.getFullYear(),NOWD.getMonth(),NOWD.getDate());
const cal={y:NOWD.getFullYear(),m:NOWD.getMonth(),sel:todayKey};
let barP=0,calScale=3;
function dayRec(k){return CALD.days[k]||null}
function firstMonth(){if(!CALD.first)return null;const p=CALD.first.split('-').map(Number);return{y:p[0],m:p[1]-1}}
function cellStyle(r,k){
 if(k>todayKey)return['fut','',''];
 if(!r)return['off','',''];
 const a=Math.min(1,Math.abs(r.pnl)/calScale),tx=sgn(r.pnl,Math.abs(r.pnl)>=10?0:1);
 if(r.pnl>=0)return['up',`background:rgba(255,255,255,${(.1+a*.82).toFixed(2)});color:${a>.45?'#000':'#fff'}`,tx];
 return['dn',`border-style:dashed;border-color:#4a4a4a;color:#b0b0b0;background:rgba(255,255,255,${(a*.07).toFixed(3)})`,tx]}
function buildCal(){
 const{y,m}=cal,dim=new Date(y,m+1,0).getDate(),off=(new Date(y,m,1).getDay()+6)%7,weeks=Math.ceil((off+dim)/7),ym=y+'-'+pad(m+1);
 calScale=3;for(let d=1;d<=dim;d++){const r=dayRec(dkey(y,m,d));if(r)calScale=Math.max(calScale,Math.abs(r.pnl))}
 $('#cal-title').textContent=MON[m]+' '+y;
 const fm=firstMonth(),atMin=!fm||y<fm.y||(y===fm.y&&m<=fm.m),atMax=y>NOWD.getFullYear()||(y===NOWD.getFullYear()&&m>=NOWD.getMonth());
 $('#cal-prev').style.opacity=atMin?.25:1;$('#cal-next').style.opacity=atMax?.25:1;
 let h='',i=0;
 for(let w=0;w<weeks;w++){for(let d=0;d<7;d++){const day=w*7+d-off+1;
   h+=(day<1||day>dim)?'<div class="cd empty"></div>':`<div class="cd" data-k="${dkey(y,m,day)}" data-i="${i++}"><i>${day}</i><b></b></div>`}
  h+='<div class="cw"></div>'}
 $('#calgrid').innerHTML=h;barP=0;
 if(!cal.sel||cal.sel.slice(0,7)!==ym){const ks=Object.keys(CALD.days).filter(k=>k.slice(0,7)===ym).sort();cal.sel=todayKey.slice(0,7)===ym?todayKey:(ks[ks.length-1]||dkey(y,m,1))}
 paintCells();renderDay(cal.sel)}
function paintCells(){
 const kids=[...$('#calgrid').children];let tot=0,win=0,loss=0,best=null,worst=null,cnt=0;
 for(let w=0;w*8<kids.length;w++){let ws=0,any=false;
  for(let d=0;d<7;d++){const el=kids[w*8+d];if(!el||!el.dataset.k)continue;const k=el.dataset.k,r=dayRec(k),cs=cellStyle(r,k);
   el.className='cd '+cs[0]+(k===todayKey?' today':'')+(k===cal.sel?' sel':'');el.style.cssText='--d:'+el.dataset.i+';'+cs[1];el.lastChild.textContent=cs[2];
   if(cs[0]==='up'||cs[0]==='dn'){ws+=r.pnl;any=true;tot+=r.pnl;cnt++;if(r.pnl>=0)win++;else loss++;const dd=+k.slice(8);if(!best||r.pnl>best.v)best={v:r.pnl,d:dd};if(!worst||r.pnl<worst.v)worst={v:r.pnl,d:dd}}}
  const wc=kids[w*8+7];if(wc){wc.textContent=any?sgn(ws,Math.abs(ws)>=10?0:1):'';wc.style.color=any?(ws>=0?'#fff':'#8a8a8a'):''}}
 tween($('#cs-pnl'),tot,{sign:true,dur:500});$('#cs-wl').textContent=win+'W · '+loss+'L';
 $('#cs-best').textContent=best?sgn(best.v,1):'—';$('#cs-best-d').textContent=best?'tgl '+best.d:'';
 $('#cs-worst').textContent=worst?sgn(worst.v,1):'—';$('#cs-worst-d').textContent=worst?'tgl '+worst.d:'';
 $('#cs-avg').textContent=cnt?sgn(tot/cnt,2):'—';
 const ks=Object.keys(CALD.days).filter(k=>k<=todayKey).sort();let sk=0;
 for(let i=ks.length-1;i>=0;i--){if(CALD.days[ks[i]].pnl>0)sk++;else break}
 $('#cs-streak').textContent=sk+' hari'}
function renderDay(k,anim=true){
 const box=$('#calday'),p=k.split('-').map(Number),dt=new Date(p[0],p[1]-1,p[2]),title=DOWL[(dt.getDay()+6)%7]+', '+p[2]+' '+MONT[p[1]-1]+' '+p[0],r=k>todayKey?null:dayRec(k);
 let h=`<h3>${title}${k===todayKey?'<span class="badge s">HARI INI</span>':''}</h3>`;
 if(!r){h+=`<div class="empty"><canvas class="px" data-sp="GHOST" data-sc="5" data-lock="1" style="margin:0 auto 10px"></canvas>${k>todayKey?'Belum terjadi':'Tidak ada trade tertutup hari itu'}</div>`}
 else{const ags=Object.entries(r.ag).sort((a,b)=>Math.abs(b[1])-Math.abs(a[1]));
  h+=`<div class="eq" style="font-size:28px">${sgn(r.pnl,2)} <span class="dim" style="font-size:13px">USDT</span></div>
  <div class="grid3" style="margin:10px 0"><div class="kpi" style="min-height:0"><div class="l">TRADE</div><div class="v" style="font-size:18px">${r.n}</div></div><div class="kpi" style="min-height:0"><div class="l">WIN RATE</div><div class="v" style="font-size:18px">${r.n?Math.round(r.w/r.n*100):0}%</div></div><div class="kpi" style="min-height:0"><div class="l">TERBAIK</div><div class="v" style="font-size:18px">${r.best?sgn(r.best.pnl,1):'—'}</div></div></div>`;
  h+=ags.map(a=>{const M=MAS[a[0]]||{sp:'GHOST',nm:a[0]};return `<div class="mv"><span style="display:flex;gap:9px;align-items:center"><canvas class="px" data-sp="${M.sp}" data-sc="3"></canvas>${M.nm}</span><span class="dim">${a[0]}</span><b>${sgn(a[1],2)}</b></div>`}).join('');
  if(r.best){const M=MAS[r.best.id]||{nm:r.best.id};h+=`<div class="dim mono" style="font-size:11px;margin-top:10px">Trade terbaik: ${shortSym(r.best.sym)} oleh ${M.nm} (${sgn(r.best.pnl,2)})</div>`}
  if(r.trades&&r.trades.length){h+=`<div class="dim mono" style="font-size:10px;letter-spacing:.12em;margin:12px 0 2px">TRADE HARI ITU (WIT)</div>`+r.trades.map(t=>`<div class="row"><span>${tmWit(t.ts)} · ${shortSym(t.symbol)} <span class="badge ${t.side==='long'?'s':''}">${t.side==='long'?'LONG':'SHORT'}</span></span><span class="dim">${esc(t.strategy.split('_')[0])} · ${esc(String(t.reason).split(':')[0])}</span><b class="${t.pnl>=0?'pl':'mn'}">${sgn(t.pnl)}</b></div>`).join('')}}
 box.innerHTML=`<div class="${anim?'ani':''}">${h}</div>`;paintAll()}
function updCal(){paintCells();if(cal.sel===todayKey)renderDay(cal.sel,false)}
function drawBars(){
 const c=$('#calbars');if(!c)return;const x=c.getContext('2d'),dpr=devicePixelRatio||1,w=c.clientWidth,h=c.clientHeight;if(!w)return;
 if(c.width!==Math.round(w*dpr)){c.width=Math.round(w*dpr);c.height=Math.round(h*dpr)}
 x.setTransform(dpr,0,0,dpr,0,0);x.clearRect(0,0,w,h);
 const y=cal.y,m=cal.m,dim=new Date(y,m+1,0).getDate(),vals=[];
 for(let d=1;d<=dim;d++){const k=dkey(y,m,d),r=k>todayKey?null:dayRec(k);vals.push(r?r.pnl:null)}
 const mx=Math.max(3,...vals.map(v=>Math.abs(v||0))),mid=h/2,bw=w/dim;barP=Math.min(1,barP+.03);const e=1-Math.pow(1-barP,3);
 x.strokeStyle='#262626';x.setLineDash([3,5]);x.lineWidth=1;x.beginPath();x.moveTo(0,mid);x.lineTo(w,mid);x.stroke();x.setLineDash([]);
 vals.forEach((v,i)=>{if(v===null)return;const bh=Math.max(1,Math.abs(v)/mx*(mid-8)*e),bx2=i*bw+bw*.16,bww=bw*.68,sel=dkey(y,m,i+1)===cal.sel;
  if(v>=0){x.fillStyle=sel?'#fff':'#c4c4c4';x.fillRect(bx2,mid-bh,bww,bh)}else{x.strokeStyle=sel?'#fff':'#777';x.lineWidth=1.2;x.strokeRect(bx2+.5,mid+.5,bww-1,bh)}
  if(sel){x.fillStyle='#fff';x.beginPath();x.arc(bx2+bww/2,h-3,2,0,6.3);x.fill()}})}
function calLoop(){if(curTab==='cal')drawBars();requestAnimationFrame(calLoop)}
calLoop();
$('#calgrid').onclick=e=>{const c=e.target.closest('.cd[data-k]');if(!c)return;cal.sel=c.dataset.k;paintCells();renderDay(cal.sel)};
$('#cal-prev').onclick=()=>{const fm=firstMonth();if(!fm||(cal.y<fm.y||(cal.y===fm.y&&cal.m<=fm.m)))return toast('Belum ada data sebelum ini');cal.m--;if(cal.m<0){cal.m=11;cal.y--}buildCal()};
$('#cal-next').onclick=()=>{if(cal.y>NOWD.getFullYear()||(cal.y===NOWD.getFullYear()&&cal.m>=NOWD.getMonth()))return toast('Bulan depan belum ada');cal.m++;if(cal.m>11){cal.m=0;cal.y++}buildCal()};

/* ====== pasar ====== */
let obSym='BTCUSDT',heatKey='';
const prevMid={};
function renderMkt(){
 if(!S)return;
 const top=S.candidates||[];
 const key=top.map(c=>c.symbol).join(',');
 if(key!==heatKey){heatKey=key;$('#heat').innerHTML=top.map(c=>`<div class="tile" data-t="${c.symbol}"><b>${shortSym(c.symbol)}</b><span></span></div>`).join('')}
 $$('#heat .tile').forEach(t=>{const c=top.find(x=>x.symbol===t.dataset.t);if(!c)return;const a=Math.min(.9,Math.abs(c.chg_pct)/5),up=c.chg_pct>=0;
  t.style.background=up?`rgba(255,255,255,${.05+a})`:'#0a0a0a';t.style.color=up&&a>.38?'#000':'#fff';t.style.borderStyle=up?'solid':'dashed';t.style.borderColor=up?'#222':'#3a3a3a';
  t.lastChild.textContent=(up?'▲':'▼')+Math.abs(c.chg_pct).toFixed(1);t.style.opacity=up?1:.55+a*.5});
 const sorted=[...top].sort((a,b)=>b.chg_pct-a.chg_pct),mv=c=>`<div class="mv"><span>${shortSym(c.symbol)}</span><span class="dim">${fp(c.price)}</span><b>${sgn(c.chg_pct,2)}%</b></div>`;
 $('#gain').innerHTML=sorted.slice(0,4).map(mv).join('');$('#lose').innerHTML=sorted.slice(-4).reverse().map(mv).join('');
 const b=(S.books||{})[obSym];
 $('#obsym').textContent=shortSym(obSym)+(b&&b.mid?' · '+fp(b.mid):'');
 if(!b||(!b.asks.length&&!b.bids.length)){$('#ob').innerHTML='<div class="dim" style="padding:10px 0">menunggu data order book…</div>'}
 else{
  const mx=Math.max(...b.asks.map(a=>a[1]),...b.bids.map(a=>a[1]),1e-9);
  const row=(cl,q,p)=>`<div class="r ${cl}"><i style="width:${q/mx*100}%"></i><span>${fp(p)}</span><span style="text-align:right">${fmt(q,q<1?3:2)}</span></div>`;
  const arrow=prevMid[obSym]===undefined||b.mid===prevMid[obSym]?'':(b.mid>prevMid[obSym]?'▲':'▼');prevMid[obSym]=b.mid;
  $('#ob').innerHTML=[...b.asks].reverse().map(a=>row('a',a[1],a[0])).join('')+`<div class="mid">${fp(b.mid)} ${arrow}</div>`+b.bids.map(a=>row('b',a[1],a[0])).join('');
 }
 const fx=[...top].sort((a,b)=>Math.abs(b.funding)-Math.abs(a.funding)).slice(0,6);
 $('#fund').innerHTML=fx.length?fx.map(c=>`<div class="mv"><span>${shortSym(c.symbol)}</span><span class="dim">${c.funding>=0?'long bayar short':'short bayar long'}</span><b>${sgn(c.funding*100,4)}%</b></div>`).join(''):'<div class="dim">—</div>';
 renderNews();renderEvents();
}
$('#heat').onclick=e=>{const t=e.target.closest('.tile');if(!t||!S)return;const c=(S.candidates||[]).find(x=>x.symbol===t.dataset.t);if(c)toast(`${c.symbol}  ${fp(c.price)}  ${sgn(c.chg_pct,2)}%`)};
$('#obsel').onclick=e=>{const b=e.target.closest('button');if(!b)return;$$('#obsel button').forEach(x=>x.classList.remove('on'));b.classList.add('on');obSym=b.dataset.s;renderMkt()};

/* ====== pemantau berita (data nyata kolektor: S.news) ====== */
function ago(ts){if(!ts)return'';const s=Math.max(0,Date.now()/1000-ts);if(s<90)return'baru saja';if(s<3600)return Math.floor(s/60)+' mnt lalu';if(s<86400)return Math.floor(s/3600)+' jam lalu';return Math.floor(s/86400)+' hari lalu'}
let newsF='ALL';
const NAMECOIN={Bitcoin:'BTC','Bitcoin Cash':'BCH',Ethereum:'ETH',Solana:'SOL',Ripple:'XRP',Dogecoin:'DOGE',Cardano:'ADA',Chainlink:'LINK',Avalanche:'AVAX',Polkadot:'DOT','Binance Coin':'BNB',Litecoin:'LTC',Uniswap:'UNI',Aave:'AAVE',Sui:'SUI',Aptos:'APT',Arbitrum:'ARB',Optimism:'OP',Injective:'INJ',Pepe:'PEPE',Bonk:'BONK',Filecoin:'FIL',Hedera:'HBAR',Stellar:'XLM',Cosmos:'ATOM',Ethena:'ENA',Ondo:'ONDO',Worldcoin:'WLD',Celestia:'TIA',Sei:'SEI',Jupiter:'JUP',Pyth:'PYTH',Maker:'MKR',Lido:'LDO',Curve:'CRV',Synthetix:'SNX',Stacks:'STX',Kaspa:'KAS',Bittensor:'TAO',Toncoin:'TON',Shiba:'SHIB',Floki:'FLOKI',THORChain:'RUNE'};
function coinsOf(title){
 if(!S)return[];
 const bases=new Set((S.candidates||[]).map(c=>shortSym(c.symbol))),out=[];
 for(const nm in NAMECOIN){if(title.includes(nm)&&bases.has(NAMECOIN[nm])&&!out.includes(NAMECOIN[nm]))out.push(NAMECOIN[nm])}
 const toks=title.match(/\\b[A-Z]{2,6}\\b/g)||[];
 for(const t of toks){if(bases.has(t)&&!out.includes(t))out.push(t)}
 return out.slice(0,4)}
function newsHTML(h){
 const imp=h.major?3:1,coins=coinsOf(h.title),mine=coins.some(c=>S.positions.some(p=>shortSym(p.symbol)===c));
 const sb=h.sentiment==='bullish'?'<span class="badge s">BULLISH</span>':h.sentiment==='bearish'?'<span class="badge">BEARISH</span>':'<span class="badge u">NETRAL</span>';
 return `<div class="nw ${h.major?'hi':''}"><div class="nt"><a href="${esc(h.url).replace(/"/g,'&quot;')}" target="_blank" rel="noopener">${esc(h.title)}</a></div><div class="nm2">${sb}<span class="dots">${'●'.repeat(imp)}<u>${'●'.repeat(3-imp)}</u></span>${h.major?'<span class="badge s">MAJOR</span>':''}${coins.map(c=>`<span class="tg">${c}</span>`).join('')}${mine?'<span class="tg me">POSISIMU</span>':''}<span class="ts">${ago(h.published||h.ts)}</span><span class="src">${esc(h.source)}</span></div></div>`}
function renderNews(){
 const box=$('#newslist');if(!box||!S)return;
 const n=S.news;
 const key=n?String(n.updated_ts)+'|'+(n.latest||[]).length+'|'+(n.latest&&n.latest[0]?n.latest[0].id:'')+'|'+newsF+'|'+S.positions.map(p=>p.symbol).join(','):'null';
 if(key===prevNewsKey)return;prevNewsKey=key;
 const chip=$('#newschip');
 if(!n){chip.innerHTML='BELUM AKTIF';$('#sentmk').style.left='50%';$('#sentv').textContent='NETRAL';box.innerHTML='<div class="dim" style="padding:6px 0">kolektor berita belum aktif</div>';$('#newsupd').textContent='—';$('#majorunread').textContent='';return}
 chip.innerHTML='<i class="dot"></i>LIVE';
 const items=n.latest||[];
 const rec=items.slice(0,12);let w=0,sum=0;
 rec.forEach(h=>{const imp=h.major?3:1,s=h.sentiment==='bullish'?1:h.sentiment==='bearish'?-1:0;w+=imp;sum+=s*imp});
 const v=w?sum/w:0;
 $('#sentmk').style.left=(50+v*50)+'%';
 $('#sentv').textContent=v>.45?'SANGAT SERAKAH':v>.15?'SERAKAH':v<-.45?'SANGAT TAKUT':v<-.15?'TAKUT':'NETRAL';
 $('#newsupd').textContent=n.updated_ts?ago(n.updated_ts):'—';
 $('#majorunread').textContent=n.major_unread_count?' · '+n.major_unread_count+' MAJOR belum dibaca':'';
 if(!items.length){box.innerHTML='<div class="dim" style="padding:6px 0">belum ada headline tertangkap</div>';return}
 const list=items.filter(h=>newsF==='ALL'||h.category===newsF).slice(0,8);
 box.innerHTML=list.length?list.map(newsHTML).join(''):'<div class="dim" style="padding:6px 0">tidak ada headline kategori ini</div>';
}
$('#newsf').onclick=e=>{const b=e.target.closest('button');if(!b)return;$$('#newsf button').forEach(x=>x.classList.remove('on'));b.classList.add('on');newsF=b.dataset.f;prevNewsKey='';renderNews()};

/* ====== event mendatang (tampilan saja — TANPA filter trading) ====== */
function cdText(ts){const ms=ts*1000-Date.now();
 if(ms<=0)return (Date.now()-ts*1000<3600000)?'SEDANG RILIS':'—';
 const s=Math.floor(ms/1000),d=Math.floor(s/86400);
 if(d>=2)return d+' hari '+Math.floor(s%86400/3600)+' jam';
 return pad(Math.floor(s/3600))+':'+pad(Math.floor(s%3600/60))+':'+pad(s%60)}
function renderEvents(){
 const el=$('#evlist');if(!el||!S)return;
 const evs=S.events||[];
 const key=evs.map(e=>e.name+e.ts).join(',');
 if(key===prevEvKey)return;prevEvKey=key;
 el.innerHTML=evs.length?evs.map(e=>`<div class="ev"><span class="evn">${esc(e.label)}</span><span class="evd dots">${'●'.repeat(e.imp||3)}<u>${'●'.repeat(3-(e.imp||3))}</u></span><span class="cd2" data-cd="${e.ts}">${cdText(e.ts)}</span></div>`).join(''):'<div class="dim" style="padding:6px 0">tidak ada event terjadwal</div>';
}
$('#sw-guard').onclick=()=>{toast('News guard nonaktif — keputusan tuan 26 Nov 2026')};
/* jam + hitung mundur tiap detik */
setInterval(()=>{$('#clock').textContent=hms();$$('[data-cd]').forEach(el=>{el.textContent=cdText(+el.dataset.cd);
 const row=el.closest('.ev');if(row){const d=+el.dataset.cd*1000-Date.now();row.classList.toggle('soon',d<900000&&d>0)}})},1000);

/* ====== risiko ====== */
const ring=(id,p,txt)=>{const el=$('#'+id);if(el)el.style.strokeDashoffset=213.6*(1-clamp(p,0,1));const v=$('#'+id+'-v');if(v)v.textContent=txt};
function renderRisk(){
 if(!S)return;
 const dd=S.drawdown_pct||0,lev=S.eff_leverage||0,expo=S.exposure_pct||0,maxLev=S.max_total_leverage||3;
 ring('g-dd',dd/10,fmt(dd,1)+'%');ring('g-lev',lev/maxLev,fmt(lev,1)+'x');ring('g-exp',expo/(maxLev*100),fmt(expo,0)+'%');
 const byStr={};S.positions.forEach(p=>{byStr[p.strategy]=(byStr[p.strategy]||0)+p.notional});
 const ids=Object.keys(byStr),sum=ids.reduce((a,id)=>a+byStr[id],0),sh=['#fff','#9a9a9a','#555','#2a2a2a','#d8d8d8','#6a6a6a'];
 $('#stack').innerHTML=sum?ids.map((id,i)=>`<i style="width:${byStr[id]/sum*100}%;background:${sh[i%sh.length]}"></i>`).join(''):'';
 $('#stackleg').innerHTML=sum?ids.map((id,i)=>`<span style="margin-right:12px"><span style="color:${sh[i%sh.length]}">■</span> ${id} $${fmt(byStr[id],0)}</span>`).join(''):'Belum ada eksposur';
 const br=$('#breaker');br.classList.toggle('on',!!S.brake);$('#brk-t').textContent=S.brake?'CIRCUIT BREAKER: AKTIF':'CIRCUIT BREAKER: AMAN';$('#brk-reset').style.display=S.brake?'':'none';
 const lim=$('#lim');if(!limDrag&&document.activeElement!==lim){lim.value=S.daily_limit_pct||5;$('#lim-v').textContent=fmt(S.daily_limit_pct||5,(S.daily_limit_pct||5)%1?1:0)+'%'}
 $('#sw-pause').classList.toggle('on',!!S.paused);
 const k=$('#kill');k.classList.toggle('dead',!!S.killed);
 $('#kill-t').textContent=S.killed?'SEMUA DITUTUP · TAHAN LAGI UNTUK HIDUPKAN':'TAHAN 1.5 DETIK · TUTUP SEMUA';
}
$('#brk-reset').onclick=async()=>{const j=await ctl('breaker_reset',{});if(j.ok){toast('Circuit breaker di-reset');pull()}};
const limEl=$('#lim');
limEl.addEventListener('pointerdown',()=>limDrag=true);
addEventListener('pointerup',()=>limDrag=false);
limEl.addEventListener('input',e=>{$('#lim-v').textContent=(+e.target.value)+'%'});
limEl.addEventListener('change',async e=>{const j=await ctl('limit',{pct:+e.target.value});if(j.ok)toast('Batas rugi harian: '+(+e.target.value)+'%');pull()});
$('#spd').addEventListener('input',e=>{speed=+e.target.value;$('#spd-v').textContent=speed+'x'});
$('#sw-pause').onclick=async()=>{if(!S)return;const was=S.paused;const j=await ctl('pause',{paused:!was});if(j.ok){toast(was?'Bot jalan lagi ▶':'Bot dijeda ⏸');pull()}};
/* kill switch: tahan 1,5 detik (pola mockup) */
(function(){const k=$('#kill'),f=$('#kf');let t0=0,raf=0;
 const step=()=>{const p=clamp((performance.now()-t0)/1500,0,1);f.style.transform=`scaleX(${p})`;if(p>=1){fire();return}raf=requestAnimationFrame(step)};
 const fire=async()=>{cancelAnimationFrame(raf);f.style.transform='scaleX(0)';if(!S)return;
  if(S.killed){const j=await ctl('pause',{paused:false});if(j.ok){toast('Bot hidup lagi 🌙');pull()}return}
  const j=await ctl('kill',{});if(j.ok){toast('Kill switch! Semua posisi ditutup');if(navigator.vibrate)navigator.vibrate(120);pull()}};
 const go=e=>{e.preventDefault();t0=performance.now();raf=requestAnimationFrame(step)},stop=()=>{cancelAnimationFrame(raf);f.style.transition='transform .3s';f.style.transform='scaleX(0)';setTimeout(()=>f.style.transition='',320)};
 k.addEventListener('pointerdown',go);['pointerup','pointerleave','pointercancel'].forEach(ev=>k.addEventListener(ev,stop))})();

/* ====== nav ====== */
$('#nav').onclick=e=>{const b=e.target.closest('button');if(!b)return;const btns=$$('#nav button'),i=btns.indexOf(b);
 btns.forEach(x=>x.classList.remove('on'));b.classList.add('on');$('#pill').style.transform=`translateX(${i*100}%)`;
 curTab=b.dataset.t;$$('.tab').forEach(t=>t.classList.remove('on'));const t=$('#t-'+curTab);t.classList.add('on');
 $$('.card',t).forEach((c,j)=>{c.style.animation='none';void c.offsetWidth;c.style.animation='';c.style.setProperty('--i',j)});
 scrollTo({top:0,behavior:'smooth'});if(curTab==='home')chartP=0;
 ({pos:renderPos,str:renderStr,cal:buildCal,mkt:renderMkt,risk:renderRisk})[curTab]?.();render();paintAll()};

/* ====== boot ====== */
pull();pullCal();paintAll();setInterval(paintAll,450);
</script>
</body>
</html>
"""


def make_server(host, port, state_provider, control_handler=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        # --- gerbang kunci akses ---
        def _key_ok(self, cand) -> bool:
            if not cand:
                return False
            return hmac.compare_digest(cand, _access_key())

        def _authed(self) -> bool:
            raw = self.headers.get("Cookie", "")
            if not raw:
                return False
            try:
                jar = SimpleCookie(raw)
            except Exception:
                return False
            morsel = jar.get(COOKIE_NAME)
            return self._key_ok(morsel.value if morsel else None)

        def _send_cookie_redirect(self, location: str):
            self.send_response(302)
            self.send_header(
                "Set-Cookie",
                f"{COOKIE_NAME}={_access_key()}; Path=/; "
                f"Max-Age={COOKIE_MAX_AGE}; HttpOnly; SameSite=Lax")
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _deny(self, path: str):
            if path.startswith("/api/"):
                self._send(401, json.dumps(
                    {"ok": False,
                     "error": "perlu kunci akses dashboard"}).encode(),
                    "application/json")
            else:
                self._send(401, _login_page(), "text/html; charset=utf-8")

        def do_GET(self):
            parts = urlsplit(self.path)
            p = parts.path
            qs = parse_qs(parts.query)
            # Bootstrap dari APK/tautan pribadi: /?k=<token> -> cookie.
            if p == "/" and "k" in qs:
                if self._key_ok(qs["k"][0]):
                    self._send_cookie_redirect("/")
                else:
                    self._send(401, _login_page(True),
                               "text/html; charset=utf-8")
                return
            if p == "/login":
                if self._authed():
                    self.send_response(302)
                    self.send_header("Location", "/")
                    self.end_headers()
                else:
                    self._send(401, _login_page(), "text/html; charset=utf-8")
                return
            if not self._authed():
                self._deny(p)
                return
            if p == "/api/state":
                payload = state_provider()
                try:
                    payload = dict(payload)
                    payload["news"] = _news_payload()
                except Exception:
                    pass  # panel berita tak boleh mengganggu state trading
                try:
                    # Event makro: TAMPILAN saja (tanpa filter trading —
                    # keputusan user 26 Nov 2026).
                    payload["events"] = _macro.upcoming()
                except Exception:
                    payload["events"] = []
                self._send(200, json.dumps(payload).encode(),
                           "application/json")
            elif p == "/api/calendar":
                self._send(200, json.dumps(_calendar_payload()).encode(),
                           "application/json")
            elif p == "/":
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            parts = urlsplit(self.path)
            if parts.path == "/login":
                try:
                    n = int(self.headers.get("Content-Length", 0))
                except ValueError:
                    n = 0
                raw = self.rfile.read(n).decode("utf-8", "replace") if n > 0 else ""
                form = parse_qs(raw)
                if self._key_ok(form.get("k", [None])[0]):
                    self._send_cookie_redirect("/")
                else:
                    self._send(401, _login_page(True),
                               "text/html; charset=utf-8")
                return
            if parts.path.startswith("/api/control/"):
                # Kontrol operator: gerbang kunci yang sama dengan baca.
                if not self._authed():
                    self._send(401, json.dumps(
                        {"ok": False,
                         "error": "perlu kunci akses dashboard"}).encode(),
                        "application/json")
                    return
                if control_handler is None:
                    self._send(404, json.dumps(
                        {"ok": False,
                         "error": "kontrol tidak tersedia"}).encode(),
                        "application/json")
                    return
                action = parts.path[len("/api/control/"):]
                try:
                    n = int(self.headers.get("Content-Length", 0))
                except ValueError:
                    n = 0
                raw = self.rfile.read(n) if n > 0 else b""
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                    if not isinstance(data, dict):
                        data = {}
                except (ValueError, UnicodeDecodeError):
                    data = {}
                try:
                    result = control_handler(action, data)
                except Exception as e:
                    result = {"ok": False, "error": str(e)}
                self._send(200, json.dumps(result).encode(),
                           "application/json")
                return
            self.send_response(404)
            self.end_headers()

    return ThreadingHTTPServer((host, port), Handler)


def serve_in_thread(host, port, state_provider, control_handler=None):
    server = make_server(host, port, state_provider, control_handler)
    t = threading.Thread(target=server.serve_forever, daemon=True,
                         name="dashboard")
    t.start()
    return server
