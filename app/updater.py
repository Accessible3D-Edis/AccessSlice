"""updater.py - download a new AccessSlice and install it from inside
the program (asked for by Edis 2026-12-05: "it will say, it is now
downloaded, do you wish to install, then you hit yes, and then it
starts installing").

Nothing happens on its own. The daily update check (online.py) only
learns that a newer version exists. Then the user presses "Download
and install" on Home. AccessSlice downloads the installer, checks it,
and asks "Install now?". Only a Yes starts it.

Where the installer comes from, and why it can be trusted (the
releases are not code-signed, so the check is AccessSlice's own):

- The download address is never taken from the website. AccessSlice
  builds it itself from the version number: the official GitHub
  release, https://github.com/Accessible3D-Edis/AccessSlice/releases/
  download/v<version>/AccessSlice-Setup-<version>.exe.
- The SHA-256 fingerprint the file must have comes from
  accessible3d.io's update answer (installer_sha256). Without one, no
  in-app install is offered, only the download page as before.
- So a fake installer would need GitHub AND accessible3d.io broken
  into at once. A file that does not match is deleted and never run.
  The fingerprint is checked again right before the installer starts.

Installing: the installer (Inno Setup) runs with /SILENT. It shows only
its progress window, asks no questions, keeps the install folder and
settings, and starts AccessSlice again when it is done (the [Run]
entry with skipifnotsilent in packaging/AccessSlice.iss). AccessSlice
closes itself a moment after starting it, so its files can be replaced.

Only the installed program can update itself (sys.frozen). Run from
the source, the update notice keeps the download page button only.
Installers are kept in an "updates" folder beside config.json, and
ones that are not newer than the running version are deleted at start.
"""

import hashlib
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import config_store
import diagnostics
import online
from version import VERSION

RELEASE_URL = ("https://github.com/Accessible3D-Edis/AccessSlice/releases/"
               "download/v{version}/AccessSlice-Setup-{version}.exe")
INSTALLER_NAME = "AccessSlice-Setup-{version}.exe"
INSTALLER_ARGS = ["/SILENT", "/NORESTART", "/CLOSEAPPLICATIONS"]
MAX_BYTES = 400 * 1024 * 1024     # the installer is about 80 MB
CHUNK = 256 * 1024
TIMEOUT_S = 30
QUIT_DELAY_S = 1.5                # lets the "installing" page arrive
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")

_lock = threading.Lock()
_job = None
# How AccessSlice closes itself; appwindow sets the real one. Tests
# replace it (and the launcher) so nothing is started or ended.
_quit = None
# Tests set a stand-in for urllib's urlopen; the suite never goes
# online (ACCESSSLICE_OFFLINE also stops a real download).
_OPENER = None


class UpdateError(Exception):
    pass


# ------------------------------------------------------------- facts

def updates_dir():
    """The folder for downloaded installers (looked up at call time,
    so the test suite's sandboxed config folder is honoured)."""
    return config_store.CONFIG_PATH.parent / "updates"


def installer_path(version):
    return updates_dir() / INSTALLER_NAME.format(version=version)


def release_url(version):
    if online.parse_version(version) is None:
        raise UpdateError(f"{version!r} is not a version number.")
    return RELEASE_URL.format(version=version)


def can_install():
    """Only the installed program replaces itself."""
    return bool(getattr(sys, "frozen", False)) and os.name == "nt"


def clean_sha(text):
    text = str(text or "").strip().lower()
    return text if _SHA_RE.match(text) else None


def offer(config, state=None):
    """(version, sha256, notes) when a newer version can be downloaded
    and installed from inside AccessSlice, else None."""
    found = online.update_available(config, state)
    if not found or not can_install():
        return None
    state = online.load_state() if state is None else state
    sha = clean_sha((state.get("latest") or {}).get("sha256"))
    if not sha:
        return None
    return found[0], sha, found[2]


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def ready_installer(version, sha):
    """The path of an already downloaded, matching installer, or None."""
    path = installer_path(version)
    try:
        if path.is_file() and file_sha256(path) == sha:
            return path
    except OSError:
        pass
    return None


def clean_old(current=VERSION):
    """Delete downloaded installers that are not newer than the running
    version (the update is done, or was never needed). Never raises."""
    ours = online.parse_version(current)
    try:
        for path in updates_dir().glob("AccessSlice-Setup-*"):
            m = re.match(r"AccessSlice-Setup-([\d.]+)\.exe(\.part)?$",
                         path.name)
            theirs = online.parse_version(m.group(1)) if m else None
            if theirs is None or ours is None or theirs <= ours:
                path.unlink()
    except OSError:
        pass


# ---------------------------------------------------------- download

class Download:
    """One installer download in a background thread.

    status: "downloading", "ready" (downloaded and the fingerprint
    matches), or "failed" (error says why, in words)."""

    def __init__(self, version, sha, url=None, opener=None):
        self.version = version
        self.sha = sha
        self.url = url or release_url(version)
        self._opener = opener or _OPENER or urllib.request.urlopen
        self.status = "downloading"
        self.done = 0
        self.total = 0
        self.error = ""
        self.path = None
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="accessslice-update")

    def start(self):
        self._thread.start()
        return self

    def wait(self, timeout=None):
        self._thread.join(timeout)

    def snapshot(self):
        return {"status": self.status, "version": self.version,
                "done": self.done, "total": self.total,
                "error": self.error,
                "path": str(self.path) if self.path else ""}

    def _run(self):
        final = installer_path(self.version)
        part = final.with_name(final.name + ".part")
        try:
            if self._opener is urllib.request.urlopen and online.offline():
                raise UpdateError("AccessSlice is set to stay offline "
                                  "(ACCESSSLICE_OFFLINE)")
            final.parent.mkdir(parents=True, exist_ok=True)
            req = urllib.request.Request(
                self.url, headers={"User-Agent": f"AccessSlice/{VERSION}"})
            digest = hashlib.sha256()
            with self._opener(req, timeout=TIMEOUT_S) as resp, \
                    open(part, "wb") as out:
                where = getattr(resp, "url", self.url) or self.url
                if not str(where).startswith("https://"):
                    raise UpdateError("the download was redirected away "
                                      "from a secure address")
                self.total = int(resp.headers.get("Content-Length") or 0)
                if self.total > MAX_BYTES:
                    raise UpdateError("the file is far larger than an "
                                      "AccessSlice installer")
                while True:
                    block = resp.read(CHUNK)
                    if not block:
                        break
                    self.done += len(block)
                    if self.done > MAX_BYTES:
                        raise UpdateError("the file is far larger than "
                                          "an AccessSlice installer")
                    digest.update(block)
                    out.write(block)
            if self.total and self.done != self.total:
                raise UpdateError("the download stopped before the end")
            if digest.hexdigest() != self.sha:
                raise UpdateError(
                    "the downloaded file is not the published installer "
                    "(its fingerprint does not match), so it was deleted "
                    "and will not be run")
            os.replace(part, final)
            self.path = final
            self.status = "ready"
            diagnostics.log(f"Update {self.version} downloaded and "
                            "verified")
        except Exception as e:  # noqa: BLE001 - every failure is told
            self.error = (str(e) if isinstance(e, UpdateError) else
                          f"the download failed ({type(e).__name__}: {e})")
            self.status = "failed"
            diagnostics.log(f"Update {self.version} download failed: "
                            f"{self.error}")
            try:
                part.unlink()
            except OSError:
                pass


def start_download(version, sha, url=None, opener=None):
    """Start (or keep) the download of version; returns the job. An
    installer already downloaded and matching is ready at once."""
    global _job
    with _lock:
        if (_job is not None and _job.version == version
                and _job.status in ("downloading", "ready")):
            return _job
        path = ready_installer(version, sha)
        job = Download(version, sha, url=url, opener=opener)
        if path:
            job.status, job.path = "ready", path
            job.done = job.total = path.stat().st_size
            _job = job
            return job
        _job = job.start()
        return job


def current():
    """The download job of this run, or None."""
    return _job


def progress_words(snap):
    """'34 of 81 MB downloaded' for the live region."""
    mb = 1024 * 1024
    if snap["total"]:
        return (f"{snap['done'] / mb:.0f} of {snap['total'] / mb:.0f} MB "
                "downloaded.")
    return f"{snap['done'] / mb:.0f} MB downloaded."


# ----------------------------------------------------------- install

def set_quit(fn):
    """appwindow tells the updater how to close AccessSlice."""
    global _quit
    _quit = fn


def _default_quit():
    os._exit(0)  # noqa: SLF001 - the installer must find the files free


def install(version, sha, launcher=None, quit_fn=None, delay=QUIT_DELAY_S):
    """Start the verified installer and close AccessSlice a moment
    later. Raises UpdateError (nothing started) when the file is
    missing or no longer matches its fingerprint."""
    path = ready_installer(version, sha)
    if path is None:
        raise UpdateError(
            "The downloaded installer is missing or has changed since it "
            "was checked, so it was not started. Download it again.")
    cmd = [str(path)] + INSTALLER_ARGS
    (launcher or _launch)(cmd)
    diagnostics.log(f"Started the installer for {version}; AccessSlice "
                    "closes now")
    quitter = quit_fn or _quit or _default_quit

    def later():
        time.sleep(delay)
        quitter()

    threading.Thread(target=later, daemon=True,
                     name="accessslice-quit").start()
    return cmd


def _launch(cmd):
    """Start the installer on its own: it must outlive AccessSlice."""
    flags = 0
    if os.name == "nt":
        flags = (subprocess.DETACHED_PROCESS
                 | subprocess.CREATE_NEW_PROCESS_GROUP)
    subprocess.Popen(cmd, close_fds=True, creationflags=flags,
                     cwd=str(Path(cmd[0]).parent))
