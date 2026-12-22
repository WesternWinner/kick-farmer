"""Claim modes, the de-duplicated wins list, idle channels and the unified inventory."""
import os
import tempfile
import time
import unittest

os.environ.setdefault("KICKFARM_DATA", tempfile.mkdtemp())

from kickfarm import engine as eng, inventory, store  # noqa: E402
from tests.test_engine import FakeAPI, FakeWatcher, campaign, run  # noqa: E402


class ChestAPI(FakeAPI):
    def __init__(self):
        super().__init__()
        self.chests, self.claimed_chests, self.boxed, self.unboxed = [], [], [], []

    async def challenges(self):
        return self.chests

    async def claim_challenge(self, cid):
        self.claimed_chests.append(cid)
        return {"data": {}}

    async def streak(self):
        return None

    async def boxed_rewards(self):
        return self.boxed

    async def mark_unboxed(self, ids):
        self.unboxed += ids
        self.boxed = []


def chest(name, ends_in, recurrence="daily"):
    now = time.time()
    return {"id": name, "name": name, "recurrence": recurrence, "status": "completed",
            "condition": {"progress": 60, "threshold": 60},
            "window": {"starts_at": "2026-12-18T00:00:00Z",
                       "ends_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + ends_in))}}


class ClaimModes(unittest.TestCase):
    def setUp(self):
        eng.Watcher = FakeWatcher
        self.e = eng.Engine()
        self.api = ChestAPI()
        self.e.api = self.api
        self.e.claimed_keys = set()
        self.e.wins.clear()

    def test_instant_claims_and_opens_once(self):
        self.e.settings["claim_mode"] = "instant"
        self.e.campaigns = [campaign("A", 1, units=60)]
        run(self.e._claim_drops())
        self.assertEqual(self.api.claimed, ["A-r"])
        # the prize box then gets opened: that's the same prize, not a second win
        self.api.boxed = [{"id": "b1", "display_label": "r", "type": "emote", "source_label": "A",
                           "thumbnail_url": "x.png", "rarity": "rare"}]
        run(self.e._unbox())
        self.assertEqual(len(self.e.wins), 1)
        w = self.e.wins[0]
        self.assertEqual((w["kind"], w["type"], w["image"], w["rarity"]), ("drop", "emote", "x.png", "rare"))

    def test_daily_chest_prize_replaces_chest_name(self):
        self.e.settings["claim_mode"] = "instant"
        self.api.chests = [chest("Daily Reward", 10 * 3600)]
        run(self.e._daily())
        self.api.boxed = [{"id": "b1", "display_label": "CigAro", "type": "emote",
                           "source_label": "Daily Reward", "thumbnail_url": "c.png"}]
        run(self.e._unbox())
        self.assertEqual([(w["name"], w["kind"]) for w in self.e.wins], [("CigAro", "daily")])

    def test_claimed_chest_names_its_prize(self):
        self.e.settings["claim_mode"] = "instant"
        winners = {"Daily Reward": {"id": "0", "watch_time": {"watch_time_minutes": 25}},
                   "Weekly Reward": {"id": "w1", "card_url": "x/Copege_Uncommon_card_89.png"}}
        self.api.chests = [chest("Daily Reward", 9000), chest("Weekly Reward", 9000, "weekly")]

        async def claim(cid):
            self.api.chests = [dict(c, status="claimed", claimed_at="2026-12-21T09:35:40Z",
                                    winner=winners[cid]) if c["id"] == cid else c for c in self.api.chests]
            return {"data": {"type": {"name": "level"}}}
        self.api.claim_challenge = claim
        run(self.e._daily())
        said = [e["msg"] for e in self.e.events if e["msg"].startswith("Claimed ")][-2:]
        xp = eng.history.XP_PER_MIN * 25
        self.assertEqual(sorted(said), [f"Claimed Daily Reward - won {xp:,} XP", "Claimed Weekly Reward - won Copege"])
        self.assertEqual(sorted(w["name"] for w in self.e.wins), ["Copege", "XP prize (Daily Reward)"])

    def test_backup_waits_until_just_before_expiry(self):
        self.e.settings["claim_mode"] = "backup"
        c = campaign("A", 1, units=60)
        c["ends_at"] = time.time() + 3 * 86400
        self.e.campaigns = [c]
        self.api.chests = [chest("Daily Reward", 5 * 3600), chest("Weekly Reward", 13 * 3600, "weekly")]
        run(self.e._claim_drops())
        run(self.e._daily())
        self.assertEqual((self.api.claimed, self.api.claimed_chests), ([], []))
        told = [e["msg"] for e in self.e.events if "ready to claim on Kick" in e["msg"]]
        self.assertEqual(len(told), 3)
        run(self.e._daily())  # said once, not every refresh
        self.assertEqual(len([e for e in self.e.events if "ready to claim on Kick" in e["msg"]]), 3)
        # close to the end: the farmer claims them
        c["ends_at"] = time.time() + eng.BACKUP_DROP_MARGIN - 60
        self.api.chests = [chest("Daily Reward", eng.BACKUP_CHEST_MARGIN - 60),
                           chest("Weekly Reward", eng.BACKUP_EVENT_MARGIN - 60, "weekly")]
        run(self.e._claim_drops())
        run(self.e._daily())
        self.assertEqual(self.api.claimed, ["A-r"])
        self.assertEqual(self.api.claimed_chests, ["Daily Reward", "Weekly Reward"])

    def test_backup_never_opens_prizes(self):
        self.e.settings["claim_mode"] = "backup"
        self.api.boxed = [{"id": "b1", "display_label": "x"}]
        self.api.level = lambda: _none()
        self.e.raw_campaigns = [{"id": "z"}]
        self.api.campaigns = lambda: _none()
        run(self.e.refresh(campaigns=False))
        self.assertEqual(self.api.unboxed, [])


async def _none():
    return {}


class OldSettings(unittest.TestCase):
    def test_two_switches_become_one_choice(self):
        for saved, mode in (({"auto_claim": True, "auto_unbox": True}, "instant"),
                            ({"auto_claim": False, "auto_unbox": False}, "backup"),
                            ({"auto_claim": True, "auto_unbox": False}, "backup"),
                            ({}, "instant"),
                            ({"claim_mode": "backup", "auto_claim": True}, "backup")):
            store.write_json("settings.json", saved)
            self.assertEqual(store.load_settings()["claim_mode"], mode, saved)
        store.write_json("settings.json", {})


class DoubledWins(unittest.TestCase):
    def test_level_wins_become_xp_prizes(self):
        wins = [{"ts": 10.0, "name": "level", "kind": "daily", "source": s, "image": None}
                for s in ("Daily Reward", "Weekly Reward")]
        self.assertEqual([w["name"] for w in eng.dedupe_wins(wins)],
                         ["XP prize (Daily Reward)", "XP prize (Weekly Reward)"])

    def test_old_doubles_are_merged(self):
        t = 1796095497.0
        wins = [  # newest first, as stored
            {"ts": t + 0.6, "name": "CigAro", "kind": "emote", "source": "Sunset Reward Case", "image": "c.png"},
            {"ts": t, "name": "Sunset Reward Case", "kind": "daily", "source": "Sunset Reward Case", "image": None},
            {"ts": t - 50, "name": "Navi Gang", "kind": "emote", "source": "NaviGang", "image": "n.png", "rarity": "rare"},
            {"ts": t - 52, "name": "Navi Gang", "kind": "drop", "source": "NaviGang", "image": None},
            {"ts": t - 9000, "name": "Navi Gang", "kind": "drop", "source": "NaviGang 2", "image": None},
        ]
        out = eng.dedupe_wins(wins)
        self.assertEqual([(w["name"], w["kind"]) for w in out],
                         [("CigAro", "daily"), ("Navi Gang", "drop"), ("Navi Gang", "drop")])
        self.assertEqual((out[1]["image"], out[1]["rarity"], out[1]["type"]), ("n.png", "rare", "emote"))


class IdleChannels(unittest.TestCase):
    def setUp(self):
        eng.Watcher = FakeWatcher
        self.e = eng.Engine()
        self.api = FakeAPI()
        self.e.api = self.api
        self.e.campaigns = []
        self.e.settings.update(idle_watch=True, idle_channels=["fav", "second"], disabled=[])

    def test_switches_to_preferred_channel_when_it_goes_live(self):
        self.api.live = {"popular": (5, 1)}
        run(self.e.ensure_target())
        self.assertEqual(self.e.target["slug"], "popular")
        self.api.live["second"] = (6, 2)
        self.e.last_idle_check = 0
        run(self.e.ensure_target())
        self.assertEqual(self.e.target["slug"], "second")
        self.api.live["fav"] = (7, 3)  # your first choice beats your second
        self.e.last_idle_check = 0
        run(self.e.ensure_target())
        self.assertEqual(self.e.target["slug"], "fav")
        self.e.last_idle_check = 0
        run(self.e.ensure_target())
        self.assertEqual(self.e.target["slug"], "fav")  # stays put

    def test_turning_idle_watch_off_stops_watching(self):
        self.api.live = {"popular": (5, 1)}
        run(self.e.ensure_target())
        self.e.settings["idle_watch"] = False
        run(self.e.ensure_target())
        self.assertIsNone(self.e.target)
        self.assertEqual(self.e.status, "idle")


class Inventory(unittest.TestCase):
    def test_one_list_without_duplicates(self):
        rewards = [{"id": "1", "display_label": "Navi Gang", "type": "emote", "source": "drops",
                    "source_label": "NaviGang", "rarity": "rare", "obtained_at": "2026-12-14T00:00:00Z"},
                   {"id": "2", "display_label": "Xmas Red", "type": "skin", "source": "gamification_reward_chest",
                    "source_label": "Christmas Reward Case", "rarity": "epic", "obtained_at": "2026-12-11T00:00:00Z"}]
        col = [{"id": "c1", "card_url": "x/Aloo_Uncommon_card_847f.png", "owned": True, "rarity": "uncommon", "type": "emote"},
               {"id": "c2", "card_url": "x/GOAT_Legendary_card_f80d.png", "owned": False, "rarity": "legendary", "type": "badge"}]
        camps = [{"name": "NaviGang", "category": {"name": "GTA"}, "ends_at": 1.0, "connect_url": "",
                  "rewards": [{"id": "r1", "name": "Navi Gang Emote", "claimed": True, "image": "n"}]},
                 {"name": "Rustmas", "category": {"name": "Rust"}, "ends_at": 2.0, "connect_url": "https://f",
                  "rewards": [{"id": "r2", "name": "Kick Locker", "claimed": True, "image": "l"},
                              {"id": "r3", "name": "Not yet", "claimed": False}]}]
        rewards.append({"id": "3", "display_label": "Aloo", "type": "emote", "source": "daily_rewards",
                        "source_label": "Daily Rewards", "rarity": "uncommon", "obtained_at": "2026-12-18T03:00:00Z"})
        out = inventory.build(rewards, col, camps,
                              [{"name": "Kick Locker", "ts": 5.0}])
        groups = sorted((i["group"], i["name"]) for i in out["items"])
        self.assertEqual(groups, [("collection", "Aloo"), ("collection", "GOAT"), ("game", "Kick Locker"),
                                  ("kick", "Aloo"), ("kick", "Navi Gang"), ("kick", "Xmas Red")])
        self.assertEqual(out["counts"], {"kick": 3, "game": 1})
        self.assertEqual((out["collection"]["owned"], out["collection"]["total"]), (1, 2))
        by = {(i["group"], i["name"]): i for i in out["items"]}
        # the collection card gets the date you won it; game drops the date the farmer claimed it
        self.assertEqual(by[("collection", "Aloo")]["date"], by[("kick", "Aloo")]["date"])
        self.assertIsNone(by[("collection", "GOAT")]["date"])
        self.assertEqual(by[("game", "Kick Locker")]["claimed_at"], 5.0)

    def test_game_drops_are_kept_after_kick_stops_listing_them(self):
        camp = [{"name": "Kick Off 2", "category": {"name": "Rust"}, "ends_at": 1.0, "connect_url": "https://f",
                 "rewards": [{"id": "r9", "name": "Kick Locker", "claimed": True, "image": "l"}]}]
        first = inventory.build([], [], camp, [])
        saved = inventory.keep_game_drops(first, [])
        later = inventory.build([], [], [], [])   # Kick no longer lists the campaign
        inventory.keep_game_drops(later, saved)
        self.assertEqual([(i["group"], i["name"]) for i in later["items"]], [("game", "Kick Locker")])
        self.assertEqual(later["counts"]["game"], 1)


if __name__ == "__main__":
    unittest.main()


class PrizeTest(unittest.TestCase):
    def test_xp_prize(self):
        from kickfarm.engine import prize_of
        ch = {"claimed_at": "2026-12-14T10:05:38Z", "winner": {
            "id": "00000000-0000-0000-0000-000000000000", "watch_time": {"watch_time_minutes": 600}}}
        p = prize_of(ch, [], [])
        self.assertEqual((p["kind"], p["xp"]), ("xp", 1200))

    def test_duplicate_item(self):
        from kickfarm.engine import prize_of
        ch = {"claimed_at": "2026-12-20T01:21:47Z", "consolation": {"watch_time_minutes": 25},
              "winner": {"id": "r1", "rarity": "common", "thumbnail_url": "x"}}
        owned = [{"reward_id": "r1", "display_label": "oop", "obtained_at": "2026-10-14T00:59:57Z"}]
        p = prize_of(ch, owned, [])
        self.assertEqual((p["name"], p["dupe"], p["xp"]), ("oop", True, 50))

    def test_new_item(self):
        from kickfarm.engine import prize_of
        ch = {"claimed_at": "2026-12-18T03:26:50Z", "winner": {"id": "r2", "rarity": "legendary"}}
        owned = [{"reward_id": "r2", "display_label": "GoldenK", "obtained_at": "2026-12-18T03:26:52Z"}]
        p = prize_of(ch, owned, [])
        self.assertEqual((p["name"], p["dupe"]), ("GoldenK", False))
        self.assertNotIn("xp", p)
