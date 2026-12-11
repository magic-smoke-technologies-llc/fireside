"""Read one member of an uploaded zip without trusting its size.

An EPUB or a DOCX is a zip the user supplied, and a few kilobytes of it can
inflate to gigabytes. The upload cap bounds the compressed bytes only, so every
member read goes through here: it stops at a limit instead of at the end of the
stream, whatever the header claims the size is.

A limit per member is not enough on its own. An epub's spine may name the same
chapter as often as it likes, and every mention is another full read, so one
small member under the limit multiplies into any total. Each archive therefore
also has a budget for everything read from it, counted across calls.
"""

import zipfile

MEMBER_LIMIT = 64 * 1024 * 1024     # a chapter or a document body, with room to spare
TOTAL_LIMIT = 256 * 1024 * 1024     # a whole book, covers and images included

# Where the running total for one archive lives. On the ZipFile itself, so the
# budget is born and dies with the archive and no caller has to carry it.
_SPENT = "_safezip_spent"


def read(z, name, limit=None, total=None):
    """z.read(name), or BadZipFile when the member inflates past `limit`, or
    when everything read from `z` so far, this member included, passes `total`.

    BadZipFile is what every reader already treats as "not a usable file", so a
    bomb is refused the same way a corrupt archive is.
    """
    limit = MEMBER_LIMIT if limit is None else limit
    total = TOTAL_LIMIT if total is None else total
    spent = getattr(z, _SPENT, 0)
    left = max(total - spent, 0)
    with z.open(name) as f:
        # Never inflate more than either ceiling allows, plus one byte to tell
        # "exactly at it" from "past it".
        data = f.read(min(limit, left) + 1)
    setattr(z, _SPENT, spent + len(data))
    if len(data) > limit:
        raise zipfile.BadZipFile("%s is larger than %d bytes once unpacked"
                                 % (name, limit))
    if len(data) > left:
        raise zipfile.BadZipFile("this archive is larger than %d bytes once "
                                 "unpacked" % total)
    return data
