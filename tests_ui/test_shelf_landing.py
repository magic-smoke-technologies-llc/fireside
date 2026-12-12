"""The landing is My Shelf, and the full collection is one named tap away.

Two spaces over one collection, so the only way to know which one a reader got
is to read the page after its script ran. The claim: a signed-in reader lands on
My Shelf (resume, recent, a capped shelf) without the tools that only make sense
over hundreds of books, and "All of it" opens Library with those tools and the
collection heading. Chris, 12-12.
"""

import unittest

from tests_ui.support import BrowserTest, wait_until, wait_visible


class TestShelfLanding(BrowserTest):

    def landing_tab(self):
        return self.page.evaluate(
            "() => (document.querySelector('#tabs button.on') || {}).dataset"
            "  ? document.querySelector('#tabs button.on').dataset.v : ''")

    def test_a_reader_lands_small_and_the_library_is_one_tap_away(self):
        self.register("ui_landing")
        # one real book, so the difference between the spaces is visible at all
        self.page.click("#addbtn")
        wait_visible(self.page, "#exbtn")
        self.page.click("#exbtn")
        self.wait_library(1)

        self.page.click("#tabs button[data-v='shelf']")
        wait_until(self.page, "() => !!document.querySelector('#v-lib.on')")
        wait_until(self.page, "() => document.querySelector('#shelflabel')"
                              ".textContent.trim() === 'My shelf'")
        self.assertEqual(self.landing_tab(), "shelf")
        self.assertTrue(self.page.evaluate(
            "() => document.body.classList.contains('shelfspace')"))
        self.assertFalse(self.page.is_visible("#libtools"),
                         "search, sort and select belong to the whole collection")
        self.assertFalse(self.page.is_visible("#libmore"))
        self.assertTrue(self.page.is_visible("#liballbtn"))
        self.assertTrue(self.page.is_visible("#addbtn"))
        self.assertEqual(len(self.shelf()), 1, "the shelf itself still shows the books")

        self.page.click("#liballbtn")
        wait_until(self.page, "() => document.querySelector('#shelflabel')"
                              ".textContent.trim() === 'My library'")
        self.assertEqual(self.landing_tab(), "lib")
        self.assertTrue(self.page.is_visible("#libtools"))
        self.assertFalse(self.page.is_visible("#liballbtn"))
        self.assertFalse(self.page.evaluate(
            "() => document.body.classList.contains('shelfspace')"))
        self.assert_no_page_errors()

    def test_back_returns_to_the_space_left_behind(self):
        """One section holds both spaces, so a wrong history entry would make
        Back a no-op instead of a return."""
        self.register("ui_landing_back")
        self.page.click("#addbtn")
        wait_visible(self.page, "#exbtn")
        self.page.click("#exbtn")
        self.wait_library(1)
        self.page.click("#tabs button[data-v='shelf']")
        wait_until(self.page, "() => document.querySelector('#shelflabel')"
                              ".textContent.trim() === 'My shelf'")
        self.page.click("#liballbtn")
        wait_until(self.page, "() => document.querySelector('#shelflabel')"
                              ".textContent.trim() === 'My library'")
        self.page.go_back()
        wait_until(self.page, "() => document.querySelector('#shelflabel')"
                              ".textContent.trim() === 'My shelf'")
        self.assert_no_page_errors()


if __name__ == "__main__":
    unittest.main()
