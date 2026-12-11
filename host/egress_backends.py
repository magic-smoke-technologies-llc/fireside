"""Fetch backends for host-owned egress. See docs/SOURCE-CONTRACT.md.

A source names a backend, never a client library. Each backend hides its own
dependency here, so the core carries no vendor vocabulary and swapping a client
touches exactly one file.

  plain    stdlib urllib. The default; no third-party dependency.
  browser  presents a browser TLS/HTTP fingerprint, for sites whose bot check
           grades the ClientHello rather than the request.

Every backend has the same shape:

    fn(url, headers, limit, timeout, opts, cookie_for=None) -> text
                                                      (raises on failure)

`opts` is the source's declared transport dict. A backend reads the keys it
knows and ignores the rest, so the generic policy (headers, retries, backoff,
timeout) lives in the host while a backend's own knobs live here.

`cookie_for(url)` is the host's credential scope: the Cookie a request to `url`
may carry, or "". A backend that follows redirects asks it again for every hop
and never copies the first request's Cookie onward, so a login scoped to one
site is not handed to wherever that site redirects.
"""

import urllib.parse
import urllib.request

from host import netguard


class HttpStatusError(RuntimeError):
    """A non-2xx answer, with the status and the head of the body attached.

    The retry loop has no business guessing what a site meant, and the host
    must not learn one site's vocabulary. So the backend hands the raw facts
    over (status, url, a short body) and a source that knows its site can name
    the cause in the user's words (AO3's "Shields are up!" page is a 403 that
    is not a refusal of that link at all).
    """

    SNIPPET = 3000

    def __init__(self, status, url, body=""):
        super().__init__("HTTP %d from %s" % (status, url))
        self.status = status
        self.url = url
        self.body = (body or "")[:self.SNIPPET]


def _without_cookie(headers):
    return {k: v for k, v in headers.items() if k.lower() != "cookie"}


def _scope(url, headers, cookie_for):
    """cookie_for as given, or, for a caller that passed none, the Cookie in
    `headers` sent to the first URL's own host and nowhere else."""
    if cookie_for is not None:
        return cookie_for
    cookie = next((v for k, v in headers.items() if k.lower() == "cookie"), "")
    first = urllib.parse.urlparse(url).hostname

    def same_host(hop_url):
        return cookie if urllib.parse.urlparse(hop_url).hostname == first else ""

    return same_host


class _ScopedCookie(urllib.request.BaseHandler):
    """Adds the Cookie to each request urllib makes, the redirects included,
    only when that request's own URL is in scope. It goes in as an unredirected
    header, which urllib does not copy to the next hop."""

    def __init__(self, cookie_for):
        self.cookie_for = cookie_for

    def http_request(self, req):
        cookie = self.cookie_for(req.full_url)
        if cookie:
            req.add_unredirected_header("Cookie", cookie)
        return req

    https_request = http_request


def fetch_plain(url, headers, limit, timeout, opts, cookie_for=None):
    cookie_for = _scope(url, headers, cookie_for)
    req = urllib.request.Request(url, headers=_without_cookie(headers))
    with netguard.opener(_ScopedCookie(cookie_for)).open(req, timeout=timeout) as r:
        raw = r.read(limit)
        cs = r.headers.get_content_charset()
    return raw.decode(cs or "utf-8", "replace")


def fetch_browser(url, headers, limit, timeout, opts, cookie_for=None):
    """Present a browser TLS/HTTP fingerprint. The client (curl_cffi) is imported
    lazily so the dependency is only needed when a source actually declares this
    backend. `opts["profile"]` names the browser to imitate; the backend owns the
    fallback. Raises on non-2xx so the retry loop can back off (challenge and
    rate-limit responses are often transient)."""
    try:
        from curl_cffi import requests as creq
    except Exception as e:  # pragma: no cover - dependency-missing path
        raise RuntimeError(
            "this source needs the 'browser' fetch backend, which uses curl_cffi "
            "(pip install curl_cffi): %s" % e)
    # One fingerprint can go stale: the same site that answers a Safari
    # profile can hang a Chrome one for a minute and then the other way round.
    # A source may name a list ("profiles"); each is tried once, first answer
    # wins, and the last failure is what the caller sees.
    cookie_for = _scope(url, headers, cookie_for)
    plain = _without_cookie(headers)
    main = opts.get("profile") or "safari17_0"
    order = [main] + [p for p in (opts.get("profiles") or []) if p != main]
    last = None
    for prof in order:
        sess = creq.Session(impersonate=prof)
        try:
            # Follow redirects here, not in the client, so each hop is checked.
            at = url
            for _hop in range(netguard.MAX_REDIRECTS + 1):
                hop = dict(plain)
                cookie = cookie_for(at)       # each hop is in scope or not on its own
                if cookie:
                    hop["Cookie"] = cookie
                r = sess.get(at, headers=hop, timeout=timeout, allow_redirects=False)
                loc = r.headers.get("Location") if 300 <= r.status_code < 400 else None
                if not loc:
                    break
                at = urllib.parse.urljoin(at, loc)
                netguard.check_public(at)
            else:
                raise RuntimeError("too many redirects")
        except netguard.BlockedAddress:
            raise
        except Exception as e:
            last = e
            continue
        if r.status_code >= 400:
            last = HttpStatusError(r.status_code, at, r.text)
            continue
        return r.text[:limit]
    raise last


BACKENDS = {
    "plain": fetch_plain,
    "browser": fetch_browser,
}
DEFAULT_BACKEND = "plain"
