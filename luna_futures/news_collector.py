"""Kolektor berita kripto — service TERPISAH `luna-futures-news`.

Terisolasi penuh dari engine trading: proses sendiri, tidak mengimpor
engine/execution/risk, dan engine TIDAK membaca hasil kolektor. Bila
kolektor mati atau feed mati, trading paper tidak terpengaruh sama
sekali (kegagalan feed hanya dicatat log, dicoba lagi siklus berikut).

Tugas: polling RSS gratis (CoinDesk, Cointelegraph, Decrypt, The Block)
tiap `config.NEWS_POLL_INTERVAL_SEC`, dedupe per id (sha1 judul+URL),
klasifikasi tiap headline (major via `config.NEWS_MAJOR_KEYWORDS`,
category & sentiment via daftar kata kunci config), lalu menulis ke
DATA_DIR:

- `news_headlines.jsonl` — arsip append-only SEMUA headline baru.
- `news_state.json` — state ringkas (ditulis atomik) untuk dashboard
  & Luna (laporan MAJOR). KONTRAK FINAL berkas ini (lihat README):
  {updated_ts, poll_interval_sec, feeds{name:{ok,last_ts,last_error,
  items,new}}, total_seen, latest[<=NEWS_LATEST_MAX],
  unread_major[<=NEWS_MAJOR_UNREAD_MAX]}; record headline:
  {id, ts, published, source, title, url, major(bool),
  category("KRIPTO"|"MAKRO"|"EXCHANGE"),
  sentiment("bullish"|"bearish"|"netral"), matched[]}
- `news_ack.json` — MASUKAN: {"acked_ids": ["<id>", ...]}. Kolektor
  mengonsumsi berkas ini di awal siklus: id yang cocok dibuang dari
  unread_major lalu berkas ack dihapus. Inilah cara menandai MAJOR
  sebagai sudah terbaca (race-free; jangan edit news_state.json
  langsung saat kolektor berjalan).

Jalankan: python3 -m luna_futures.news_collector
Murni Python 3.12 stdlib — tanpa pip, tanpa dependensi luar.
"""
import hashlib
import json
import logging
import os
import re
import signal
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from . import config

log = logging.getLogger("news_collector")

STATE_FILE = "news_state.json"
JSONL_FILE = "news_headlines.jsonl"
ACK_FILE = "news_ack.json"

_REDIRECT_CODES = (301, 302, 303, 307, 308)


# ---------------------------------------------------------------------------
# Util murni (diuji unit)
# ---------------------------------------------------------------------------
def headline_id(title, url):
    """Id dedupe: sha1 dari judul ternormalisasi + URL."""
    norm = re.sub(r"\s+", " ", (title or "").strip().lower())
    raw = norm + "|" + (url or "").strip()
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def is_major(title, keywords=None):
    """Kepentingan dari JUDUL saja -> (major: bool, matched).

    major=True bila judul memuat >= 1 frasa config.NEWS_MAJOR_KEYWORDS
    (tidak peka huruf besar/kecil). Sengaja hanya judul agar
    deterministik & mudah diuji; daftar kata kunci di config.
    """
    if keywords is None:
        keywords = config.NEWS_MAJOR_KEYWORDS
    # padding spasi: kata kunci ber-spasi ("sec ") tetap cocok di akhir judul
    low = " " + (title or "").lower() + " "
    matched = [kw for kw in keywords if kw.lower() in low]
    return bool(matched), matched


def classify_category(title, exchange_keywords=None, macro_keywords=None):
    """Kategori headline -> "EXCHANGE" | "MAKRO" | "KRIPTO".

    Urutan cek: nama bursa (EXCHANGE) lebih dulu, lalu kata kunci
    bank sentral/regulator/makro (MAKRO); selain itu KRIPTO.
    """
    if exchange_keywords is None:
        exchange_keywords = config.NEWS_EXCHANGE_KEYWORDS
    if macro_keywords is None:
        macro_keywords = config.NEWS_MACRO_KEYWORDS
    low = " " + (title or "").lower() + " "
    if any(kw.lower() in low for kw in exchange_keywords):
        return "EXCHANGE"
    if any(kw.lower() in low for kw in macro_keywords):
        return "MAKRO"
    return "KRIPTO"


def classify_sentiment(title, bullish_keywords=None, bearish_keywords=None):
    """Sentimen headline -> "bullish" | "bearish" | "netral".

    Heuristik transparan: hitung frasa bullish vs bearish yang muncul
    di judul (daftar di config); yang lebih banyak menang, seri netral.
    """
    if bullish_keywords is None:
        bullish_keywords = config.NEWS_BULLISH_KEYWORDS
    if bearish_keywords is None:
        bearish_keywords = config.NEWS_BEARISH_KEYWORDS
    low = " " + (title or "").lower() + " "
    bull = sum(1 for kw in bullish_keywords if kw.lower() in low)
    bear = sum(1 for kw in bearish_keywords if kw.lower() in low)
    if bull > bear:
        return "bullish"
    if bear > bull:
        return "bearish"
    return "netral"


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _child_text(elem, name):
    for child in elem:
        if _local(child.tag) == name:
            text = (child.text or "").strip()
            if text:
                return text
    return ""


def _parse_dt(text):
    """pubDate RSS (RFC822) / published Atom (ISO8601) -> epoch | None."""
    if not text:
        return None
    text = text.strip()
    try:
        dt = parsedate_to_datetime(text)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def parse_feed(xml_bytes):
    """Parse RSS 2.0 / Atom -> list {title, url, published} (urutan feed).

    Namespace-agnostik (nama lokal elemen). Item tanpa judul/URL dibuang.
    Melempar ET.ParseError bila XML rusak — pemanggil mencatat & lanjut.
    """
    root = ET.fromstring(xml_bytes)
    items = []
    if _local(root.tag) == "feed":  # Atom
        for entry in root:
            if _local(entry.tag) != "entry":
                continue
            title = _child_text(entry, "title")
            url = ""
            for child in entry:
                if _local(child.tag) == "link":
                    href = child.get("href") or ""
                    rel = child.get("rel") or "alternate"
                    if href and (rel == "alternate" or not url):
                        url = href
            published = _parse_dt(_child_text(entry, "published")
                                  or _child_text(entry, "updated"))
            if title and url:
                items.append({"title": title, "url": url,
                              "published": published})
    else:  # RSS 2.0 (root <rss> -> <channel> -> <item>)
        for elem in root.iter():
            if _local(elem.tag) != "item":
                continue
            title = _child_text(elem, "title")
            url = _child_text(elem, "link")
            published = _parse_dt(_child_text(elem, "pubDate")
                                  or _child_text(elem, "date"))
            if title and url:
                items.append({"title": title, "url": url,
                              "published": published})
    return items


# ---------------------------------------------------------------------------
# Ambil HTTP (stdlib; redirect diikuti manual termasuk 308)
# ---------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(url, timeout, user_agent):
    """GET url -> bytes. Redirect 3xx diikuti manual (maks 5)."""
    opener = urllib.request.build_opener(_NoRedirect())
    for _ in range(6):
        req = urllib.request.Request(url, headers={
            "User-Agent": user_agent,
            "Accept": "application/rss+xml, application/atom+xml, "
                      "application/xml, text/xml, */*",
        })
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") if e.headers else None
            if e.code in _REDIRECT_CODES and loc:
                url = urllib.parse.urljoin(url, loc)
                continue
            raise
    raise OSError("terlalu banyak redirect")


# ---------------------------------------------------------------------------
# Kolektor
# ---------------------------------------------------------------------------
class NewsCollector:
    def __init__(self, data_dir, feeds=None, keywords=None,
                 poll_interval=None, timeout=None):
        self.data_dir = data_dir
        self.feeds = list(feeds) if feeds is not None else list(
            config.NEWS_FEEDS)
        self.keywords = (list(keywords) if keywords is not None
                         else list(config.NEWS_MAJOR_KEYWORDS))
        self.poll_interval = (poll_interval if poll_interval is not None
                              else config.NEWS_POLL_INTERVAL_SEC)
        self.timeout = (timeout if timeout is not None
                        else config.NEWS_FETCH_TIMEOUT_SEC)
        self.user_agent = config.NEWS_USER_AGENT
        self.seen = set()
        self.latest = []
        self.unread_major = []
        self.feed_status = {}
        self.total_seen = 0
        os.makedirs(data_dir, exist_ok=True)
        self._load_existing()

    # -- path ------------------------------------------------------------
    def _path(self, name):
        return os.path.join(self.data_dir, name)

    def _normalize(self, rec):
        """Lengkapi record format lama (pra-kontrak final: field 'level')
        ke skema kontrak: major/category/sentiment selalu ada."""
        if "major" not in rec:
            rec["major"] = (rec.get("level") == "MAJOR")
        rec.pop("level", None)
        if "category" not in rec:
            rec["category"] = classify_category(rec.get("title", ""))
        if "sentiment" not in rec:
            rec["sentiment"] = classify_sentiment(rec.get("title", ""))
        rec.setdefault("matched", [])
        rec.setdefault("published", None)
        return rec

    # -- muat ulang state (restart tidak mengulang headline lama) --------
    def _load_existing(self):
        jsonl = self._path(JSONL_FILE)
        if os.path.exists(jsonl):
            try:
                with open(jsonl, encoding="utf-8") as fh:
                    lines = fh.read().splitlines()
            except OSError:
                lines = []
            records = []
            for line in lines[-config.NEWS_SEEN_REBUILD_MAX:]:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("id"):
                    self.seen.add(rec["id"])
                    records.append(self._normalize(rec))
            self.total_seen = len(self.seen)
            self.latest = list(reversed(records))[:config.NEWS_LATEST_MAX]
        state_path = self._path(STATE_FILE)
        if os.path.exists(state_path):
            try:
                with open(state_path, encoding="utf-8") as fh:
                    state = json.load(fh)
                unread = (state.get("unread_major")
                          or state.get("major_unread", []))
                self.unread_major = [
                    self._normalize(r) for r in unread
                    if r.get("id") in self.seen]
                self.feed_status = state.get("feeds", {}) or {}
            except (OSError, ValueError):
                pass

    # -- inti -------------------------------------------------------------
    def add_headline(self, item, source, now):
        """Tambah satu headline; kembalikan record bila BARU, else None."""
        hid = headline_id(item.get("title", ""), item.get("url", ""))
        if hid in self.seen:
            return None
        self.seen.add(hid)
        title = item.get("title", "")
        major, matched = is_major(title, self.keywords)
        rec = {"id": hid, "ts": int(now),
               "published": item.get("published"),
               "source": source, "title": title,
               "url": item.get("url", ""), "major": major,
               "category": classify_category(title),
               "sentiment": classify_sentiment(title),
               "matched": matched}
        self.latest.insert(0, rec)
        del self.latest[config.NEWS_LATEST_MAX:]
        if major:
            self.unread_major.insert(0, rec)
            del self.unread_major[config.NEWS_MAJOR_UNREAD_MAX:]
        self.total_seen += 1
        return rec

    def _apply_ack(self):
        """Konsumsi news_ack.json: buang id dari unread_major, hapus berkas."""
        path = self._path(ACK_FILE)
        if not os.path.exists(path):
            return 0
        try:
            with open(path, encoding="utf-8") as fh:
                ack = json.load(fh)
            ids = set(ack.get("acked_ids", []))
        except (OSError, ValueError):
            ids = set()
        before = len(self.unread_major)
        if ids:
            self.unread_major = [r for r in self.unread_major
                                 if r.get("id") not in ids]
        try:
            os.remove(path)
        except OSError:
            pass
        return before - len(self.unread_major)

    def _save_state(self, now):
        state = {"updated_ts": int(now),
                 "poll_interval_sec": self.poll_interval,
                 "feeds": self.feed_status,
                 "total_seen": self.total_seen,
                 "latest": self.latest,
                 "unread_major": self.unread_major}
        tmp = self._path(STATE_FILE + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
        os.replace(tmp, self._path(STATE_FILE))

    def poll_once(self, now=None):
        """Satu siklus polling semua feed. TIDAK pernah melempar keluar:
        feed mati = status ok:False di state + log, siklus tetap jalan."""
        now = time.time() if now is None else now
        acked = self._apply_ack()
        if acked:
            log.info("ack: %d MAJOR ditandai sudah terbaca", acked)
        new_records = []
        for feed in self.feeds:
            name = feed.get("name", "?")
            try:
                raw = fetch(feed["url"], self.timeout, self.user_agent)
                items = parse_feed(raw)
                fresh = 0
                for item in items:
                    rec = self.add_headline(item, name, now)
                    if rec is not None:
                        new_records.append(rec)
                        fresh += 1
                self.feed_status[name] = {
                    "ok": True, "last_ts": int(now), "last_error": None,
                    "items": len(items), "new": fresh}
                log.info("feed %s: %d item, %d baru", name, len(items),
                         fresh)
            except Exception as e:  # feed mati tidak boleh mematikan siklus
                prev = self.feed_status.get(name, {})
                self.feed_status[name] = {
                    "ok": False, "last_ts": prev.get("last_ts"),
                    "last_error": str(e)[:200],
                    "items": prev.get("items", 0), "new": 0}
                log.warning("feed %s gagal: %s", name, e)
        if new_records:
            with open(self._path(JSONL_FILE), "a", encoding="utf-8") as fh:
                for rec in new_records:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._save_state(now)
        return new_records

    def run(self, stop_flag):
        """Loop utama: polling segera, lalu tiap poll_interval detik."""
        log.info("kolektor berita mulai — %d feed, interval %ds, "
                 "data_dir %s", len(self.feeds), self.poll_interval,
                 self.data_dir)
        while not stop_flag.is_set():
            try:
                self.poll_once()
            except Exception as e:  # jaring pengaman terakhir
                log.exception("siklus polling gagal total: %s", e)
            stop_flag.wait(self.poll_interval)
        log.info("kolektor berita berhenti")


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config.assert_phase1_locks()  # invariant proyek: live tetap terkunci
    import threading
    stop_flag = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *a: stop_flag.set())
        except (ValueError, OSError):
            pass
    NewsCollector(config.DATA_DIR).run(stop_flag)


if __name__ == "__main__":
    main()
