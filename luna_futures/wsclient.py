"""Klien WebSocket minimal (RFC 6455) berbasis asyncio murni stdlib.

Cukup untuk kebutuhan Fase 1: koneksi wss, frame teks (termasuk pesan
terfragmentasi), ping/pong otomatis, kirim teks ter-mask (wajib untuk
klien), dan SUBSCRIBE dinamis ala Binance. Bukan klien serbaguna.
"""
import asyncio
import base64
import hashlib
import os
import ssl
import struct
from urllib.parse import urlparse

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def encode_text_frame(text: str, mask_key: bytes = None) -> bytes:
    """Encode satu frame teks klien (FIN=1, ter-mask). Dipakai juga di test."""
    payload = text.encode("utf-8")
    if mask_key is None:
        mask_key = os.urandom(4)
    header = bytearray([0x81])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n <= 0xFFFF:
        header.append(0x80 | 126)
        header += struct.pack(">H", n)
    else:
        header.append(0x80 | 127)
        header += struct.pack(">Q", n)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return bytes(header) + mask_key + masked


class WSConnectionError(Exception):
    pass


class WSClient:
    """Satu koneksi websocket. `on_message(str)` dipanggil per pesan utuh."""

    def __init__(self, url: str, on_message, on_disconnect=None):
        self.url = url
        self.on_message = on_message
        self.on_disconnect = on_disconnect
        self._reader = None
        self._writer = None
        self._send_lock = asyncio.Lock()
        self.connected = False

    async def connect(self):
        u = urlparse(self.url)
        if u.scheme != "wss":
            raise WSConnectionError(f"hanya wss yang didukung: {self.url}")
        host = u.hostname
        port = u.port or 443
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        ctx = ssl.create_default_context()
        self._reader, self._writer = await asyncio.open_connection(
            host, port, ssl=ctx, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._writer.write(req.encode())
        await self._writer.drain()
        raw = await self._reader.readuntil(b"\r\n\r\n")
        status_line = raw.split(b"\r\n", 1)[0].decode("latin1")
        if "101" not in status_line:
            raise WSConnectionError(f"handshake gagal: {status_line}")
        expect = base64.b64encode(
            hashlib.sha1((key + _GUID).encode()).digest()).decode()
        if expect.encode() not in raw:
            raise WSConnectionError("Sec-WebSocket-Accept tidak cocok")
        self.connected = True

    async def send_text(self, text: str):
        async with self._send_lock:
            self._writer.write(encode_text_frame(text))
            await self._writer.drain()

    async def _send_frame(self, opcode: int, payload: bytes):
        mask = os.urandom(4)
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n <= 0xFFFF:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        async with self._send_lock:
            self._writer.write(bytes(header) + mask + masked)
            await self._writer.drain()

    async def _read_frame(self):
        head = await self._reader.readexactly(2)
        fin = bool(head[0] & 0x80)
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", await self._reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", await self._reader.readexactly(8))[0]
        mask = await self._reader.readexactly(4) if masked else None
        payload = await self._reader.readexactly(length) if length else b""
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    async def run(self):
        """Loop baca sampai koneksi putus. Melempar exception saat putus."""
        buf = bytearray()
        try:
            while True:
                fin, opcode, payload = await self._read_frame()
                if opcode == 0x8:  # close
                    raise WSConnectionError("server menutup koneksi")
                if opcode == 0x9:  # ping -> pong
                    await self._send_frame(0xA, payload)
                    continue
                if opcode == 0xA:  # pong
                    continue
                if opcode in (0x1, 0x2, 0x0):  # text/binary/continuation
                    buf += payload
                    if fin:
                        msg = bytes(buf)
                        buf.clear()
                        if opcode != 0x2 or True:
                            try:
                                self.on_message(msg.decode("utf-8", "replace"))
                            except Exception:
                                pass
                # opcode lain diabaikan
        finally:
            self.connected = False
            if self.on_disconnect:
                try:
                    self.on_disconnect()
                except Exception:
                    pass

    async def close(self):
        try:
            if self._writer:
                self._writer.close()
        except Exception:
            pass
        self.connected = False
