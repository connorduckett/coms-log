"""One Coms Log at a time: a second launch brings the running window to the front and quits.

The running app writes its pid and port to instance.json in the data folder. A new launch asks that port for
/api/focus; only an answer that says it is Coms Log counts (a stale file or another program on the port is
ignored and this launch carries on normally).
"""
import json
import logging
import os
import sys
import urllib.request

from .paths import data_dir

log = logging.getLogger("comslog")


def _path():
    return os.path.join(data_dir(), "instance.json")


def focus_running():
    """True if another Coms Log is running and was asked to come to the front."""
    try:
        with open(_path(), encoding="utf-8") as f:
            info = json.load(f)
        pid, port = int(info.get("pid") or 0), int(info.get("port") or 0)
    except (OSError, ValueError, TypeError):
        return False
    if not port or pid == os.getpid():
        return False
    if sys.platform == "win32" and pid:
        try:   # let the running copy take the foreground (Windows only lets the active app hand it over)
            import ctypes
            ctypes.windll.user32.AllowSetForegroundWindow(pid)
        except Exception:
            pass
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/focus", timeout=2) as r:
            ok = json.loads(r.read() or b"{}").get("app") == "Coms Log"
    except Exception:
        return False
    if ok:
        log.info("already running (pid %s, port %s): brought it to the front", pid, port)
    return ok


def write(port):
    try:
        with open(_path(), "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "port": port}, f)
    except OSError as e:
        log.warning("instance file: %s", e)


def clear():
    """Remove the file if it is ours."""
    try:
        with open(_path(), encoding="utf-8") as f:
            if int(json.load(f).get("pid") or 0) != os.getpid():
                return
        os.remove(_path())
    except (OSError, ValueError, TypeError):
        pass
