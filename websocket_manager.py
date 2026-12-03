"""WebSocket connection manager for real-time broadcasting."""

import asyncio
import json
from typing import Set

from fastapi import WebSocket

DEFAULT_SEND_TIMEOUT_SECONDS = 0.25


class ConnectionManager:
    """Manages WebSocket connections and broadcasts events to all clients."""

    def __init__(self, *, send_timeout: float = DEFAULT_SEND_TIMEOUT_SECONDS) -> None:
        self._connections: Set[WebSocket] = set()
        self._lock = asyncio.Lock()
        self._send_timeout = max(float(send_timeout), 0.05)

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._connections.add(websocket)

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._connections.discard(websocket)
        try:
            await asyncio.wait_for(websocket.close(), timeout=0.2)
        except Exception:
            pass

    async def _send_one(self, websocket: WebSocket, message: str) -> WebSocket | None:
        try:
            await asyncio.wait_for(websocket.send_text(message), timeout=self._send_timeout)
            return None
        except Exception:
            return websocket

    async def broadcast(self, event: str, data: dict) -> None:
        """Broadcast an event concurrently without letting a slow client block others."""
        message = json.dumps({"event": event, "data": data})
        async with self._lock:
            targets = list(self._connections)
        if not targets:
            return

        results = await asyncio.gather(
            *(self._send_one(ws, message) for ws in targets),
            return_exceptions=False,
        )
        dead = [ws for ws in results if ws is not None]
        if dead:
            async with self._lock:
                for ws in dead:
                    self._connections.discard(ws)
            for ws in dead:
                try:
                    await asyncio.wait_for(ws.close(), timeout=0.1)
                except Exception:
                    pass
