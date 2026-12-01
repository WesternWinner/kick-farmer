"""Viewer presence over Kick's websocket: what the web player sends while a stream plays.

No video is downloaded. The server credits watch time (XP, daily-reward minutes, drop minutes)
from `tracking.user.watch.livestream` events sent on a presence socket, kept alive with
channel handshakes and pings.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Optional

from curl_cffi.requests import AsyncSession

from .api import KickAPI, AuthError

log = logging.getLogger(__name__)
WS_URL = "wss://websockets.kick.com/viewer/v1/connect"
HANDSHAKE_EVERY = 15
PING_EVERY = 30
SILENCE_TIMEOUT = 90
BACKOFF_MAX = 300


class Watcher:
    def __init__(self, api: KickAPI, slug: str, channel_id: int, livestream_id: int,
                 interval: int = 120):
        self.api, self.slug = api, slug
        self.channel_id, self.livestream_id = int(channel_id), int(livestream_id)
        self.interval = max(30, int(interval))
        self.connected = False
        self.events_sent = 0
        self.last_event: Optional[float] = None
        self.reconnects = 0
        self.auth_failed = False
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        self._task = asyncio.ensure_future(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self.connected = False

    def status(self) -> dict:
        return {"connected": self.connected, "events_sent": self.events_sent,
                "last_event": self.last_event, "reconnects": self.reconnects}

    def _frame(self, kind: str) -> str:
        if kind == "handshake":
            return json.dumps({"type": "channel_handshake",
                               "data": {"message": {"channelId": self.channel_id}}})
        if kind == "watch":
            # IDs must stay JSON numbers: string ids are silently not credited.
            return json.dumps({"type": "user_event", "data": {"message": {
                "name": "tracking.user.watch.livestream",
                "channel_id": self.channel_id, "livestream_id": self.livestream_id}}})
        if kind == "disconnect":
            return json.dumps({"type": "channel_disconnect",
                               "data": {"message": {"channelId": self.channel_id}}})
        return json.dumps({"type": "ping"})

    async def _run(self) -> None:
        backoff = 5
        while True:
            started = time.monotonic()
            try:
                token = await self.api.viewer_token()
                async with AsyncSession(impersonate="chrome") as s:
                    ws = await s.ws_connect(WS_URL, params={"token": token},
                                            headers={"Origin": "https://kick.com"})
                    try:
                        self.connected = True
                        await self._session(ws)
                    finally:
                        self.connected = False
                        try:
                            await ws.send_str(self._frame("disconnect"))
                            await ws.close()
                        except Exception:  # noqa: BLE001
                            pass
            except asyncio.CancelledError:
                raise
            except AuthError:
                self.auth_failed = True
                log.warning("viewer token refused: session expired")
                return
            except Exception as e:  # noqa: BLE001 - network/protocol: reconnect with backoff
                log.info("presence socket for %s dropped (%s)", self.slug, type(e).__name__)
            self.reconnects += 1
            if time.monotonic() - started > 300:
                backoff = 5
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)

    async def _session(self, ws) -> None:
        async def sender():
            await ws.send_str(self._frame("handshake"))
            await ws.send_str(self._frame("watch"))
            self.events_sent += 1
            self.last_event = time.time()
            last_watch = last_hs = last_ping = time.monotonic()
            while True:
                await asyncio.sleep(5)
                now = time.monotonic()
                if now - last_hs >= HANDSHAKE_EVERY:
                    await ws.send_str(self._frame("handshake"))
                    last_hs = now
                if now - last_ping >= PING_EVERY:
                    await ws.send_str(self._frame("ping"))
                    last_ping = now
                if now - last_watch >= self.interval:
                    await ws.send_str(self._frame("watch"))
                    self.events_sent += 1
                    self.last_event = time.time()
                    last_watch = now

        async def receiver():
            # Kick answers every ping with a pong; long silence means a dead socket.
            while True:
                await asyncio.wait_for(ws.recv(), SILENCE_TIMEOUT)

        tasks = [asyncio.ensure_future(sender()), asyncio.ensure_future(receiver())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                t.result()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
