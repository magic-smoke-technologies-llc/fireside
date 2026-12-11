"""A scene break is read by the page, not by the voice.

2026-12-10: two complaints about one chapter. A reader heard the voice stumble
on a run of "xXxXxXxXx", and the highlight ran about two paragraphs ahead of the
sentence being spoken. Both were the same line: a scene-break rule was being
handed to the engine. The engine says it as noise (a stumble) and takes a
length of time the reading map never budgeted for (the drift).

These tests hold the seam, not the guess: the text the provider is asked to say
holds no rule, the prose around it survives character for character, and only a
chapter that carries a rule changes its cache tag.
"""

import tempfile
import unittest

from host import dividers, jobs, library, pron
from host.contracts import Audio, Book, Chapter
from host.db import connect
from storage.local import LocalBackend

jobs.SYNTH_BACKOFF = 0.0


class RuleTest(unittest.TestCase):
    def test_symbol_rules(self):
        for line in ("-----", "========================================",
                     "~*~*~", "* * *", ". . .", "# # #", "· · ·"):
            self.assertTrue(dividers.is_rule(line), line)

    def test_letter_rules(self):
        for line in ("xXxXxXxXx", "xXx", "oOoOoO", "xxx", "XXX"):
            self.assertTrue(dividers.is_rule(line), line)

    def test_positive_controls_are_speech(self):
        # The cases a sloppy divider rule eats: a kiss, a scream, a real word,
        # a year, a numbered heading, and a single dash used as punctuation.
        for line in ("x", "X", "hahaha", "aaaaa", "2020", "Chapter 14: Step",
                     "Mr. Smith", "-", "--", "I", "an", "oOo not a divider"):
            self.assertFalse(dividers.is_rule(line), line)

    def test_a_long_line_is_never_a_rule(self):
        self.assertFalse(dividers.is_rule("-" * 200))

    def test_blanking_keeps_the_shape(self):
        text = "one\n\n====\n\ntwo\n"
        self.assertEqual(dividers.speakable(text), "one\n\n\n\ntwo\n")
        self.assertTrue(dividers.has_rule(text))
        self.assertFalse(dividers.has_rule("one\n\ntwo\n"))


class FakeSpeech:
    id = "fake"
    ext = "mp3"
    mime = "audio/mpeg"
    needs_key = False

    def __init__(self):
        self.calls = 0
        self.heard = []

    def synth(self, text, voice, opts, cred):
        self.calls += 1
        self.heard.append(text)
        return Audio(data=("A[%s]%s" % (voice, text)).encode(),
                     ext="mp3", mime="audio/mpeg")

    def list_voices(self, cred):
        return []


class RenderSeamTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fireside-dividers-")
        self.storage = LocalBackend(self.tmp + "/blobs")
        self.conn = connect(":memory:")
        library.create_user(self.conn, "u1")
        # Long enough to be more than one request chunk, with a rule at a
        # paragraph edge and another glued to the final paragraph: the two
        # shapes a real chapter produced on 2026-12-10.
        body = "She ran. " * 500
        text = "------------------------------\n\n" + body + \
               "\n\nxXxXxXxXxXxXx\n\n" + body + "\n\n" + "=" * 40
        self.bid = library.add_book(self.conn, self.storage, "u1",
                                    Book(title="B", chapters=[Chapter("c0", text)]))
        self.speech = FakeSpeech()

    def test_the_engine_is_never_asked_to_say_a_rule(self):
        jobs.render_book(self.conn, self.storage, self.speech, "u1", self.bid,
                         voice="v1")
        said = "\n".join(self.speech.heard)
        self.assertNotIn("xX", said)
        self.assertNotIn("=", said)
        self.assertNotIn("------------------------------", said)
        # the prose around every rule still goes out, and so does the last word
        self.assertIn("She ran.", said)
        self.assertTrue(said.rstrip().endswith("She ran."), repr(said[-40:]))

    def test_a_rule_changes_the_cache_tag_and_nothing_else_does(self):
        plain = "She ran. " * 50
        ruled = plain + "\n\n====\n"
        self.assertEqual(pron.cache_tag(plain, []), pron.token_for(plain, []))
        self.assertNotEqual(pron.cache_tag(ruled, []), pron.cache_tag(plain, []))

    def test_a_chapter_without_a_rule_keeps_its_old_tag(self):
        # The change must not re-voice a library that never used a divider.
        text = "She ran. He followed."
        self.assertEqual(pron.cache_tag(text, []), pron.token_for(text, []))
