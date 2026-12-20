"""Sign-in helper: opens a real Chrome/Brave/Edge window with its own profile, you log in to Kick
yourself, and the `session_token` cookie is read over the local DevTools port. Your password
never passes through this tool."""
from __future__ import annotations

import asyncio
import os
import shutil
import socket
import sys
from pathlib import Path
from typing import List, Optional
from urllib.parse import unquote

import aiohttp

from .engine import DuplicateAccount


CANDIDATES = {
    "darwin": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
               "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
               "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
               "/Applications/Chromium.app/Contents/MacOS/Chromium"],
    "win32": [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
              r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
              r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"],
}


def find_browser() -> Optional[str]:
    for p in CANDIDATES.get(sys.platform, []):
        if os.path.exists(p):
            return p
    for name in ("google-chrome", "chromium", "chromium-browser", "brave-browser", "microsoft-edge"):
        p = shutil.which(name)
        if p:
            return p
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _cookies(port: int) -> List[dict]:
    async with aiohttp.ClientSession() as s:
        async with s.get(f"http://127.0.0.1:{port}/json/version") as r:
            ws_url = (await r.json())["webSocketDebuggerUrl"]
        async with s.ws_connect(ws_url, max_msg_size=0) as ws:
            await ws.send_json({"id": 1, "method": "Storage.getCookies"})
            async for msg in ws:
                data = msg.json()
                if data.get("id") == 1:
                    return (data.get("result") or {}).get("cookies") or []
    return []


async def _close_browser(port: int) -> None:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"http://127.0.0.1:{port}/json/version") as r:
                ws_url = (await r.json())["webSocketDebuggerUrl"]
            async with s.ws_connect(ws_url) as ws:
                await ws.send_json({"id": 2, "method": "Browser.close"})
    except Exception:  # noqa: BLE001
        pass


async def browser_login(engine, timeout: float = 600) -> None:
    """Runs in the background; progress goes to engine.login_state for the dashboard."""
    exe = find_browser()
    if not exe:
        engine.login_state = {"state": "error", "error": "No Chrome, Brave or Edge found. "
                              "Paste your session token instead."}
        return
    port = _free_port()
    profile = Path(engine.store.root) / "browser-profile"  # one per account
    profile.mkdir(parents=True, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        exe, f"--user-data-dir={profile}", f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
        "--window-size=1100,800", "https://kick.com/",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    engine.login_state = {"state": "waiting", "browser": Path(exe).name}
    try:
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        last_bad = None
        while loop.time() < deadline:
            await asyncio.sleep(2)
            if proc.returncode is not None:
                engine.login_state = {"state": "error", "error": "Browser closed before sign-in."}
                return
            try:
                cookies = await _cookies(port)
            except Exception:  # noqa: BLE001 - browser still starting
                continue
            tok = next((unquote(c["value"]) for c in cookies if c.get("name") == "session_token"
                        and c.get("domain", "").lstrip(".").endswith("kick.com") and c.get("value")),
                       None)
            if not tok or tok == last_bad:
                continue
            try:
                me = await engine.set_token(tok)
            except DuplicateAccount as e:
                engine.login_state = {"state": "error", "error": f"{e} is already added in "
                                      "Kick Farmer. Sign in with a different Kick account."}
                await _close_browser(port)
                return
            except Exception:  # noqa: BLE001 - logged-out cookie; keep waiting
                last_bad = tok
                continue
            engine.login_state = {"state": "done", "username": me.get("username")}
            await _close_browser(port)
            return
        engine.login_state = {"state": "error", "error": "Timed out waiting for sign-in."}
    finally:
        if proc.returncode is None:
            await asyncio.sleep(1)
            if proc.returncode is None:
                proc.terminate()
