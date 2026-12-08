# Minimal RFC 6455 client used for the Cloudflare TCP WebSocket tunnel.

import asyncio
import base64
import hashlib
import os
import struct
from .runtime import VERSION


GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

def _mask(data: bytes, key: bytes) -> bytes:
    if not data:
        return b""
    stream = (key * (len(data) // 4 + 1))[:len(data)]
    return (int.from_bytes(data, "big") ^ int.from_bytes(stream, "big")).to_bytes(len(data), "big")

class WebSocket:
    def __init__(self, reader, writer):
        self.r, self.w, self.closed = reader, writer, False
        
    @classmethod
    async def connect(cls, host, port, path, ssl_ctx, connect_host=None, timeout=12):
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(connect_host or host, port, ssl=ssl_ctx,
                                    server_hostname=host if ssl_ctx else None), timeout)
        try:
            if len(path) > 8192 or "\r" in path or "\n" in path:
                raise ValueError("invalid WebSocket request path")
            if any(character in host for character in "\r\n"):
                raise ValueError("invalid WebSocket host")
            key = base64.b64encode(os.urandom(16)).decode()
            authority = host if port == 443 else "%s:%d" % (host, port)
            request = ("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                       "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n"
                       "User-Agent: youtube-ws-proxy/%s\r\n\r\n") % (path, authority, key, VERSION)
            writer.write(request.encode())
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
            lines = head.decode("latin1").split("\r\n")
            parts = lines[0].split(" ", 2)
            if len(parts) < 2 or parts[1] != "101":
                raise ConnectionError("WS handshake: " + lines[0])
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    name, value = line.split(":", 1)
                    headers[name.strip().lower()] = value.strip()
            tokens = {item.strip().lower() for item in headers.get("connection", "").split(",")}
            upgrades = {item.strip().lower() for item in headers.get("upgrade", "").split(",")}
            expected = base64.b64encode(hashlib.sha1(key.encode() + GUID).digest()).decode()
            if "upgrade" not in tokens or "websocket" not in upgrades:
                raise ConnectionError("WS handshake: invalid Upgrade headers")
            if headers.get("sec-websocket-accept") != expected:
                raise ConnectionError("WS handshake: bad Sec-WebSocket-Accept")
        except BaseException:
            writer.close()
            wait_closed = getattr(writer, "wait_closed", None)
            if wait_closed is not None:
                try:
                    await wait_closed()
                except (ConnectionError, OSError):
                    pass
            raise
        return cls(reader, writer)

    def _frame(self, opcode, payload):
        size = len(payload)
        header = bytearray([0x80 | opcode])
        if size < 126:
            header.append(0x80 | size)
        elif size < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", size)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", size)
        key = os.urandom(4)
        header += key
        return bytes(header) + _mask(payload, key)

    async def send(self, data: bytes):
        self.w.write(self._frame(0x2, data))
        await self.w.drain()

    async def recv(self):
        try:
            while True:
                first, second = await self.r.readexactly(2)
                opcode, size = first & 0x0f, second & 0x7f
                if size == 126:
                    size = struct.unpack(">H", await self.r.readexactly(2))[0]
                elif size == 127:
                    size = struct.unpack(">Q", await self.r.readexactly(8))[0]
                mask_key = await self.r.readexactly(4) if second & 0x80 else None
                payload = await self.r.readexactly(size) if size else b""
                if mask_key:
                    payload = _mask(payload, mask_key)
                if opcode in (0x0, 0x1, 0x2):
                    return payload
                if opcode == 0x8:
                    return None
                if opcode == 0x9:
                    self.w.write(self._frame(0xA, payload[:125]))
                    await self.w.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            return None

    async def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.w.write(self._frame(0x8, struct.pack(">H", 1000)))
            await asyncio.wait_for(self.w.drain(), 2)
        except (ConnectionError, OSError, asyncio.TimeoutError):
            pass
        self.w.close()
        wait_closed = getattr(self.w, "wait_closed", None)
        if wait_closed is not None:
            try:
                await asyncio.wait_for(wait_closed(), 2)
            except (ConnectionError, OSError, asyncio.TimeoutError):
                pass
