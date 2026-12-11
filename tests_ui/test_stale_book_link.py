"""A #/play/<id> link to a book that is not on the shelf.

The address outlives the shelf (a notice, a bookmark, a message from someone
else), so it can name a book that was deleted or was never the reader's. The
host answers 404 for both, on purpose, so the page has to treat it as a place
that is gone: back to the shelf, one quiet line, and no error raised on the
bell. The alternative is what this test was written against, where a dead link
shook the bell and stacked "no such book" toasts over the library.
"""

import unittest

from tests_ui.support import BrowserTest, wait_until


class TestStaleBookLink(BrowserTest):

    def test_a_link_to_a_book_that_is_gone_lands_on_the_shelf(self):
        self.register("stale_link")
        self.wait_in_app()
        self.page.evaluate("() => { location.hash = '#/play/never-here'; }")
        wait_until(self.page, "() => location.hash === '#/library'")
        wait_until(self.page, "() => !!document.querySelector('#v-lib.on')")
        self.page.wait_for_timeout(400)      # let the refused /progress report in
        self.assertIn("no longer on your shelf", self.page.text_content("#rtext") or "")
        self.assertNotIn("alert", self.page.get_attribute("#bell", "class") or "")
        self.assert_no_page_errors(allow_console=("/progress?user=",))


if __name__ == "__main__":
    unittest.main()
