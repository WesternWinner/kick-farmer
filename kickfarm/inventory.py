"""One Inventory list from Kick's separate sources (no I/O here; unit tested).

- Kick items: emotes, badges, skins you own, with the date you got them (/v2/rewards,
  including the daily chest's prizes)
- Collection: Kick's set of collectible emotes and badges (the daily chest's prize pool),
  owned or still missing. Owned ones are also Kick items; they get that item's date here
- Game drops: claimed drop rewards that land in a game (e.g. Rust skins), which Kick's own
  inventory doesn't list; they come from your drop progress, including ended campaigns
- Unopened: prizes waiting for their reveal on Kick
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, Iterable, List, Optional

from .planner import parse_ts

RARITIES = ["mythic", "legendary", "epic", "rare", "uncommon", "common"]
CARD = re.compile(r"^(.+?)_(common|uncommon|rare|epic|legendary|mythic)_card", re.I)


def card_name(url: Optional[str], fallback: str = "item") -> str:
    """Collectibles carry no name, but their card file does: 'Aloo_Uncommon_card_<hash>.png'."""
    f = (url or "").split("/")[-1]
    m = CARD.match(f)
    return m.group(1).replace("_", " ") if m else fallback


def _rarity(v: Any) -> str:
    v = (v or "").lower()
    return v if v in RARITIES else ""


def build(rewards: Optional[List[Dict[str, Any]]], collectibles: Optional[List[Dict[str, Any]]],
          boxed: Optional[List[Dict[str, Any]]], campaigns: Iterable[Dict[str, Any]],
          wins: Iterable[Dict[str, Any]], now: Optional[float] = None) -> Dict[str, Any]:
    now = now if now is not None else time.time()
    won: Dict[str, float] = {}
    for w in wins:  # newest first: keep the earliest claim of each name
        if w.get("name"):
            won[w["name"].lower()] = w.get("ts") or 0
    items: List[Dict[str, Any]] = []
    kick_names = set()
    for r in rewards or []:
        name = r.get("display_label") or "Reward"
        kick_names.add(name.lower())
        date = parse_ts(r.get("obtained_at"))
        items.append({"id": r.get("id"), "group": "kick", "name": name,
                      "type": r.get("type") or "reward", "rarity": _rarity(r.get("rarity")),
                      "image": r.get("thumbnail_url"), "source": r.get("source_label") or "",
                      "date": date, "owned": True, "_daily": r.get("source") == "daily_rewards"})
    for b in boxed or []:
        name = b.get("display_label") or "Prize"
        items.append({"id": b.get("id"), "group": "unopened", "name": name,
                      "type": b.get("type") or "reward", "rarity": _rarity(b.get("rarity")),
                      "image": b.get("thumbnail_url"), "source": b.get("source_label") or "",
                      "date": parse_ts(b.get("obtained_at")), "owned": True})
    for c in campaigns:
        if not c.get("connect_url"):
            continue  # no game account to link: its rewards are Kick emotes/badges, listed above
        ends = c.get("ends_at")
        for r in c.get("rewards") or []:
            name = r.get("name") or "Drop"
            if not r.get("claimed") or name.lower() in kick_names:
                continue
            claimed = won.get(name.lower())
            items.append({"id": r.get("id"), "group": "game", "name": name,
                          "type": "game item", "rarity": "", "image": r.get("image"),
                          "source": c.get("name") or "", "game": (c.get("category") or {}).get("name"),
                          # Kick doesn't say when you claimed it: sort by when the campaign began
                          "date": claimed or c.get("starts_at") or min(ends or now, now), "owned": True,
                          "claimed_at": claimed, "ends": ends, "ended": bool(ends and ends < now)})
    col = []
    daily = [dict(i, group="collection", source="Kick collection") for i in items
             if i["group"] == "kick" and i.pop("_daily", False)]
    for c in collectibles or []:
        owned = c.get("owned") is not False
        if owned and daily:
            continue  # shown from your daily-chest prizes, which have names and dates
        name = card_name(c.get("card_url"), "Unnamed " + (c.get("type") or "item").replace("_", " "))
        col.append({"id": c.get("id"), "group": "collection", "type": c.get("type") or "item",
                    "name": name, "rarity": _rarity(c.get("rarity")), "image": c.get("card_url"),
                    "source": "Kick collection", "owned": owned, "date": None})
    col = daily + col
    items += col
    catalog = [{"rarity": _rarity(c.get("rarity")), "owned": c.get("owned") is not False}
               for c in collectibles or []] or col
    by_rarity = []
    for r in RARITIES:
        tier = [c for c in catalog if c["rarity"] == r]
        if tier:
            by_rarity.append({"rarity": r, "owned": sum(c["owned"] for c in tier), "total": len(tier)})
    counts: Dict[str, int] = {}
    for i in items:
        if i["owned"] and i["group"] != "collection":
            counts[i["group"]] = counts.get(i["group"], 0) + 1
    return {"items": items, "counts": counts,
            "collection": {"owned": sum(c["owned"] for c in catalog), "total": len(catalog),
                           "by_rarity": by_rarity}}


def keep_game_drops(out: Dict[str, Any], saved: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Kick stops listing a campaign's progress some time after it ends, and its in-game drops
    would vanish with it. Add the ones saved earlier to `out`; return the list to save now."""
    items = out["items"]
    have = {i["id"] for i in items if i["group"] == "game"}
    for g in saved:
        if g.get("id") and g["id"] not in have:
            items.append(dict(g, ended=True))
            have.add(g["id"])
    out["counts"]["game"] = len(have)
    return [i for i in items if i["group"] == "game"]

