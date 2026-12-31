"""The request handlers: how an answer is written. What each path answers is in routes.py."""
import gzip
import json
from http.server import BaseHTTPRequestHandler

import spaghetti
from pygmy_http import auth, routes


class Handler(BaseHTTPRequestHandler):
    """The server makes a subclass with its own `get_app`."""

    protocol_version = "HTTP/1.1"
    timeout = 60
    get_app = None  # () -> App

    @property
    def app(self):
        """Looked up at each use: one connection serves many requests, and the test kit swaps the App."""
        return self.get_app()

    def log_message(self, *args):
        pass

    def packed(self, data):
        """(data, gzipped). Text answers shrink to a third: a 5G link relayed by Tailscale stalls on 200 KB pages."""
        if len(data) < 1400 or "gzip" not in self.headers.get("Accept-Encoding", ""):
            return data, False
        return gzip.compress(data, 6), True

    def reply(self, code, body=None):
        data = b"" if body is None else json.dumps(body).encode()
        data, zipped = self.packed(data)
        self.send_response(code)
        if data:
            self.send_header("Content-Type", "application/json")
        if zipped:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_bytes(self, ctype, data):
        zipped = False
        if ctype.startswith(("text/", "application/json")):  # images are already compressed
            data, zipped = self.packed(data)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if zipped:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_plain(self, data, *headers):
        """200 with these headers only: no compression, no Cache-Control."""
        self.send_response(200)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def machine(self):
        """Name of the machine owning the bearer token, or None."""
        return auth.machine(self.app, self.headers.get("Authorization", ""))

    do_GET = routes.get
    do_PUT = routes.put
    do_POST = routes.post
    do_DELETE = auth.refuse


class StreamOnlyHandler(Handler):
    """The LAN listener: /stream/ and nothing else, so no bearer-protected route is exposed there."""

    def do_GET(self):
        if self.path.startswith("/obico/"):
            # The one-shot nonce is the credential: Obico fetches each frame once, within FRAME_TTL_S.
            self.close_connection = True
            jpeg = spaghetti.pop(self.path[len("/obico/"):].removesuffix(".jpg"))
            return self.send_bytes("image/jpeg", jpeg) if jpeg else self.reply(404)
        if not self.path.startswith("/stream/"):
            self.close_connection = True
            return self.reply(404)
        return super().do_GET()

    def do_POST(self):
        self.close_connection = True
        self.reply(404)

    do_PUT = do_DELETE = do_POST
