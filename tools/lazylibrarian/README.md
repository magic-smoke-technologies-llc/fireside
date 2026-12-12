# Automatic import from a finished-book folder

LazyLibrarian finishes a book by writing it into its library folder. This
watcher sends each new file to fireside, which imports it into the account its
key belongs to. It never voices anything: the book lands on the shelf, and a
person decides when to render it.

The same watcher works for any downloader or folder that fills up over time
(Readarr, calibre-web, a synced dropbox). Nothing in it knows what
LazyLibrarian is.

## 1. Get a key from fireside

Settings -> Automatic import -> Create an import key. The key is shown once.
It names your account and can only do one thing: import. It cannot read your
library, render, or change settings. Revoke it from the same panel.

## 2. Run the watcher

```sh
docker run -d --name fireside-ingest --restart unless-stopped \
  -e FIRESIDE_URL=https://readfireside.com \
  -e FIRESIDE_INGEST_KEY=fsk_...                       \
  -e BOOK_DIR=/books/ebook                             \
  -e STATE_FILE=/state/sent.json                       \
  -v /mnt/user/media/ebooks/ebook:/books/ebook:ro \
  -v /mnt/user/appdata/fireside-ingest:/state \
  python:3.12-alpine python /app/fireside_watch.py
```

Mount `fireside_watch.py` from this folder at `/app/fireside_watch.py`, or bake
it into a small image. The first scan only *records* what is already there, so
pointing it at a full library sends nothing. Every later drop is sent once.

`BACKFILL=1` sends the existing shelf on the first scan instead. Check your
plan's storage first: an epub library is about 1.4 GB for 500 books, and
fireside counts the text it stores.

## What the fireflies

- A file is skipped until it has not been modified for `MIN_AGE_SECONDS` (90 by
  default), so a half-written download is never sent.
- Already-sent files are recorded by path, size and sha256 in `STATE_FILE`.
- A 409 from fireside ("you already have this book") is treated as sent, so a
  lost state file does not stack duplicates.
- A 401 means the key is wrong or revoked and is logged loudly; the watcher
  keeps running so a fixed key starts working without a restart.
- A 507 means the account is out of storage; it retries on later scans.

## LazyLibrarian settings that make it find books

Two settings bite here, both outside this watcher:

- Search uses the metadata title, which for GoodReads often includes a
  subtitle ("Dragon's Kin: Fantasy"). Newznab ANDs every word, so the subtitle
  can make a query return zero. LazyLibrarian's scheduled search retries with
  the title alone; a manual force-search does not, so a first miss is not final.
- Every "provider" must point at a live Prowlarr indexer path
  (`http://prowlarr:9696/<id>/api`). A host without the numeric proxy path
  returns Prowlarr's version page and always reads as zero results.
