# -*- coding: utf-8 -*-
"""Kalender event makro berdampak tinggi — KHUSUS TAMPILAN dashboard.

Keputusan user 26 Nov 2026: filter berita untuk futures DIBATALKAN
("filter nya ga usah"). Modul ini TIDAK terhubung ke engine trading
dengan cara apa pun: tidak ada logika pemblokiran entry di sini dan
engine tidak pernah membaca modul ini. Fungsinya hanya menyediakan
daftar event berikutnya (FOMC/CPI/NFP) + hitung mundur untuk kartu
"Event Mendatang" di dashboard.

Tanggal DISALIN dari kalender yang sama yang dipakai bot XAU
(luna_bot/news_calendar.py, diambil 24 Nov 2026 dari sumber resmi
federalreserve.gov & bls.gov): rilis dalam America/New_York (ET) —
FOMC 14:00 ET, CPI 08:30 ET, NFP 08:30 ET. Kalender mencakup sisa
2026 + seluruh 2027; tinjau ulang berkala (jadwal 2027 tentatif).
"""
from __future__ import annotations

import time
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# (nama, label tampil, tanggal rilis ET, jam rilis ET) — salinan dari
# kalender bot XAU; ketiga event berdampak tinggi (imp 3).
_EVENTS_RAW = [
    # ---- FOMC — pernyataan 14:00 ET (hari kedua rapat) ----
    ("FOMC", "FOMC · Keputusan Suku Bunga Fed", "2026-12-09", dtime(14, 0)),
    ("FOMC", "FOMC · Keputusan Suku Bunga Fed", "2027-01-27", dtime(14, 0)),
    ("FOMC", "FOMC · Keputusan Suku Bunga Fed", "2027-03-17", dtime(14, 0)),
    ("FOMC", "FOMC · Keputusan Suku Bunga Fed", "2027-04-28", dtime(14, 0)),
    ("FOMC", "FOMC · Keputusan Suku Bunga Fed", "2027-06-09", dtime(14, 0)),
    ("FOMC", "FOMC · Keputusan Suku Bunga Fed", "2027-07-28", dtime(14, 0)),
    ("FOMC", "FOMC · Keputusan Suku Bunga Fed", "2027-09-15", dtime(14, 0)),
    ("FOMC", "FOMC · Keputusan Suku Bunga Fed", "2027-10-27", dtime(14, 0)),
    ("FOMC", "FOMC · Keputusan Suku Bunga Fed", "2027-11-17", dtime(14, 0)),
    # ---- NFP / Employment Situation — 08:30 ET ----
    ("NFP", "NFP · Data Pekerjaan AS", "2026-12-04", dtime(8, 30)),
    ("NFP", "NFP · Data Pekerjaan AS", "2027-01-08", dtime(8, 30)),
    ("NFP", "NFP · Data Pekerjaan AS", "2027-02-05", dtime(8, 30)),
    ("NFP", "NFP · Data Pekerjaan AS", "2027-03-05", dtime(8, 30)),
    ("NFP", "NFP · Data Pekerjaan AS", "2027-04-02", dtime(8, 30)),
    ("NFP", "NFP · Data Pekerjaan AS", "2027-05-07", dtime(8, 30)),
    ("NFP", "NFP · Data Pekerjaan AS", "2027-06-04", dtime(8, 30)),
    ("NFP", "NFP · Data Pekerjaan AS", "2027-07-02", dtime(8, 30)),
    ("NFP", "NFP · Data Pekerjaan AS", "2027-08-06", dtime(8, 30)),
    ("NFP", "NFP · Data Pekerjaan AS", "2027-09-03", dtime(8, 30)),
    ("NFP", "NFP · Data Pekerjaan AS", "2027-10-08", dtime(8, 30)),
    ("NFP", "NFP · Data Pekerjaan AS", "2027-11-05", dtime(8, 30)),
    ("NFP", "NFP · Data Pekerjaan AS", "2027-12-03", dtime(8, 30)),
    # ---- CPI — 08:30 ET ----
    ("CPI", "CPI · Inflasi AS", "2026-12-10", dtime(8, 30)),
    ("CPI", "CPI · Inflasi AS", "2027-01-13", dtime(8, 30)),
    ("CPI", "CPI · Inflasi AS", "2027-02-11", dtime(8, 30)),
    ("CPI", "CPI · Inflasi AS", "2027-03-10", dtime(8, 30)),
    ("CPI", "CPI · Inflasi AS", "2027-04-13", dtime(8, 30)),
    ("CPI", "CPI · Inflasi AS", "2027-05-12", dtime(8, 30)),
    ("CPI", "CPI · Inflasi AS", "2027-06-10", dtime(8, 30)),
    ("CPI", "CPI · Inflasi AS", "2027-07-14", dtime(8, 30)),
    ("CPI", "CPI · Inflasi AS", "2027-08-11", dtime(8, 30)),
    ("CPI", "CPI · Inflasi AS", "2027-09-14", dtime(8, 30)),
    ("CPI", "CPI · Inflasi AS", "2027-10-14", dtime(8, 30)),
    ("CPI", "CPI · Inflasi AS", "2027-11-10", dtime(8, 30)),
    ("CPI", "CPI · Inflasi AS", "2027-12-10", dtime(8, 30)),
]


def _build() -> list[dict]:
    out = []
    for name, label, dstr, jam in _EVENTS_RAW:
        d = datetime.strptime(dstr, "%Y-%m-%d").date()
        rel = datetime.combine(d, jam, tzinfo=ET)
        out.append({"name": name, "label": label,
                    "ts": rel.timestamp(), "imp": 3})
    out.sort(key=lambda e: e["ts"])
    return out


EVENTS = _build()


def upcoming(now: float | None = None, limit: int = 4,
             grace_sec: int = 3600) -> list[dict]:
    """Event berikutnya untuk tampilan: yang rilisnya belum lewat lebih
    dari `grace_sec` (agar status "SEDANG RILIS" sempat tampil),
    urut waktu, maks `limit`."""
    now = time.time() if now is None else now
    out = [dict(e) for e in EVENTS if e["ts"] >= now - grace_sec]
    return out[:limit]
