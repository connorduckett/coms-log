"""Small HTTP server for the app's page and JSON API (stdlib only).

The desktop window loads http://127.0.0.1:<port>/. With "Share on the network" on, other computers and phones
on the same network can open http://<this-computer>:<port>/ to follow the log read-only. Changes (settings,
typed notes, clear) are only accepted from this computer and need the per-launch token the local page gets.
"""
import json
import logging
import mimetypes
import os
import secrets
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .paths import resource
from . import remote

log = logging.getLogger("comslog.web")
TOKEN = secrets.token_urlsafe(24)


def lan_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127.") and not i.startswith("169.254."))


class Server:
    def __init__(self, app):
        self.app = app
        self.httpd = None
        self.port = None
        self.responder = remote.Responder(app)

    def start(self):
        s = self.app.settings
        share = bool(s.get("share_lan")) and not self.app.following
        host = "0.0.0.0" if share else "127.0.0.1"
        want = int(s.get("port") or 8770)
        app = self.app

        class H(Handler):
            pass
        H.app = app
        for port in [want] + list(range(want + 1, want + 20)) + [0]:
            try:
                self.httpd = ThreadingHTTPServer((host, port), H)
                break
            except OSError:
                continue
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name="web").start()
        log.info("serving on %s:%d", host, self.port)
        if share:
            self.responder.start(self.port)      # lets other Coms Logs find this one by name
        else:
            self.responder.stop()

    def restart(self):
        old = self.httpd
        if old:
            old.shutdown()
            old.server_close()
        self.start()

    @property
    def local_url(self):
        return f"http://127.0.0.1:{self.port}/"


class Handler(BaseHTTPRequestHandler):
    app = None
    server_version = "ComsLog"

    def log_message(self, fmt, *args):
        pass

    @property
    def local(self):
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if not isinstance(body, (bytes, bytearray)):
            body = (json.dumps(body) if ctype.startswith("application/json") else str(body)).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            log.exception("GET %s", self.path)
            self._send(500, {"error": str(e)})

    def do_POST(self):
        try:
            if not self.local or self.headers.get("X-ComsLog-Token") != TOKEN:
                return self._send(403, {"error": "Changes can only be made on the computer running Coms Log"})
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            self._post(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            log.exception("POST %s", self.path)
            self._send(500, {"error": str(e)})

    def _get(self):
        app = self.app
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        path = u.path
        if path in ("/", "/index.html"):
            with open(resource("static", "index.html"), encoding="utf-8") as f:
                html = f.read()
            import sys
            boot = {"token": TOKEN if self.local else None, "version": __version__, "local": self.local,
                    "platform": sys.platform}
            html = html.replace("/*BOOT*/", "window.BOOT=" + json.dumps(boot) + ";")
            return self._send(200, html, "text/html; charset=utf-8")
        if path.startswith("/static/"):
            name = os.path.normpath(path[len("/static/"):]).replace("\\", "/")
            if name.startswith("..") or name.startswith("/"):
                return self._send(404, {"error": "not found"})
            fp = resource("static", *name.split("/"))
            if not os.path.isfile(fp):
                return self._send(404, {"error": "not found"})
            with open(fp, "rb") as f:
                return self._send(200, f.read(), mimetypes.guess_type(fp)[0] or "application/octet-stream")
        if app.following and self.local and path in ("/api/feed", "/api/days", "/api/day", "/api/search", "/api/export"):
            return self._proxy(path, u.query)
        if path == "/api/focus":
            # a second launch of the app asks the running one to come to the front, then quits
            if not self.local:
                return self._send(403, {"error": "local only"})
            if app.window:
                app.window.focus()
            return self._send(200, {"app": "Coms Log", "ok": True})
        if path == "/api/state":
            return self._send(200, app.state(full=self.local))
        if path == "/api/feed":
            return self._send(200, {"items": app.tr.feed(int(q.get("since") or 0)), "seq": app.tr.seq,
                                    "levels": app.audio.status(), "engine": app.tr.status(), "now": time.time()})
        if path == "/api/devices":
            if not self.local:
                return self._send(403, {"error": "local only"})
            return self._send(200, app.devices())
        if path == "/api/days":
            return self._send(200, {"days": app.tr.days()})
        if path == "/api/day":
            return self._send(200, {"items": app.tr.read_day(q.get("day", ""))})
        if path == "/api/search":
            return self._send(200, {"items": app.tr.search(q.get("q", ""))})
        if path == "/api/export":
            day, fmt = q.get("day", ""), q.get("fmt", "txt")
            fmt = "csv" if fmt == "csv" else "txt"
            body = app.tr.export(day, fmt)
            return self._send(200, body, "text/csv; charset=utf-8" if fmt == "csv" else "text/plain; charset=utf-8",
                              {"Content-Disposition": f'attachment; filename="coms-log-{day}.{fmt}"'})
        return self._send(404, {"error": "not found"})

    def _proxy(self, path, query):
        """Following another Coms Log: pass read-only requests through to it."""
        try:
            st, body, hdr = remote.fetch(self.app.settings.get("remote_url"), path + ("?" + query if query else ""))
        except Exception as e:
            return self._send(502, {"error": f"Lost connection to {self.app.settings.get('remote_name') or 'the shared Coms Log'} ({remote._short(e)})"})
        if path == "/api/feed" and st == 200:
            try:
                self.app.remote_items(json.loads(body).get("items"))
            except ValueError:
                pass
        extra = {"Content-Disposition": hdr["Content-Disposition"]} if hdr.get("Content-Disposition") else None
        return self._send(st, body, hdr.get("Content-Type") or "application/json; charset=utf-8", extra)

    def _post(self, b):
        app = self.app
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/settings":
            return self._send(200, app.update_settings(b))
        if path == "/api/note":
            item = app.add_note(b.get("ch"), b.get("text", ""))
            return self._send(200, {"ok": bool(item), "item": item})
        if path == "/api/clear":
            app.tr.clear_view()
            return self._send(200, {"ok": True})
        if path == "/api/gate":
            app.set_gate(b.get("ch"), float(b.get("gate_db", -45)))
            return self._send(200, {"ok": True})
        if path == "/api/install-update":
            return self._send(200, app.updates.start_install())
        if path == "/api/check-updates":
            app.updates.check_now()
            return self._send(200, {"ok": True})
        if path == "/api/discover":
            return self._send(200, {"found": remote.discover()})
        if path == "/api/probe":
            url = remote.normalize_url(b.get("url"))
            if not url:
                return self._send(200, {"ok": False, "error": "That doesn't look like an address. Try 192.168.1.20 or 192.168.1.20:8770"})
            return self._send(200, dict(remote.probe(url), url=url))
        if path == "/api/test-alert":
            app.alert("Test alert")
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})
