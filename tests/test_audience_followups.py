"""Follow-ups to naming who a shared voice server is for (#335).

The audience list is a security rule, so every place that reaches a server has
to honour it, and every place that forgets an account has to forget it from the
list too. Each class below is one gap a review found:

- a share the server refuses must leave the row exactly as it was;
- erasing (or deleting) leaves no id behind in the audience table, and a list
  that names only accounts that are gone is not a list that hides the server;
- the sale connection and the free example are not offered to someone the
  admin left off the list;
- a render already queued is stopped from using a server its owner was taken
  off.
"""

import os
import tempfile
import unittest

from host import connections, erase, library, renderjob
from host.db import connect
from storage.local import LocalBackend
from tests.test_app_branches import Base


def _shared(conn, owner="admin", provider="sale", label="Tower", to=()):
    cid = connections.upsert(conn, owner, provider, label, {"api_key": "k"},
                             scope=connections.SYSTEM)
    if to:
        connections.set_audience(conn, cid, list(to))
    return cid


class TestARefusedShareChangesNothing(Base):
    def _personal(self):
        return connections.upsert(self.conn, "admin", "sale", "Mine",
                                  {"api_key": "k"})

    def _save(self, **body):
        body.setdefault("user", "admin")
        return self.app.connection_save({}, body)

    def _assert_untouched(self, cid):
        c = connections.get(self.conn, cid)
        self.assertEqual(c["scope"], connections.PERSONAL,
                         "a refused share left the server shared")
        self.assertEqual(c["shared_with"], [])
        self.assertNotIn(cid, [x["id"] for x in
                               connections.list_for(self.conn, "u1")])

    def test_an_unknown_account_leaves_a_personal_server_personal(self):
        cid = self._personal()
        s, out = self._save(id=cid, scope="system", shared_with=["local:gone"])
        self.assertEqual(s, 400, out)
        self._assert_untouched(cid)

    def test_a_list_of_non_strings_is_a_400_and_changes_nothing(self):
        cid = self._personal()
        s, out = self._save(id=cid, scope="system", shared_with=[{}])
        self.assertEqual(s, 400, out)
        self._assert_untouched(cid)

    def test_a_non_list_changes_nothing(self):
        cid = self._personal()
        s, out = self._save(id=cid, scope="system", shared_with="u1")
        self.assertEqual(s, 400, out)
        self._assert_untouched(cid)

    def test_a_refused_new_shared_server_is_not_created(self):
        before = self.conn.execute("SELECT COUNT(*) AS n FROM connections"
                                   ).fetchone()["n"]
        s, out = self._save(provider="sale", scope="system",
                            data={"api_key": "k"}, shared_with=["local:gone"])
        self.assertEqual(s, 400, out)
        after = self.conn.execute("SELECT COUNT(*) AS n FROM connections"
                                  ).fetchone()["n"]
        self.assertEqual(before, after)

    def test_a_good_share_still_lands_with_its_list(self):
        cid = self._personal()
        s, out = self._save(id=cid, scope="system", shared_with=["u2"])
        self.assertEqual(s, 200, out)
        c = connections.get(self.conn, cid)
        self.assertEqual((c["scope"], c["shared_with"]),
                         (connections.SYSTEM, ["u2"]))
        ids = lambda u: [x["id"] for x in connections.list_for(self.conn, u)]
        self.assertIn(cid, ids("u2"))
        self.assertNotIn(cid, ids("u1"))


class TestNoIdOutlivesItsAccount(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fireside-aud-")
        self.storage = LocalBackend(os.path.join(self.tmp, "blobs"))
        self.conn = connect(":memory:")
        for uid in ("admin", "u1", "u2"):
            library.create_user(self.conn, uid)

    def _rows(self, **where):
        k, v = next(iter(where.items()))
        return self.conn.execute(
            "SELECT * FROM connection_audience WHERE %s=?" % k, (v,)).fetchall()

    def test_erasing_an_account_takes_it_off_every_list(self):
        cid = _shared(self.conn, to=["u1"])
        erase.purge_user(self.conn, self.storage, "u1")
        self.assertEqual(self._rows(user_id="u1"), [],
                         "the erased account's id is still on a list")
        # with nobody left named, the server is everyone's again
        self.assertIn(cid, [c["id"] for c in
                            connections.list_for(self.conn, "u2")])

    def test_a_list_naming_only_gone_accounts_does_not_hide_the_server(self):
        # rows orphaned before the erase fix: the id names no account any more
        cid = _shared(self.conn)
        self.conn.execute("INSERT INTO connection_audience(connection_id,user_id)"
                          " VALUES(?,?)", (cid, "local:gone"))
        self.conn.commit()
        self.assertEqual(connections.get(self.conn, cid)["shared_with"], [])
        self.assertIn(cid, [c["id"] for c in
                            connections.list_for(self.conn, "u2")])
        self.assertTrue(connections.may_use(connections.get(self.conn, cid), "u2"))

    def test_deleting_a_server_drops_its_list(self):
        cid = _shared(self.conn, to=["u1"])
        connections.delete(self.conn, cid)
        self.assertEqual(self._rows(connection_id=cid), [])


class TestTheSaleIsOnlyForItsAudience(Base):
    def test_no_offer_for_someone_left_off_the_list(self):
        cid = _shared(self.conn, to=["u2"])
        self.app.sale_connection = {"connection_id": cid, "voice": "v"}
        self.assertEqual(self.app._sale_connection("u1"), (None, None, None))
        s, out = self.app.credits({}, {"user": "u1"})
        self.assertEqual(s, 200, out)
        self.assertIsNone(out["sale"])
        # the person on the list still gets the offer
        self.assertEqual(self.app._sale_connection("u2")[0], "sale")

    def test_no_free_example_voice_for_someone_left_off_the_list(self):
        cid = _shared(self.conn, to=["u2"])
        self.app.sale_connection = {"connection_id": cid, "voice": "v"}
        self.assertIsNone(self.app._example_voice("u1"))
        self.assertEqual(self.app._example_voice("u2")["connection_id"], cid)
        s, out = self.app.add_example_book({}, {"user": "u1", "render": True})
        self.assertEqual(s, 200, out)
        self.assertIsNone(out["example_voice"])
        self.assertNotIn("render_status", out)

    def test_an_admin_off_the_list_still_finds_it_by_provider(self):
        _shared(self.conn, to=["u2"])
        self.app.sale_connection = {"provider": "sale", "voice": "v"}
        self.assertEqual(self.app._sale_connection("admin")[0], "sale")
        self.assertEqual(self.app._sale_connection("u1"), (None, None, None))


class TestAQueuedRenderHonoursTheList(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        for uid in ("admin", "u1", "u2"):
            library.create_user(self.conn, uid)
        self.conn.execute("INSERT INTO admins(user_id,created_at) VALUES(?,?)",
                          ("admin", "2026-01-01"))
        self.conn.commit()

    def test_a_reader_taken_off_the_list_cannot_resolve_the_credential(self):
        cid = _shared(self.conn, to=["u2"])
        with self.assertRaises(RuntimeError):
            renderjob._cred(self.conn, "u1", "sale", cid)

    def test_the_named_reader_and_an_admin_still_can(self):
        cid = _shared(self.conn, to=["u2"])
        self.assertEqual(renderjob._cred(self.conn, "u2", "sale", cid),
                         {"api_key": "k"})
        self.assertEqual(renderjob._cred(self.conn, "admin", "sale", cid),
                         {"api_key": "k"})

    def test_someone_elses_personal_server_is_refused(self):
        cid = connections.upsert(self.conn, "u2", "sale", "theirs",
                                 {"api_key": "k"})
        with self.assertRaises(RuntimeError):
            renderjob._cred(self.conn, "u1", "sale", cid)


if __name__ == "__main__":
    unittest.main()
