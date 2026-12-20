"""python -m kickfarm [run|login]"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import webbrowser
from logging.handlers import RotatingFileHandler

from aiohttp import web

from . import store
from .accounts import Farm
from .login import browser_login
from .web import make_app


def setup_logging(verbose: bool) -> None:
    store.DATA.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fh = RotatingFileHandler(store.DATA / "kickfarm.log", maxBytes=2_000_000, backupCount=2)
    sh = logging.StreamHandler()
    for h in (fh, sh):
        h.setFormatter(fmt)
        root.addHandler(h)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


async def main(args) -> None:
    farm = Farm()
    engine = farm.primary
    port = args.port or engine.settings.get("port", 8787)
    runner = web.AppRunner(make_app(farm), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    url = f"http://127.0.0.1:{port}/"
    logging.getLogger("kickfarm").info("Dashboard: %s", url)
    if args.open:
        webbrowser.open(url)
    if args.cmd == "login" or (not engine.api.token and not args.no_login):
        asyncio.ensure_future(browser_login(engine))
    stop = asyncio.Event()
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass
    task = asyncio.ensure_future(farm.run())
    await stop.wait()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await runner.cleanup()


def cli() -> None:
    p = argparse.ArgumentParser(prog="kickfarm", description="Kick drops + rewards farmer")
    p.add_argument("cmd", nargs="?", default="run", choices=["run", "login"])
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--open", action="store_true", help="open the dashboard in your browser")
    p.add_argument("--no-login", action="store_true",
                   help="don't open the sign-in browser automatically when signed out")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    setup_logging(args.verbose)
    asyncio.get_event_loop().run_until_complete(main(args))


if __name__ == "__main__":
    cli()
