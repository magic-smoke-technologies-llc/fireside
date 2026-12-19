"""A page that reloads in the middle of a conversion has to catch up by itself.

Cat opened a volume, pressed Convert, and left the page. When she came back the
host was voicing chapter 42 of 49, the volume page showed every finished chapter
as voiced, and the shelf still said "0 of 49": the shelf's counts are read once
at boot, and only the page that started the run polls the job. The render is
durable on the server, so a page that reloads into a live run has to follow it
too.

The test reloads once, mid-run, and then never touches the page again. The only
thing that can move the shelf from its boot count to the true one is the page
following a job it did not start.
"""

import time
import unittest

from tests_ui.support import (BrowserTest, cookie_jar, wait_until,
                              wait_visible)


class TestShelfReloadMidJob(BrowserTest):

    def add_local_voice(self):
        """The offline tone provider: no key, no network, one voice."""
        status, body = self.host.request(
            "/connections", cookies=cookie_jar(self.context), method="POST",
            body={"provider": "local", "label": "Offline tone"})
        self.assertEqual(status, 200, "the host would not take a local voice: %r" % (body,))

    def jobs(self):
        status, body = self.host.request("/jobs?user=", cookies=cookie_jar(self.context))
        self.assertEqual(status, 200, "the host refused its own job list: %r" % (body,))
        return (body or {}).get("jobs", [])

    def wait_for_job(self, timeout=60):
        """The run exists on the host, whether it is still queued or voicing."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            for j in self.jobs():
                if j.get("status") == "error":
                    self.fail("the conversion failed: %s" % j.get("error"))
                if j.get("status") in ("queued", "running", "done"):
                    return j
            time.sleep(0.5)
        self.fail("no job ever started on the host\n%s" % self.host.tail())

    def wait_job_done(self, timeout=300):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for j in self.jobs():
                if j.get("status") == "error":
                    self.fail("the conversion failed: %s" % j.get("error"))
                if j.get("status") == "done":
                    return j
            time.sleep(1.0)
        self.fail("the run never finished\nhost jobs: %r\n%s"
                  % (self.jobs(), self.host.tail()))

    def shelf_line_for(self, title, timeout):
        """The shelf cell's voiced line, read until it changes or time runs out."""
        deadline = time.time() + timeout
        seen = ''
        while time.time() < deadline:
            for cell in self.shelf():
                if title in cell["title"]:
                    seen = cell["line"]
            # a poll lands every ~12 s, so reading more often than that is
            # enough to see the repaint without betting on its exact timing
            time.sleep(1.0)
        return seen

    def test_a_reloaded_page_follows_a_run_it_did_not_start(self):
        self.register("ui_reload")
        self.add_local_voice()

        status, add = self.host.request(
            "/book/example", cookies=cookie_jar(self.context), method="POST",
            body={"user": "ui_reload", "render": False})
        self.assertEqual(status, 200, "the example book did not import: %r" % (add,))
        book_id = add["book_id"]

        self.page.reload()
        self.wait_library(1)
        self.open_library()
        host = self.library_via_host()[0]
        title = host["title"]
        total = host["chapters"]
        self.assertEqual(host["rendered"], 0, "the book arrived already voiced")

        # Start a two-chapter run through the reader's own dialog, then leave
        # the page the way a phone does when it reloads.
        self.page.evaluate("() => openBook(%r)" % book_id)
        wait_until(self.page, "() => !!book && book.id === %r" % book_id)
        self.page.evaluate("() => openConvert()")
        wait_visible(self.page, "#convertdlg")
        wait_until(self.page, "() => { const v = document.querySelector('#cvvoice');"
                              " return !!(v && v.value); }")
        self.page.click("#cvlist input.chk[data-idx='0']")
        self.page.click("#cvlist input.chk[data-idx='1']")
        self.page.click("#cvsel")

        job = self.wait_for_job()
        self.assertEqual(job.get("total"), 2,
                         "the run does not cover the two chapters this test ticks: %r" % (job,))

        # The reload. Nothing after this touches the page.
        self.page.reload()
        self.wait_in_app()
        self.wait_library(1)
        self.open_library()
        self.assertEqual(self.page.evaluate("() => RENDERJOB"), None,
                         "the reloaded page thinks it owns the run; it did not start it")

        done = self.wait_job_done()
        self.assertEqual(done.get("current"), 2,
                         "the host did not finish both chapters: %r" % (done,))

        # The shelf has to read the host's answer without another reload. Give
        # it a poll cycle plus the settle read at the end of the run.
        line = ''
        deadline = time.time() + 90
        while time.time() < deadline:
            for cell in self.shelf():
                if title in cell["title"]:
                    line = cell["line"]
            if line.startswith("2 of "):
                break
            time.sleep(1.0)
        self.assertEqual(line, "2 of %d voiced" % total,
                         "the shelf kept its boot count while the page watched the "
                         "run finish: %r" % (line,))

        self.assert_no_page_errors()


if __name__ == "__main__":
    unittest.main()
