"""Per-day stats for the History tab: watch time, XP, level-ups, drops and rewards.

daily.json keeps one small record per local calendar day:
    {"2026-12-01": {"watched": 3600.0, "xp_start": 142492, "xp_end": 144100,
                    "level_start": 49, "level_end": 49}}
Drops and rewards come from the farmer's own wins list (each has a timestamp).
"""
from __future__ import annotations

import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

KEEP_DAYS = 400
XP_PER_MIN = 2      # Kick gives 2 XP per minute watched; XP prizes are paid as "N minutes" of it
BONUS_MIN = 30      # a jump this far above the watch rate is a reward (the smallest seen is +50)


def day_of(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def add_watch(daily: Dict[str, Dict[str, Any]], ts: float, seconds: float) -> None:
    d = daily.setdefault(day_of(ts), {})
    d["watched"] = round(d.get("watched", 0.0) + max(0.0, seconds), 1)


def add_xp(daily: Dict[str, Dict[str, Any]], sample: Dict[str, Any]) -> None:
    """Record an XP reading as the day's first and/or latest value."""
    xp, lv = sample.get("total_xp"), sample.get("level")
    if xp is None:
        return
    d = daily.setdefault(day_of(sample["ts"]), {})
    d.setdefault("xp_start", xp)
    d.setdefault("level_start", lv)
    d["xp_end"], d["level_end"] = xp, lv


def reward_events(samples: Iterable[Dict[str, Any]]) -> List[Tuple[float, int]]:
    """XP that came from rewards (chest XP prizes, duplicate prizes), found as jumps in the
    5-minute XP readings above what watching earns. Returns (when, xp) pairs."""
    s = sorted((x for x in samples if x.get("total_xp") is not None), key=lambda x: x["ts"])
    out = []
    for a, b in zip(s, s[1:]):
        dt = b["ts"] - a["ts"]
        if not 0 < dt <= 15 * 60:
            continue
        delta = b["total_xp"] - a["total_xp"]
        bonus = delta - XP_PER_MIN * dt / 60
        if bonus >= BONUS_MIN:
            out.append((b["ts"], min(delta, int(round(bonus / 10) * 10))))
    return out


def mark_reward_xp(daily: Dict[str, Dict[str, Any]], samples: Iterable[Dict[str, Any]]) -> None:
    """Store each day's reward XP (kept after the 30-day XP readings are pruned)."""
    days: Dict[str, int] = {}
    for ts, xp in reward_events(samples):
        days[day_of(ts)] = days.get(day_of(ts), 0) + xp
    for k, v in days.items():
        d = daily.setdefault(k, {})
        d["xp_reward"] = max(v, d.get("xp_reward", 0))


def backfill_xp(daily: Dict[str, Dict[str, Any]], samples: Iterable[Dict[str, Any]]) -> None:
    """Fill XP for days recorded before daily.json existed (from the 30-day XP history)."""
    have = {k for k, v in daily.items() if "xp_end" in v}
    for s in sorted(samples, key=lambda s: s["ts"]):
        if day_of(s["ts"]) not in have:
            add_xp(daily, s)


def prune(daily: Dict[str, Dict[str, Any]], now: Optional[float] = None) -> None:
    cutoff = day_of((now if now is not None else time.time()) - KEEP_DAYS * 86400)
    for k in [k for k in daily if k < cutoff]:
        del daily[k]


def build(daily: Dict[str, Dict[str, Any]], wins: Iterable[Dict[str, Any]],
          days: Optional[int] = 7, now: Optional[float] = None) -> Dict[str, Any]:
    """Rows newest first, plus totals for the shown range. days=None means everything."""
    now = now if now is not None else time.time()
    today = day_of(now)
    by_day: Dict[str, Dict[str, List[str]]] = {}
    for w in wins:
        if not w.get("ts") or not w.get("name"):
            continue
        bucket = by_day.setdefault(day_of(w["ts"]), {"drops": [], "rewards": []})
        (bucket["drops"] if w.get("kind") == "drop" else bucket["rewards"]).append(w["name"])

    keys = sorted(set(daily) | set(by_day) | {today})
    if days:
        first = day_of(now - (days - 1) * 86400)
        keys = [k for k in keys if k >= first]
    all_days = sorted(daily)
    rows = []
    for k in reversed(keys):
        d = daily.get(k, {})
        xp = level_up = None
        if "xp_end" in d:
            pk = next((p for p in reversed(all_days) if p < k and "xp_end" in daily[p]), None)
            if pk and _consecutive(pk, k):  # count from yesterday's last reading
                base, before = daily[pk]["xp_end"], daily[pk].get("level_end")
            else:                           # app was off yesterday: from today's first reading
                base, before = d["xp_start"], d.get("level_start")
            xp = max(0, d["xp_end"] - base)
            if d.get("level_end") and before and d["level_end"] > before:
                level_up = d["level_end"]
        w = by_day.get(k, {"drops": [], "rewards": []})
        xp_reward = min(xp, d.get("xp_reward", 0)) if xp is not None else None
        rows.append({"day": k, "today": k == today, "watched": d.get("watched"), "xp": xp,
                     "xp_reward": xp_reward,
                     "level_up": level_up, "drops": list(reversed(w["drops"])),
                     "rewards": list(reversed(w["rewards"]))})

    xp_days = [r["xp"] for r in rows if r["xp"] is not None]
    watched = [r["watched"] for r in rows if r["watched"] is not None]
    totals = {
        "days": len(rows),
        "watched": sum(watched) if watched else None,
        "xp": sum(xp_days) if xp_days else None,
        "xp_avg": round(sum(xp_days) / len(xp_days)) if xp_days else None,
        "xp_reward": sum(r["xp_reward"] or 0 for r in rows),
        "levels": sum(1 for r in rows if r["level_up"]),
        "drops": sum(len(r["drops"]) for r in rows),
        "rewards": sum(len(r["rewards"]) for r in rows),
        "since": min(daily) if daily else today,
    }
    return {"rows": rows, "totals": totals}


def _consecutive(a: Optional[str], b: str) -> bool:
    """True when day a is the calendar day right before b."""
    if not a:
        return False
    ta = time.mktime(time.strptime(a, "%Y-%m-%d"))
    return day_of(ta + 36 * 3600) == b
