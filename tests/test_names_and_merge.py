"""Naming patterns and author merging: two shelf views that never rewrite text.

The pattern is a display over the fields a book already has, so clearing it
restores every title. A merge rewrites the author column (that is the point)
and remembers the answer so the next import arrives right instead of asking.
"""

import tempfile
import unittest

from host import authors, library
from host.contracts import Book, Chapter
from host.db import connect
from storage.local import LocalBackend


def _book(title="Seed", author="", published="", publisher=""):
    meta = {}
    if author:
        meta["author"] = author
    return Book(title=title, chapters=[Chapter("Ch", "text of " + title)],
                meta=meta)


class TestPattern(unittest.TestCase):
    def f(self, **kw):
        return authors.fields_for(kw)

    def test_no_pattern_is_the_plain_title(self):
        self.assertEqual(authors.render_pattern("", self.f(title="Dragonflight")),
                         "Dragonflight")

    def test_tokens_render(self):
        got = authors.render_pattern(
            "{author} - {title}",
            self.f(author="Anne McCaffrey", title="Dragonflight"))
        self.assertEqual(got, "Anne McCaffrey - Dragonflight")

    def test_an_optional_group_vanishes_whole(self):
        # a standalone book must not leave "[]" or a dangling dash
        got = authors.render_pattern(
            "{author} - [{series} {number}] - {title}",
            self.f(author="Anne McCaffrey", title="Dragonflight"))
        self.assertEqual(got, "Anne McCaffrey - Dragonflight")
        fields = authors.fields_for(
            {"author": "Anne McCaffrey", "title": "Dragonflight"},
            {"name": "Pern", "place": 1})
        got = authors.render_pattern("{author} - [{series} {number}] - {title}",
                                     fields)
        self.assertEqual(got, "Anne McCaffrey - [Pern 01] - Dragonflight")

    def test_series_number_is_padded(self):
        self.assertEqual(
            authors.fields_for({}, {"name": "Pern", "place": 1})["number"], "01")
        self.assertEqual(
            authors.fields_for({}, {"name": "Pern", "place": 12})["number"], "12")

    def test_year_comes_from_published(self):
        self.assertEqual(self.f(published="1987-03-01")["year"], "1987")
        self.assertEqual(self.f(published="")["year"], "")

    def test_unknown_token_is_empty(self):
        self.assertEqual(authors.render_pattern("{nope} {title}",
                                                self.f(title="X")), "X")

    def test_empty_pattern_result_falls_back_to_title(self):
        self.assertEqual(authors.render_pattern("{author}", self.f(author="",
                                                                   title="X")), "X")


class TestSamePerson(unittest.TestCase):
    def k(self, a, b):
        return authors.similarity(authors.author_key(a), authors.author_key(b))

    def test_the_typo_he_named_is_caught(self):
        self.assertGreater(self.k("Mccafrey, Anne", "Anne McCaffrey"), 0)

    def test_a_middle_initial_matches_a_full_middle_name(self):
        self.assertGreater(self.k("Lois M Bujold", "Lois McMaster Bujold"), 0)

    def test_initials_in_the_middle_are_fine(self):
        self.assertGreater(self.k("Ursula K Le Guin", "Ursula Le Guin"), 0)

    def test_one_first_name_is_not_another(self):
        self.assertEqual(self.k("Anne McCaffrey", "Todd McCaffrey"), 0)

    def test_a_different_surname_is_not_a_typo(self):
        self.assertEqual(self.k("Anne Rice", "Anne Bishop"), 0)

    def test_a_short_first_name_misspelling_is_noise(self):
        self.assertEqual(self.k("Jim Butcher", "Tim Butcher"), 0)

    def test_exact_keys_are_not_a_question(self):
        self.assertEqual(self.k("Anne McCaffrey", "anne mccaffrey"), 0)


class TestShelfNaming(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fireside-names-")
        self.storage = LocalBackend(self.tmp + "/blobs")
        self.conn = connect(":memory:")
        library.create_user(self.conn, "u1")
        library.create_user(self.conn, "u2")

    def add(self, title, author="", user="u1"):
        bid = library.add_book(self.conn, self.storage, user,
                               _book(title, author))
        if author:
            library.set_details(self.conn, bid, author=author)
        return bid

    def pattern(self, p, user="u1"):
        self.conn.execute(
            "INSERT OR REPLACE INTO user_prefs(user_id,name_pattern) VALUES(?,?)",
            (user, p))
        self.conn.commit()

    def test_no_pattern_names_the_title(self):
        self.add("Dragonflight", "Anne McCaffrey")
        self.assertEqual(library.list_books(self.conn, "u1")[0]["name"],
                         "Dragonflight")

    def test_pattern_names_the_book_without_touching_the_title(self):
        self.add("Dragonflight", "Anne McCaffrey")
        self.pattern("{author} - {title}")
        row = library.list_books(self.conn, "u1")[0]
        self.assertEqual(row["name"], "Anne McCaffrey - Dragonflight")
        self.assertEqual(row["title"], "Dragonflight")

    def test_clearing_the_pattern_restores_the_title(self):
        self.add("Dragonflight", "Anne McCaffrey")
        self.pattern("{author} - {title}")
        self.pattern("")
        self.assertEqual(library.list_books(self.conn, "u1")[0]["name"],
                         "Dragonflight")

    def test_a_typed_title_wins_over_the_pattern(self):
        bid = self.add("Dragonflight", "Anne McCaffrey")
        self.pattern("{author} - {title}")
        library.set_user_details(self.conn, bid, title="Pern 1")
        row = library.list_books(self.conn, "u1")[0]
        self.assertEqual(row["name"], "Pern 1")

    def test_the_pattern_is_per_account(self):
        self.add("Dragonflight", "Anne McCaffrey")
        self.pattern("{title}", user="u2")
        self.assertEqual(library.list_books(self.conn, "u1")[0]["name"],
                         "Dragonflight")


class TestMerge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fireside-merge-")
        self.storage = LocalBackend(self.tmp + "/blobs")
        self.conn = connect(":memory:")
        library.create_user(self.conn, "u1")
        library.create_user(self.conn, "u2")

    def add(self, title, author, user="u1"):
        bid = library.add_book(self.conn, self.storage, user, _book(title))
        library.set_details(self.conn, bid, author=author)
        return bid

    def test_groups_are_exact_keys_and_one_spelling_each(self):
        # A typo is a different key: it is not silently the same author, it is
        # a suggestion. Only spellings the key already considers equal group.
        self.add("One", "Anne McCaffrey")
        self.add("Two", "Anne McCaffrey")
        self.add("Three", "Mccafrey, Anne")
        self.add("Four", "McCaffrey, Anne")
        gs = authors.groups(self.conn, "u1")
        self.assertEqual(len(gs), 2)
        keeper = gs[0]
        self.assertEqual(keeper["name"], "Anne McCaffrey")
        self.assertEqual(keeper["count"], 3)
        self.assertEqual({n["name"] for n in keeper["names"]},
                         {"Anne McCaffrey", "McCaffrey, Anne"})

    def test_merge_rewrites_every_book_on_that_key(self):
        self.add("One", "Anne McCaffrey")
        self.add("Two", "Mccafrey, Anne")
        out = authors.merge(self.conn, "u1", ["Mccafrey, Anne"], "Anne McCaffrey")
        self.assertEqual(out["moved"], 1)
        names = {r["author"] for r in library.list_books(self.conn, "u1")}
        self.assertEqual(names, {"Anne McCaffrey"})

    def test_merge_is_remembered_so_the_next_import_arrives_right(self):
        self.add("One", "Anne McCaffrey")
        authors.merge(self.conn, "u1", ["Mccafrey, Anne"], "Anne McCaffrey")
        bid = self.add("New", "Mccafrey, Anne")
        got = authors.apply_alias(self.conn, "u1", bid)
        self.assertEqual(got, "Anne McCaffrey")
        self.assertEqual(library.get_book(self.conn, bid)["author"],
                         "Anne McCaffrey")

    def test_merge_does_not_reach_another_account(self):
        self.add("Mine", "Mccafrey, Anne", user="u1")
        self.add("Theirs", "Mccafrey, Anne", user="u2")
        authors.merge(self.conn, "u1", ["Mccafrey, Anne"], "Anne McCaffrey")
        self.assertEqual(library.list_books(self.conn, "u2")[0]["author"],
                         "Mccafrey, Anne")

    def test_merge_marks_the_author_as_the_readers_decision(self):
        bid = self.add("One", "Mccafrey, Anne")
        authors.merge(self.conn, "u1", ["Mccafrey, Anne"], "Anne McCaffrey")
        self.assertTrue(library.get_book(self.conn, bid)["user_edited"])

    def test_a_merge_needs_a_name_to_keep(self):
        self.add("One", "Mccafrey, Anne")
        with self.assertRaises(ValueError):
            authors.merge(self.conn, "u1", ["Mccafrey, Anne"], "  ")

    def test_suggestion_names_the_existing_author(self):
        self.add("One", "Anne McCaffrey")
        got = authors.suggestions(self.conn, "u1", "Mccafrey, Anne")
        self.assertEqual([s["name"] for s in got], ["Anne McCaffrey"])
        self.assertGreater(got[0]["score"], 0)

    def test_a_kept_apart_pair_stops_asking(self):
        self.add("One", "Anne McCaffrey")
        self.assertTrue(authors.suggestions(self.conn, "u1", "Mccafrey, Anne"))
        authors.remember_different(self.conn, "u1",
                                   authors.author_key("Anne McCaffrey"),
                                   authors.author_key("Mccafrey, Anne"))
        self.assertEqual(authors.suggestions(self.conn, "u1", "Mccafrey, Anne"), [])

    def test_the_pair_is_one_row_whichever_order_it_is_answered(self):
        authors.remember_different(self.conn, "u1", "b key", "a key")
        self.assertIn(("a key", "b key"), authors.kept_apart(self.conn, "u1"))
        self.assertEqual(len(authors.kept_apart(self.conn, "u1")), 1)


if __name__ == "__main__":
    unittest.main()


# ---- over HTTP -------------------------------------------------------------
# The pattern and the merge are account settings, so the door matters: a
# visitor cannot name another account's books, and the preview writes nothing.

import json
import os
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from host.app import App, make_handler
from tests.test_app import SPEECH_BODY, STORAGE_BODY
from tests.test_pluginhost import write_plugin


class TestNamesOverHttp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        root = os.path.join(self.tmp, "plugins")
        write_plugin(root, "speech", "fake", body=SPEECH_BODY)
        write_plugin(root, "storage", "mem", body=STORAGE_BODY)
        self.app = App(root, db_path=os.path.join(self.tmp, "db.sqlite"),
                       storage_id="mem")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                         make_handler(self.app))
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.storage = self.app.storage
        library.create_user(self.app.conn, "u1")
        self.bid = library.add_book(self.app.conn, self.storage, "u1",
                                    _book("Dragonflight", "Anne McCaffrey"))

    def tearDown(self):
        self.httpd.shutdown()

    def _get(self, path):
        with urllib.request.urlopen(
                "http://127.0.0.1:%d%s" % (self.port, path)) as r:
            return r.status, json.loads(r.read())

    def _post(self, path, obj):
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path),
            data=json.dumps(obj).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_saving_a_pattern_changes_the_shelf_without_touching_the_title(self):
        s, _ = self._post("/prefs", {"user": "u1",
                                     "name_pattern": "{author} - {title}"})
        self.assertEqual(s, 200)
        s, rows = self._get("/library?user=u1")
        self.assertEqual(s, 200)
        self.assertEqual(rows[0]["name"], "Anne McCaffrey - Dragonflight")
        self.assertEqual(rows[0]["title"], "Dragonflight")

    def test_the_preview_writes_nothing(self):
        s, out = self._post("/names/preview",
                            {"user": "u1", "pattern": "{title} ({year})"})
        self.assertEqual(s, 200)
        self.assertEqual(out["sample"][0]["name"], "Dragonflight ()")
        s, rows = self._get("/library?user=u1")
        self.assertEqual(rows[0]["name"], "Dragonflight")

    def test_names_lists_the_pattern_and_the_authors(self):
        self._post("/prefs", {"user": "u1", "name_pattern": "{title}"})
        s, out = self._get("/names?user=u1")
        self.assertEqual(s, 200)
        self.assertEqual(out["pattern"], "{title}")
        self.assertEqual(out["authors"][0]["name"], "Anne McCaffrey")

    def test_merging_over_http_moves_the_books(self):
        library.add_book(self.app.conn, self.storage, "u1",
                         _book("Moreta", "Mccafrey, Anne"))
        s, out = self._post("/authors/merge",
                            {"user": "u1", "from": ["Mccafrey, Anne"],
                             "to": "Anne McCaffrey"})
        self.assertEqual(s, 200)
        self.assertEqual(out["moved"], 1)
        names = {r["author"] for r in library.list_books(self.app.conn, "u1")}
        self.assertEqual(names, {"Anne McCaffrey"})

    def test_saying_two_people_are_different_stops_the_question(self):
        library.add_book(self.app.conn, self.storage, "u1",
                         _book("Moreta", "Mccafrey, Anne"))
        s, out = self._get("/names?user=u1")
        self.assertTrue(out["same"])
        s, out = self._post("/authors/apart",
                            {"user": "u1", "a": "Anne McCaffrey",
                             "b": "Mccafrey, Anne"})
        self.assertEqual(s, 200)
        self.assertEqual(out["same"], [])
