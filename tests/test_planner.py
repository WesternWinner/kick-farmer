import unittest

from kickfarm.planner import (is_farmable, merge_campaigns, order_campaigns, rank_streams,
                              stream_ok, xp_stats)

NOW = 1_780_000_000.0  # fixed clock
ISO = "2026-06-{}T00:00:00Z"


def camp(cid, ends, rewards, cat=3, channels=(), starts="2026-01-01T00:00:00Z", connect=""):
    return {"id": cid, "name": cid, "status": "active", "starts_at": starts, "ends_at": ends,
            "category": {"id": cat, "name": "Fortnite", "slug": "fortnite"},
            "channels": [{"slug": s} for s in channels], "connect_url": connect,
            "rewards": [{"id": f"{cid}-r{i}", "name": f"r{i}", "required_units": u}
                        for i, u in enumerate(rewards)]}


class Planner(unittest.TestCase):
    def setUp(self):
        self.camps = [camp("late", "2026-12-30T00:00:00Z", [60, 120]),
                      camp("soon", "2026-12-02T00:00:00Z", [30]),
                      camp("old", "2020-01-01T00:00:00Z", [30]),
                      camp("linked", "2026-12-20T00:00:00Z", [30], connect="https://x")]
        self.prog = [{"id": "late", "progress_units": 70, "user_app_connected": True,
                      "rewards": [{"id": "late-r0", "claimed": True, "progress": 1},
                                  {"id": "late-r1", "claimed": False, "progress": 0.58}]},
                     {"id": "linked", "progress_units": 30, "user_app_connected": False,
                      "rewards": [{"id": "linked-r0", "claimed": False, "progress": 1}]}]

    def merged(self):
        return {c["id"]: c for c in merge_campaigns(self.camps, self.prog, now=NOW)}

    def test_merge_drops_ended_and_computes_remaining(self):
        m = self.merged()
        self.assertNotIn("old", m)
        self.assertEqual(m["late"]["units"], 70)
        self.assertEqual(m["late"]["remaining"], 50)
        self.assertTrue(m["late"]["rewards"][0]["claimed"])
        self.assertTrue(m["linked"]["rewards"][0]["claimable"])
        self.assertIs(m["linked"]["linked"], False)

    def test_farmable_rules(self):
        m = self.merged()
        self.assertTrue(is_farmable(m["late"], {}))
        self.assertFalse(is_farmable(m["late"], {"disabled": ["late"]}))
        self.assertFalse(is_farmable(m["linked"], {}), "0 minutes left -> nothing to farm")
        m["linked"]["remaining"] = 5
        self.assertFalse(is_farmable(m["linked"], {"skip_unlinked": True}))
        self.assertTrue(is_farmable(m["linked"], {}))

    def test_priority_then_ending_soonest(self):
        cs = list(self.merged().values())
        self.assertEqual([c["id"] for c in order_campaigns(cs, [])][:2], ["soon", "linked"])
        self.assertEqual(order_campaigns(cs, ["late"])[0]["id"], "late")

    def test_rank_streams(self):
        streams = [
            {"title": "chill", "viewer_count": 900, "channel": {"slug": "Big"}, "category": {"id": 3}},
            {"title": "DROPS ON!", "viewer_count": 50, "channel": {"slug": "small"}, "category": {"id": 3}},
            {"title": "x", "viewer_count": 9999, "channel": {"slug": "other"}, "category": {"id": 4}},
            {"title": "x", "viewer_count": 500, "channel": {"slug": "bad"}, "category": {"id": 3}},
        ]
        self.assertEqual(rank_streams(streams, 3, ["bad"]), ["small", "big"])
        self.assertEqual(rank_streams(streams, 3, [], allowed=["BIG"]), ["big"])

    def test_stream_ok(self):
        info = {"livestream": {"is_live": True, "categories": [{"id": 3}]}}
        self.assertTrue(stream_ok(info, 3))
        self.assertFalse(stream_ok(info, 13))
        self.assertTrue(stream_ok(info, None))
        self.assertFalse(stream_ok({"livestream": None}, None))

    def test_xp_stats(self):
        s = [{"ts": NOW - 3600 + i * 300, "level": 5, "total_xp": 1000 + i * 10, "progress_xp": 100,
              "xp_to_next_level": 240} for i in range(13)]
        st = xp_stats(s, NOW)
        self.assertAlmostEqual(st["rate_1h"], 120.0)
        self.assertAlmostEqual(st["eta_next_s"], 7200.0)



class Timestamps(unittest.TestCase):
    def test_kick_time_formats(self):
        from kickfarm.planner import parse_ts
        base = parse_ts("2026-10-25T10:02:53Z")
        self.assertAlmostEqual(parse_ts("2026-10-25T10:02:53.78619Z"), base + 0.78619, places=4)
        self.assertAlmostEqual(parse_ts("2026-10-25T10:02:53.7Z"), base + 0.7, places=4)
        self.assertAlmostEqual(parse_ts("2026-10-25T10:02:53.123456789Z"), base + 0.123456, places=4)
        self.assertEqual(parse_ts("2026-10-25T10:02:53+00:00"), base)
        self.assertIsNone(parse_ts("soon"))


if __name__ == "__main__":
    unittest.main()
