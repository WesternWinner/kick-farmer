"""Update check: version compare, skip handling, caching (no network)."""
import unittest

import kickfarm
from kickfarm import updates


class Updates(unittest.TestCase):
    def setUp(self):
        self.saved = (kickfarm.__version__, kickfarm.REPO, updates._fetch)
        kickfarm.__version__, kickfarm.REPO = "1.0.0", "someone/kick-farmer"
        updates._state.update(checked=0.0, latest=None, url=None, error=None)
        self.calls = 0

        def fake():
            self.calls += 1
            return self.release
        self.release = ("1.1.0", "https://example/r")
        updates._fetch = fake

    def tearDown(self):
        kickfarm.__version__, kickfarm.REPO, updates._fetch = self.saved

    def test_newer_release_is_offered_until_skipped(self):
        i = updates.check()
        self.assertTrue(i["available"])
        self.assertEqual(i["latest"], "1.1.0")
        self.assertFalse(updates.info("")["skipped"])
        self.assertTrue(updates.info("1.1.0")["skipped"])
        self.assertTrue(updates.info("1.1.0")["available"])  # still shown in Settings
        self.release = ("1.2.0", "u")                       # a later version un-skips
        updates.check(force=True)
        self.assertFalse(updates.info("1.1.0")["skipped"])

    def test_same_or_older_is_not_offered(self):
        self.release = ("1.0.0", "u")
        self.assertFalse(updates.check()["available"])
        self.release = ("0.9.9", "u")
        self.assertFalse(updates.check(force=True)["available"])

    def test_checks_at_most_every_12_hours(self):
        updates.check()
        updates.check()
        self.assertEqual(self.calls, 1)
        updates.check(force=True)
        self.assertEqual(self.calls, 2)

    def test_offline_is_harmless(self):
        def boom():
            raise OSError("offline")
        updates._fetch = boom
        i = updates.check()
        self.assertFalse(i["available"])
        self.assertEqual(i["error"], "offline")

    def test_version_compare(self):
        self.assertGreater(updates.ver("v1.10.0"), updates.ver("1.9.9"))
        self.assertEqual(updates.ver("v2.0"), updates.ver("2.0"))


if __name__ == "__main__":
    unittest.main()
