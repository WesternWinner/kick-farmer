"""Engine switching logic against a fake Kick API (no network)."""
import asyncio
import os
import tempfile
import time
import unittest

os.environ["KICKFARM_DATA"] = tempfile.mkdtemp()

from kickfarm import engine as eng  # noqa: E402


class FakeWatcher:
    def __init__(self, api, slug, cid, lid, interval):
        self.slug, self.lid, self.auth_failed = slug, lid, False

    def start(self):
        pass

    async def stop(self):
        pass

    def status(self):
        return {}


class FakeAPI:
    token = "t"

    def __init__(self):
        self.live = {}       # slug -> (category_id, livestream_id)
        self.claimed = []

    def info(self, slug):
        if slug not in self.live:
            return {"id": 1, "livestream": None}
        cat, lid = self.live[slug]
        return {"id": hash(slug) % 1000, "livestream": {"id": lid, "is_live": True,
                "categories": [{"id": cat, "name": f"cat{cat}"}]}}

    async def channel_info(self, slug):
        return self.info(slug)

    async def live_in_category(self, cat, limit=30):
        return [{"title": "", "viewer_count": 10, "channel": {"slug": s}, "category": {"id": c}}
                for s, (c, _) in self.live.items() if c == cat]

    async def followed_live(self):
        return []

    async def top_live(self, n=10):
        return [{"channel": {"slug": s}} for s in self.live]

    async def claim_drop(self, rid, cid):
        self.claimed.append(rid)

    async def drops_progress(self):
        return []


def campaign(cid, cat, units=0, req=60):
    return {"id": cid, "name": cid, "status": "active", "started": True, "starts_at": None,
            "ends_at": time.time() + 86400, "category": {"id": cat, "name": f"cat{cat}"},
            "channels": [], "connect_url": "", "linked": None, "units": units,
            "remaining": max(0, req - units), "complete": units >= req,
            "rewards": [{"id": cid + "-r", "name": "r", "required": req, "claimed": False,
                         "claimable": units >= req, "progress": units / req}]}


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class EngineSwitching(unittest.TestCase):
    def setUp(self):
        eng.Watcher = FakeWatcher
        self.e = eng.Engine()
        self.api = FakeAPI()
        self.e.api = self.api
        self.e.settings.update(priority=["A", "B"], disabled=[], idle_watch=True)
        self.e.campaigns = [campaign("A", 1), campaign("B", 2)]

    def test_picks_highest_priority_live_campaign(self):
        self.api.live = {"b1": (2, 10)}
        run(self.e.ensure_target())
        self.assertEqual(self.e.target["campaign_id"], "B")
        # A goes live -> preempts B on the next search
        self.api.live["a1"] = (1, 20)
        self.e.last_search = 0
        run(self.e.ensure_target())
        self.assertEqual((self.e.target["slug"], self.e.status), ("a1", "farming"))

    def test_category_change_and_stream_end_switch(self):
        self.api.live = {"a1": (1, 20), "a2": (1, 21)}
        run(self.e.ensure_target())
        first = self.e.target["slug"]
        other = "a2" if first == "a1" else "a1"
        self.api.live[first] = (99, 20)   # streamer changed category
        run(self.e.ensure_target())
        self.assertEqual(self.e.target["slug"], other)
        del self.api.live[other]          # stream ended, nothing else live -> idle watch
        run(self.e.ensure_target())
        self.assertEqual(self.e.target["slug"], first)
        self.assertIsNone(self.e.target["campaign_id"])
        self.assertEqual(self.e.status, "watching")

    def test_restarted_stream_reconnects(self):
        self.api.live = {"a1": (1, 20)}
        run(self.e.ensure_target())
        self.api.live["a1"] = (1, 30)
        run(self.e.ensure_target())
        self.assertEqual(self.e.target["livestream_id"], 30)

    def test_stall_blocks_stream(self):
        self.api.live = {"a1": (1, 20), "a2": (1, 21)}
        run(self.e.ensure_target())
        slug = self.e.target["slug"]
        self.e.target["since"] -= eng.STALL_AFTER + 60
        self.e.unit_marks["A"] = (0, time.time() - eng.STALL_AFTER - 60)
        run(self.e.ensure_target())
        self.assertIn(slug, self.e.blocked)
        self.assertNotEqual(self.e.target["slug"], slug)

    def test_stalled_campaign_stays_in_rotation(self):
        # Kick doesn't credit some channels: keep trying the campaign's other streams
        self.api.live = {"a1": (1, 20), "a2": (1, 21), "a3": (1, 22), "b1": (2, 10)}
        seen = []
        for _ in range(3):
            run(self.e.ensure_target())
            self.assertEqual(self.e.target["campaign_id"], "A")
            seen.append(self.e.target["slug"])
            self.e.target["since"] -= eng.STALL_AFTER + 60
            self.e.unit_marks["A"] = (0, time.time() - eng.STALL_AFTER - 60)
        self.assertEqual(sorted(seen), ["a1", "a2", "a3"])   # a new channel each time
        run(self.e.ensure_target())                           # all of A's channels skipped
        self.assertEqual(self.e.target["campaign_id"], "B")
        self.assertIn("A", [c["id"] for c in self.e.farmable()])
        self.assertIn("3 channels in a row", self.e.events[-2]["msg"] + self.e.events[-3]["msg"])

    def test_activity_survives_restart(self):
        self.e.event("hello from before the restart", kind="stream")
        again = eng.Engine()
        self.assertEqual(again.events[-1]["msg"], "hello from before the restart")
        self.assertEqual(again.events[-1]["kind"], "stream")

    def test_disabled_and_completed_campaigns_are_skipped(self):
        self.api.live = {"a1": (1, 20), "b1": (2, 10)}
        self.e.settings["disabled"] = ["A"]
        run(self.e.ensure_target())
        self.assertEqual(self.e.target["campaign_id"], "B")
        self.e.campaigns = [campaign("A", 1), campaign("B", 2, units=60)]
        run(self.e._claim_drops())
        self.assertEqual(self.api.claimed, ["B-r"])

    def test_sign_out_forgets_browser_login(self):
        prof = eng.store.DATA / "browser-profile"
        prof.mkdir(parents=True, exist_ok=True)
        (prof / "Cookies").write_text("x")
        self.e.user = {"username": "someone"}
        run(self.e.logout())
        self.assertFalse(prof.exists())
        self.assertIsNone(self.e.api.token)
        self.assertEqual(self.e.status, "login_required")

    def _msgs(self):
        return [e["msg"] for e in self.e.events]

    def test_settings_changes_are_explained(self):
        camps = self.e.campaigns
        orig, eng.merge_campaigns = eng.merge_campaigns, lambda raw, prog: camps
        try:
            self.api.live = {"b1": (2, 10)}
            run(self.e.ensure_target())
            self.e.update_settings({"priority": ["B", "A"]})
            self.assertIn("You moved B to #1 in priority", self._msgs())
            run(self.e.ensure_target())
            self.assertIn("B is still your top campaign - staying on b1", self._msgs())
            self.e.update_settings({"priority": ["A", "B"]})
            self.assertIn("You moved A to #1 in priority", self._msgs())
            run(self.e.ensure_target())
            self.assertEqual(self.e.target["slug"], "b1")
            self.assertIn("Staying on b1 (B): no live stream right now earns A", self._msgs()[-1])
            self.assertIn("A", self.e.no_stream)
            n = len(self.e.events)
            self.e.last_search = 0
            run(self.e.ensure_target())             # later searches stay quiet
            self.assertEqual(len(self.e.events), n)
            self.e.update_settings({"disabled": ["B"]})
            self.assertIn("You turned off B", self._msgs())
            run(self.e.ensure_target())
            self.assertIn("Leaving b1: you turned off B", self._msgs())
        finally:
            eng.merge_campaigns = orig

    def test_other_device_on_same_account_is_detected(self):
        self.api.live = {"a1": (1, 20), "a2": (1, 21)}
        run(self.e.ensure_target())
        slug = self.e.target["slug"]
        self.e.target["since"] -= eng.STALL_AFTER + 60
        b = self.e.campaigns[1]                     # B (another game) gains progress twice
        now = time.time()
        self.e._check_elsewhere(b, now - 300)
        self.assertIsNone(self.e.other_device(now))  # once could be lag
        self.e._check_elsewhere(b, now)
        self.assertEqual(self.e.other_device(now)["campaign"], "B")
        self.assertEqual(self.e.events[-1]["kind"], "account")
        self.assertIn("Another device signed in to this Kick account", self.e.events[-1]["msg"])
        # A's lack of progress isn't the channel's fault: don't skip it
        self.e.unit_marks["A"] = (0, now - eng.STALL_AFTER - 60)
        run(self.e.ensure_target())
        self.assertEqual(self.e.target["slug"], slug)
        self.assertNotIn(slug, self.e.blocked)
        self.assertIn("crediting another device", self.e.events[-1]["msg"])
        self.assertIsNotNone(self.e.snapshot()["other_device"])

    def test_progress_from_the_watched_category_is_ours(self):
        self.api.live = {"b1": (2, 10)}
        self.e.settings["disabled"] = ["A", "B"]     # watching b1 for XP only
        run(self.e.ensure_target())
        self.assertIsNone(self.e.target["campaign_id"])
        self.e.target["since"] -= 3600
        for dt in (300, 0):
            self.e._check_elsewhere(self.e.campaigns[1], time.time() - dt)
        self.assertIsNone(self.e.other_device())
        self.e._check_elsewhere(self.e.campaigns[0], time.time() - 300)  # A: not this category
        self.e._check_elsewhere(self.e.campaigns[0], time.time())
        self.assertIsNotNone(self.e.other_device())

    def test_switching_recently_is_not_another_device(self):
        self.api.live = {"a1": (1, 20)}
        run(self.e.ensure_target())                 # just started: old stream's credit may trail in
        for dt in (300, 0):
            self.e._check_elsewhere(self.e.campaigns[1], time.time() - dt)
        self.assertIsNone(self.e.other_device())

    def tearDown(self):
        run(self.e._stop_watch())


if __name__ == "__main__":
    unittest.main()
