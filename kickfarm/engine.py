"""The farming loop: pick the best stream, keep it honest, claim everything, track XP."""
from __future__ import annotations

import asyncio
import collections
import logging
import shutil
import time
from typing import Any, Dict, List, Optional, Tuple

from . import history, inventory, store
from .api import AuthError, KickAPI, KickError
from .planner import (is_farmable, live_categories, merge_campaigns, order_campaigns,
                      parse_ts, rank_streams, stream_ok, xp_stats)
from .watcher import Watcher

log = logging.getLogger("kickfarm")

CHECK_EVERY = 60          # verify the watched stream is still live / in the right category
REFRESH_EVERY = 300       # progress, level, daily reward, claims
CAMPAIGNS_EVERY = 900     # the campaign list itself
SEARCH_EVERY = 300        # look for a higher-priority campaign while farming a lower one
STALL_AFTER = 20 * 60     # no drop progress for this long on one stream -> try another
BLOCK_FOR = 2 * 3600      # how long a stalled stream is skipped
STALL_WARN = 10 * 60      # mention it in Activity when a stream has given nothing for this long
ELSEWHERE_SETTLE = 10 * 60  # progress this soon after switching may still be for the old stream
ELSEWHERE_WINDOW = 20 * 60  # progress we didn't earn, seen this recently, means another device
# "Claim on Kick" mode: how long before a reward would be lost the farmer claims it for you
BACKUP_DROP_MARGIN = 24 * 3600    # drop rewards: the last day of the campaign
BACKUP_CHEST_MARGIN = 2 * 3600    # daily reward chest: the last 2 hours before it resets
BACKUP_EVENT_MARGIN = 12 * 3600   # weekly and event chests


def dedupe_wins(wins: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Older versions recorded a prize twice: once when claiming it and again when opening it
    (daily chests showed up as the chest's name plus the prize). Keep one entry per prize."""
    out: List[Dict[str, Any]] = []
    for w in wins:  # newest first
        if w.get("kind") == "daily" and w.get("name") == "level":  # 1.4 test builds: an XP prize
            w = dict(w, name=f"XP prize ({w.get('source')})")
        twin = next((o for o in out[-6:] if abs((o.get("ts") or 0) - (w.get("ts") or 0)) < 600
                     and (o.get("name") == w.get("name")
                          or (w.get("kind") == "daily" and not w.get("image")
                              and o.get("source") == w.get("source")))), None)
        if twin is None:
            out.append(dict(w))
            continue
        for k in ("image", "rarity"):  # keep the most complete version of the prize
            if not twin.get(k) and w.get(k):
                twin[k] = w[k]
        if w.get("kind") not in (None, "daily", "drop"):  # the opened prize's emote/badge type
            twin.setdefault("type", w["kind"])
        if twin.get("kind") not in ("daily", "drop") and w.get("kind") in ("daily", "drop"):
            twin["type"], twin["kind"] = twin.get("kind"), w["kind"]
    return out


def _when(ts: float) -> str:
    """'Sat 4:30 PM' (strftime's no-padding flags differ between Mac and Windows)."""
    t = time.localtime(ts)
    return time.strftime("%a ", t) + str(t.tm_hour % 12 or 12) + time.strftime(":%M %p", t)


def _join(names: List[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]


def _xp_winner(w: Optional[Dict[str, Any]]) -> bool:
    """Kick reports an XP prize as a placeholder 'winner' with a watch_time amount."""
    w = w or {}
    return bool(w.get("watch_time")) or set(str(w.get("id") or "0")) <= set("0-")


def prize_of(ch: Dict[str, Any], owned: List[Dict[str, Any]],
             bonuses: List[Tuple[float, int]]) -> Optional[Dict[str, Any]]:
    """The prize a claimed chest gave: {name, rarity, image, type, dupe, xp, ts}."""
    w, ts = ch.get("winner"), parse_ts(ch.get("claimed_at"))
    if not w or not ts:
        return None
    near = next((x for t, x in bonuses if abs(t - ts) <= 10 * 60), None)  # XP seen arriving
    if _xp_winner(w):
        mins = (w.get("watch_time") or {}).get("watch_time_minutes") or 0
        return {"kind": "xp", "xp": history.XP_PER_MIN * mins or near, "ts": ts}
    mine = [r for r in owned if r.get("reward_id") == w.get("id")]
    first = min((parse_ts(r.get("obtained_at")) or ts for r in mine), default=None)
    dupe = first is not None and first < ts - 120
    p = {"kind": "item", "name": (mine[0].get("display_label") if mine else None)
         or inventory.card_name(w.get("card_url"), "Prize"),
         "rarity": (w.get("rarity") or (mine[0].get("rarity") if mine else "") or "").lower(),
         "image": w.get("thumbnail_url") or (mine[0].get("thumbnail_url") if mine else None),
         "type": mine[0].get("type") if mine else None, "dupe": dupe, "ts": ts}
    if dupe:
        cons = (ch.get("consolation") or {}).get("watch_time_minutes")
        p["xp"] = near or (history.XP_PER_MIN * cons if cons else None)
    return p


class DuplicateAccount(Exception):
    """That Kick account is already signed in on another account tab."""


class Engine:
    def __init__(self, st: Optional["store.Store"] = None, account_id: str = "main") -> None:
        self.store = st or store.default()
        self.id = account_id
        self.others = lambda: set()  # user ids signed in on this computer's other accounts
        self.settings = self.store.load_settings()
        self.api = KickAPI(self.store.load_token() or None)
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
        self.xp = self.store.load_xp()
        self.blocked: Dict[str, float] = {}
        self.stalls: Dict[str, int] = {}       # campaign id -> streams in a row without progress
        self.seen_campaigns: Optional[set] = None
        self.campaign_names: Dict[str, str] = {}
        self.reconnects_seen = 0
        self.claimed_keys = set(self.store.read_json("claims.json", []))
        self.events: collections.deque = collections.deque(self.store.load_events(), maxlen=500)
        self.wins: collections.deque = collections.deque(
            dedupe_wins(self.store.read_json("wins.json", [])), maxlen=1000)
        self.daily: Dict[str, Dict[str, Any]] = self.store.read_json("daily.json", {})
        history.backfill_xp(self.daily, self.xp)
        history.mark_reward_xp(self.daily, self.xp)
        self.last_watch_tick: Optional[float] = None
        self.daily_saved = 0.0
        self.unit_marks: Dict[str, Tuple[int, float]] = {}  # campaign -> (units, when they last rose)
        self.no_stream: Dict[str, float] = {}  # campaign -> when a search last found no stream for it
        self.elsewhere: List[Dict[str, Any]] = []  # progress this farmer didn't earn (other device)
        self.elsewhere_warned = 0.0
        self.watch_stopped = 0.0
        self.explain = False  # say what the next search decided (after a settings change)
        self.last_idle_check = 0.0
        self.prizes: Dict[str, Dict[str, Any]] = self.store.read_json("prizes.json", {})  # chest name -> its last prize
        self.prizes_key: Optional[str] = None
        self.ready_told: set = set()  # rewards we told you are waiting for you on Kick
        self.last_refresh = self.last_campaigns = self.last_search = 0.0
        self.last_compact = time.time()
        self.wake = asyncio.Event()
        self.login_state: Dict[str, Any] = {"state": "idle"}

    # ---------- logging / control ----------
    def event(self, msg: str, level: str = "info", kind: str = "app") -> None:
        """Something worth showing in Activity. kind: drops, stream, reward, account, app."""
        e = {"ts": time.time(), "level": level, "kind": kind, "msg": msg}
        self.events.append(e)
        try:
            self.store.append_event(e)
        except OSError:
            pass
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
        old_order = [c["id"] for c in order_campaigns(self.campaigns, self.settings.get("priority", []))]
        old_off = set(self.settings.get("disabled", []))
        for k, v in patch.items():
            if k in store.DEFAULT_SETTINGS:
                self.settings[k] = v
        self.store.save_settings(self.settings)
        self.campaigns = merge_campaigns(self.raw_campaigns, self.progress)
        self._log_settings_change(old_order, old_off, patch)
        self.last_search = self.last_idle_check = 0  # re-plan right away
        if "claim_mode" in patch:
            self.event("Rewards: " + ("the farmer claims and opens them as soon as they're ready"
                                      if self.settings["claim_mode"] == "instant" else
                                      "you claim them on Kick; the farmer claims any you forget "
                                      "just before they'd expire"), kind="app")
            self.last_refresh = 0
        self.poke()

    def _log_settings_change(self, old_order: List[str], old_off: set, patch: Dict[str, Any]) -> None:
        names = {c["id"]: c["name"] for c in self.campaigns}
        changed = False
        if "disabled" in patch:
            new_off = set(self.settings.get("disabled", []))
            for cid in [c for c in old_order if c in new_off - old_off]:
                self.event(f"You turned off {names.get(cid, cid)}", kind="app")
                changed = True
            for cid in [c for c in old_order if c in old_off - new_off]:
                self.event(f"You turned on {names.get(cid, cid)}", kind="app")
                changed = True
        if "priority" in patch:
            new_order = [c["id"] for c in order_campaigns(self.campaigns, self.settings["priority"])]
            if new_order != old_order:
                moved = next((cid for cid in new_order
                              if [x for x in old_order if x != cid] == [x for x in new_order if x != cid]
                              and old_order.index(cid) != new_order.index(cid)), None)
                if moved:
                    self.event(f"You moved {names.get(moved, moved)} to #{new_order.index(moved) + 1} "
                               "in priority", kind="app")
                else:
                    self.event("You changed the campaign priority order", kind="app")
                changed = True
        if changed:
            self.explain = True

    async def set_token(self, token: str) -> Dict[str, Any]:
        token = token.strip()
        api = KickAPI(token)
        try:
            me = await api.me()
        except Exception:
            await api.close()
            raise
        if me.get("id") is not None and me.get("id") in self.others():
            await api.close()
            raise DuplicateAccount(me.get("username") or "")
        await self._stop_watch()
        await self.api.close()
        self.api, self.user = api, me
        self.store.save_token(token)
        self.event(f"Signed in as {me.get('username')}", kind="account")
        self.last_refresh = self.last_campaigns = self.last_search = 0
        self.poke()
        return me

    async def logout(self) -> None:
        await self._stop_watch()
        self.store.clear_token()
        # forget the kick.com login in the sign-in browser too, so the next sign-in can be
        # a different account instead of silently reusing this one
        shutil.rmtree(self.store.root / "browser-profile", ignore_errors=True)
        name = (self.user or {}).get("username")
        self.api.token, self.user, self.status = None, None, "login_required"
        self.login_state = {"state": "idle"}
        self.event(f"Signed out{f' of {name}' if name else ''}", kind="account")
        self.poke()

    async def force_switch(self) -> None:
        if self.target:
            self.blocked[self.target["slug"]] = time.time() + 1800
            self.event(f"Switched away from {self.target['slug']} by hand (skipped for 30 min)",
                       kind="stream")
        await self._stop_watch()
        self.last_search = 0
        self.poke()

    # ---------- main loop ----------
    async def run(self) -> None:
        from . import __version__
        self.event(f"Kick Farmer {__version__} started")
        self.interval = await self.api.watch_interval()
        while True:
            try:
                await self._tick()
            except AuthError:
                await self._stop_watch()
                self.status = "login_required"
                self.event("Kick session expired or missing - sign in from the dashboard", "warn",
                           kind="account")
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
            self.event(f"Signed in as {self.user.get('username')}", kind="account")
        if self.watcher and self.watcher.auth_failed:
            raise AuthError(401)
        self._count_watch_time()
        if self.watcher:
            r = self.watcher.status().get("reconnects", 0)
            if r > self.reconnects_seen:
                self.reconnects_seen = r
                self.event(f"Connection to Kick dropped and was restored ({self.watcher.slug}); "
                           "watch time keeps counting", kind="stream")
        now = time.time()
        if now - self.last_refresh >= REFRESH_EVERY:
            await self.refresh(campaigns=now - self.last_campaigns >= CAMPAIGNS_EVERY)
        if self.paused:
            await self._stop_watch()
            self.status = "paused"
            return
        await self.ensure_target()
        if now - self.last_compact > 86400:
            self.store.compact_xp(self.xp)
            history.prune(self.daily)
            self.last_compact = now

    # ---------- history ----------
    def _count_watch_time(self) -> None:
        """Add the time since the last tick to today's watch time while a stream is connected."""
        now = time.time()
        last, self.last_watch_tick = self.last_watch_tick, now
        st = self.watcher.status() if self.watcher else {}
        if last and st.get("connected") and not self.paused:
            history.add_watch(self.daily, now, min(now - last, 3 * CHECK_EVERY))
            self._save_daily()

    def _save_daily(self, force: bool = False) -> None:
        if force or time.time() - self.daily_saved > 60:
            self.store.write_json("daily.json", self.daily)
            self.daily_saved = time.time()

    def history(self, days: Optional[int]) -> Dict[str, Any]:
        return history.build(self.daily, self.wins, days)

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
                    if any(not r["claimed"] and not r["claimable"] for r in c["rewards"]):
                        # finished campaigns keep counting minutes; that's just noise in Activity
                        self.event(self._progress_msg(c, c["units"] - units), kind="drops")
                    self._check_elsewhere(c, now)
        ids = {c["id"]: c for c in self.campaigns}
        if self.seen_campaigns is not None:
            for cid in ids.keys() - self.seen_campaigns:
                c = ids[cid]
                self.event(f"New drop campaign: {c['name']} ({c['category']['name']})", kind="drops")
            for cid in self.seen_campaigns - ids.keys():
                self.event(f"Drop campaign ended: {self.campaign_names.get(cid, cid)}", kind="drops")
        self.seen_campaigns = set(ids)
        self.campaign_names = {cid: c["name"] for cid, c in ids.items()}
        await self._claim_drops()
        await self._daily()
        await self._level()
        await self._prizes()
        if self.instant():
            await self._unbox()
        self.last_refresh = time.time()

    def instant(self) -> bool:
        return self.settings.get("claim_mode", "instant") != "backup"

    def _claim_now(self, key: str, what: str, ends: Optional[float], margin: float) -> bool:
        """Instant mode claims right away. Claim-on-Kick mode leaves it for you until it's
        about to expire, and says once in Activity that it's waiting."""
        if self.instant() or not ends or ends - time.time() <= margin:
            return True
        if key not in self.ready_told:
            self.ready_told.add(key)
            self.event(f"{what} is ready to claim on Kick. If you haven't by "
                       f"{_when(ends - margin)}, the farmer "
                       "claims it for you", "success", kind="reward")
        return False

    async def _claim_drops(self) -> None:
        claimed_any = False
        for c in self.campaigns:
            for r in c["rewards"]:
                if not r["claimable"]:
                    continue
                if not self._claim_now(f"drop:{r['id']}", f"{r['name']} ({c['name']})",
                                       c.get("ends_at"), BACKUP_DROP_MARGIN):
                    continue
                try:
                    await self.api.claim_drop(r["id"], c["id"])
                    self.event(f"Claimed drop: {r['name']} ({c['name']})"
                               + ("" if self.instant() else " before the campaign ends"),
                               "success", kind="reward")
                    self._win(r["name"], "drop", c["name"], r.get("image"))
                    claimed_any = True
                except KickError as e:
                    self.event(f"Could not claim {r['name']}: HTTP {e.status}"
                               + (" (link your game account?)" if c["connect_url"] else ""), "warn", kind="reward")
        if claimed_any:
            self.progress = await self.api.drops_progress()
            self.campaigns = merge_campaigns(self.raw_campaigns, self.progress)

    async def _daily(self) -> None:
        try:
            self.challenges = await self.api.challenges()
        except KickError as e:
            self.event(f"Daily rewards unavailable (HTTP {e.status})", "warn", kind="reward")
            return
        for ch in self.challenges:
            status = (ch.get("status") or "").lower()
            cond = ch.get("condition") or {}
            done = status in ("completed", "claimable", "ready", "ready_to_claim") or (
                cond.get("threshold") and (cond.get("progress") or 0) >= cond["threshold"])
            if status in ("claimed", "expired", "locked") or not done:
                continue
            win = ch.get("window") or ch.get("active_period") or {}
            key = f"{ch.get('id')}@{win.get('starts_at', '')}"
            if key in self.claimed_keys:
                continue
            daily = ch.get("recurrence") == "daily" or "daily" in (ch.get("name") or "").lower()
            if not self._claim_now("chest:" + key, ch.get("name") or "A reward chest",
                                   parse_ts(win.get("ends_at")),
                                   BACKUP_CHEST_MARGIN if daily else BACKUP_EVENT_MARGIN):
                continue
            try:
                await self.api.claim_challenge(ch["id"])
                label = win_name = None
                p = await self._chest_prize(ch["id"])
                if p and p["kind"] == "xp":
                    label = f"{p['xp']:,} XP" if p.get("xp") else "an XP prize"
                    win_name = f"XP prize ({ch.get('name')})"
                elif p and p["name"] != "Prize":
                    label = win_name = p["name"]
                self.event(f"Claimed {ch.get('name')}" + ("" if self.instant() else " before it reset")
                           + (f" - won {label}" if label else ""),
                           "success", kind="reward")
                self._win(win_name or ch.get("name"), "daily", ch.get("name"), None)
            except KickError as e:
                self.event(f"Could not claim {ch.get('name')}: HTTP {e.status}", "warn", kind="reward")
                if e.status not in (400, 409, 422):
                    continue
            self.claimed_keys.add(key)
            self.store.write_json("claims.json", sorted(self.claimed_keys)[-500:])
        try:
            self.streak = await self.api.streak()
        except KickError:
            pass

    async def _chest_prize(self, cid: str) -> Optional[Dict[str, Any]]:
        """What a chest just claimed gave: Kick lists the winner on the chest itself."""
        try:
            self.challenges = await self.api.challenges()
        except KickError:
            return None
        return next((prize_of(c, [], []) for c in self.challenges if c.get("id") == cid), None)

    async def _prizes(self) -> None:
        """What each chest (daily, weekly, event case) gave you last, wherever it was claimed:
        an item, an item you already had (a duplicate, paid in XP) or an XP prize.
        Looked up again only when a chest is claimed."""
        key = "|".join(f"{c.get('id')}:{c.get('claimed_at')}" for c in self.challenges)
        if key == self.prizes_key:
            return
        owned: List[Dict[str, Any]] = []
        if any(not _xp_winner(c.get("winner")) for c in self.challenges if c.get("claimed_at")):
            try:
                owned = await self.api.owned_rewards()
            except (KickError, AttributeError):
                return
        bonuses = history.reward_events(self.xp[-600:])
        for c in self.challenges:
            p = prize_of(c, owned, bonuses)
            if p:
                self.prizes[c.get("name") or c.get("id")] = p
        self.store.write_json("prizes.json", self.prizes)
        self.prizes_key = key

    async def _level(self) -> None:
        lv = await self.api.level()
        if not lv:
            return
        s = {"ts": time.time(), "level": lv.get("level"), "total_xp": lv.get("total_xp"),
             "progress_xp": lv.get("progress_xp"), "xp_to_next_level": lv.get("xp_to_next_level")}
        if self.xp and s["level"] and self.xp[-1].get("level") and s["level"] > self.xp[-1]["level"]:
            self.event(f"Level up! Now level {s['level']}", "success", kind="reward")
        prev = self.xp[-1] if self.xp else None
        self.xp.append(s)
        self.store.append_xp(s)
        history.add_xp(self.daily, s)
        if prev:
            for ts, xp in history.reward_events([prev, s]):
                d = self.daily.setdefault(history.day_of(ts), {})
                d["xp_reward"] = d.get("xp_reward", 0) + xp
        self._save_daily(force=True)

    async def _unbox(self) -> None:
        try:
            boxed = await self.api.boxed_rewards()
        except KickError:
            return
        if not boxed:
            return
        try:
            await self.api.mark_unboxed([b["id"] for b in boxed if b.get("id")])
            # Kick's "not seen yet" marker; the prize was already yours when it was claimed,
            # so this isn't logged. It does fill in a recent win's picture and rarity.
            for b in boxed:
                self._opened(b)
        except KickError as e:
            self.event(f"Could not open rewards: HTTP {e.status}", "warn", kind="reward")

    def _opened(self, b: Dict[str, Any]) -> None:
        """A prize was revealed: fill in the win we recorded when claiming it (a chest's
        prize, or a drop's image and rarity) instead of recording it a second time."""
        name, source = b.get("display_label"), b.get("source_label")
        now = time.time()
        for w in list(self.wins)[:20]:
            if now - (w.get("ts") or 0) > 3 * 86400:
                break
            if w.get("name") == name or (w.get("kind") == "daily" and w.get("source") == source
                                         and not w.get("image")):
                w.update(name=name or w.get("name"), type=b.get("type") or w.get("type"),
                         image=b.get("thumbnail_url") or w.get("image"),
                         rarity=b.get("rarity") or w.get("rarity"))
                self.store.write_json("wins.json", list(self.wins))
                return
        self._win(name, b.get("type") or "reward", source, b.get("thumbnail_url"), b.get("rarity"))

    def _win(self, name, kind, source, image, rarity=None) -> None:
        self.wins.appendleft({"ts": time.time(), "name": name, "kind": kind, "source": source,
                              "image": image, "rarity": rarity})
        self.store.write_json("wins.json", list(self.wins))

    def _check_elsewhere(self, c: Dict[str, Any], now: float) -> None:
        """Progress on a campaign this farmer isn't watching means another device on the same
        Kick account is watching it. Kick credits one stream at a time, so they compete."""
        t = self.target
        if t:
            if t.get("campaign_id") == c["id"] or now - t["since"] < ELSEWHERE_SETTLE:
                return
            cat = c["category"]["id"]
            if cat is not None and int(cat) in t.get("category_ids", []):
                return  # the stream we're watching may count for this campaign too
        elif now - self.watch_stopped < ELSEWHERE_SETTLE:
            return
        self.elsewhere = [e for e in self.elsewhere if now - e["ts"] < ELSEWHERE_WINDOW]
        self.elsewhere.append({"ts": now, "campaign": c["name"]})
        if len(self.elsewhere) >= 2 and now - self.elsewhere_warned > 3600:
            self.elsewhere_warned = now
            here = (f"this farmer is watching {t['slug']} ({t['category']})" if t
                    else "this farmer isn't watching anything")
            self.event(f"{c['name']} is gaining progress, but {here}. Another device signed in "
                       "to this Kick account is watching too (Kick Farmer on another computer, or "
                       "Kick in a browser or app). Kick credits one stream at a time, so they take "
                       "credit from each other - run Kick Farmer on one computer per account",
                       "warn", kind="account")

    def other_device(self, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """The latest progress we didn't earn, if it's recent and happened more than once."""
        now = now if now is not None else time.time()
        recent = [e for e in self.elsewhere if now - e["ts"] < ELSEWHERE_WINDOW]
        return recent[-1] if len(recent) >= 2 else None

    def _progress_msg(self, c: Dict[str, Any], gained: int) -> str:
        nxt = next((r for r in c["rewards"] if not r.get("claimed")), None)
        where = f" on {self.target['slug']}" if self.target and \
            self.target.get("campaign_id") == c["id"] else ""
        if not nxt:
            return f"{c['name']}: +{gained} min{where} - all rewards earned"
        req = nxt.get("required") or 0
        have = min(c["units"], req) if req else c["units"]
        pct = f" ({int(have / req * 100)}%)" if req else ""
        return (f"{c['name']}: +{gained} min{where} - {nxt['name']} {have}/{req} min{pct}")

    # ---------- stream selection ----------
    def farmable(self) -> List[Dict[str, Any]]:
        return order_campaigns([c for c in self.campaigns if is_farmable(c, self.settings)],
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

    def preferred(self) -> List[str]:
        return [s.strip().lower() for s in self.settings.get("idle_channels") or [] if s.strip()]

    async def find_preferred(self, better_than: Optional[str] = None
                             ) -> Optional[Tuple[str, Dict[str, Any]]]:
        """The first of your preferred idle channels that is live (only ones listed before
        `better_than`, when you're already on a preferred channel)."""
        prefs = self.preferred()
        if better_than in prefs:
            prefs = prefs[:prefs.index(better_than)]
        blocked = set(self._blocked())
        for slug in prefs:
            if slug in blocked:
                continue
            try:
                info = await self.api.channel_info(slug)
            except KickError:
                continue
            if stream_ok(info, None):
                return slug, info
        return None

    async def find_idle(self) -> Optional[Tuple[str, Dict[str, Any]]]:
        found = await self.find_preferred()
        if found:
            return found
        slugs: List[str] = []
        try:
            slugs += await self.api.followed_live()
        except KickError:
            pass
        slugs += [(s.get("channel") or {}).get("slug") for s in await self.api.top_live(10)]
        blocked = set(self._blocked()) | set(self.preferred())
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
                reason = ("you turned off " + cur.get("campaign", "its campaign")
                          if cur["campaign_id"] in self.settings.get("disabled", [])
                          else (cur.get("campaign") or "its campaign") + " is finished or no longer farmable")
            else:
                info = await self.api.channel_info(cur["slug"])
                cat = cur_c["category"]["id"] if cur_c else None
                if not stream_ok(info, cat):
                    ls = info.get("livestream")
                    reason = "stream ended" if not ls or not ls.get("is_live") else "category changed"
                elif int(info["livestream"]["id"]) != cur["livestream_id"]:
                    self.event(f"{cur['slug']} restarted their stream - reconnecting", kind="stream")
                    await self._start_watch(cur["slug"], info, cur_c, cur["reason"])
                    return
            if not reason and cur_c:
                units, since = self.unit_marks.get(cur_c["id"], (0, now))
                quiet = now - max(since, cur["since"])
                if quiet > STALL_AFTER and self.other_device(now):
                    if not cur.get("blamed_other"):
                        cur["blamed_other"] = True
                        self.event(f"No {cur_c['name']} progress on {cur['slug']}, but Kick is "
                                   "crediting another device on this account, so the channel isn't "
                                   "the problem - staying on it", "warn", kind="stream")
                elif quiet > STALL_AFTER:
                    # Kick doesn't credit some channels even when they look eligible: skip this
                    # one for a while and try another. The campaign itself stays in rotation.
                    self.blocked[cur["slug"]] = now + BLOCK_FOR
                    n = self.stalls[cur_c["id"]] = self.stalls.get(cur_c["id"], 0) + 1
                    reason = (f"no {cur_c['name']} progress for {STALL_AFTER // 60} min, so Kick "
                              f"probably isn't crediting this channel - skipping it for "
                              f"{BLOCK_FOR // 3600}h and trying another")
                    if n >= 3:
                        reason += (f" ({n} channels in a row without progress"
                                   + ("; if this campaign needs a linked game account, link it"
                                      if cur_c["connect_url"] and cur_c.get("linked") is not True
                                      else "") + ")")
                elif quiet > STALL_WARN and not cur.get("warned"):
                    cur["warned"] = True
                    self.event(f"No {cur_c['name']} progress on {cur['slug']} for "
                               f"{int(quiet // 60)} min yet - Kick's numbers can lag; will try "
                               f"another channel at {STALL_AFTER // 60} min", kind="stream")
            if not reason and not cur.get("campaign_id") and not self.settings.get("idle_watch"):
                reason = "you turned off watching when no drops are live"
            if reason:
                self.event(f"Leaving {cur['slug']}: {reason}", "warn", kind="stream")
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
                    self.no_stream.pop(c["id"], None)
                    slug, info = found
                    why = f"drops: {c['name']}"
                    if cur:
                        self.event(f"{c['name']} is live and ranks higher - switching to it", kind="drops")
                    self.explain = False
                    await self._start_watch(slug, info, c, why)
                    return
                self.no_stream[c["id"]] = now
            if self.explain:
                self.explain = False
                skipped = [c["name"] for c in farm[:limit]]
                if cur and skipped:
                    self.event(f"Staying on {cur['slug']} ({cur.get('campaign') or 'XP only'}): "
                               f"no live stream right now earns {_join(skipped)}. "
                               f"Checking again every {SEARCH_EVERY // 60} min", kind="stream")
                elif cur and cur_c:
                    self.event(f"{cur_c['name']} is still your top campaign - staying on "
                               f"{cur['slug']}", kind="stream")
                elif not cur and skipped:
                    self.event(f"No live stream right now earns {_join(skipped)}", kind="stream")
        elif searching and self.explain and not farm:
            self.explain = False
            self.event("None of your turned-on campaigns can be farmed right now", kind="stream")
        if cur and not cur_c and self.preferred() and now - self.last_idle_check >= SEARCH_EVERY:
            # watching for XP: move to a preferred channel (or a higher one) once it's live
            self.last_idle_check = now
            found = await self.find_preferred(better_than=cur["slug"])
            if found:
                self.event(f"{found[0]} is live - switching to your preferred channel", kind="stream")
                await self._start_watch(found[0], found[1], None, self._idle_reason(found[0]))
                return
        if cur:
            self.status = "farming" if cur_c else "watching"
            return
        if self.settings.get("idle_watch"):
            self.last_idle_check = now
            found = await self.find_idle()
            if found:
                await self._start_watch(found[0], found[1], None, self._idle_reason(found[0]))
                return
        self.status = "idle"

    def _idle_reason(self, slug: str) -> str:
        why = "your preferred channel" if slug in self.preferred() else (
            "followed or popular channel" + (" (none of your preferred channels are live)"
                                             if self.preferred() else ""))
        return f"XP + daily reward, no drop stream available - {why}"

    async def _start_watch(self, slug: str, info: Dict[str, Any], c: Optional[Dict[str, Any]],
                           reason: str) -> None:
        await self._stop_watch()
        ls = info["livestream"]
        cats = [x.get("name") for x in ls.get("categories") or []]
        self.watcher = Watcher(self.api, slug, info["id"], ls["id"], self.interval)
        self.watcher.start()
        self.reconnects_seen = 0
        self.target = {
            "slug": slug, "channel_id": info["id"], "livestream_id": int(ls["id"]),
            "title": ls.get("session_title"), "viewers": ls.get("viewer_count"),
            "category": ", ".join(n for n in cats if n), "category_ids": live_categories(info),
            "campaign_id": c["id"] if c else None,
            "campaign": c["name"] if c else None, "since": time.time(), "reason": reason,
            "thumb": (ls.get("thumbnail") or {}).get("url"),
            "avatar": ((info.get("user") or {}).get("profile_pic")),
        }
        self.status = "farming" if c else "watching"
        self.event(f"Watching {slug} ({self.target['category']}, "
                   f"{ls.get('viewer_count') or 0:,} viewers) - {reason}", kind="stream")

    async def _stop_watch(self) -> None:
        if self.watcher:
            await self.watcher.stop()
            self.watch_stopped = time.time()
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
                               stalls=self.stalls.get(c["id"], 0),
                               no_stream_at=self.no_stream.get(c["id"]))
                          for c in camps],
            "daily": daily, "challenges": self.challenges, "streak": self.streak,
            "xp": xp_stats(self.xp, now),
            "xp_series": [[s["ts"], s["total_xp"]] for s in self.xp if s["ts"] > now - 7 * 86400],
            "events": list(self.events)[-300:][::-1], "wins": list(self.wins)[:60],
            "blocked": {k: v for k, v in self.blocked.items() if v > now},
            "other_device": self.other_device(now), "prizes": self.prizes,
            "settings": self.settings, "login": self.login_state,
            "next_refresh": self.last_refresh + REFRESH_EVERY,
        }

    async def inventory(self) -> Dict[str, Any]:
        got: Dict[str, Any] = {}
        errors: Dict[str, str] = {}
        for key, fn in (("rewards", self.api.owned_rewards), ("collectibles", self.api.collectibles)):
            try:
                got[key] = await fn()
            except KickError as e:
                got[key] = None
                errors[key] = f"HTTP {e.status}"
        if got["rewards"] is None:  # older endpoint, without dates
            try:
                v1 = await self.api.rewards()
                got["rewards"] = (v1 or {}).get("rewards") if isinstance(v1, dict) else v1
                errors.pop("rewards", None)
            except KickError:
                pass
        out = inventory.build(got["rewards"], got["collectibles"],
                              merge_campaigns(self.raw_campaigns, self.progress, now=0.0),
                              self.wins)
        saved = self.store.read_json("game_drops.json", [])
        keep = inventory.keep_game_drops(out, saved)
        if len(keep) != len(saved):
            self.store.write_json("game_drops.json", keep)
        out["errors"] = errors
        out["claim_mode"] = self.settings.get("claim_mode")
        return out
