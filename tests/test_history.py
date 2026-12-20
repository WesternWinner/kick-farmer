"""History tab: per-day watch time, XP, level-ups, drops and rewards."""
import time
import unittest

from kickfarm import history as h


def at(day, hour=12):
    return time.mktime(time.strptime(f"{day} {hour}", "%Y-%m-%d %H"))


class History(unittest.TestCase):
    def test_xp_counts_from_yesterdays_last_reading(self):
        daily = {}
        for day, hour, xp, lv in [("2026-11-28", 9, 1000, 40), ("2026-11-28", 23, 3000, 40),
                                  ("2026-11-29", 0, 3010, 40), ("2026-11-29", 23, 5900, 41)]:
            h.add_xp(daily, {"ts": at(day, hour), "total_xp": xp, "level": lv})
        rows = {r["day"]: r for r in h.build(daily, [], days=None, now=at("2026-11-29", 23))["rows"]}
        self.assertEqual(rows["2026-11-28"]["xp"], 2000)          # first day: from first reading
        self.assertEqual(rows["2026-11-29"]["xp"], 2900)          # 5900 - 3000
        self.assertEqual(rows["2026-11-29"]["level_up"], 41)
        self.assertIsNone(rows["2026-11-28"]["level_up"])

    def test_gap_day_does_not_inflate_xp(self):
        daily = {}
        h.add_xp(daily, {"ts": at("2026-11-20"), "total_xp": 1000, "level": 40})
        h.add_xp(daily, {"ts": at("2026-11-25", 8), "total_xp": 9000, "level": 42})
        h.add_xp(daily, {"ts": at("2026-11-25", 20), "total_xp": 9500, "level": 42})
        rows = {r["day"]: r for r in h.build(daily, [], days=None, now=at("2026-11-25", 20))["rows"]}
        self.assertEqual(rows["2026-11-25"]["xp"], 500)           # not 8500 earned while off
        self.assertIsNone(rows["2026-11-25"]["level_up"])

    def test_watch_time_drops_rewards_and_totals(self):
        daily = {}
        h.add_watch(daily, at("2026-12-01", 10), 3600)
        h.add_watch(daily, at("2026-12-01", 11), 1800)
        wins = [{"ts": at("2026-12-01", 13), "name": "SunsetK", "kind": "drop"},
                {"ts": at("2026-12-01", 14), "name": "Sunset Reward Case", "kind": "daily"},
                {"ts": at("2026-12-01", 14), "name": "CigAro", "kind": "emote"}]
        out = h.build(daily, wins, days=7, now=at("2026-12-01", 15))
        today = out["rows"][0]
        self.assertTrue(today["today"])
        self.assertEqual(today["watched"], 5400)
        self.assertEqual(today["drops"], ["SunsetK"])
        self.assertEqual(sorted(today["rewards"]), ["CigAro", "Sunset Reward Case"])
        self.assertEqual((out["totals"]["drops"], out["totals"]["rewards"]), (1, 2))

    def test_range_and_prune(self):
        daily = {f"2026-11-{d:02d}": {"watched": 100} for d in range(1, 31)}
        self.assertEqual(len(h.build(daily, [], days=7, now=at("2026-11-30"))["rows"]), 7)
        self.assertEqual(len(h.build(daily, [], days=None, now=at("2026-11-30"))["rows"]), 30)
        h.prune(daily, now=at("2026-11-30") + (h.KEEP_DAYS - 10) * 86400)
        self.assertEqual(min(daily), "2026-11-20")  # keeps exactly KEEP_DAYS


if __name__ == "__main__":
    unittest.main()


class RewardXPTest(unittest.TestCase):
    def test_jumps_above_the_watch_rate_are_rewards(self):
        s = [{"ts": 1000 + i * 300, "total_xp": 100 + i * 10} for i in range(5)]
        s[3]["total_xp"] += 50          # a duplicate prize: +50 XP
        for x in s[4:]:
            x["total_xp"] += 50
        ev = h.reward_events(s)
        self.assertEqual([x for _, x in ev], [50])

    def test_gaps_and_normal_watching_are_ignored(self):
        s = [{"ts": 0, "total_xp": 0}, {"ts": 300, "total_xp": 12}, {"ts": 5000, "total_xp": 900}]
        self.assertEqual(h.reward_events(s), [])

    def test_build_reports_reward_share(self):
        day = h.day_of(1797700000)
        daily = {day: {"xp_start": 0, "xp_end": 3000, "level_start": 1, "level_end": 1, "xp_reward": 1200}}
        row = h.build(daily, [], days=None, now=1797700000)["rows"][0]
        self.assertEqual(row["xp_reward"], 1200)
