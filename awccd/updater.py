"""Manual updater: checks GitHub Releases and installs new versions on request.

Installs only ever happen when the user presses the button in the GUI (or runs
`awcc-cli update install`). Checking is manual too, unless the user opts in to
periodic background checks (config `update.auto_check`, off by default), which
only *report* a new version. Runs inside awccd (root). Clients never supply URLs or paths — the daemon only
ever talks to the hard-coded upstream repo over HTTPS — so the attack surface is
the same as the user running `git pull && ./packaging/install.sh` themselves,
and the trigger is gated by the same `wheel` socket as every other command.

Install flow:
  1. download the release's source tarball into STATE_DIR/update/,
  2. extract it (tarfile "data" filter: no absolute paths, links out, devices),
  3. sanity-check that the extracted tree is AWCC-Linux at the advertised version,
  4. hand off to that version's own packaging/install.sh via `systemd-run`.

Step 4 matters: install.sh restarts awccd, and a plain child process would live
in awccd's cgroup and be killed by that very restart. A transient systemd unit
runs outside it and survives. The staging dir lives under STATE_DIR (not /run/awcc)
for the same reason — RuntimeDirectory is wiped when the service stops.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.request

from . import __version__, protocol

REPO = "32bitcolor/awcc-linux"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
TARBALL_URL = f"https://github.com/{REPO}/archive/refs/tags/{{tag}}.tar.gz"

INSTALL_PREFIX = "/opt/awcc"
STAGING_DIR = os.path.join(protocol.STATE_DIR, "update")

HTTP_TIMEOUT = 20
MAX_TARBALL = 50 * 1024 * 1024

# Opt-in background checks.
CHECK_INTERVAL = 24 * 3600   # after a successful check
RETRY_INTERVAL = 3600        # after a failed one (e.g. offline at boot)
STARTUP_DELAY = 90           # let the network come up before the first check

# If the installer hasn't restarted us by now, it failed.
INSTALL_TIMEOUT = 180

_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_INIT_VERSION_RE = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.M)


def parse_version(s: str | None) -> tuple[int, int, int] | None:
    m = _VERSION_RE.match((s or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None  # type: ignore[return-value]


def _http_get(url: str, accept: str) -> urllib.request.addinfourl:
    req = urllib.request.Request(url, headers={
        "Accept": accept,
        "User-Agent": f"awcc-linux/{__version__}",
    })
    return urllib.request.urlopen(req, timeout=HTTP_TIMEOUT)


def install_blocker() -> str | None:
    """Why this daemon can't install updates, or None if it can."""
    if os.geteuid() != 0:
        return "the daemon isn't running as root (dev mode)"
    here = os.path.realpath(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if here != os.path.realpath(INSTALL_PREFIX):
        return (f"running from {here}, not an installed copy — "
                "update the checkout with git instead")
    if not shutil.which("systemd-run"):
        return "systemd-run not found"
    return None


class Updater:
    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self._lock = threading.Lock()   # one check/install at a time
        self._next_auto = time.monotonic() + STARTUP_DELAY
        self._install_started = 0.0
        self._install_unit = ""
        self._status = {
            "current": __version__,
            "latest": None,          # tag version string, e.g. "0.2.0"
            "available": False,
            "notes": "",
            "release_url": None,
            "published": None,
            "last_checked": None,    # unix time
            "checking": False,
            "installing": False,
            "error": None,
        }
        blocker = install_blocker()
        self._status.update(can_install=blocker is None, install_blocker=blocker)

    # -- state -------------------------------------------------------------

    def status(self) -> dict:
        if (self._status["installing"]
                and time.monotonic() - self._install_started > INSTALL_TIMEOUT):
            self._status.update(
                installing=False,
                error=f"the update didn't finish — see: journalctl -u {self._install_unit}")
        st = dict(self._status)
        st["auto_check"] = bool(self.cfg.update.get("auto_check"))
        return st

    def maybe_auto_check(self) -> None:
        """Called from the control tick; starts a background check when the user
        has opted in and one is due. Never installs anything."""
        if not self.cfg.update.get("auto_check"):
            return
        if time.monotonic() < self._next_auto or self._lock.locked():
            return
        threading.Thread(target=self.check, name="awccd-update-check",
                         daemon=True).start()

    # -- check -------------------------------------------------------------

    def check(self) -> dict:
        """Query GitHub for the latest release. Blocking; returns status()."""
        if not self._lock.acquire(blocking=False):
            return self.status()  # a check/install is already running
        self._status.update(checking=True, error=None)
        try:
            with _http_get(API_LATEST, "application/vnd.github+json") as resp:
                rel = json.load(resp)
            tag = rel.get("tag_name") or ""
            latest = parse_version(tag)
            if latest is None:
                raise ValueError(f"unrecognised release tag {tag!r}")
            current = parse_version(__version__) or (0, 0, 0)
            self._status.update(
                latest=".".join(map(str, latest)),
                available=latest > current,
                notes=(rel.get("body") or "").strip(),
                release_url=rel.get("html_url"),
                published=rel.get("published_at"),
                last_checked=time.time(),
            )
            self._next_auto = time.monotonic() + CHECK_INTERVAL
        except urllib.error.HTTPError as exc:
            # 404 == the repo has no published releases yet.
            msg = "no releases published yet" if exc.code == 404 else f"HTTP {exc.code}"
            self._status.update(error=f"update check failed: {msg}",
                                last_checked=time.time())
            self._next_auto = time.monotonic() + RETRY_INTERVAL
        except Exception as exc:  # noqa: BLE001 — offline, DNS, bad JSON...
            reason = getattr(exc, "reason", exc)
            self._status["error"] = f"update check failed: {reason}"
            self._next_auto = time.monotonic() + RETRY_INTERVAL
        finally:
            self._status["checking"] = False
            self._lock.release()
        if self._status["available"]:
            print(f"[awccd] update available: {__version__} -> "
                  f"{self._status['latest']}", flush=True)
        return self.status()

    # -- install -----------------------------------------------------------

    def install(self) -> dict:
        """Download + stage the latest release and launch its installer.

        Blocking until the installer has been handed to systemd; the installer
        then restarts this daemon. Raises on any failure (the engine turns that
        into an error reply)."""
        blocker = install_blocker()
        if blocker:
            raise RuntimeError(f"can't install the update: {blocker}")
        if not self._status["available"] or not self._status["latest"]:
            raise RuntimeError("no update available — run a check first")
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("an update check or install is already running")
        version = self._status["latest"]
        tag = f"v{version}"
        self._status.update(installing=True, error=None)
        try:
            src = self._stage(tag, version)
            unit = f"awcc-update-{int(time.time())}"
            subprocess.run(
                ["systemd-run", f"--unit={unit}", "--collect", "--quiet",
                 f"--description=AWCC-Linux update to {tag}",
                 "/bin/bash", os.path.join(src, "packaging", "install.sh")],
                check=True, capture_output=True, text=True, timeout=30)
            self._install_started, self._install_unit = time.monotonic(), unit
            print(f"[awccd] installing {tag} via transient unit {unit}.service "
                  f"(journalctl -u {unit})", flush=True)
            # Leave installing=True: the installer restarts us momentarily.
            return self.status()
        except subprocess.CalledProcessError as exc:
            self._status.update(installing=False,
                                error=f"install failed: {exc.stderr.strip() or exc}")
            raise RuntimeError(self._status["error"]) from exc
        except Exception as exc:
            self._status.update(installing=False, error=f"install failed: {exc}")
            raise
        finally:
            self._lock.release()

    def _stage(self, tag: str, version: str) -> str:
        """Fetch + extract the tarball. Returns the extracted source root."""
        shutil.rmtree(STAGING_DIR, ignore_errors=True)
        os.makedirs(STAGING_DIR, mode=0o700)
        archive = os.path.join(STAGING_DIR, f"{tag}.tar.gz")
        with _http_get(TARBALL_URL.format(tag=tag), "application/octet-stream") as resp, \
                open(archive, "wb") as fh:
            total = 0
            while chunk := resp.read(1 << 16):
                total += len(chunk)
                if total > MAX_TARBALL:
                    raise RuntimeError("download is unexpectedly large")
                fh.write(chunk)

        dest = os.path.join(STAGING_DIR, "src")
        with tarfile.open(archive, "r:gz") as tf:
            tf.extractall(dest, filter="data")
        # GitHub tarballs have one top-level dir: awcc-linux-<version>/
        roots = [d for d in os.listdir(dest) if os.path.isdir(os.path.join(dest, d))]
        if len(roots) != 1:
            raise RuntimeError("unexpected archive layout")
        src = os.path.join(dest, roots[0])

        installer = os.path.join(src, "packaging", "install.sh")
        init = os.path.join(src, "awccd", "__init__.py")
        if not (os.path.isfile(installer) and os.path.isfile(init)):
            raise RuntimeError("archive doesn't look like AWCC-Linux")
        with open(init) as fh:
            m = _INIT_VERSION_RE.search(fh.read())
        if not m or m.group(1) != version:
            raise RuntimeError(
                f"release {tag} contains version {m.group(1) if m else '?'}")
        return src
