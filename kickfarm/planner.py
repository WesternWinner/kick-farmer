"""Pure campaign logic: merge Kick's campaign list with your progress, decide what's farmable,
order by priority, rank candidate streams, and compute XP rates. No I/O here (unit tested)."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from .api import cdn

DROPS_TITLE = re.compile(r"drops?\s*(on|enabled|active)|\bdrops\b", re.I)


def parse_ts(s: Optional[str]) -> Optional[float]:
    if not s:
        return None
    s = s.strip().replace("Z", "+00:00")
    # Kick trims trailing zeros ("53.78619"); Python before 3.11 only reads 3 or 6 digits
    s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def merge_campaigns(campaigns: List[Dict[str, Any]], progress: List[Dict[str, Any]],
                    now: Optional[float] = None) -> List[Dict[str, Any]]:
    """One normalized record per campaign that hasn't ended yet."""
    now = now if now is not None else datetime.now(timezone.utc).timestamp()
    prog = {p.get("id"): p for p in progress}
    out = []
    seen = set()
    for c in campaigns + [p for p in progress if p.get("id") not in {x.get("id") for x in campaigns}]:
        cid = c.get("id")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        p = prog.get(cid, {})
        starts, ends = parse_ts(c.get("starts_at")), parse_ts(c.get("ends_at"))
        if ends and ends < now:
            continue
        units = int(p.get("progress_units") or 0)
        prog_rewards = {r.get("id"): r for r in p.get("rewards") or []}
        rewards = []
        for r in c.get("rewards") or p.get("rewards") or []:
            pr = prog_rewards.get(r.get("id"), {})
            req = int(r.get("required_units") or pr.get("required_units") or 0)
            frac = float(pr.get("progress") or (min(1.0, units / req) if req else 0))
            claimed = bool(pr.get("claimed"))
            rewards.append({
                "id": r.get("id"), "name": r.get("name"), "required": req,
                "image": cdn(r.get("image_url") or pr.get("image_url")),
                "claimed": claimed, "progress": min(1.0, frac),
                "claimable": bool((not claimed) and (frac >= 0.9999 or (req and units >= req))),
            })
        rewards.sort(key=lambda r: r["required"])
        cat = c.get("category") or {}
        unclaimed = [r for r in rewards if not r["claimed"]]
        remaining = max([max(0, r["required"] - units) for r in unclaimed] or [0])
        status = c.get("status") or ("active" if not starts or starts <= now else "upcoming")
        connect_url = c.get("connect_url") or p.get("connect_url") or ""
        linked = p.get("user_app_connected") if "user_app_connected" in p else None
        out.append({
            "id": cid, "name": c.get("name"), "status": status,
            "starts_at": starts, "ends_at": ends,
            "category": {"id": cat.get("id"), "name": cat.get("name"), "slug": cat.get("slug"),
                         "image": cat.get("image_url") or cat.get("banner_image_url")},
            "org": (c.get("organization") or {}).get("name"),
            "org_logo": (c.get("organization") or {}).get("logo_url"),
            "channels": [ch.get("slug") for ch in c.get("channels") or [] if ch.get("slug")],
            "connect_url": connect_url, "linked": linked,
            "units": units, "remaining": remaining, "rewards": rewards,
            "complete": bool(rewards) and not unclaimed,
            "started": status not in ("upcoming", "expired", "ended", "scheduled")
            and (not starts or starts <= now),
        })
    return out


def is_farmable(c: Dict[str, Any], settings: Dict[str, Any]) -> bool:
    if c["id"] in settings.get("disabled", []):
        return False
    if not c["started"] or c["complete"] or c["remaining"] <= 0:
        return False
    if settings.get("skip_unlinked") and c["connect_url"] and c["linked"] is False:
        return False
    return c["category"]["id"] is not None


def order_campaigns(campaigns: List[Dict[str, Any]], priority: List[str]) -> List[Dict[str, Any]]:
    """User priority first (in their order); the rest by soonest end, then least time left."""
    rank = {cid: i for i, cid in enumerate(priority)}
    big = float("inf")
    return sorted(campaigns, key=lambda c: (rank.get(c["id"], big), c["ends_at"] or big,
                                            c["remaining"]))


def rank_streams(streams: Iterable[Dict[str, Any]], category_id: int, blocked: Iterable[str],
                 allowed: Optional[List[str]] = None) -> List[str]:
    """Candidate slugs from a /livestreams listing: drops-mentioning titles first, then viewers."""
    blocked = {b.lower() for b in blocked}
    allow = {a.lower() for a in allowed} if allowed else None
    out = []
    for s in streams:
        slug = ((s.get("channel") or {}).get("slug") or "").lower()
        if not slug or slug in blocked or (allow is not None and slug not in allow):
            continue
        cat = (s.get("category") or {}).get("id")
        if cat is not None and int(cat) != int(category_id):
            continue
        out.append((0 if DROPS_TITLE.search(s.get("title") or "") else 1,
                    -int(s.get("viewer_count") or 0), slug))
    return [slug for *_, slug in sorted(out)]


def live_categories(info: Dict[str, Any]) -> List[int]:
    ls = info.get("livestream") or {}
    return [int(c["id"]) for c in ls.get("categories") or [] if c.get("id") is not None]


def stream_ok(info: Dict[str, Any], category_id: Optional[int]) -> bool:
    ls = info.get("livestream")
    if not ls or not ls.get("is_live") or info.get("is_banned"):
        return False
    return category_id is None or int(category_id) in live_categories(info)


def xp_stats(samples: List[Dict[str, Any]], now: float) -> Dict[str, Any]:
    """XP/hour over the last hour and 24h, today's gain, and time to next level."""
    if not samples:
        return {}
    last = samples[-1]

    def rate(window: float) -> Optional[float]:
        pts = [s for s in samples if s["ts"] >= now - window]
        if len(pts) < 2 or pts[-1]["ts"] - pts[0]["ts"] < 600:
            return None
        return (pts[-1]["total_xp"] - pts[0]["total_xp"]) / ((pts[-1]["ts"] - pts[0]["ts"]) / 3600)

    midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    today = [s for s in samples if s["ts"] >= midnight.timestamp()]
    r1, r24 = rate(3600), rate(86400)
    r = r1 or r24
    need = last.get("xp_to_next_level") or 0
    return {
        "level": last.get("level"), "total_xp": last.get("total_xp"),
        "progress_xp": last.get("progress_xp"), "xp_to_next": need,
        "rate_1h": r1, "rate_24h": r24,
        "today": (today[-1]["total_xp"] - today[0]["total_xp"]) if len(today) > 1 else 0,
        "eta_next_s": (need / r * 3600) if r and r > 0 else None,
    }
