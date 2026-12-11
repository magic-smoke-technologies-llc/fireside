# Review follow-ups (drafts for review)

A code review in December 2026 led to PRs #300–#333 for the self-contained
fixes. The items below were not made into PRs: they are redesigns, or they
need a product decision first. Each one is a draft issue, to be filed,
changed or dropped after review.

## Redesigns and decisions

1. **ui: split the inline script in index.html into modules.**
   ui/index.html has about 6,000 lines of inline JavaScript (roughly lines
   1833–7678), with global functions and state, and no modules, lint or type
   checks. It is now the main obstacle to changing the UI safely. Proposal:
   move it into ES modules one area at a time (player, library, settings,
   billing), with the UI tests as the safety net, and add a lint step to CI.

2. **db: versioned schema migrations.**
   Schema changes are additive lists in host/db.py (`_ADDED_COLUMNS`,
   `_ADDED_INDEXES`) with no schema version. Data migrations, renames and type
   changes are impossible. A failed ALTER is logged and the boot continues; a
   failed CREATE INDEX is ignored. Proposal: a `schema_version` table and
   numbered steps that run once, stop the boot on failure, and are tested on
   SQLite and MySQL.

3. **render: one owner for the run lifecycle.**
   `routes_render._work` and `renderjob._run_with` implement the same lifecycle
   (chapters to do, pronunciation rules, settle, finish notice, failure
   handling) twice. They have already drifted, and #301 and #302 had to patch
   both. Proposal: one function that both call.

4. **accounting: store money as integer minor units.**
   Balances, reservations and ledger amounts are floats, and the tests use
   `assertAlmostEqual`. Rounding drift is untested. Proposal: integer cents
   (characters are already integers), migrated once. Depends on (2).

5. **netguard: close the DNS-rebinding window.**
   An address is checked as public, then resolved again by the fetch; the
   netguard docstring acknowledges the gap. Proposal: connect to the address
   that was checked, on every redirect hop.

6. **observability: levelled, structured logs with request ids.**
   host/ uses print and stderr almost everywhere, with a hand-rolled access
   log, no request ids and no metrics. Proposal: stdlib logging, JSON output
   when hosted, a request id echoed in fault refs, and basic counters
   (requests, render queue depth, failures).

7. **ci: run the unit suite against MySQL.**
   MySQL is only exercised through mocks; bugs such as `translate()` and
   savepoints under autocommit were found on the live server. Proposal: a CI
   job with a mysql:8 service container. #322 in particular needs this,
   because its MySQL path is untested.

8. **accounting: pending reservations are never reconciled.**
   When a provider reports a charge as unknown, `settle()` parks the
   reservation as `pending`. `reconcile()` has no callers, so the hold never
   ends. Proposal: a periodic reconcile pass, with a timeout after which the
   hold is released and the case goes to support. Follows on from #301.

9. **routes: route-level access policy, and explicit mixin interfaces.**
   Authorization is decided handler by handler (#326 added one shared guard,
   but each handler still has to call it). The App mixins call each other's
   private helpers with no declared interface. Proposal: declare each route's
   policy (public, signed-in, owns-book, admin) in one table that `_dispatch`
   enforces, and give shared helpers a home module.

10. **android-shell: cleartext and mixed content are allowed for every server.**
    android-shell/capacitor.config.json sets `cleartext: true` and
    `allowMixedContent: true`, and the NativeMedia bridge is exposed to any
    server URL the user enters. That is reasonable for LAN self-hosting, but
    Play review will flag it. Decision needed: keep it, or allow cleartext only
    for private-network addresses. Capacitor is also pinned only as `^7.0.0`.

11. **render: the one-render-at-a-time lock is per process.**
    `jobs._RENDER_LOCK` is per process. Detached workers each have their own,
    and in-process mode queues every user behind one book. Decision needed: a
    cross-process limit, and whether API or GPU providers need a limit at all.

## Found while making the fixes

12. **tests: `tests.test_resale` fails intermittently under load.**
    It failed on unmodified main in 4 of 12 runs under parallel load (a job not
    done within its 10-second wait), and passes when run alone. It can turn CI
    red at random.

13. **audio: cache headers for chapter audio.**
    The player downloads each chapter whole (by design, see PLAYBACK.md), so
    there is no per-Range cost. Each page reload still downloads it again.
    The ref is a content hash, so `ETag` plus
    `Cache-Control: private, immutable`, with 304 answers, would remove those
    downloads.

14. **i18n: about 36 call-argument strings are still English.**
    Calls such as `idle('Saved.')` and `settingsReload('Cover set.')` were out
    of scope for #331.

15. **authz: the remaining owner checks answer 403, not 404.**
    `/delete`, `/delete-books`, `/renditions/remove` and the model-pass routes
    were already guarded, but they answer 403, which tells the caller the book
    exists. #326 uses 404 for the routes it guards.

16. **storage: Azure `size()` cannot tell a missing blob from an error.**
    It returns 0 for any non-200 response, so quota (#313) cannot report an
    unreachable blob as unsized.

17. **quota: decide whether an unsizable blob should fail closed.**
    #313 counts a blob it cannot size as 0 bytes, so a storage error never
    locks a user out. Decide whether that is the right side to fail on.
