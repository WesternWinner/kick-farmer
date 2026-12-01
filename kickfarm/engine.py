"""The farming loop: pick the best stream, keep it honest, claim everything, track XP."""
from __future__ import annotations

import asyncio
import collections
import logging
import shutil
import time
from typing import Any, Dict, List, Optional, Tuple

from . import store
from .api import AuthError, KickAPI, KickError
from .planner import (is_farmable, merge_campaigns, order_campaigns, rank_streams, stream_ok,
                      xp_stats)
from .watcher import Watcher

log = logging.getLogger("kickfarm")

CHECK_EVERY = 60          # verify the watched stream is still live / in the right category
REFRESH_EVERY = 300       # progress, level, daily reward, claims
CAMPAIGNS_EVERY = 900     # the campaign list itself
SEARCH_EVERY = 300        # look for a higher-priority campaign while farming a lower one
STALL_AFTER = 20 * 60     # no drop progress for this long on one stream -> try another
BLOCK_FOR = 2 * 3600      # how long a stalled stream is skipped
CAMPAIGN_COOLDOWN = 6 * 3600  # campaign that stalled on 2 streams in a row (e.g. unlinked)


def _find_label(v: Any) -> Optional[str]:
    """Best-effort name of whatever a claim returned (wheel prize, drop reward)."""
    if isinstance(v, dict):
        for k in ("display_label", "reward_name", "name", "label", "title"):
            if isinstance(v.get(k), str) and v[k]:
                return v[k]
        for x in v.values():
            r = _find_label(x)
            if r:
                return r
    elif isinstance(v, list):
        for x in v:
            r = _find_label(x)
            if r:
                return r
    return None


class Engine:
    def __init__(self) -> None:
        self.settings = store.load_settings()
        self.api = KickAPI(store.load_token() or None)
        self.user: Optional[Dict[str, Any]] = None
        self.status = "starting"
        self.paused = False
        self.target: Optional[Dict[str, Any]] = None
        self.watcher: Optional[Watcher] = None
        self.interval = 120
        self.raw_campaigns: List[Dict[str, Any]] = []
        self.progress: List[Dict[str, Any]] = []
        self.campaigns: List[Dict[str, Any]] = []
        self.challenges: List[Dict[str, Any]] = []
        self.streak: Any = None
        self.xp = store.load_xp()
        self.blocked: Dict[str, float] = {}
        self.cooldown: Dict[str, float] = {}   # campaign id -> skip until
        self.stalls: Dict[str, int] = {}       # campaign id -> streams in a row without progress
        self.claimed_keys = set(store.read_json("claims.json", []))
        self.events: collections.deque = collections.deque(maxlen=300)
        self.wins: collections.deque = collections.deque(store.read_json("wins.json", []), maxlen=200)
        self.unit_marks: Dict[str, Tuple[int, float]] = {}  # campaign -> (units, when they last rose)
        self.last_refresh = self.last_campaigns = self.last_search = 0.0
        self.last_compact = time.time()
        self.wake = asyncio.Event()
        self.login_state: Dict[str, Any] = {"state": "idle"}

    # ---------- logging / control ----------
    def event(self, msg: str, level: str = "info") -> None:
        self.events.append({"ts": time.time(), "level": level, "msg": msg})
        getattr(log, "warning" if level == "warn" else level, log.info)(msg)

    def poke(self) -> None:
        self.wake.set()

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.wake.wait(), seconds)
        except asyncio.TimeoutError:
            pass
        self.wake.clear()

    def update_settings(self, patch: Dict[str, Any]) -> None:
        for k, v in patch.items():
            if k in store.DEFAULT_SETTINGS:
                self.settings[k] = v
        store.save_settings(self.settings)
        self.campaigns = merge_campaigns(self.raw_campaigns, self.progress)
        self.last_search = 0  # re-plan right away (priority may have changed)
        self.poke()

    async def set_token(self, token: str) -> Dict[str, Any]:
        token = token.strip()
        api = KickAPI(token)
        try:
            me = await api.me()
        except Exception:
            await api.close()
            raise
        await self._stop_watch()
        await self.api.close()
        self.api, self.user = api, me
        store.save_token(token)
        self.event(f"Signed in as {me.get('username')}")
        self.last_refresh = self.last_campaigns = self.last_search = 0
        self.poke()
        return me

    async def logout(self) -> None:
        await self._stop_watch()
        store.clear_token()
        # forget the kick.com login in the sign-in browser too, so the next sign-in can be
        # a different account instead of silently reusing this one
        shutil.rmtree(store.DATA / "browser-profile", ignore_errors=True)
        name = (self.user or {}).get("username")
        self.api.token, self.user, self.status = None, None, "login_required"
        self.login_state = {"state": "idle"}
        self.event(f"Signed out{f' of {name}' if name else ''}")
        self.poke()

    async def force_switch(self) -> None:
        if self.target:
            self.blocked[self.target["slug"]] = time.time() + 1800
            self.event(f"Manual switch away from {self.target['slug']}")
        await self._stop_watch()
        self.last_search = 0
        self.poke()

    # ---------- main loop ----------
    async def run(self) -> None:
        self.interval = await self.api.watch_interval()
        while True:
            try:
                await self._tick()
            except AuthError:
                await self._stop_watch()
                self.status = "login_required"
                self.event("Kick session expired or missing - sign in from the dashboard", "warn")
                self.api.token = None
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - never die; log and retry next tick
                log.exception("tick failed")
                self.event(f"Error: {e}", "warn")
            await self._sleep(CHECK_EVERY)

    async def _tick(self) -> None:
        if not self.api.token:
            self.status = "login_required"
            if time.time() - self.last_campaigns >= CAMPAIGNS_EVERY:  # public list for the UI
                self.raw_campaigns = await self.api.campaigns()
                self.campaigns = merge_campaigns(self.raw_campaigns, [])
                self.last_campaigns = time.time()
            return
        if self.user is None:
            self.user = await self.api.me()
            self.event(f"Signed in as {self.user.get('username')}")
        if self.watcher and self.watcher.auth_failed:
            raise AuthError(401)
        now = time.time()
        if now - self.last_refresh >= REFRESH_EVERY:
            await self.refresh(campaigns=now - self.last_campaigns >= CAMPAIGNS_EVERY)
        if self.paused:
            await self._stop_watch()
            self.status = "paused"
            return
        await self.ensure_target()
        if now - self.last_compact > 86400:
            store.compact_xp(self.xp)
            self.last_compact = now

    # ---------- data refresh + claims ----------
    async def refresh(self, campaigns: bool = True) -> None:
        if campaigns or not self.raw_campaigns:
            self.raw_campaigns = await self.api.campaigns()
            self.last_campaigns = time.time()
        self.progress = await self.api.drops_progress()
        self.campaigns = merge_campaigns(self.raw_campaigns, self.progress)
        now = time.time()
        for c in self.campaigns:
            units, since = self.unit_marks.get(c["id"], (-1, now))
            if c["units"] != units:
                self.unit_marks[c["id"]] = (c["units"], now)
                if units >= 0 and c["units"] > units:
                    self.stalls.pop(c["id"], None)
                    self.cooldown.pop(c["id"], None)
        if self.settings.get("auto_claim"):
            await self._claim_drops()
        await self._daily()
        await self._level()
        if self.settings.get("auto_unbox"):
            await self._unbox()
        self.last_refresh = time.time()

    async def _claim_drops(self) -> None:
        claimed_any = False
        for c in self.campaigns:
            for r in c["rewards"]:
                if not r["claimable"]:
                    continue
                try:
                    await self.api.claim_drop(r["id"], c["id"])
                    self.event(f"Claimed drop: {r['name']} ({c['name']})", "success")
                    self._win(r["name"], "drop", c["name"], r.get("image"))
                    claimed_any = True
                except KickError as e:
                    self.event(f"Could not claim {r['name']}: HTTP {e.status}"
                               + (" (link your game account?)" if c["connect_url"] else ""), "warn")
        if claimed_any:
            self.progress = await self.api.drops_progress()
            self.campaigns = merge_campaigns(self.raw_campaigns, self.progress)

    async def _daily(self) -> None:
        try:
            self.challenges = await self.api.challenges()
        except KickError as e:
            self.event(f"Daily rewards unavailable (HTTP {e.status})", "warn")
            return
        for ch in self.challenges:
            status = (ch.get("status") or "").lower()
            cond = ch.get("condition") or {}
            done = status in ("completed", "claimable", "ready", "ready_to_claim") or (
                cond.get("threshold") and (cond.get("progress") or 0) >= cond["threshold"])
            if status in ("claimed", "expired", "locked") or not done:
                continue
            key = f"{ch.get('id')}@{(ch.get('window') or {}).get('starts_at', '')}"
            if key in self.claimed_keys or not self.settings.get("auto_claim"):
                continue
            try:
                res = await self.api.claim_challenge(ch["id"])
                prize = _find_label(res.get("data") if isinstance(res, dict) else res)
                self.event(f"Claimed {ch.get('name')}" + (f" - won {prize}" if prize else ""),
                           "success")
                self._win(prize or ch.get("name"), "daily", ch.get("name"), None)
            except KickError as e:
                self.event(f"Could not claim {ch.get('name')}: HTTP {e.status}", "warn")
                if e.status not in (400, 409, 422):
                    continue
            self.claimed_keys.add(key)
            store.write_json("claims.json", sorted(self.claimed_keys)[-500:])
        try:
            self.streak = await self.api.streak()
        except KickError:
            pass

    async def _level(self) -> None:
        lv = await self.api.level()
        if not lv:
            return
        s = {"ts": time.time(), "level": lv.get("level"), "total_xp": lv.get("total_xp"),
             "progress_xp": lv.get("progress_xp"), "xp_to_next_level": lv.get("xp_to_next_level")}
        if self.xp and s["level"] and self.xp[-1].get("level") and s["level"] > self.xp[-1]["level"]:
            self.event(f"Level up! Now level {s['level']}", "success")
        self.xp.append(s)
        store.append_xp(s)

    async def _unbox(self) -> None:
        try:
            boxed = await self.api.boxed_rewards()
        except KickError:
            return
        if not boxed:
            return
        try:
            await self.api.mark_unboxed([b["id"] for b in boxed if b.get("id")])
            for b in boxed:
                self._win(b.get("display_label"), b.get("type") or "reward",
                          b.get("source_label"), b.get("thumbnail_url"), b.get("rarity"))
            self.event("Opened " + ", ".join(b.get("display_label") or "?" for b in boxed), "success")
        except KickError as e:
            self.event(f"Could not open rewards: HTTP {e.status}", "warn")

    def _win(self, name, kind, source, image, rarity=None) -> None:
        self.wins.appendleft({"ts": time.time(), "name": name, "kind": kind, "source": source,
                              "image": image, "rarity": rarity})
        store.write_json("wins.json", list(self.wins))

    # ---------- stream selection ----------
    def farmable(self) -> List[Dict[str, Any]]:
        now = time.time()
        return order_campaigns([c for c in self.campaigns if is_farmable(c, self.settings)
                                and self.cooldown.get(c["id"], 0) <= now],
                               self.settings.get("priority", []))

    def _blocked(self) -> List[str]:
        now = time.time()
        self.blocked = {k: v for k, v in self.blocked.items() if v > now}
        return list(self.blocked)

    async def find_stream(self, c: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
        cat = c["category"]["id"]
        listing = await self.api.live_in_category(cat, 100 if c["channels"] else 30)
        ranked = rank_streams(listing, cat, self._blocked(), c["channels"] or None)
        tried = set()
        for slug in ranked[:5]:
            tried.add(slug)
            info = await self.api.channel_info(slug)
            if stream_ok(info, cat):
                return slug, info
        if c["channels"]:  # restricted campaigns: the listing may miss small channels
            for slug in c["channels"][:15]:
                s = slug.lower()
                if s in tried or s in self.blocked:
                    continue
                try:
                    info = await self.api.channel_info(s)
                except KickError:
                    continue
                if stream_ok(info, cat):
                    return s, info
        return None

    async def find_idle(self) -> Optional[Tuple[str, Dict[str, Any]]]:
        slugs = list(self.settings.get("idle_channels") or [])
        try:
            slugs += await self.api.followed_live()
        except KickError:
            pass
        slugs += [(s.get("channel") or {}).get("slug") for s in await self.api.top_live(10)]
        blocked = set(self._blocked())
        for slug in [s for s in slugs if s and s.lower() not in blocked][:8]:
            try:
                info = await self.api.channel_info(slug.lower())
            except KickError:
                continue
            if stream_ok(info, None):
                return slug.lower(), info
        return None

    async def ensure_target(self) -> None:
        now = time.time()
        farm = self.farmable()
        cur = self.target
        cur_c = next((c for c in farm if cur and c["id"] == cur.get("campaign_id")), None)

        if cur:  # is the current stream still worth watching?
            reason = None
            if cur.get("campaign_id") and not cur_c:
                reason = "campaign finished or disabled"
            else:
                info = await self.api.channel_info(cur["slug"])
                cat = cur_c["category"]["id"] if cur_c else None
                if not stream_ok(info, cat):
                    ls = info.get("livestream")
                    reason = "stream ended" if not ls or not ls.get("is_live") else "category changed"
                elif int(info["livestream"]["id"]) != cur["livestream_id"]:
                    self.event(f"{cur['slug']} restarted their stream - reconnecting")
                    await self._start_watch(cur["slug"], info, cur_c, cur["reason"])
                    return
            if not reason and cur_c:
                units, since = self.unit_marks.get(cur_c["id"], (0, now))
                if now - max(since, cur["since"]) > STALL_AFTER:
                    reason = "no drop progress for 20 min"
                    self.blocked[cur["slug"]] = now + BLOCK_FOR
                    n = self.stalls[cur_c["id"]] = self.stalls.get(cur_c["id"], 0) + 1
                    if n >= 2:
                        self.cooldown[cur_c["id"]] = now + CAMPAIGN_COOLDOWN
                        self.stalls.pop(cur_c["id"], None)
                        reason += (f"; {cur_c['name']} isn't crediting on any stream"
                                   + (" (link your game account?)" if cur_c["connect_url"] else "")
                                   + " - set aside for 6h")
            if reason:
                self.event(f"Leaving {cur['slug']}: {reason}", "warn")
                await self._stop_watch()
                cur, cur_c = None, None
                self.last_search = 0

        searching = cur is None or (now - self.last_search >= SEARCH_EVERY)
        if searching and farm:
            self.last_search = now
            # Only campaigns ranked above the current one can take over.
            limit = farm.index(cur_c) if cur_c else len(farm)
            for c in farm[:limit]:
                found = await self.find_stream(c)
                if found:
                    slug, info = found
                    why = f"drops: {c['name']}"
                    if cur:
                        self.event(f"Switching to higher priority {c['name']}")
                    await self._start_watch(slug, info, c, why)
                    return
        if cur:
            self.status = "farming" if cur_c else "watching"
            return
        if self.settings.get("idle_watch"):
            found = await self.find_idle()
            if found:
                await self._start_watch(found[0], found[1], None,
                                        "XP + daily reward (no drop stream available)")
                return
        self.status = "idle"

    async def _start_watch(self, slug: str, info: Dict[str, Any], c: Optional[Dict[str, Any]],
                           reason: str) -> None:
        await self._stop_watch()
        ls = info["livestream"]
        cats = [x.get("name") for x in ls.get("categories") or []]
        self.watcher = Watcher(self.api, slug, info["id"], ls["id"], self.interval)
        self.watcher.start()
        self.target = {
            "slug": slug, "channel_id": info["id"], "livestream_id": int(ls["id"]),
            "title": ls.get("session_title"), "viewers": ls.get("viewer_count"),
            "category": ", ".join(n for n in cats if n), "campaign_id": c["id"] if c else None,
            "campaign": c["name"] if c else None, "since": time.time(), "reason": reason,
            "thumb": (ls.get("thumbnail") or {}).get("url"),
            "avatar": ((info.get("user") or {}).get("profile_pic")),
        }
        self.status = "farming" if c else "watching"
        self.event(f"Watching {slug} ({self.target['category']}) - {reason}")

    async def _stop_watch(self) -> None:
        if self.watcher:
            await self.watcher.stop()
        self.watcher, self.target = None, None

    # ---------- dashboard ----------
    def snapshot(self) -> Dict[str, Any]:
        now = time.time()
        farm_ids = [c["id"] for c in self.farmable()]
        camps = order_campaigns(self.campaigns, self.settings.get("priority", []))
        daily = next((c for c in self.challenges if (c.get("recurrence") == "daily")
                      or "daily" in (c.get("name") or "").lower()), None)
        return {
            "now": now, "status": self.status, "paused": self.paused,
            "user": {"username": self.user.get("username"),
                     "avatar": self.user.get("profile_pic") or self.user.get("profilepic")}
            if self.user else None,
            "target": self.target, "watch": self.watcher.status() if self.watcher else None,
            "interval": self.interval,
            "campaigns": [dict(c, farmable=c["id"] in farm_ids,
                               disabled=c["id"] in self.settings.get("disabled", []),
                               active_target=bool(self.target and
                                                  self.target.get("campaign_id") == c["id"]),
                               stalled_since=self.unit_marks.get(c["id"], (0, None))[1],
                               cooldown_until=self.cooldown.get(c["id"]) if
                               self.cooldown.get(c["id"], 0) > now else None)
                          for c in camps],
            "daily": daily, "challenges": self.challenges, "streak": self.streak,
            "xp": xp_stats(self.xp, now),
            "xp_series": [[s["ts"], s["total_xp"]] for s in self.xp if s["ts"] > now - 7 * 86400],
            "events": list(self.events)[-120:][::-1], "wins": list(self.wins)[:60],
            "blocked": {k: v for k, v in self.blocked.items() if v > now},
            "settings": self.settings, "login": self.login_state,
            "next_refresh": self.last_refresh + REFRESH_EVERY,
        }

    async def inventory(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for key, fn in (("rewards", self.api.rewards), ("collectibles", self.api.collectibles),
                        ("boxed", self.api.boxed_rewards)):
            try:
                out[key] = await fn()
            except KickError as e:
                out[key] = None
                out[key + "_error"] = f"HTTP {e.status}"
        claimed = []
        for c in merge_campaigns(self.raw_campaigns, self.progress, now=0.0):
            for r in c["rewards"]:
                if r["claimed"]:
                    claimed.append({"name": r["name"], "image": r["image"], "campaign": c["name"],
                                    "game": c["category"]["name"], "connect_url": c["connect_url"]})
        out["claimed_drops"] = claimed
        return out
