"""Two things the shelf said without meaning to.

1. Sorted by author, a one-off by an author who also writes series sat directly
   under that author's last series, reading as one more book of it. Cat, 12-12:
   "they are right under where the last series ends so it looks a bit
   misleading". The fix is a divider, and only where there is something above
   it to be confused with - an author whose books are all one-offs needs no
   line saying so.

2. A book file's own subject list arrives as tags the reader never chose, and
   the panel said "removing one hides it for good" while offering no way to do
   it. Each file tag is now a button. The claim here is the whole path: the
   chip goes, the host forgets the word, and a re-import cannot bring it back
   (that last half is the server's, proven in tests/test_tags.py; this test
   reads the rendered page and the host's own answer).
"""

import base64
import unittest

from tests_ui.support import BrowserTest, cookie_jar, wait_until, wait_visible


def _prose(title, extra=""):
    body = ("Chapter one\n\n"
            "%s walked into the shop with a broken radio and no plan. "
            "The owner looked at the case, then at the owner of the case, "
            "and said nothing for a while. %s\n\n"
            "Chapter two\n\n"
            "It was the kind of silence that costs more than advice, so the two "
            "of them got to work on it and did not stop until the light went."
            % (title, extra))
    return body


class TestShelfLooseAndTags(BrowserTest):

    def add_text_book(self, name, title):
        status, body = self.host.request(
            "/import", cookies=cookie_jar(self.context), method="POST",
            body={"kind": "upload", "filename": name + ".txt",
                  "data_b64": base64.b64encode(
                      _prose(title, name).encode()).decode()})
        self.assertEqual(status, 200, "the text book did not import: %r" % (body,))
        return body["book_id"]

    def set_author(self, book_id, author):
        status, body = self.host.request(
            "/book/meta", cookies=cookie_jar(self.context), method="POST",
            body={"book": book_id, "author": author})
        self.assertEqual(status, 200, "author would not save: %r" % (body,))

    def open_settings(self, book_id):
        self.page.evaluate("(id) => openBook(id)", book_id)
        wait_until(self.page, "() => !!book && book.id === %r" % book_id)
        self.page.evaluate("() => openSettings()")
        wait_visible(self.page, "#stitle")

    def test_a_loose_book_is_not_read_as_part_of_the_series_above_it(self):
        self.register("ui_loose")
        ser = self.add_text_book("vanguard1", "The Vanguard")
        loose = self.add_text_book("vanguard2", "A Quiet Year")
        alone = self.add_text_book("other1", "Something Else Entirely")

        self.set_author(ser, "Keira Marcos")
        self.set_author(loose, "Keira Marcos")
        self.set_author(alone, "Someone Else")

        status, body = self.host.request(
            "/series", cookies=cookie_jar(self.context), method="POST",
            body={"op": "create", "name": "The Vanguard"})
        self.assertEqual(status, 200, body)
        sid = body["series"][0]["id"]
        status, body = self.host.request(
            "/book/series", cookies=cookie_jar(self.context), method="POST",
            body={"book": ser, "series": sid})
        self.assertEqual(status, 200, body)

        # Every import after the first arrives off My Shelf now, so a test
        # about the library's sort puts its books on explicitly.
        self.put_on_shelf([ser, loose, alone])
        self.page.reload()
        self.wait_library(3)
        self.open_library()
        self.page.select_option("#libsort", "author")
        wait_until(self.page, "() => document.querySelectorAll('#shelf .libauth').length === 2")

        # Order inside Keira's bucket: author head, series head, the series'
        # book, the divider, then the one-off.
        seen = self.page.evaluate("""() => Array.from(document.querySelectorAll('#shelf > *')).map(
            el => el.className.indexOf('libauth') >= 0 ? 'author:' + el.textContent
                : el.className.indexOf('loosehd') >= 0 ? 'loose:' + el.textContent
                : el.className.indexOf('serieshd') >= 0 ? 'series'
                : el.className.indexOf('bk') >= 0 ? 'book'
                : 'other')""")
        self.assertIn("loose:Not in a series", seen,
                      "a one-off still reads as part of the series above it: %r" % (seen,))
        i_auth = seen.index("author:Keira Marcos · 2")
        i_loose = seen.index("loose:Not in a series")
        i_other = seen.index("author:Someone Else · 1")
        self.assertLess(i_auth, i_loose)
        self.assertLess(i_loose, i_other)
        self.assertEqual(seen.count("loose:Not in a series"), 1,
                         "an author with no series got a divider saying so: %r" % (seen,))
        self.assert_no_page_errors()

    def test_taking_a_book_off_the_shelf_leaves_it_in_the_library(self):
        """Cat, 12-12: the only way off the landing was Delete, and Delete took
        the book out of her series. Off the shelf has to be a view flag: the
        landing loses the row, the library keeps it, and Book settings can put
        it back."""
        self.register("ui_offshelf")
        keep = self.add_text_book("keep1", "Stays On The Shelf")
        off = self.add_text_book("off1", "Comes Off The Shelf")
        self.put_on_shelf([off])
        self.page.reload()
        self.wait_library(2)
        self.page.click("#tabs button[data-v='shelf']")
        wait_until(self.page, "() => document.querySelector('#shelflabel')"
                              ".textContent.trim() === 'My shelf'")
        self.assertEqual(len(self.shelf()), 2)

        self.open_settings(off)
        wait_visible(self.page, "#sshelfbtn")
        self.assertEqual(self.page.text_content("#sshelfbtn").strip(),
                         "Take off My Shelf")
        self.page.click("#sshelfbtn")
        wait_until(self.page, "() => document.querySelectorAll('#shelf .bk').length === 1")
        rows = {b["id"]: b for b in self.library_via_host()}
        keep_name = rows[keep]["name"]
        titles = [r["title"] for r in self.shelf()]
        self.assertEqual(titles, [keep_name], "the wrong book left the landing")
        self.assertEqual(self.page.text_content("#sshelfbtn").strip(),
                         "Put it back on My Shelf")

        # the library still holds both, and the row is the same row
        self.assertEqual(len(self.library_via_host()), 2)
        self.page.evaluate("() => { document.querySelector('#settingsdlg').hidden = true; }")
        self.page.click("#liballbtn")
        wait_until(self.page, "() => document.querySelector('#shelflabel')"
                              ".textContent.trim() === 'My library'")
        wait_until(self.page, "() => document.querySelectorAll('#shelf .bk').length === 2")

        self.open_settings(off)
        self.page.click("#sshelfbtn")
        wait_until(self.page, "() => document.querySelectorAll('#shelf .bk').length === 2")
        self.page.evaluate("() => { document.querySelector('#settingsdlg').hidden = true; }")
        self.page.click("#tabs button[data-v='shelf']")
        wait_until(self.page, "() => document.querySelector('#shelflabel')"
                              ".textContent.trim() === 'My shelf'")
        self.assertEqual(len(self.shelf()), 2)
        self.assert_no_page_errors()

    def put_on_shelf(self, ids, on=True):
        status, body = self.host.request(
            "/books/shelf", cookies=cookie_jar(self.context), method="POST",
            body={"books": ids, "on": on})
        self.assertEqual(status, 200, "shelf pick did not land: %r" % (body,))

    def test_a_picked_set_goes_on_the_shelf_from_the_library(self):
        """Cat, 12-13: "I'd rather it take the current one, then let me pick
        all the rest I want on there." The first import is on the shelf; the
        second is not; Select in the library puts a picked set on it."""
        self.register("ui_pickshelf")
        first = self.add_text_book("first1", "The First One")
        second = self.add_text_book("second1", "The Second One")
        self.page.reload()
        self.wait_library(1)
        self.page.click("#liballbtn")
        wait_until(self.page, "() => document.querySelector('#shelflabel')"
                              ".textContent.trim() === 'My library'")
        wait_until(self.page, "() => document.querySelectorAll('#shelf .bk').length === 2")
        self.page.click("#libselbtn")
        wait_visible(self.page, "#libselbar")
        self.page.click("#libselall")
        wait_until(self.page, "() => !document.querySelector('#libselon').disabled")
        self.page.click("#libselon")
        wait_until(self.page, "() => document.querySelector('#libselbar').hidden")
        rows = {b["id"]: b for b in self.library_via_host()}
        self.assertTrue(rows[first]["on_shelf"])
        self.assertTrue(rows[second]["on_shelf"], "the picked book stayed off the shelf")
        self.page.click("#tabs button[data-v='shelf']")
        wait_until(self.page, "() => document.querySelector('#shelflabel')"
                              ".textContent.trim() === 'My shelf'")
        wait_until(self.page, "() => document.querySelectorAll('#shelf .bk').length === 2")
        self.assert_no_page_errors()

    def test_a_file_tag_can_be_taken_off(self):
        self.register("ui_ftags")
        book_id = self.add_text_book("tagged", "A Tagged Book")
        status, body = self.host.request(
            "/tags", cookies=cookie_jar(self.context), method="POST",
            body={"book": book_id, "tag": "General", "source": "opf"})
        self.assertEqual(status, 200, body)

        self.page.reload()
        self.wait_library(1)
        self.open_settings(book_id)
        wait_visible(self.page, "#sfiletags .ftag")
        words = self.page.evaluate("() => Array.from(document.querySelectorAll('#sfiletags .ftag'))"
                                   ".map(el => el.textContent.replace('\\u00d7', '').trim())")
        self.assertEqual(words, ["general"], "the file tag is not shown as a word")

        self.page.click("#sfiletags .ftag")
        wait_until(self.page, "() => !document.querySelector('#sfiletags .ftag')")

        # The chip going is the page agreeing with itself. The host's answer is
        # the receipt: the tag is gone from the book, and remembered as hidden.
        host = [b for b in self.library_via_host() if b["id"] == book_id][0]
        self.assertEqual([t["tag"] for t in host["tags"]], [],
                         "the page dropped the chip and the host kept the tag")
        self.assertTrue(self.page.evaluate("() => document.querySelector('#sfiletags').hidden"))
        self.assert_no_page_errors()
