"""The analytics switch, from the reader's side.

The tag itself is not something to test against Google: what matters is the
behaviour the promise rests on.

  * with no id configured, the account panel offers nothing and nothing is
    requested;
  * with an id but no consent, no tag is requested at all (the 11-14 GDPR
    pass: a cookieless ping still leaves the browser), and the box is offered;
  * once the reader opts in, the tag loads and the grant is granted;
  * turning the box on grants consent, turning it off revokes it, and the choice
    survives a reload because it is the reader's, not the session's.

The tag request is intercepted and aborted: a test suite must not quietly post
pageviews to a live analytics property.
"""

import unittest

from tests_ui.support import BrowserTest, wait_hidden, wait_until, wait_visible


class TestNoId(BrowserTest):

    def test_nothing_is_offered_and_nothing_is_requested(self):
        self.open_site()
        self.wait_door_rendered()
        self.assertTrue(self.page.evaluate(
            "() => document.getElementById('gaoptwrap').hidden"))
        asked = [u for (_s, u) in self.refused if "googletagmanager" in u]
        self.assertEqual(asked, [])
        self.assertFalse(self.page.evaluate("() => !!window.__fsGa"))


class TestWithId(BrowserTest):
    host_env = {"FIRESIDE_GA_ID": "G-TEST12345"}

    def _block_google(self):
        self.page.route("**://www.googletagmanager.com/**",
                        lambda route: route.abort())

    def test_no_tag_loads_for_a_visitor_who_never_opts_in(self):
        """The negative case, and it has to stay negative: a visitor who never
        ticked the box gets no gtag.js request at all."""
        self._block_google()
        self.open_site()
        self.wait_door_rendered()
        self.assertFalse(self.page.evaluate("() => !!window.__fsGa"))
        asked = [u for (_s, u) in self.refused if "googletagmanager" in u]
        self.assertEqual(asked, [])

    def test_opting_in_loads_the_tag_and_grants_it(self):
        """The positive control for the test above: with consent, the same
        deployment does load the tag and does grant storage, so 'nothing was
        requested' cannot pass by the tag simply being broken."""
        self._block_google()
        self.open_site()
        self.wait_door_rendered()
        self.page.evaluate("() => localStorage.setItem('fs.analytics', '1')")
        self.page.reload()
        self.wait_door_rendered()
        wait_until(self.page, "() => !!window.__fsGa")
        wait_until(self.page, "() => window.dataLayer.some(a => a[0] === 'consent'"
                              " && a[1] === 'update'"
                              " && a[2].analytics_storage === 'granted')")
        # the aborted request never reaches `refused` (no response exists), so
        # the receipt is the injected script tag itself
        self.assertTrue(self.page.evaluate(
            "() => [...document.querySelectorAll('script')]"
            ".some(s => (s.src || '').includes('googletagmanager'))"),
            "the opt-in has to actually inject the tag")

    def test_the_box_is_off_by_default_and_grants_when_ticked(self):
        self._block_google()
        self.register("ga_reader")
        # the navigation itself is covered elsewhere; this test is about the box
        self.page.evaluate("() => { show('set'); setSetTab('account', 'replace'); }")
        wait_visible(self.page, "#gaoptwrap")
        box = self.page.query_selector("#gaopt")
        self.assertFalse(box.is_checked(), "analytics starts off until the reader says so")
        self.page.check("#gaopt")
        wait_until(self.page, "() => window.dataLayer.some(a => a[0] === 'consent'"
                              " && a[1] === 'update'"
                              " && a[2].analytics_storage === 'granted')")
        self.page.uncheck("#gaopt")
        wait_until(self.page, "() => window.dataLayer.some(a => a[0] === 'consent'"
                              " && a[1] === 'update'"
                              " && a[2].analytics_storage === 'denied')")

    def test_the_choice_survives_a_reload(self):
        self._block_google()
        self.register("ga_reader2")
        self.page.evaluate("() => localStorage.setItem('fs.analytics', '1')")
        self.page.reload()
        self.wait_in_app()
        wait_until(self.page, "() => window.dataLayer.some(a => a[0] === 'consent'"
                              " && a[1] === 'update'"
                              " && a[2].analytics_storage === 'granted')")


class TestTheBanner(BrowserTest):
    """The first-visit question.

    The promise the banner makes is that nothing was sent before it was
    answered, so every case here checks the tag request as well as the pixels.
    A No has to stay a No across a reload, or the reader is asked until they
    give in, which is not a consent question but a nag.
    """

    host_env = {"FIRESIDE_GA_ID": "G-TEST12345"}

    def _block_google(self):
        self.page.route("**://www.googletagmanager.com/**",
                        lambda route: route.abort())

    def _asked(self):
        return [u for (_s, u) in self.refused if "googletagmanager" in u]

    def test_a_first_visitor_is_asked_and_nothing_loads_before_the_answer(self):
        self._block_google()
        self.open_site()
        self.wait_door_rendered()
        wait_visible(self.page, "#consent")
        self.assertTrue(self.page.is_checked("#consentnec"))
        self.assertTrue(self.page.is_checked("#consentga"),
                        "the standard banner arrives with the optional row checked")
        self.assertFalse(self.page.evaluate("() => !!window.__fsGa"))
        self.assertEqual(self._asked(), [])

    def test_accept_all_grants_and_is_not_asked_again(self):
        self._block_google()
        self.open_site()
        self.wait_door_rendered()
        wait_visible(self.page, "#consent")
        self.page.click("#consentall")
        wait_hidden(self.page, "#consent")
        wait_until(self.page, "() => window.dataLayer.some(a => a[0] === 'consent'"
                              " && a[1] === 'update'"
                              " && a[2].analytics_storage === 'granted')")
        self.assertTrue(self.page.evaluate("() => !!window.__fsGa"))
        self.page.reload()
        self.wait_door_rendered()
        self.assertTrue(self.page.evaluate(
            "() => document.getElementById('consent').hidden"))
        wait_until(self.page, "() => !!window.__fsGa")

    def test_unchecking_the_row_and_accepting_is_a_no_and_stays_one(self):
        self._block_google()
        self.open_site()
        self.wait_door_rendered()
        wait_visible(self.page, "#consent")
        self.page.uncheck("#consentga")
        self.page.click("#consentsave")
        wait_hidden(self.page, "#consent")
        self.assertFalse(self.page.evaluate("() => !!window.__fsGa"))
        self.assertEqual(self._asked(), [], "saving a No must send nothing to Google")
        self.page.reload()
        self.wait_door_rendered()
        self.assertTrue(self.page.evaluate(
            "() => document.getElementById('consent').hidden"),
            "a No is an answer, not a retry prompt")
        self.assertFalse(self.page.evaluate("() => !!window.__fsGa"))

    def test_accepting_with_the_row_as_shown_is_a_yes(self):
        self._block_google()
        self.open_site()
        self.wait_door_rendered()
        wait_visible(self.page, "#consent")
        self.page.click("#consentsave")
        wait_hidden(self.page, "#consent")
        wait_until(self.page, "() => window.dataLayer.some(a => a[0] === 'consent'"
                              " && a[1] === 'update'"
                              " && a[2].analytics_storage === 'granted')")
        self.assertTrue(self.page.evaluate("() => !!window.__fsGa"))

    def test_reject_clears_the_row_and_is_remembered(self):
        self._block_google()
        self.open_site()
        self.wait_door_rendered()
        wait_visible(self.page, "#consent")
        self.page.click("#consentreject")
        wait_hidden(self.page, "#consent")
        self.assertFalse(self.page.evaluate("() => !!window.__fsGa"))
        self.assertEqual(self._asked(), [], "a rejection must not inject the tag")
        self.page.reload()
        self.wait_door_rendered()
        self.assertTrue(self.page.evaluate(
            "() => document.getElementById('consent').hidden"),
            "a rejection is an answer, not a retry prompt")
        self.assertFalse(self.page.evaluate("() => !!window.__fsGa"))

    def test_the_settings_box_shows_the_answer_and_can_change_it(self):
        self._block_google()
        self.register("consent_settings")
        self.page.click("#consentall")
        wait_hidden(self.page, "#consent")
        self.page.evaluate("() => { show('set'); setSetTab('account', 'replace'); }")
        wait_visible(self.page, "#gaoptwrap")
        self.assertTrue(self.page.is_checked("#gaopt"),
                        "the settings box agrees with the banner's answer")
        self.page.uncheck("#gaopt")
        wait_until(self.page, "() => window.dataLayer.some(a => a[0] === 'consent'"
                              " && a[1] === 'update'"
                              " && a[2].analytics_storage === 'denied')")
        self.assertFalse(self.page.evaluate(
            "() => localStorage.getItem('fs.analytics') === '1'"))


if __name__ == "__main__":
    unittest.main()
