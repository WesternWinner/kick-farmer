"""Local dashboard (http://127.0.0.1:8787). Bound to loopback only; POSTs must come from the
dashboard's own origin so other websites can't drive it."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

from aiohttp import web

from . import updates
from .api import AuthError, KickError
from .login import browser_login

STATIC = Path(__file__).parent / "static"


def make_app(engine) -> web.Application:
    inv_cache = {"ts": 0.0, "data": None}
    login_task = {"t": None}

    @web.middleware
    async def guard(request, handler):
        if request.method == "POST":
            origin = request.headers.get("Origin", "")
            host = request.headers.get("Host", "")
            if not host.startswith(("127.0.0.1", "localhost")) or (
                    origin and origin not in (f"http://{host}",)):
                return web.json_response({"error": "forbidden"}, status=403)
        resp = await handler(request)
        if request.path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    async def index(_):
        # never cached: the dashboard window would otherwise keep showing an older version
        return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    async def state(_):
        if updates.stale():  # look for a new version in the background, at most every 12h
            asyncio.get_event_loop().run_in_executor(None, updates.check)
        snap = engine.snapshot()
        snap["version"] = updates.info(engine.settings.get("skip_version", ""))
        return web.json_response(snap)

    async def inventory(request):
        fresh = request.query.get("fresh") == "1"
        if fresh or time.time() - inv_cache["ts"] > 120 or inv_cache["data"] is None:
            if not engine.api.token:
                return web.json_response({"error": "not signed in"}, status=401)
            inv_cache["data"] = await engine.inventory()
            inv_cache["ts"] = time.time()
        return web.json_response(inv_cache["data"])

    async def history(request):
        d = request.query.get("days", "7")
        days = None if d == "all" else max(1, min(400, int(d) if d.isdigit() else 7))
        return web.json_response(engine.history(days))

    async def settings(request):
        engine.update_settings(await request.json())
        return web.json_response(engine.settings)

    async def action(request):
        body = await request.json()
        a = body.get("action")
        if a == "pause":
            engine.paused = True
            engine.event("Paused", kind="app")
        elif a == "resume":
            engine.paused = False
            engine.event("Resumed", kind="app")
        elif a == "switch":
            await engine.force_switch()
        elif a == "refresh":
            engine.last_refresh = engine.last_campaigns = engine.last_search = 0
            inv_cache["ts"] = 0
        elif a == "unblock":
            engine.blocked.pop(body.get("slug", ""), None)
        elif a == "logout":
            await engine.logout()
        elif a == "check_update":
            await asyncio.get_event_loop().run_in_executor(None, updates.check, True)
        else:
            return web.json_response({"error": "unknown action"}, status=400)
        engine.poke()
        return web.json_response({"ok": True})

    async def login_browser(_):
        t = login_task["t"]
        if t is None or t.done():
            login_task["t"] = asyncio.ensure_future(browser_login(engine))
        return web.json_response({"ok": True})

    async def login_token(request):
        token = ((await request.json()).get("token") or "").strip()
        if not token:
            return web.json_response({"error": "empty token"}, status=400)
        try:
            me = await engine.set_token(token)
        except (AuthError, KickError):
            return web.json_response({"error": "Kick rejected that token"}, status=400)
        engine.login_state = {"state": "done", "username": me.get("username")}
        return web.json_response({"ok": True, "username": me.get("username")})

    app = web.Application(middlewares=[guard])
    app.router.add_get("/", index)
    app.router.add_get("/api/state", state)
    app.router.add_get("/api/inventory", inventory)
    app.router.add_get("/api/history", history)
    app.router.add_post("/api/settings", settings)
    app.router.add_post("/api/action", action)
    app.router.add_post("/api/login/browser", login_browser)
    app.router.add_post("/api/login/token", login_token)
    return app
