"""Tiny HTTP endpoint: GET /health (JSON, 200/503) and GET /metrics (Prometheus text)."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Callable

log = logging.getLogger(__name__)


class HealthServer:
    def __init__(self, host: str, port: int, health: Callable[[], tuple[bool, dict]], metrics: Callable[[], str]):
        self.host = host
        self.port = port
        self._health = health
        self._metrics = metrics
        self._server: asyncio.base_events.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        log.info("health server listening", extra={"host": self.host, "port": self.port})

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5)
            while (await asyncio.wait_for(reader.readline(), timeout=5)) not in (b"\r\n", b"\n", b""):
                pass
            parts = request_line.decode("latin-1").split()
            path = parts[1] if len(parts) >= 2 else "/"
            if path.startswith("/health"):
                ok, details = self._health()
                status = "200 OK" if ok else "503 Service Unavailable"
                body = json.dumps(details, ensure_ascii=False, default=str).encode()
                ctype = "application/json"
            elif path.startswith("/metrics"):
                status, body, ctype = "200 OK", self._metrics().encode(), "text/plain; version=0.0.4"
            else:
                status, body, ctype = "404 Not Found", b"not found", "text/plain"
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n".encode() + body
            )
            await writer.drain()
        except (asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()
