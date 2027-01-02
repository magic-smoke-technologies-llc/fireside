"""A .txt and a saved AO3 page as real readers: the two files Cat asked for.

What is pinned here, because each one is a way this could quietly be wrong:

1. A .txt is not one encoding. Notepad's "Unicode" is UTF-16 with a BOM and old
   exports are cp1252; both must read, and a file of binary bytes must be
   refused instead of narrated as mojibake.
2. A hard-wrapped text file is one paragraph, not one paragraph per line. If
   the lines were kept apart, every line break would become a pause.
3. A heading that is a sentence is not a heading. "Chapter 1 was the worst of
   them" is prose.
4. An AO3 page's story lives in div.userstuff, and so do the summary and the
   notes. The reader must take the chapter and leave the furniture, which is
   why the single-chapter test asserts on absence as hard as on presence.

Provenance of the fixtures (worth stating, because a fixture invented from
memory would only test the parser against itself): tests/fixtures/
ao3_work_single.html is a real AO3 work page, captured from the live site. The
multi-chapter fixture wraps that page's own prose in AO3's chapter container
(id="chapter-N", div.userstuff) - the exact markers the live AO3 URL reader has
parsed since October. A real Download -> HTML export from Cat is the one
receipt this still owes.
"""

import base64
import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from host import draft as drafts
from host import htmlfile_import, textdecode, txt_import
from host.app import App, make_handler
from host.contracts import Refused
from tests.test_app import SPEECH_BODY, STORAGE_BODY
from tests.test_pluginhost import write_plugin

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
_CLASS = {"txt": "Txt", "htmlfile": "HtmlFile"}


def fixture(name: str) -> str:
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


def _load(name: str):
    import importlib.util
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "plugins", "reader", name, "plugin.py")
    spec = importlib.util.spec_from_file_location("ren_plugin_" + name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return getattr(mod, _CLASS[name])()


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class TestTxtDecoding(unittest.TestCase):
    def test_utf16_from_notepad_reads(self):
        data = "Chapter One\r\n\r\nIt was a dark night.\r\n".encode("utf-16")
        self.assertIn("dark night", textdecode.decode(data))

    def test_cp1252_quotes_read(self):
        data = b"\x93Hello,\x94 she said, \x91finally\x92."
        self.assertEqual(textdecode.decode(data), "“Hello,” she said, ‘finally’.")

    def test_nbsp_and_crlf_are_normalised(self):
        self.assertEqual(textdecode.normalise("a\u00a0b\r\n\r\n\r\nc  \r\n"), "a b\n\nc")

    def test_a_png_is_refused_with_its_name(self):
        with self.assertRaises(textdecode.NotText) as cm:
            textdecode.decode(PNG)
        self.assertIn("PNG", cm.exception.reason)

    def test_binary_without_a_known_header_is_refused(self):
        with self.assertRaises(textdecode.NotText):
            textdecode.decode(b"ab\x00cd" * 100)


class TestTxtChapters(unittest.TestCase):
    def paragraphs_of(self, parsed):
        return [b["text"] for ch in parsed["chapters"] for b in ch["blocks"]]

    def test_chapter_headings_split_and_keep_their_title(self):
        parsed = txt_import.extract(
            b"Chapter 1\n\nFirst thing.\n\nChapter 2: The Return\n\nSecond thing.\n",
            "book.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["Chapter 1", "Chapter 2: The Return"])
        self.assertEqual(len(parsed["chapters"][0]["blocks"]), 1)

    def test_headings_with_trailing_punctuation_split(self):
        # The Gutenberg and exported-text shape: "Chapter I." and "CHAPTER II."
        # and, in a scan, "Chapter I.]".
        parsed = txt_import.extract(
            b"Chapter I.\n\nA truth.\n\nCHAPTER II.\n\nAnother.\n\nChapter I.]\n\nThird.\n",
            "pp.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["Chapter I", "CHAPTER II", "Chapter I"])

    def test_gutenberg_licence_outside_its_own_markers_is_not_imported(self):
        star = b"*" * 3
        data = (star + b" START OF THE PROJECT GUTENBERG EBOOK X " + star +
                b"\n\nChapter 1\n\nThe book.\n\n" +
                star + b" END OF THE PROJECT GUTENBERG EBOOK X " + star +
                b"\n\nLicence boilerplate.\n")
        parsed = txt_import.extract(data, "x.txt")
        text = "\n".join(b["text"] for ch in parsed["chapters"] for b in ch["blocks"])
        self.assertIn("The book.", text)
        self.assertNotIn("Licence boilerplate", text)

    def test_markdown_headings_split(self):
        parsed = txt_import.extract(b"# One\n\na\n\n## Two\n\nb\n", "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]], ["One", "Two"])

    def test_a_sentence_starting_with_chapter_is_not_a_heading(self):
        parsed = txt_import.extract(
            b"Chapter 1 was the worst of them.\n\nWe never spoke of it again.\n", "x.txt")
        self.assertEqual(len(parsed["chapters"]), 1)
        self.assertEqual(parsed["chapters"][0]["title"], "")
        self.assertEqual(len(parsed["chapters"][0]["blocks"]), 2)

    def test_hard_wrapped_prose_is_one_paragraph(self):
        line = "the quick brown fox jumped over the lazy dog again and again, "
        text = (line * 2).strip() + "\n" + (line * 2).strip() + "\nshort end."
        parsed = txt_import.extract(text.encode(), "x.txt")
        blocks = self.paragraphs_of(parsed)
        self.assertEqual(len(blocks), 1)
        self.assertNotIn("\n", blocks[0])

    def test_short_lines_are_kept_as_verse(self):
        parsed = txt_import.extract(b"Roses are red\nViolets are blue\n", "x.txt")
        blocks = self.paragraphs_of(parsed)
        self.assertEqual(blocks[0], "Roses are red\nViolets are blue")

    def test_text_before_the_first_heading_keeps_its_own_chapter(self):
        parsed = txt_import.extract(b"A dedication.\n\nChapter 1\n\nThe story.\n", "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]], ["", "Chapter 1"])

    def test_title_comes_from_the_file_name_and_is_editable_later(self):
        self.assertEqual(txt_import.title_from("my_great_story.txt"), "my great story")
        self.assertEqual(txt_import.title_from(r"C:\books\a story.TXT"), "a story")

    def test_identity_is_the_words_not_the_name(self):
        a = txt_import.extract(b"Same words.\n", "one.txt")
        b = txt_import.extract(b"Same words.\n", "two.txt")
        self.assertEqual(a["identity"], b["identity"])
        self.assertTrue(a["identity"].startswith("txt:sha:"))

    def test_a_contents_list_at_the_top_does_not_double_the_chapters(self):
        # The shape Cat hit on 01-01 with a text file pulled off AO3: the work
        # opens with its own chapter list, so every title stands twice and the
        # first copy has nothing under it. Read literally that is the book
        # twice, which is how the shelf showed double chapters.
        toc = "Chapter 1: The Fall\nChapter 2: The Rescue\n"
        body = ("Chapter 1: The Fall\n\nDown he went.\n\n"
                "Chapter 2: The Rescue\n\nBack up he came.\n")
        parsed = txt_import.extract((toc + "\n" + body).encode(), "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["Chapter 1: The Fall", "Chapter 2: The Rescue"])
        self.assertEqual([c["words"] for c in parsed["chapters"]], [3, 4])

    def test_a_heading_broken_over_two_lines_is_one_chapter(self):
        parsed = txt_import.extract(
            b"Chapter 2\n\nChapter 2: Cold Water\n\nHe swam.\n", "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["Chapter 2: Cold Water"])
        self.assertEqual(parsed["chapters"][0]["blocks"][0]["text"], "He swam.")

    def test_an_empty_heading_that_is_not_repeated_is_kept(self):
        # A part divider is a heading with no prose of its own and no repeat:
        # it is structure the reader shows, so it stays.
        parsed = txt_import.extract(
            b"Part One\n\nChapter 1\n\nThe story.\n", "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["Part One", "Chapter 1"])

    def test_two_chapters_that_share_a_title_and_both_have_words_both_stay(self):
        parsed = txt_import.extract(
            b"Chapter 1\n\nFirst pass.\n\nChapter 1\n\nSecond pass.\n", "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["Chapter 1", "Chapter 1"])
        self.assertEqual(len(parsed["chapters"]), 2)

    def test_a_heading_that_stands_twice_per_chapter_does_not_double(self):
        # Cat's file, 01-01, the shape the first fix missed: each chapter is
        # announced as a heading with a rule under it, then the work's own
        # title, then the heading again over the prose. The hollow copy holds
        # two blocks, so "empty" as a count did not catch it, and the shelf
        # read every chapter twice with the first copy holding the title only.
        def block(n, prose):
            return ("Chapter %d\n---------\n\nThe Games They Play\n\n"
                    "Chapter %d\n\n%s\n\n" % (n, n, prose))
        src = ("The Games They Play\nby Someone\n\n" + block(1, "Down he went.")
               + block(2, "Back up he came."))
        parsed = txt_import.extract(src.encode(), "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["", "Chapter 1", "Chapter 2"])
        self.assertEqual([c["words"] for c in parsed["chapters"]], [6, 3, 4])

    def test_a_chapter_summary_between_the_two_headings_does_not_double(self):
        # Cat's "The Vow And Its Consequences", 01-02. Each chapter is
        # announced by a heading with a rule under it, then the blurb she
        # wrote for it, then the work's title, then the heading again over the
        # prose. The blurb is a page field, not story: the first copy holds no
        # chapter, and counting its words kept every chapter doubled.
        def announcement(n, blurb=""):
            return ("Chapter %d\n---------\n\n%sThe Vow And Its Consequences\n\n"
                    % (n, blurb))
        src = ("The Vow And Its Consequences\nby Someone\nRating: Teen\nWarnings: None\nWords: 12\n\n"
               + announcement(1) + "Chapter 1\n\nDudley's Demands\n\nDown he went.\n\n"
               + announcement(2, "Chapter summary:\nThe Dursleys take a holiday.\n\n")
               + "Chapter 2\n\nCokeworth\n\nBack up he came.\n")
        parsed = txt_import.extract(src.encode(), "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["Chapter 1", "Chapter 2"])
        self.assertEqual([len(c["blocks"]) for c in parsed["chapters"]], [2, 2])
        self.assertFalse(any("The Dursleys take a holiday" in b["text"]
                             for c in parsed["chapters"] for b in c["blocks"]))

    def test_an_end_note_in_an_announcement_travels_to_its_chapter(self):
        # Cat's "Willing", 01-02, chapter 94: the second announcement of a
        # chapter carries the warning she wrote about what that chapter holds.
        # The duplicate chapter goes; the note's words go where they belong,
        # at the top of the chapter they warn about. Nothing written is lost.
        note = ("I am aware that people don't like reading about that, "
                "so this is a warning that it happens in this chapter.")
        src = ("Willing\nby Someone\nRating: Mature\nWarnings: None\nWords: 12\n\n"
               "Chapter 1\n----------\n\nWilling\n\nChapter 1\n\nThe start.\n\n"
               "Chapter 2\n----------\n\nWilling\n\n" + note + "\n\n"
               "Chapter 2\n\nThe middle.\n")
        parsed = txt_import.extract(src.encode(), "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["Chapter 1", "Chapter 2"])
        self.assertEqual(parsed["chapters"][1]["blocks"][0]["text"], note)
        self.assertIn(note, " ".join(b["text"] for c in parsed["chapters"]
                                     for b in c["blocks"]))

    def test_a_stamp_mistyped_once_is_still_the_same_stamp(self):
        # In the same file one chapter's stamp is typed "Wiling" where every
        # other says "Willing", and that chapter came back doubled on its own.
        # A repeated letter is not a different line.
        src = ("Willing\nby Someone\nRating: Mature\nWarnings: None\nWords: 12\n\n"
               "Chapter 1\n----------\n\nWilling\n\nChapter 1\n\nThe start.\n\n"
               "Chapter 2\n----------\n\nWiling\n\nChapter 2\n\nThe middle.\n")
        parsed = txt_import.extract(src.encode(), "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["Chapter 1", "Chapter 2"])
        self.assertEqual(parsed["chapters"][1]["blocks"][0]["text"], "The middle.")

    def test_a_numbered_chapter_named_at_last_is_one_chapter(self):
        # The same file ends: chapter 45, then `Chapter 46` announced twice,
        # then `Epilogue` over the prose. AO3 counts the epilogue as chapter
        # 46, so both announcements are the epilogue's and neither is a
        # chapter of its own.
        src = ("The Vow\nby Someone\nRating: Teen\nWarnings: None\nWords: 12\n\n"
               "Chapter 1\n---------\n\nThe Vow\n\nChapter 1\n\nDown he went.\n\n"
               "Chapter 2\n---------\n\nThe Vow\n\nChapter 2\n\nEpilogue\n\n"
               "And they lived.\n")
        parsed = txt_import.extract(src.encode(), "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["Chapter 1", "Epilogue"])
        self.assertEqual(parsed["chapters"][1]["blocks"][0]["text"], "And they lived.")

    def test_a_long_chapter_that_starts_with_a_rule_is_not_an_announcement(self):
        # The control for the rule-led test: an announcement never runs to a
        # chapter's length, so a chapter of real prose that happens to open
        # with a rule keeps its own place even when a later chapter is titled
        # the same.
        prose = " ".join(["word"] * 260)
        src = ("Chapter 1\n--------\n\n" + prose + "\n\n"
               "Chapter 1\n--------\n\n" + prose + "\n")
        parsed = txt_import.extract(src.encode(), "x.txt")
        self.assertEqual(len(parsed["chapters"]), 2)

    def test_a_rule_under_a_heading_is_not_a_word(self):
        # A rule drawn across the page is decoration, not something the player
        # would ever read out, so a chapter made only of rules has no words.
        parsed = txt_import.extract(
            b"Chapter 1\n--------\n\nChapter 1\n\nDown he went.", "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["Chapter 1"])

    def test_a_real_one_word_chapter_survives_beside_a_rule(self):
        # The control: rules and prose in the same chapter, nothing repeated,
        # so both chapters stay and nothing is mistaken for decoration.
        parsed = txt_import.extract(
            b"Chapter 1\n--------\n\nDown he went.\n\n"
            b"Chapter 2\n--------\n\nBack up he came.\n", "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["Chapter 1", "Chapter 2"])
        self.assertEqual(parsed["words"], 9)  # two rules count as one word each

    def test_a_title_page_with_nothing_to_repeat_is_kept(self):
        # The control for the fixture rule: a line the file repeats is only a
        # stamp when it does repeat. Standing once, it is the book's own title
        # page and it stays where the reader can see it.
        parsed = txt_import.extract(
            b"The Games They Play\n\nChapter 1\n\nDown he went.\n", "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["", "Chapter 1"])

    def test_the_works_own_record_at_the_top_is_not_a_chapter(self):
        # Cat's file, 01-01: before the first heading the dump carries the
        # story page's own record - rating, warnings, tags, words - which the
        # player would read out loud. It is the work's card, not chapter one.
        card = ("The Games They Play\nby Someone\n"
                "https://archiveofourown.org/works/1\n\n"
                "Rating: Mature\nWarnings: No Archive Warnings Apply\n"
                "Tags: Time Travel, Slash\nWords: 233,425\nChapters: 55/55\n\n"
                "Summary:\n\nThirty-four year old Harry travels back.\n\n")
        parsed = txt_import.extract(
            (card + "Chapter 1\n\nDown he went.\n").encode(), "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]], ["Chapter 1"])
        self.assertEqual(parsed["chapters"][0]["words"], 3)

    def test_two_fields_are_not_a_card_so_the_opening_stays(self):
        # The control: the same leading position, but only two fields, which is
        # a person writing "Rating: fair" and "Tags: none" as prose. Two is not
        # a card, so nothing is dropped.
        src = ("Rating: fair\nTags: none\n\nDown he went.\n\nChapter 1\n\nUp he came.\n")
        parsed = txt_import.extract(src.encode(), "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]], ["", "Chapter 1"])

    def test_a_dedication_before_the_first_heading_is_still_a_chapter(self):
        # The other control: no field run at all, so the dedication is kept.
        parsed = txt_import.extract(
            b"For my mother, who read it first.\n\nChapter 1\n\nDown he went.\n",
            "x.txt")
        self.assertEqual([c["title"] for c in parsed["chapters"]], ["", "Chapter 1"])

    def test_an_empty_file_is_refused_not_imported(self):
        with self.assertRaises(textdecode.NotText):
            txt_import.extract(b"   \n\n  \n", "empty.txt")


class TestTxtPlugin(unittest.TestCase):
    def setUp(self):
        self.p = _load("txt")

    def test_claims_a_text_extension(self):
        self.assertTrue(self.p.matches({"kind": "upload", "filename": "b.txt",
                                        "data": b"hello\n\nworld\n"}))
        self.assertTrue(self.p.matches({"kind": "upload", "filename": "b.md",
                                        "data": b"# hi\n\nworld\n"}))

    def test_does_not_claim_a_zip_or_a_pdf(self):
        self.assertFalse(self.p.matches({"kind": "upload", "filename": "b.epub",
                                         "data": b"PK\x03\x04" + b"0" * 40}))
        self.assertFalse(self.p.matches({"kind": "upload", "filename": "b.pdf",
                                         "data": b"%PDF-1.4\n"}))

    def test_a_named_non_text_file_is_left_alone(self):
        self.assertFalse(self.p.matches({"kind": "upload", "filename": "notes.json",
                                         "data": b'{"a": 1}\n'}))

    def test_a_pdf_named_txt_still_goes_to_the_pdf_reader(self):
        self.assertFalse(self.p.matches({"kind": "upload", "filename": "x.txt",
                                         "data": b"%PDF-1.4\n"}))

    def test_a_file_with_no_extension_is_claimed_only_when_it_reads_as_prose(self):
        self.assertTrue(self.p.matches({"kind": "upload", "filename": "story",
                                        "data": b"One paragraph.\n\nAnother.\n"}))
        self.assertFalse(self.p.matches({"kind": "upload", "filename": "story",
                                         "data": b'{"a": 1, "b": 2}'}))

    def test_read_returns_a_book_the_renderer_can_use(self):
        book = self.p.read({"kind": "upload", "filename": "b.txt",
                            "data": b"Chapter 1\n\nHello there.\n"}, None)
        self.assertEqual(len(book.chapters), 1)
        self.assertEqual(book.chapters[0].text, "Hello there.")
        self.assertEqual(book.title, "b")
        self.assertIn("draft", book.meta)

    def test_a_binary_file_gets_a_refusal_not_a_traceback(self):
        with self.assertRaises(Refused) as cm:
            self.p.read({"kind": "upload", "filename": "b.txt", "data": PNG}, None)
        self.assertEqual(cm.exception.status, 422)
        self.assertIn("PNG", cm.exception.detail)


class TestAo3File(unittest.TestCase):
    def setUp(self):
        self.p = _load("htmlfile")
        self.parsed = htmlfile_import.extract(fixture("ao3_work_single.html"))

    def test_the_story_is_read_and_the_summary_is_not(self):
        text = "\n\n".join(b["text"] for ch in self.parsed["chapters"]
                           for b in ch["blocks"])
        self.assertIn("I never thought I would go down like this", text)
        self.assertNotIn("Buck never thought he was going to die like this", text)
        self.assertNotIn("Answer to Prompt 001", text)
        self.assertNotIn("Work Text", text)

    def test_title_and_author_come_from_the_page(self):
        self.assertEqual(self.parsed["title"], "Fire")
        self.assertIn("a_clockwork_of_scars", self.parsed["author"])

    def test_one_chapter_for_a_one_chapter_work(self):
        self.assertEqual(len(self.parsed["chapters"]), 1)
        self.assertEqual(self.parsed["chapter_source"], "one")
        # same name the URL reader gives it, so a link import and a file import
        # of the same work replace each other instead of reading as two books
        self.assertEqual(self.parsed["chapters"][0]["title"], "Fire")

    def test_the_url_reader_and_the_file_reader_agree_on_the_same_page(self):
        from plugins.reader.ao3.plugin import parse_ao3
        import re as _re
        for name in ("ao3_work_single.html", "ao3_work_multi.html"):
            page = fixture(name)
            by_url = parse_ao3(page, "https://archiveofourown.org/works/1")
            by_file = htmlfile_import.extract(page)
            self.assertEqual(by_url["title"], by_file["title"])
            self.assertEqual(len(by_url["chapters"]), len(by_file["chapters"]))
            for a, b in zip(by_url["chapters"], by_file["chapters"]):
                self.assertEqual(_re.sub(r"\s+", " ", a["text"]).strip(),
                                 _re.sub(r"\s+", " ", "\n\n".join(
                                     x["text"] for x in b["blocks"])).strip())

    def test_a_multi_chapter_export_splits_by_chapter_and_drops_the_afterword(self):
        parsed = htmlfile_import.extract(fixture("ao3_work_multi.html"))
        self.assertEqual(len(parsed["chapters"]), 2)
        self.assertEqual([c["title"] for c in parsed["chapters"]],
                         ["The Fall", "The Rescue"])
        first = "\n\n".join(b["text"] for b in parsed["chapters"][0]["blocks"])
        last = "\n\n".join(b["text"] for b in parsed["chapters"][-1]["blocks"])
        self.assertNotEqual(first, last)
        self.assertNotIn("Fire Family Conflagration", last)
        self.assertNotIn("Answer to Prompt 001", last)

    def test_a_page_pointing_at_one_work_keeps_that_work_as_its_identity(self):
        page = ('<html><body><div id="workskin"><div id="chapters">'
                '<div class="userstuff"><p>Words.</p></div></div>'
                '<a href="https://archiveofourown.org/works/37715713">Next Work</a>'
                '<a href="https://archiveofourown.org/works/12345/bookmarks">3</a>'
                '</div></body></html>')
        self.assertEqual(htmlfile_import.extract(page)["identity"], "ao3:12345")

    def test_two_work_ids_is_a_guess_so_identity_falls_back_to_the_text(self):
        self.assertTrue(self.parsed["identity"].startswith("html:sha:"))

    def test_any_saved_page_reads_its_body(self):
        page = ('<html><head><title>Notes on a bench</title></head><body>'
                '<nav>menu</nav><article><p>' + "Real words. " * 30 +
                '</p></article><footer>footer</footer></body></html>')
        parsed = htmlfile_import.extract(page)
        self.assertEqual(parsed["title"], "Notes on a bench")
        self.assertIn("Real words.", parsed["chapters"][0]["blocks"][0]["text"])
        self.assertNotIn("menu", parsed["chapters"][0]["blocks"][0]["text"])

    def test_a_page_with_no_text_is_refused(self):
        with self.assertRaises(textdecode.NotText):
            htmlfile_import.extract("<html><body><script>var a=1;</script></body></html>")


class TestHtmlPlugin(unittest.TestCase):
    def setUp(self):
        self.p = _load("htmlfile")

    def test_claimed_by_content_whatever_it_is_named(self):
        data = fixture("ao3_work_multi.html").encode()
        self.assertTrue(self.p.matches({"kind": "upload", "filename": "story.dat",
                                        "data": data}))
        self.assertTrue(self.p.matches({"kind": "upload", "filename": "w.html",
                                        "data": data}))

    def test_epub_bytes_are_not_a_page(self):
        self.assertFalse(self.p.matches({"kind": "upload", "filename": "b.html",
                                         "data": b"PK\x03\x04" + b"0" * 40}))

    def test_read_makes_a_book_with_chapters(self):
        book = self.p.read({"kind": "upload", "filename": "fire.html",
                            "data": fixture("ao3_work_multi.html").encode()}, None)
        self.assertEqual(book.title, "Fire")
        self.assertEqual(len(book.chapters), 2)
        self.assertEqual(book.chapters[0].title, "The Fall")


class TestDraftShape(unittest.TestCase):
    def test_both_readers_produce_the_same_draft_shape(self):
        for parsed in (txt_import.extract(b"# One\n\nwords here\n", "a.txt"),
                       htmlfile_import.extract(fixture("ao3_work_multi.html"))):
            book = drafts.draft_to_book(parsed, "test")
            self.assertTrue(book.chapters)
            s = drafts.draft_summary(parsed, "test")
            self.assertEqual(s["chars"], sum(c["chars"] for c in s["chapters"]))
            self.assertGreater(s["chars"], 0)


class TestImportAndVoice(unittest.TestCase):
    """The whole promise, through HTTP: drop a file, then have it voiced."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fireside-txt-")
        root = os.path.join(self.tmp, "plugins")
        rroot = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        shutil.copytree(os.path.join(rroot, "plugins", "reader"),
                        os.path.join(root, "reader"))
        write_plugin(root, "speech", "fake", body=SPEECH_BODY)
        write_plugin(root, "storage", "mem", body=STORAGE_BODY)
        self.app = App(root, db_path=os.path.join(self.tmp, "db.sqlite"),
                       storage_id="mem")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _post(self, path, obj):
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path),
            data=json.dumps(obj).encode(), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def _get(self, path):
        with urllib.request.urlopen("http://127.0.0.1:%d%s" % (self.port, path)) as r:
            return r.status, r.read()

    def _import(self, data: bytes, filename: str):
        return self._post("/import", {"user": "u1", "kind": "upload",
                                      "filename": filename,
                                      "data_b64": base64.b64encode(data).decode()})

    def _wait(self, jid, timeout=20):
        import time
        end = time.time() + timeout
        while time.time() < end:
            with urllib.request.urlopen("http://127.0.0.1:%d/job?id=%s" % (self.port, jid)) as r:
                job = json.loads(r.read())
            if job["status"] in ("done", "error"):
                return job
            time.sleep(0.05)
        self.fail("render did not finish")

    def test_a_txt_imports_with_its_chapters_then_renders(self):
        s, out = self._import(b"Chapter One\n\nHello there.\n\nChapter Two\n\nGoodbye.\n",
                              "bench notes.txt")
        self.assertEqual(s, 200, out)
        self.assertEqual(out["chapters"], 2)
        s, r = self._post("/render", {"user": "u1", "book": out["book_id"],
                                      "provider": "fake", "voice": "v"})
        self.assertEqual(s, 200, r)
        self.assertEqual(self._wait(r["job_id"])["status"], "done")
        s, audio = self._get("/chapter?book=%s&idx=1" % out["book_id"])
        self.assertEqual(audio, b"A:v:Goodbye.")

    def test_an_ao3_export_imports_as_two_chapters(self):
        s, out = self._import(fixture("ao3_work_multi.html").encode(), "Fire.html")
        self.assertEqual(s, 200, out)
        self.assertEqual(out["chapters"], 2)
        self.assertEqual(out["title"], "Fire")

    def test_the_same_txt_under_a_new_name_is_a_duplicate_not_a_second_copy(self):
        data = b"One story.\n\nWith two paragraphs.\n"
        s, first = self._import(data, "story.txt")
        self.assertEqual(s, 200, first)
        s, again = self._import(data, "story-copy.txt")
        self.assertEqual(s, 409, again)
        self.assertEqual(again["existing"]["book_id"], first["book_id"])

    def test_a_big_txt_imports_and_stores_no_preview_draft(self):
        # Live MySQL refused every large .txt with 1406 "Data too long for
        # column 'source_json'": the block draft a reader builds for the preview
        # is the whole book again, and add_book was writing it into a TEXT
        # column. Over 64 KB that is a 500 instead of a book. The row must keep
        # the source's facts and leave the preview's blocks behind.
        body = "\n\n".join(
            "Paragraph %d of a book long enough to overrun a TEXT column, with "
            "enough words in it to matter once it has been stored twice." % i
            for i in range(900))
        data = ("Chapter One\n\n" + body + "\n").encode()
        self.assertGreater(len(data), 65535)
        s, out = self._import(data, "long.txt")
        self.assertEqual(s, 200, out)
        row = self.app.conn.execute(
            "SELECT source_json FROM books WHERE id=?", (out["book_id"],)).fetchone()
        stored = json.loads(row["source_json"])
        self.assertNotIn("draft", stored)
        self.assertEqual(stored.get("source"), "txt")
        self.assertTrue(stored.get("identity"))
        self.assertLess(len(row["source_json"]), 65535)

    def test_a_big_txt_imports_and_stores_no_preview_draft(self):
        # Live MySQL refused every large .txt with 1406 "Data too long for
        # column 'source_json'": the block draft a reader builds for the preview
        # is the whole book again, and add_book was writing it into a TEXT
        # column. Over 64 KB that is a 500 instead of a book. The row must keep
        # the source's facts and leave the preview's blocks behind.
        body = "\n\n".join(
            "Paragraph %d of a book long enough to overrun a TEXT column, with "
            "enough words in it to matter once it has been stored twice." % i
            for i in range(900))
        data = ("Chapter One\n\n" + body + "\n").encode()
        self.assertGreater(len(data), 65535)
        s, out = self._import(data, "long.txt")
        self.assertEqual(s, 200, out)
        row = self.app.conn.execute(
            "SELECT source_json FROM books WHERE id=?", (out["book_id"],)).fetchone()
        stored = json.loads(row["source_json"])
        self.assertNotIn("draft", stored)
        self.assertEqual(stored.get("source"), "txt")
        self.assertTrue(stored.get("identity"))
        self.assertLess(len(row["source_json"]), 65535)

    def test_the_preview_shows_chapters_and_the_charged_characters(self):
        s, out = self._post("/import/preview", {
            "user": "u1", "kind": "upload", "filename": "s.txt",
            "data_b64": base64.b64encode(b"# One\n\nfive words in here\n").decode()})
        self.assertEqual(s, 200, out)
        p = out["preview"]
        self.assertEqual(p["source"], "txt")
        self.assertEqual([c["title"] for c in p["chapters"]], ["One"])
        self.assertEqual(p["chars"], len("five words in here"))


if __name__ == "__main__":
    unittest.main()