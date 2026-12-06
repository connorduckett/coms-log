"""Following another Coms Log on the network.

A Coms Log with "Share on the network" on answers a small UDP broadcast ("who's out there?") so other copies
can list it by name; nobody has to type an IP address. A copy set to follow it keeps its own window (float on
top, see-through, tint, text size) and fetches the log from the sharing computer over plain HTTP, read-only.
"""
import errno
import json
import logging
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__

log = logging.getLogger("comslog.remote")
DISCOVERY_PORT = 8769
ASK = b"COMSLOG_DISCOVER_1"


# ---------------------------------------------------------------- macOS Local Network permission
# macOS (15+) asks before an app may talk to other devices on the local network. When Coms Log isn't allowed
# (refused, or an update counts as a new app because it isn't signed) every LAN send fails with "No route to
# host" (EHOSTUNREACH) or EPERM while the network itself is fine. Remember when that last happened so the page
# can say how to fix it, instead of shared logs and following just silently not working.
_lan_blocked_at = 0.0
_lan_checked_at = 0.0


def _errno(e):
    for x in (e, getattr(e, "reason", None), getattr(e, "__cause__", None)):
        n = getattr(x, "errno", None)
        if n:
            return n
    return None


def note_lan_error(e):
    global _lan_blocked_at
    if sys.platform == "darwin" and _errno(e) in (errno.EHOSTUNREACH, errno.EPERM):
        if not lan_blocked():
            log.warning("macOS looks to be blocking local network access (%s)", e)
        _lan_blocked_at = time.time()


def note_lan_ok():
    global _lan_blocked_at
    _lan_blocked_at = 0.0


def lan_blocked():
    return sys.platform == "darwin" and time.time() - _lan_blocked_at < 90


def check_lan(every=60):
    """macOS only, while sharing or following: send one empty datagram to the subnet broadcast address on the
    discovery port (responders ignore anything that isn't a discovery question) to see if the OS lets it out."""
    global _lan_checked_at
    if sys.platform != "darwin" or time.time() - _lan_checked_at < every:
        return
    _lan_checked_at = time.time()
    addrs = [a for a in _broadcast_addrs() if a != "255.255.255.255"]
    if not addrs:
        return
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.sendto(b"\n", (addrs[0], DISCOVERY_PORT))
        note_lan_ok()
    except OSError as e:
        note_lan_error(e)
    finally:
        s.close()


def host_name():
    n = socket.gethostname() or "Coms Log"
    return re.sub(r"\.local$", "", n)


def normalize_url(s):
    """'192.168.1.20', '192.168.1.20:8770', 'http://host:8770/...' -> 'http://host:port/' (or None)."""
    s = (s or "").strip()
    if not s:
        return None
    if "://" not in s:
        s = "http://" + s
    u = urllib.parse.urlparse(s)
    if u.scheme != "http" or not u.hostname or not re.fullmatch(r"[A-Za-z0-9.\-]+|[0-9a-fA-F:]+", u.hostname):
        return None
    try:
        port = u.port or 8770
    except ValueError:
        return None
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    return f"http://{host}:{port}/"


# ---------------------------------------------------------------- answering (on the sharing computer)
class Responder:
    def __init__(self, app):
        self.app = app
        self.sock = None
        self.stop_flag = threading.Event()

    def start(self, port):
        self.stop()
        self.stop_flag = threading.Event()
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", DISCOVERY_PORT))
            s.settimeout(1.0)
        except OSError as e:
            log.warning("discovery responder: %s", e)
            return
        self.sock = s
        threading.Thread(target=self._loop, args=(s, port, self.stop_flag), daemon=True, name="discovery").start()

    def _loop(self, s, port, stop):
        while not stop.is_set():
            try:
                data, addr = s.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                break
            if data.strip() != ASK:
                continue
            reply = {"app": "comslog", "name": host_name(), "port": port, "version": __version__,
                     "channels": len([c for c in self.app.settings.get("channels") if c.get("enabled", True)])}
            try:
                s.sendto(json.dumps(reply).encode(), addr)
            except OSError as e:
                note_lan_error(e)
        try:
            s.close()
        except OSError:
            pass

    def stop(self):
        self.stop_flag.set()
        self.sock = None


# ---------------------------------------------------------------- finding (on the following computer)
def _broadcast_addrs():
    from .server import lan_ips
    out = {"255.255.255.255"}
    for ip in lan_ips():
        p = ip.split(".")
        if len(p) == 4:
            out.add(".".join(p[:3] + ["255"]))       # /24 broadcast: helps when there are several adapters
    return out


def discover(wait=1.6):
    found = {}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind(("", 0))
        s.settimeout(0.25)
        sent = False
        for a in _broadcast_addrs():
            for _ in range(2):
                try:
                    s.sendto(ASK, (a, DISCOVERY_PORT))
                    sent = True
                except OSError as e:
                    note_lan_error(e)
        if sent:
            note_lan_ok()
        end = time.time() + wait
        while time.time() < end:
            try:
                data, addr = s.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                d = json.loads(data)
                if d.get("app") != "comslog":
                    continue
                port = int(d.get("port") or 8770)
            except (ValueError, TypeError):
                continue
            url = f"http://{addr[0]}:{port}/"
            found[url] = {"url": url, "name": str(d.get("name") or addr[0])[:60], "ip": addr[0],
                          "version": str(d.get("version") or ""), "channels": int(d.get("channels") or 0)}
    finally:
        s.close()
    from .server import lan_ips
    mine = set(lan_ips()) | {"127.0.0.1"}
    for v in found.values():
        v["self"] = v["ip"] in mine
    return sorted(found.values(), key=lambda v: (v["self"], v["name"].lower()))


# ---------------------------------------------------------------- fetching
def fetch(base, path, timeout=5):
    """GET base+path from the shared Coms Log. Returns (status, body bytes, headers)."""
    req = urllib.request.Request(base.rstrip("/") + path, headers={"User-Agent": f"ComsLog/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        note_lan_ok()
        return e.code, e.read(), dict(e.headers)
    except OSError as e:          # URLError is an OSError too
        note_lan_error(e)
        raise
    note_lan_ok()
    return out


def probe(base):
    """Is there a shared Coms Log at this address? Returns {"ok", "name", "error"}."""
    try:
        st, body, _ = fetch(base, "/api/state", timeout=4)
        d = json.loads(body)
        if st != 200 or "channels" not in d:
            return {"ok": False, "error": "That address answered, but it isn't a Coms Log."}
        return {"ok": True, "name": d.get("host") or base, "version": d.get("version")}
    except Exception as e:
        return {"ok": False, "error": f"Couldn't reach it ({_short(e)}). Is “Share on the network” on there?"}


def _short(e):
    r = getattr(e, "reason", None)
    return str(r or e)[:80]
