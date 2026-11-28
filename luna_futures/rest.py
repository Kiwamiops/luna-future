"""REST publik Binance USD-M (tanpa kunci) — dibungkus asyncio.to_thread."""
import asyncio
import json
import urllib.request

from . import config

_UA = {"User-Agent": "luna-futures/0.1 (paper)"}


def _get_sync(path: str, params: dict = None):
    url = config.BINANCE_REST + path
    if params:
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        url += "?" + qs
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


async def get_json(path: str, params: dict = None):
    return await asyncio.to_thread(_get_sync, path, params)


async def exchange_info():
    return await get_json("/fapi/v1/exchangeInfo")


async def ticker_24h_all():
    return await get_json("/fapi/v1/ticker/24hr")


async def klines(symbol: str, interval: str, limit: int = 200):
    return await get_json("/fapi/v1/klines",
                          {"symbol": symbol, "interval": interval,
                           "limit": limit})


async def open_interest(symbol: str):
    return await get_json("/fapi/v1/openInterest", {"symbol": symbol})
