"""The in-app update: download the installer, check it, ask, install
(asked for by Edis 2026-12-05).

What must hold:
- Nothing is downloaded until the user presses the button, and nothing
  is installed until they answer Yes.
- The installer comes only from the official GitHub release of that
  exact version, and only a file whose SHA-256 matches the one in the
  update answer is ever kept or started - checked again right before
  it starts. Without a SHA-256 in the answer, only the download page
  is offered, as before.
- Only the installed program offers it (sys.frozen); run from source
  it never does.
- The suite never downloads anything or starts a program: the opener,
  the launcher and the quit are stand-ins here.
"""

import hashlib
import http.client
import io
import shutil
import threading
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer

import support
import config_store
import online
import server
import updater
import webui
from version import VERSION

INSTALLER = b"MZ fake installer " * 1000
SHA = hashlib.sha256(INSTALLER).hexdigest()
NEWER = "9.1.0"


class FakeResponse(io.BytesIO):
    def __init__(self, data, url, length=None):
        super().__init__(data)
        self.url = url
        self.headers = {"Content-Length": str(len(data) if length is None
                                              else length)}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class FakeOpener:
    """Stands in for urlopen: records what was asked, answers bytes."""

    def __init__(self, data=INSTALLER, final_url=None, length=None):
        self.data = data
        self.final_url = final_url
        self.length = length
        self.asked = []

    def __call__(self, req, timeout=None):
        self.asked.append(req.full_url)
        return FakeResponse(self.data, self.final_url or req.full_url,
                            self.length)


class Case(unittest.TestCase):

    def setUp(self):
        self.sandbox = support.make_sandbox()
        self.addCleanup(shutil.rmtree, self.sandbox, ignore_errors=True)
        old_config = config_store.CONFIG_PATH
        config_store.CONFIG_PATH = self.sandbox / "config.json"
        self.addCleanup(setattr, config_store, "CONFIG_PATH", old_config)
        config_store.save({"slicer": "bambu"})
        self.addCleanup(setattr, updater, "_job", None)
        updater._job = None
        old_can = updater.can_install
        updater.can_install = lambda: True
        self.addCleanup(setattr, updater, "can_install", old_can)

    def announce(self, version=NEWER, sha=SHA):
        state = online.load_state()
        state["latest"] = {"version": version,
                           "url": online.DEFAULT_DOWNLOAD_URL,
                           "notes": "Tilt and plate types.",
                           "sha256": sha}
        online.save_state(state)

    def download(self, opener=None, version=NEWER, sha=SHA):
        job = updater.Download(version, sha, opener=opener or FakeOpener())
        job.start().wait(10)
        return job


class OfferTests(Case):

    def test_offered_with_a_newer_version_and_its_fingerprint(self):
        self.announce()
        self.assertEqual(updater.offer(config_store.load()),
                         (NEWER, SHA, "Tilt and plate types."))

    def test_not_offered_without_a_fingerprint(self):
        self.announce(sha="")
        self.assertIsNone(updater.offer(config_store.load()))

    def test_not_offered_for_the_running_version(self):
        self.announce(version=VERSION)
        self.assertIsNone(updater.offer(config_store.load()))

    def test_not_offered_when_run_from_source(self):
        updater.can_install = lambda: False
        self.announce()
        self.assertIsNone(updater.offer(config_store.load()))

    def test_not_offered_with_the_update_check_off(self):
        self.announce()
        config = config_store.load()
        config["update_check"] = False
        self.assertIsNone(updater.offer(config))

    def test_the_address_is_built_from_the_version_alone(self):
        self.assertEqual(
            updater.release_url("1.3.0"),
            "https://github.com/Accessible3D-Edis/AccessSlice/releases/"
            "download/v1.3.0/AccessSlice-Setup-1.3.0.exe")
        for bad in ("1.3.0/../../evil", "latest", ""):
            with self.assertRaises(updater.UpdateError):
                updater.release_url(bad)

    def test_the_update_check_keeps_only_a_real_fingerprint(self):
        self.assertEqual(online._clean_sha(SHA.upper()), SHA)
        self.assertEqual(online._clean_sha("abc"), "")
        self.assertEqual(online._clean_sha(None), "")


class DownloadTests(Case):

    def test_a_matching_download_is_kept(self):
        opener = FakeOpener()
        job = self.download(opener)
        self.assertEqual(job.status, "ready", job.error)
        self.assertEqual(opener.asked, [updater.release_url(NEWER)])
        self.assertEqual(job.path.read_bytes(), INSTALLER)
        self.assertEqual(list(updater.updates_dir().glob("*.part")), [])

    def test_a_different_file_is_deleted_and_never_kept(self):
        job = self.download(FakeOpener(data=b"MZ something else"))
        self.assertEqual(job.status, "failed")
        self.assertIn("fingerprint does not match", job.error)
        self.assertEqual(list(updater.updates_dir().iterdir()), [])

    def test_a_redirect_to_plain_http_is_refused(self):
        job = self.download(FakeOpener(final_url="http://example.org/x"))
        self.assertEqual(job.status, "failed")
        self.assertIn("secure address", job.error)

    def test_a_cut_off_download_fails(self):
        job = self.download(FakeOpener(length=len(INSTALLER) + 10))
        self.assertEqual(job.status, "failed")
        self.assertIn("stopped before the end", job.error)

    def test_an_oversized_file_is_refused_before_reading(self):
        job = self.download(FakeOpener(length=updater.MAX_BYTES + 1))
        self.assertEqual(job.status, "failed")
        self.assertIn("far larger", job.error)

    def test_offline_means_no_download(self):
        # support sets ACCESSSLICE_OFFLINE; the real urlopen is refused.
        job = updater.Download(NEWER, SHA)
        job.start().wait(10)
        self.assertEqual(job.status, "failed")
        self.assertIn("offline", job.error)

    def test_an_installer_already_downloaded_is_ready_at_once(self):
        self.download()
        opener = FakeOpener()
        job = updater.start_download(NEWER, SHA, opener=opener)
        self.assertEqual(job.status, "ready")
        self.assertEqual(opener.asked, [])

    def test_progress_in_words(self):
        snap = {"done": 34 * 1048576, "total": 81 * 1048576}
        self.assertEqual(updater.progress_words(snap),
                         "34 of 81 MB downloaded.")

    def test_old_installers_are_cleaned_up(self):
        folder = updater.updates_dir()
        folder.mkdir(parents=True)
        for name in ("AccessSlice-Setup-1.0.0.exe",
                     f"AccessSlice-Setup-{VERSION}.exe",
                     "AccessSlice-Setup-1.0.0.exe.part",
                     f"AccessSlice-Setup-{NEWER}.exe"):
            (folder / name).write_bytes(b"x")
        updater.clean_old()
        self.assertEqual([p.name for p in folder.iterdir()],
                         [f"AccessSlice-Setup-{NEWER}.exe"])


class InstallTests(Case):

    def test_install_starts_the_checked_installer_silently_then_quits(self):
        self.download()
        started, quit_called = [], threading.Event()
        cmd = updater.install(NEWER, SHA, launcher=started.append,
                              quit_fn=quit_called.set, delay=0)
        self.assertEqual(started, [cmd])
        self.assertEqual(cmd[0], str(updater.installer_path(NEWER)))
        self.assertIn("/SILENT", cmd)
        self.assertTrue(quit_called.wait(5))

    def test_a_file_changed_after_the_check_is_never_started(self):
        job = self.download()
        job.path.write_bytes(b"MZ swapped")
        started = []
        with self.assertRaises(updater.UpdateError):
            updater.install(NEWER, SHA, launcher=started.append,
                            quit_fn=lambda: None, delay=0)
        self.assertEqual(started, [])

    def test_no_download_means_nothing_starts(self):
        started = []
        with self.assertRaises(updater.UpdateError):
            updater.install(NEWER, SHA, launcher=started.append,
                            quit_fn=lambda: None, delay=0)
        self.assertEqual(started, [])

    def test_the_installer_restarts_accessslice_after_a_silent_run(self):
        iss = (support.REPO_ROOT / "packaging" / "AccessSlice.iss"
               ).read_text(encoding="utf-8")
        self.assertIn("Flags: nowait skipifnotsilent", iss)


class PageTests(Case):

    def test_home_offers_download_and_install(self):
        found = (NEWER, online.DEFAULT_DOWNLOAD_URL, "")
        html = webui.update_notice(found, (NEWER, SHA, ""), None)
        self.assertIn("Download and install AccessSlice 9.1.0", html)
        self.assertIn('action="/update/download"', html)
        self.assertIn("opens your browser", html)

    def test_without_in_app_only_the_browser(self):
        found = (NEWER, online.DEFAULT_DOWNLOAD_URL, "")
        html = webui.update_notice(found)
        self.assertNotIn("/update/download", html)
        self.assertIn('action="/update/open"', html)

    def test_the_question_after_the_download(self):
        job = self.download()
        html = webui.render_update((NEWER, SHA, ""), job.snapshot())
        self.assertIn("is downloaded -\ninstall it now?", html)
        self.assertIn('action="/update/install"', html)
        self.assertIn("Yes, install now", html)
        self.assertIn("Not now", html)
        self.assertNotIn("not saved yet", html)
        html = webui.render_update((NEWER, SHA, ""), job.snapshot(),
                                   unsaved=True)
        self.assertIn("changes that are not saved yet", html)

    def test_progress_and_failure_pages(self):
        snap = {"status": "downloading", "version": NEWER, "done": 0,
                "total": 0, "error": "", "path": ""}
        html = webui.render_update((NEWER, SHA, ""), snap)
        self.assertIn('id="update-line" aria-live="polite"', html)
        snap.update(status="failed", error="the download stopped")
        html = webui.render_update((NEWER, SHA, ""), snap)
        self.assertIn("The download stopped.", html)
        self.assertIn("Try the download again", html)


class OverHttpTests(Case):

    def setUp(self):
        super().setUp()
        server.state["session"] = None
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever,
                         daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.opener = FakeOpener()
        updater._OPENER = self.opener
        self.addCleanup(setattr, updater, "_OPENER", None)
        self.started = []
        old_launch = updater._launch
        updater._launch = self.started.append
        self.addCleanup(setattr, updater, "_launch", old_launch)
        fake_exe = support.make_fake_studio(self.sandbox)
        config_store.save({
            "slicer": "bambu", "slicer_exe": str(fake_exe),
            "projects_dir": str(self.sandbox / "projects"),
            "known_printers": ["Bambu Lab H2C 0.4 nozzle"],
            "usage_stats": False})
        self.quits = []
        old_quit = updater._quit
        updater.set_quit(lambda: self.quits.append(True))
        self.addCleanup(updater.set_quit, old_quit)

    def request(self, method, url, form=None):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.httpd.server_address[1], timeout=10)
        try:
            if form is None:
                conn.request(method, url)
            else:
                conn.request(method, url,
                             body=urllib.parse.urlencode(form),
                             headers={"Content-Type": "application/"
                                      "x-www-form-urlencoded"})
            r = conn.getresponse()
            return (r.status, dict(r.getheaders()),
                    r.read().decode("utf-8"))
        finally:
            conn.close()

    def test_download_ask_install(self):
        self.announce()
        _s, _h, home = self.request("GET", "/")
        self.assertIn("Download and install AccessSlice 9.1.0", home)
        status, headers, _b = self.request("POST", "/update/download", {})
        self.assertEqual(status, 303)
        self.assertTrue(headers["Location"].startswith("/update"))
        updater.current().wait(10)
        _s, _h, body = self.request("GET", "/api/update")
        self.assertIn('"next": "/update"', body)
        _s, _h, page = self.request("GET", "/update")
        self.assertIn("install it now?", page)
        self.assertEqual(self.started, [])          # nothing yet
        _s, _h, home = self.request("GET", "/")
        self.assertIn("Install AccessSlice 9.1.0", home)
        status, _h, page = self.request("POST", "/update/install", {})
        self.assertEqual(status, 200)
        self.assertIn("Installing AccessSlice 9.1.0", page)
        self.assertEqual(len(self.started), 1)
        self.assertIn("/SILENT", self.started[0])

    def test_nothing_to_download_without_an_offer(self):
        status, headers, _b = self.request("POST", "/update/download", {})
        self.assertEqual(status, 303)
        self.assertEqual(self.opener.asked, [])
        _s, _h, page = self.request("GET", "/update")
        self.assertIn("No update to install", page)
        self.request("POST", "/update/install", {})
        self.assertEqual(self.started, [])


if __name__ == "__main__":
    unittest.main()
