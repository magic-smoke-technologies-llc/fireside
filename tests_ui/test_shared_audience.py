"""Sharing a voice server with named people, from the page.

The picker is the only place the choice is made, so this drives it: it has to
list the accounts, keep the key off the page, and post exactly the people
chosen. Then the other half of the claim: the person it was shared with sees
the server and can switch it on, and never sees the picker.
"""

import unittest

from tests_ui.support import BrowserTest, cookie_jar, wait_until, wait_visible

SECOND = {"username": "megvu", "password": "bench-correction-1",
          "email": "megvu@example.test"}


class TestSharedAudience(BrowserTest):

    def _voice_tab(self):
        self.page.click("#avatar")
        self.page.click("#menuset")
        self.page.click("#settabs button[data-p='voice']")
        wait_visible(self.page, "#v-set .setpanel[data-p='voice']")

    def _tower(self, jar):
        st, out = self.host.request("/connections", method="POST", cookies=jar,
                                    body={"provider": "local", "label": "Tower",
                                          "scope": "system", "data": {}})
        self.assertEqual(st, 200, out)
        return out["id"]

    def test_the_admin_names_who_can_use_a_shared_server(self):
        self.register("boss")
        self.wait_in_app()
        jar = cookie_jar(self.context)
        st, out = self.host.request("/auth/local/register", method="POST", body=SECOND)
        self.assertEqual(st, 200, out)
        cid = self._tower(jar)

        self.page.reload(); self.wait_in_app(); self._voice_tab()
        wait_until(self.page, "() => !!document.querySelector('#conns .conncard')")
        btn = self.page.query_selector("#conns button:has-text('Shared with everyone')")
        self.assertIsNotNone(btn, "an un-narrowed shared server says everyone")
        btn.click()
        wait_visible(self.page, "#aud_" + cid)
        box = self.page.inner_text("#aud_" + cid)
        # The account label is uppercased by the form style (label{text-transform}),
        # so assert the control that carries the name, not the rendered casing.
        self.assertIsNotNone(
            self.page.query_selector("#aud_%s input[value='local:megvu']" % cid),
            "the picker lists the second account")
        self.assertNotIn("secret", box.lower())
        # everyone, then megvu alone
        self.page.click("#aud_%s input[type=checkbox] >> nth=0" % cid)
        self.page.check("#aud_%s input[value='local:megvu']" % cid)
        self.page.click("#aud_%s button:has-text('Save')" % cid)
        wait_until(self.page, "() => document.querySelector('#conns').innerText"
                              ".includes('Shared with 1 person')")
        st, out = self.host.request("/connections", cookies=jar)
        self.assertEqual(st, 200, out)
        card = next(c for c in out["connections"] if c["id"] == cid)
        self.assertEqual(card["shared_with"], ["local:megvu"])

    def test_the_named_person_sees_it_and_never_the_picker(self):
        self.register("boss")
        self.wait_in_app()
        jar = cookie_jar(self.context)
        self.host.request("/auth/local/register", method="POST", body=SECOND)
        cid = self._tower(jar)
        st, out = self.host.request("/connections", method="POST", cookies=jar,
                                    body={"id": cid, "scope": "system",
                                          "shared_with": ["local:megvu"]})
        self.assertEqual(st, 200, out)
        self.sign_out()
        self.sign_in("megvu")
        self._voice_tab()
        wait_until(self.page, "() => !!document.querySelector('#conns .conncard')")
        card = self.page.inner_text("#conns")
        self.assertIn("Tower", card)
        self.assertNotIn("Shared with everyone", card)
        # she gets the use-for-me switch and no admin controls
        self.assertEqual(len(self.page.query_selector_all("#conns .useme")), 1)
        self.assertIsNone(self.page.query_selector("#conns button:has-text('Shared with')"))


if __name__ == "__main__":
    unittest.main()
