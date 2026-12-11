"""An uploaded zip is read with a ceiling on what any one member may inflate to."""

import io
import unittest
import zipfile

from host import safezip


def make_zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return zipfile.ZipFile(io.BytesIO(buf.getvalue()))


class TestSafeZip(unittest.TestCase):
    def test_a_normal_member_reads_back(self):
        z = make_zip({"a.xml": b"<a/>"})
        self.assertEqual(safezip.read(z, "a.xml"), b"<a/>")

    def test_a_member_that_inflates_past_the_limit_is_refused(self):
        z = make_zip({"bomb.xml": b"0" * 50000})        # compresses to ~100 bytes
        with self.assertRaises(zipfile.BadZipFile):
            safezip.read(z, "bomb.xml", limit=1000)

    def test_a_member_exactly_at_the_limit_is_allowed(self):
        z = make_zip({"edge": b"x" * 1000})
        self.assertEqual(len(safezip.read(z, "edge", limit=1000)), 1000)

    def test_the_default_limit_is_read_when_called_not_when_defined(self):
        from unittest import mock
        z = make_zip({"m": b"y" * 5000})
        with mock.patch.object(safezip, "MEMBER_LIMIT", 100):
            with self.assertRaises(zipfile.BadZipFile):
                safezip.read(z, "m")

    def test_a_docx_whose_body_is_a_bomb_is_refused_not_parsed(self):
        from unittest import mock
        from host import docx_import
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as w:
            w.writestr("word/document.xml", b"<a>" + b"x" * 5000 + b"</a>")
        with mock.patch.object(safezip, "MEMBER_LIMIT", 100):
            with self.assertRaises(zipfile.BadZipFile):
                docx_import.extract(buf.getvalue())

    def test_a_missing_member_is_still_a_key_error(self):
        with self.assertRaises(KeyError):
            safezip.read(make_zip({"a": b"1"}), "nope")


def make_epub(spine_repeats):
    """An epub with one chapter that its spine lists `spine_repeats` times.

    The spine may name a manifest item as often as it likes, and each mention is
    another full read of the same member: a small file under the member limit
    multiplied into any total the writer wants.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as w:
        w.writestr("META-INF/container.xml",
                   '<container><rootfiles><rootfile full-path="content.opf"/>'
                   '</rootfiles></container>')
        w.writestr("content.opf",
                   '<package><metadata><dc:title>Loop</dc:title></metadata>'
                   '<manifest><item id="c1" href="c1.xhtml" '
                   'media-type="application/xhtml+xml"/></manifest>'
                   '<spine>' + '<itemref idref="c1"/>' * spine_repeats + '</spine>'
                   '</package>')
        w.writestr("c1.xhtml", "<html><body><h1>T</h1><p>%s</p></body></html>"
                   % ("word " * 2000))                 # ~10 KB, compresses to little
    return buf.getvalue()


class TestSafeZipTotal(unittest.TestCase):
    """Every member under the limit is not enough: the archive as a whole has a
    budget too, or one small member read over and over is the same bomb."""

    def test_members_each_under_the_limit_are_refused_past_the_total(self):
        z = make_zip({"a": b"a" * 600, "b": b"b" * 600})
        safezip.read(z, "a", limit=1000, total=1000)
        with self.assertRaises(zipfile.BadZipFile):
            safezip.read(z, "b", limit=1000, total=1000)

    def test_reading_the_same_member_again_counts_again(self):
        z = make_zip({"a": b"a" * 400})
        safezip.read(z, "a", total=1000)
        safezip.read(z, "a", total=1000)
        with self.assertRaises(zipfile.BadZipFile):
            safezip.read(z, "a", total=1000)

    def test_exactly_the_total_is_allowed(self):
        z = make_zip({"a": b"a" * 500, "b": b"b" * 500})
        safezip.read(z, "a", total=1000)
        self.assertEqual(len(safezip.read(z, "b", total=1000)), 500)

    def test_the_budget_belongs_to_one_archive(self):
        # Two uploads are two budgets: one book's reads never starve another's.
        data = {"a": b"a" * 800}
        safezip.read(make_zip(data), "a", total=1000)
        self.assertEqual(len(safezip.read(make_zip(data), "a", total=1000)), 800)

    def test_the_default_total_is_read_when_called_not_when_defined(self):
        from unittest import mock
        z = make_zip({"a": b"a" * 600})
        with mock.patch.object(safezip, "TOTAL_LIMIT", 1000):
            safezip.read(z, "a")
            with self.assertRaises(zipfile.BadZipFile):
                safezip.read(z, "a")

    def test_an_epub_whose_spine_repeats_one_chapter_is_refused(self):
        from unittest import mock
        from plugins.reader.epub.plugin import parse_epub
        with mock.patch.object(safezip, "TOTAL_LIMIT", 200 * 1024):
            # Read once, the book is fine under this budget...
            self.assertEqual(len(parse_epub(make_epub(1), "once.epub")["chapters"]), 1)
            # ...listed a hundred times, it unpacks to ~1 MB and is refused the
            # way a single oversized member is, which the import routes answer
            # with a 422.
            with self.assertRaises(zipfile.BadZipFile):
                parse_epub(make_epub(100), "loop.epub")


if __name__ == "__main__":
    unittest.main()
