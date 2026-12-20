"""Several accounts: each has its own folder, list survives restarts, duplicates refused."""
import asyncio
import os
import tempfile
import unittest

os.environ.setdefault("KICKFARM_DATA", tempfile.mkdtemp())

from kickfarm import accounts, engine as eng, store  # noqa: E402


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class FakeMeAPI:
    def __init__(self, token=None):
        self.token = token

    async def me(self):
        return {"id": 7, "username": "same"}

    async def close(self):
        pass


class AccountsTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self._data = store.DATA
        store.DATA = accounts.store.DATA = type(self._data)(self.root)

        async def idle(_self):
            await asyncio.sleep(3600)
        self._run = eng.Engine.run
        eng.Engine.run = idle

    def tearDown(self):
        eng.Engine.run = self._run
        store.DATA = self._data

    def test_add_keeps_data_apart_and_remove_deletes_it(self):
        async def go():
            f = accounts.Farm()
            self.assertEqual(f.ids, ["main"])
            a = f.add()
            e = f.get(a)
            self.assertEqual(e.store.root, f.root / "accounts" / a)
            e.update_settings({"idle_channels": ["x"]})
            f.primary.update_settings({"idle_channels": ["y"]})
            self.assertEqual(store.Store(e.store.root).load_settings()["idle_channels"], ["x"])
            self.assertEqual(store.load_settings()["idle_channels"], ["y"])
            self.assertEqual(accounts.Farm().ids, ["main", a])  # remembered
            self.assertEqual([s["id"] for s in f.summary()], ["main", a])
            self.assertFalse(await f.remove("main"))
            self.assertTrue(await f.remove(a))
            self.assertFalse((f.root / "accounts" / a).exists())
            self.assertEqual(accounts.Farm().ids, ["main"])
            await f.stop_all()
        run(go())

    def test_same_kick_account_twice_is_refused(self):
        async def go():
            f = accounts.Farm()
            f.primary.user = {"id": 7, "username": "same"}
            a = f.add()
            orig = eng.KickAPI
            eng.KickAPI = FakeMeAPI
            try:
                with self.assertRaises(eng.DuplicateAccount):
                    await f.get(a).set_token("tok")
            finally:
                eng.KickAPI = orig
            self.assertIsNone(f.get(a).user)
            await f.stop_all()
        run(go())


if __name__ == "__main__":
    unittest.main()
