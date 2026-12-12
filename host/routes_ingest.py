"""The ingest door: a book arrives from an outside tool on a key, not a session.

POST /ingest              {key, filename, data_b64}  import into the key's account
POST /ingest-key          {label}                    mint a key, shown once
GET  /ingest-keys                                    the account's keys
POST /ingest-keys/delete  {id}                       revoke one

Import is the same code path the create dialog uses, so quota, duplicate
detection (a book already on the shelf is a 409, not a second copy), covers and
readers all behave identically. Nothing here voices anything: a book arrives
readable, and a person chooses to render it.
"""

from host import ingest


class IngestRoutes:
    def ingest_push(self, q, body):
        uid = ingest.user_for(self.conn, (body or {}).get("key") or q.get("key") or "")
        if not uid:
            return 401, {"error": "no such ingest key"}
        payload = dict(body or {})
        # the key names the account; nothing in the body may override that, and
        # an ingest never replaces a book a person already has
        for k in ("key", "user", "replace", "keep_both"):
            payload.pop(k, None)
        payload["kind"] = payload.get("kind") or "upload"
        status, out = self.import_book({"_user": uid}, payload)
        if status == 409:
            # Already on the shelf. A watcher that re-sends a file it has seen
            # before gets the same answer as the first time: here it is.
            held = (out or {}).get("existing") or {}
            return 200, {"ok": True, "duplicate": True,
                         "book_id": held.get("book_id", ""),
                         "title": held.get("title", ""),
                         "detail": (out or {}).get("detail", "")}
        if status == 200 and isinstance(out, dict):
            out = dict(out)
            out["ok"] = True
            out["duplicate"] = False
        return status, out

    def ingest_key_create(self, q, body):
        uid = q.get("_user") or ""
        if not uid:
            return 401, {"error": "sign in first"}
        label = ((body or {}).get("label") or "").strip()[:64]
        key = ingest.mint(self.conn, uid, label)
        return 200, {"ok": True, "key": key, "label": label,
                     "note": "shown once; put it where the tool reads it"}

    def ingest_keys_list(self, q, body):
        uid = q.get("_user") or ""
        if not uid:
            return 401, {"error": "sign in first"}
        return 200, {"keys": ingest.keys(self.conn, uid)}

    def ingest_key_revoke(self, q, body):
        uid = q.get("_user") or ""
        if not uid:
            return 401, {"error": "sign in first"}
        n = ingest.revoke(self.conn, uid, (body or {}).get("id") or "")
        return 200, {"ok": True, "revoked": n}
