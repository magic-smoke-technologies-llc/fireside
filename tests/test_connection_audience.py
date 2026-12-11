"""An admin can narrow a shared voice server to the people it is meant for.

Sharing used to be all or nothing: a system-scoped connection is visible to
every account on the server. The admin can now name people, and an empty list
keeps the old meaning of "everyone". These tests drive the real routes and the
real cookie sessions.

The rule that decides the security of this: the person who may use a server is
not the person who sees whose it is. A named reader can render through it and
still never sees the key or the list of other accounts.
"""

import json
import urllib.error

from tests.test_connections import ConnBase


class TestAudience(ConnBase):
    def _three(self):
        admin = self.browser(); a = self.signup(admin, "boss")
        cat = self.browser(); c = self.signup(cat, "cat")
        meg = self.browser(); m = self.signup(meg, "megvu")
        return (admin, a["user"]), (cat, c["user"]), (meg, m["user"])

    def _share(self, b, cid, **kw):
        body = {"id": cid, "scope": "system"}
        body.update(kw)
        try:
            return self.post(b, "/connections", body)
        except urllib.error.HTTPError as e:
            return json.loads(e.read())

    def _ids(self, b):
        return [c["id"] for c in self.get(b, "/connections")["connections"]]

    def test_only_named_people_see_a_narrowed_server(self):
        (admin, _), (cat, cat_uid), (meg, meg_uid) = self._three()
        cid = self.post(admin, "/connections",
                        {"provider": "fake", "label": "Tower",
                         "data": {"key": "SECRET"}})["id"]
        ok = self._share(admin, cid, shared_with=[cat_uid])
        self.assertTrue(ok.get("ok"), ok)
        self.assertIn(cid, self._ids(cat))
        self.assertNotIn(cid, self._ids(meg))
        # the person who may use it still never sees the secret or the names
        card = next(x for x in self.get(cat, "/connections")["connections"]
                    if x["id"] == cid)
        fields = {f["name"]: f for f in card["fields"]}
        self.assertTrue(fields["key"]["set"])
        self.assertEqual(fields["key"]["value"], "")
        self.assertNotIn("shared_with", card)
        # and an unnamed account cannot render or list voices through it
        bid = self.post(meg, "/import", {"kind": "upload", "filename": "x.epub"})["book_id"]
        for path, body in (("/render", {"book": bid, "connection_id": cid,
                                        "voice": "vv"}),
                           ("/voices", {"connection_id": cid})):
            try:
                self.post(meg, path, body)
                self.fail("megvu reached a server she was not given: %s" % path)
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 403, path)

    def test_an_empty_list_is_everyone(self):
        (admin, _), (cat, _), (meg, _) = self._three()
        cid = self.post(admin, "/connections",
                        {"provider": "fake", "label": "House", "scope": "system",
                         "data": {"key": "K"}})["id"]
        self.assertIn(cid, self._ids(meg))
        self.assertIn(cid, self._ids(cat))

    def test_the_admin_sees_the_names(self):
        (admin, _), (cat, cat_uid), (meg, _) = self._three()
        cid = self.post(admin, "/connections",
                        {"provider": "fake", "label": "Tower",
                         "scope": "system",
                         "data": {"key": "K"}})["id"]
        self._share(admin, cid, shared_with=[cat_uid])
        card = next(x for x in self.get(admin, "/connections")["connections"]
                    if x["id"] == cid)
        self.assertEqual(card["shared_with"], [cat_uid])
        people = {p["id"]: p for p in self.get(admin, "/connections")["people"]}
        self.assertEqual(people[cat_uid]["name"], "cat")
        # an ordinary account is not handed the roster
        self.assertNotIn("people", self.get(cat, "/connections"))

    def test_a_non_admin_cannot_name_people(self):
        (admin, _), (cat, cat_uid), (meg, meg_uid) = self._three()
        mine = self.post(cat, "/connections",
                         {"provider": "fake", "label": "Mine",
                          "data": {"key": "K"}})["id"]
        try:
            self.post(cat, "/connections",
                      {"id": mine, "scope": "system", "shared_with": [meg_uid]})
            self.fail("a non-admin shared a server with someone")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 403)
        self.assertNotIn(mine, self._ids(meg))

    def test_an_unknown_account_is_refused(self):
        (admin, _), _, _ = self._three()
        cid = self.post(admin, "/connections",
                        {"provider": "fake", "label": "Tower", "scope": "system",
                         "data": {"key": "K"}})["id"]
        try:
            self.post(admin, "/connections",
                      {"id": cid, "scope": "system", "shared_with": ["local:nobody"]})
            self.fail("an unknown account was accepted")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)
            self.assertIn("unknown account", json.loads(e.read())["error"])
        # nothing was written on the way to the refusal
        card = next(x for x in self.get(admin, "/connections")["connections"]
                    if x["id"] == cid)
        self.assertEqual(card["shared_with"], [])

    def test_unsharing_clears_the_list(self):
        (admin, _), (cat, cat_uid), (meg, _) = self._three()
        cid = self.post(admin, "/connections",
                        {"provider": "fake", "label": "Tower",
                         "data": {"key": "K"}})["id"]
        self._share(admin, cid, shared_with=[cat_uid])
        self._share(admin, cid, scope="personal")
        self.assertNotIn(cid, self._ids(cat))
        # sharing again with nobody named is everyone again, not the old list
        self._share(admin, cid, scope="system")
        self.assertIn(cid, self._ids(meg))
        card = next(x for x in self.get(admin, "/connections")["connections"]
                    if x["id"] == cid)
        self.assertEqual(card["shared_with"], [])


if __name__ == "__main__":
    import unittest
    unittest.main()
