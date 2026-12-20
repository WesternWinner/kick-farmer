"""Several Kick accounts farming at once, one Engine each.

The first account ("main") keeps using the data folder itself, so nothing moves for anyone
upgrading. Each added account gets data/accounts/<id>/ with its own settings, sign-in,
sign-in browser, logs, XP history and collection. The list lives in data/accounts.json.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
from typing import Any, Dict, List, Optional

from . import store
from .engine import Engine

log = logging.getLogger("kickfarm.accounts")
MAIN = "main"


class Farm:
    def __init__(self) -> None:
        self.root = store.DATA
        self.ids: List[str] = self._load()
        self.engines: Dict[str, Engine] = {}
        self.tasks: Dict[str, asyncio.Task] = {}
        for i in self.ids:
            self._make(i)

    # ---------- the list of accounts ----------
    def _load(self) -> List[str]:
        saved = store.read_json("accounts.json", [])
        ids = [a["id"] for a in saved if isinstance(a, dict) and isinstance(a.get("id"), str)
               and a["id"].isalnum() and a["id"] != MAIN]
        return [MAIN] + list(dict.fromkeys(ids))

    def _save(self) -> None:
        store.write_json("accounts.json", [{"id": i} for i in self.ids if i != MAIN])

    def dir_of(self, account_id: str):
        return self.root if account_id == MAIN else self.root / "accounts" / account_id

    def _make(self, account_id: str) -> Engine:
        e = Engine(store.Store(self.dir_of(account_id)), account_id)
        e.others = lambda me=e: {o.user.get("id") for o in self.engines.values()
                                 if o is not me and o.user and o.user.get("id") is not None}
        self.engines[account_id] = e
        return e

    @property
    def primary(self) -> Engine:
        return self.engines[MAIN]

    def get(self, account_id: Optional[str]) -> Engine:
        return self.engines.get(account_id or MAIN) or self.primary

    def all(self) -> List[Engine]:
        return [self.engines[i] for i in self.ids if i in self.engines]

    # ---------- running ----------
    def start(self, account_id: str) -> None:
        e = self.engines[account_id]
        t = self.tasks.get(account_id)
        if t is None or t.done():
            self.tasks[account_id] = asyncio.ensure_future(e.run())

    def start_all(self) -> None:
        for i in self.ids:
            self.start(i)

    async def run(self) -> None:
        """Run every account until cancelled (the primary's failure ends the app, as before)."""
        self.start_all()
        try:
            while True:
                t = self.tasks.get(MAIN)
                if t is not None and t.done():
                    t.result()  # re-raise why it stopped
                    return
                await asyncio.sleep(1)
        finally:
            await self.stop_all()

    async def _stop(self, account_id: str) -> None:
        e, t = self.engines.get(account_id), self.tasks.pop(account_id, None)
        if t is not None and not t.done():
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if e is not None:
            try:
                await e._stop_watch()
                await e.api.close()
            except Exception:  # noqa: BLE001
                log.exception("stopping %s", account_id)

    async def stop_all(self) -> None:
        for i in list(self.tasks):
            await self._stop(i)

    # ---------- adding and removing ----------
    def add(self) -> str:
        account_id = secrets.token_hex(4)
        self.ids.append(account_id)
        self._save()
        e = self._make(account_id)
        e.status = "login_required"
        self.start(account_id)
        return account_id

    async def remove(self, account_id: str) -> bool:
        """Stop an added account and delete its folder. The first account can't be removed."""
        if account_id == MAIN or account_id not in self.engines:
            return False
        await self._stop(account_id)
        self.engines.pop(account_id, None)
        self.ids = [i for i in self.ids if i != account_id]
        self._save()
        shutil.rmtree(self.dir_of(account_id), ignore_errors=True)
        return True

    # ---------- what the dashboard's folder tabs show ----------
    def summary(self) -> List[Dict[str, Any]]:
        out = []
        for e in self.all():
            u = e.user or {}
            status = "paused" if e.paused and e.user else e.status
            if not e.api.token:
                status = "login_required"
            out.append({"id": e.id, "username": u.get("username"),
                        "avatar": u.get("profile_pic") or u.get("profilepic"),
                        "status": status, "main": e.id == MAIN})
        return out
