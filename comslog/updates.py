"""Tells the user when a newer Coms Log is on GitHub (checks at startup and every 6 hours), and installs it when
they press Update. Nothing is downloaded or installed unless they ask. Only the public "latest release" page and
its zips are read; nothing about this computer is sent beyond a generic User-Agent.

Updating (packaged app on Windows or macOS only):
  1. download this computer's zip from the release and check its size and SHA-256 against GitHub's listing
  2. unzip it into a folder next to the installed app (same disk, so the swap is a rename)
  3. start a small script that waits for this process to end, renames the old app aside, moves the new one into
     its place (putting the old one back if that fails) and opens it
  4. quit
If anything before step 4 goes wrong the running app is left alone and the page offers Download instead.
"""
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

from . import APP_NAME, __version__

log = logging.getLogger("comslog.updates")
REPO = "connorduckett/coms-log"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES = f"https://github.com/{REPO}/releases/latest"


def _ssl_context():
    """The packaged macOS app's Python can't see the Mac's own certificate store, so HTTPS fails with
    CERTIFICATE_VERIFY_FAILED. Use the certifi bundle shipped inside the app; fall back to the system store."""
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _asset(assets):
    """The zip built for this computer (ComsLog-<ver>-windows-x64.zip / -macos-arm64.zip), if the release has one."""
    want = "windows" if sys.platform.startswith("win") else "macos" if sys.platform == "darwin" else None
    for a in assets or []:
        name, url = (a.get("name") or "").lower(), a.get("browser_download_url") or ""
        if want and want in name and name.endswith(".zip") and url.startswith(f"https://github.com/{REPO}/"):
            digest = a.get("digest") or ""
            return {"url": url, "name": a.get("name"), "size": int(a.get("size") or 0),
                    "sha256": digest[7:].lower() if digest.startswith("sha256:") else None}
    return None


def _ver(s):
    return tuple(int(x) for x in re.findall(r"\d+", s or "")[:3]) or (0,)


def installed_app():
    """Where the running packaged app lives: the .app bundle on macOS, the folder holding the .exe on Windows.
    None when running from source, or when the app can't replace itself (see install_blocker)."""
    if not getattr(sys, "frozen", False):
        return None
    exe = os.path.abspath(sys.executable)
    if sys.platform == "darwin":
        app = os.path.dirname(os.path.dirname(os.path.dirname(exe)))     # X.app/Contents/MacOS/X
        return app if app.endswith(".app") else None
    if sys.platform == "win32":
        return os.path.dirname(exe)
    return None


def install_blocker():
    """Why Update can't work here (shown to the user), or None."""
    if sys.platform not in ("darwin", "win32"):
        return "Updating from the app works on Windows and macOS."
    if not getattr(sys, "frozen", False):
        return "Running from source: update with git pull."
    app = installed_app()
    if not app:
        return "Couldn't find where Coms Log is installed."
    if "/AppTranslocation/" in app:
        # macOS runs an unsigned app opened straight from Downloads from a hidden read-only copy
        return "Move Coms Log to your Applications folder (drag it there in Finder), open it from there, then update."
    if not os.access(os.path.dirname(app), os.W_OK):
        return f"Coms Log can't write to {os.path.dirname(app)}, so it can't replace itself there."
    return None


class Updater:
    def __init__(self, settings):
        self.settings = settings
        self.latest = None        # {"version", "url", "notes", "published", "asset"}
        self.checked = 0.0
        self.error = None
        self.install = {"state": "idle"}   # idle | downloading (progress 0..1) | installing | restarting | error
        self.quit = None          # set by the app: closes the window and exits
        self._wake = threading.Event()
        self._lock = threading.Lock()

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="updates").start()

    def check_now(self):
        self._wake.set()

    def _loop(self):
        time.sleep(5)
        while True:
            if self.settings.get("check_updates", True):
                self._check()
            self._wake.wait(6 * 3600)
            self._wake.clear()

    def _check(self):
        try:
            req = urllib.request.Request(API, headers={"Accept": "application/vnd.github+json",
                                                       "User-Agent": f"ComsLog/{__version__}"})
            with urllib.request.urlopen(req, timeout=15, context=_ssl_context()) as r:
                d = json.load(r)
            self.latest = {"version": (d.get("tag_name") or "").lstrip("v"), "url": d.get("html_url") or RELEASES,
                           "notes": (d.get("body") or "")[:2000], "published": d.get("published_at"),
                           "asset": _asset(d.get("assets"))}
            self.error = None
        except Exception as e:
            self.error = str(e)
            log.info("update check failed: %s", e)
        self.checked = time.time()

    def _newer(self):
        lt = self.latest
        return bool(lt and lt["version"] and _ver(lt["version"]) > _ver(__version__))

    def status(self):
        lt = self.latest
        asset = (lt or {}).get("asset")
        blocker = install_blocker() if asset else "This release has no download for this computer."
        return {"current": __version__, "available": self._newer(), "latest": lt["version"] if lt else None,
                "url": lt["url"] if lt else RELEASES, "download": asset["url"] if asset else None,
                "can_install": bool(asset and not blocker and self.quit), "install_blocker": blocker,
                "install": dict(self.install), "checked": self.checked, "error": self.error,
                "enabled": bool(self.settings.get("check_updates", True))}

    # ---------------- installing ----------------

    def start_install(self):
        with self._lock:
            if self.install["state"] in ("downloading", "installing", "restarting"):
                return {"ok": True}
            st = self.status()
            if not st["available"]:
                return {"ok": False, "error": "No newer version to install."}
            if not st["can_install"]:
                return {"ok": False, "error": st["install_blocker"] or "Can't update from here."}
            self.install = {"state": "downloading", "progress": 0.0, "version": self.latest["version"]}
        threading.Thread(target=self._install, args=(self.latest["version"], self.latest["asset"]),
                         daemon=True, name="install-update").start()
        return {"ok": True}

    def _install(self, version, asset):
        from .paths import sub
        work = sub("updates")
        app = installed_app()
        stage = os.path.join(os.path.dirname(app), f".{APP_NAME} {version} update")
        try:
            os.makedirs(stage, exist_ok=True)      # fail now, not after a 90 MB download, if the folder is read-only
            zp = self._download(asset, os.path.join(work, asset["name"]))
            self.install = {"state": "installing", "version": version}
            new = _unpack(zp, stage)
            os.remove(zp)
            script = _write_swap_script(work, app, new, stage)
            _launch(script, work)
            log.info("update %s staged at %s; quitting so it can replace %s", version, new, app)
            self.install = {"state": "restarting", "version": version}
            time.sleep(0.8)                   # let the page show "Restarting…"
            self.quit()
        except Exception as e:
            log.exception("update to %s failed", version)
            shutil.rmtree(stage, ignore_errors=True)
            self.install = {"state": "error", "version": version, "error": str(e)[:200]}

    def _download(self, asset, dst):
        req = urllib.request.Request(asset["url"], headers={"User-Agent": f"ComsLog/{__version__}"})
        h, got = hashlib.sha256(), 0
        with urllib.request.urlopen(req, timeout=30, context=_ssl_context()) as r, open(dst + ".part", "wb") as f:
            total = asset["size"] or int(r.headers.get("Content-Length") or 0)
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                got += len(chunk)
                if total:
                    self.install = dict(self.install, progress=min(got / total, 1.0))
        if asset["size"] and got != asset["size"]:
            raise RuntimeError(f"Download was incomplete ({got} of {asset['size']} bytes). Try again.")
        if asset["sha256"] and h.hexdigest() != asset["sha256"]:
            raise RuntimeError("Download didn't match the release's checksum. Try again.")
        os.replace(dst + ".part", dst)
        return dst


def _unpack(zp, stage):
    """Unzip next to the installed app and return the path of the new app inside it."""
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage)
    if sys.platform == "darwin":
        # ditto keeps the bundle's symlinks, permissions and signature; Python's zipfile doesn't
        subprocess.run(["ditto", "-x", "-k", zp, stage], check=True, capture_output=True)
        new = os.path.join(stage, APP_NAME + ".app")
        ok = os.path.isfile(os.path.join(new, "Contents", "MacOS", APP_NAME))
    else:
        import zipfile
        with zipfile.ZipFile(zp) as z:
            for n in z.namelist():           # refuse anything that would land outside the staging folder
                if os.path.isabs(n) or ".." in n.replace("\\", "/").split("/"):
                    raise RuntimeError("The update zip has an unexpected layout.")
            z.extractall(stage)
        new = os.path.join(stage, APP_NAME)
        ok = os.path.isfile(os.path.join(new, APP_NAME + ".exe"))
    if not ok:
        raise RuntimeError("The update zip has an unexpected layout.")
    return new


def _write_swap_script(work, app, new, stage):
    old = app + ".previous"
    pid = os.getpid()
    if sys.platform == "darwin":
        q = shlex.quote
        body = f"""#!/bin/sh
# Coms Log updater: wait for the old copy to quit, swap in the new one, open it.
OLD={q(app)}; NEW={q(new)}; BAK={q(old)}; STAGE={q(stage)}
i=0
while kill -0 {pid} 2>/dev/null; do
  i=$((i+1)); if [ $i -ge 60 ]; then echo "old copy still running; update skipped"; rm -rf "$STAGE"; exit 1; fi
  sleep 1
done
rm -rf "$BAK"
if mv "$OLD" "$BAK"; then
  if mv "$NEW" "$OLD"; then rm -rf "$BAK"; echo "updated"; else mv "$BAK" "$OLD"; echo "swap failed; old copy restored"; fi
else
  echo "couldn't move the old copy; update skipped"
fi
rm -rf "$STAGE"
xattr -dr com.apple.quarantine "$OLD" 2>/dev/null
open "$OLD"
rm -f "$0"
"""
        path = os.path.join(work, "swap.sh")
    else:
        def v(s):                             # cmd: % starts a variable, so double it in literal paths
            return s.replace("%", "%%")
        exe = os.path.join(app, APP_NAME + ".exe")
        body = f"""@echo off
chcp 65001 >NUL
rem Coms Log updater: wait for the old copy to quit, swap in the new one, open it.
set "OLD={v(app)}"
set "NEW={v(new)}"
set "BAK={v(old)}"
set "STAGE={v(stage)}"
set /a N=0
:wait
tasklist /FI "PID eq {pid}" /NH 2>NUL | find " {pid} " >NUL
if errorlevel 1 goto gone
set /a N+=1
if %N% GEQ 60 goto skip
ping -n 2 127.0.0.1 >NUL
goto wait
:gone
if exist "%BAK%" rmdir /s /q "%BAK%"
set /a N=0
:moveold
move "%OLD%" "%BAK%" >NUL 2>&1
if not errorlevel 1 goto movenew
set /a N+=1
if %N% GEQ 15 goto skip
ping -n 2 127.0.0.1 >NUL
goto moveold
:movenew
move "%NEW%" "%OLD%" >NUL 2>&1
if errorlevel 1 goto restore
echo updated
rmdir /s /q "%BAK%"
goto open
:restore
echo swap failed; old copy restored
move "%BAK%" "%OLD%" >NUL 2>&1
goto open
:skip
echo old copy still running or locked; update skipped
:open
rmdir /s /q "%STAGE%" 2>NUL
start "" "{v(exe)}"
(goto) 2>NUL & del "%~f0"
"""
        path = os.path.join(work, "swap.cmd")
    with open(path, "w", encoding="utf-8", newline="\n" if sys.platform == "darwin" else "\r\n") as f:
        f.write(body)
    return path


def _launch(script, work):
    """Start the swap script so it outlives this process."""
    out = open(os.path.join(work, "update.log"), "a", encoding="utf-8")
    out.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} from {__version__} ---\n")
    out.flush()
    if sys.platform == "darwin":
        subprocess.Popen(["/bin/sh", script], cwd=work, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                         start_new_session=True, close_fds=True)
    else:
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        args = dict(cwd=work, stdin=subprocess.DEVNULL, stdout=out, stderr=out, close_fds=True)
        try:
            subprocess.Popen(["cmd.exe", "/d", "/c", script], creationflags=flags | 0x01000000, **args)  # BREAKAWAY_FROM_JOB
        except OSError:
            subprocess.Popen(["cmd.exe", "/d", "/c", script], creationflags=flags, **args)
    out.close()
