"""A scene break is a line on the page, not a line to say out loud.

Fiction separates scenes with a line that is not language: "-----", "=====",
"~*~*~", or a run of one letter ("xXxXxXx"). The page keeps it; the voice must
not be handed it. Given to an engine, a rule is seconds of nonsense phonemes
(Kokoro stutters through "xXxXxXx") and it is audio the reading map never
budgeted, which is how the highlight ends up a paragraph away from the sentence
being spoken. 2026-12-10: a reader heard both, in the same chapter.

`speakable()` blanks those lines and leaves every other byte alone. It is
deterministic and cheap: one pass over the lines, two tests per line.

What counts as a rule, and what deliberately does not:

  * a line of three or more characters with no letter and no digit in it
    ("---", "***", "~*~*~", "= = =", ". . .") is a rule;
  * a line of three or more characters that is one letter repeated and that
    letter is x or o ("xXxXxXx", "oOoOoO") is a rule. Those are the two a scene
    break wears when it is typed with letters;
  * anything else is speech, including a lone "x" (a kiss or a mark), a year,
    a chapter number and every real word. "hahaha" is something a person wrote.

A rule is blanked, never deleted: the line break stays, so the page's shape and
the paragraphs around it do not move.
"""

# Longer than this is a paragraph someone typed, not a divider. The longest
# real divider in a book is a screen width.
_RULE_MAX = 80

# The two letters dividers are typed with. Any other repeated letter is a word
# ("aaaaa" is a scream, and a scream is speech).
_LETTER_RULES = ("x", "o")


def is_rule(line):
    """True when this line is a scene-break rule, not language."""
    t = (line or "").strip()
    if not t or len(t) > _RULE_MAX:
        return False
    core = t.replace(" ", "")
    if len(core) < 3:
        return False
    if not any(ch.isalnum() for ch in core):
        return True
    low = core.lower()
    return low[0] in _LETTER_RULES and low == low[0] * len(low)


def speakable(text):
    """The same text with every scene-break rule line blanked."""
    if not text:
        return text or ""
    return "\n".join("" if is_rule(line) else line for line in text.split("\n"))


def has_rule(text):
    """True when `speakable(text)` would change anything."""
    return speakable(text) != (text or "")
