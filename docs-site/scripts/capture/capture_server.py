#!/usr/bin/env python3
"""
Tiny local server for taking docs screenshots from a running ComfyUI page (see README.md here).

  python3 scripts/capture/capture_server.py --origin http://127.0.0.1:8188

  GET  /capture.js               the in-page capture functions
  GET  /session                  an origin-bound, in-memory capture token
  GET  /workflows/<slug>.json    public/workflows/<slug>.json
  POST /save/<path>              writes the body to docs-site/src/assets/<path>
"""

import argparse
import http.server
import json
import os
import re
import secrets
import tempfile
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.dirname(os.path.dirname(HERE))
ASSETS = os.path.join(SITE, "src", "assets")
WORKFLOWS = os.path.join(SITE, "public", "workflows")
MAX_BODY_BYTES = 32 * 1024 * 1024
TOKEN_HEADER = "X-BytePlus-Capture-Token"


def normalize_origin(origin):
    try:
        parsed = urllib.parse.urlsplit(origin)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        raise ValueError("Use a complete HTTP(S) origin.") from None
    if (
        parsed.scheme not in ("http", "https")
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or any(char.isspace() or ord(char) < 32 for char in origin)
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError("Use a complete HTTP(S) origin without credentials, a path or query.")
    host = f"[{host}]" if ":" in host else host
    default_port = 443 if parsed.scheme == "https" else 80
    suffix = f":{port}" if port is not None and port != default_port else ""
    return f"{parsed.scheme}://{host}{suffix}"


def screenshot_path(relative):
    # The browser helper always encodes PNGs. Reject aliases, drive paths and links.
    if not re.fullmatch(r"[a-zA-Z0-9_/-]{1,240}\.png", relative) or not all(relative[:-4].split("/")):
        raise ValueError("Invalid screenshot name.")
    root = os.path.realpath(ASSETS)
    target = os.path.join(root, *relative.split("/"))
    if os.path.realpath(target) != target:
        raise ValueError("Screenshot paths must not follow links.")
    return target


class Handler(http.server.BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def _host_allowed(self):
        return self.headers.get_all("Host", []) == [f"127.0.0.1:{self.server.server_port}"]

    def _origin_allowed(self):
        return self.headers.get_all("Origin", []) == [self.server.allowed_origin]

    def _authorized(self, token_required=True):
        if not self._host_allowed() or not self._origin_allowed():
            self._send(403)
            return False
        if token_required:
            tokens = self.headers.get_all(TOKEN_HEADER, [])
            if (
                len(tokens) != 1
                or not tokens[0].isascii()
                or not secrets.compare_digest(tokens[0], self.server.session_token)
            ):
                self._send(403)
                return False
        return True

    def _send(self, code, body=b"", kind="text/plain"):
        self.send_response(code)
        if self._host_allowed() and self._origin_allowed():
            self.send_header("Access-Control-Allow-Origin", self.server.allowed_origin)
            self.send_header("Access-Control-Allow-Headers", f"Content-Type, {TOKEN_HEADER}")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Vary", "Origin")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        if not self._authorized(token_required=False):
            return
        requested_headers = {
            name.strip().lower()
            for name in self.headers.get("Access-Control-Request-Headers", "").split(",")
            if name.strip()
        }
        if self.headers.get("Access-Control-Request-Method") not in ("GET", "POST") or not requested_headers <= {
            "content-type",
            TOKEN_HEADER.lower(),
        }:
            return self._send(403)
        self._send(204)

    def do_GET(self):
        if not self._host_allowed():
            return self._send(403)
        path = urllib.parse.unquote(self.path.split("?")[0])
        if path == "/capture.js":
            with open(os.path.join(HERE, "capture.js"), "rb") as file:
                return self._send(200, file.read(), "application/javascript")
        if path == "/session":
            if not self._authorized(token_required=False):
                return
            return self._send(200, json.dumps({"token": self.server.session_token}).encode(), "application/json")
        if not self._authorized():
            return
        if path.startswith("/workflows/") and path.endswith(".json"):
            # Only serve regular files present in the public workflow catalog.
            with os.scandir(WORKFLOWS) as entries:
                for entry in entries:
                    if path == f"/workflows/{entry.name}" and entry.is_file(follow_symlinks=False):
                        with open(entry.path, "rb") as file:
                            return self._send(200, file.read(), "application/json")
        self._send(404)

    def do_POST(self):
        if not self._authorized():
            return
        path = urllib.parse.unquote(self.path.split("?")[0])
        if not path.startswith("/save/"):
            return self._send(404)
        if self.headers.get_all("Transfer-Encoding"):
            return self._send(400)
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            return self._send(411)
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
            return self._send(400)
        try:
            length = int(lengths[0])
        except ValueError:
            return self._send(400)
        if length > MAX_BODY_BYTES:
            return self._send(413)
        try:
            body = self.rfile.read(length)
        except OSError:
            return self._send(408)
        if len(body) != length:
            return self._send(400)
        try:
            target = screenshot_path(path[len("/save/") :])
            directory = os.path.dirname(target)
            os.makedirs(directory, exist_ok=True)
            # Replace the directory entry instead of truncating a linked file.
            with tempfile.TemporaryDirectory(dir=directory) as staging:
                staged = os.path.join(staging, "capture.png")
                with open(staged, "xb") as file:
                    file.write(body)
                os.replace(staged, target)
        except ValueError:
            return self._send(400)
        except OSError:
            return self._send(500)
        return self._send(200, b"ok")

    def log_message(self, *args):
        pass


def create_server(origin="http://127.0.0.1:8188", port=8300):
    allowed_origin = normalize_origin(origin)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.allowed_origin = allowed_origin
    server.session_token = secrets.token_urlsafe(32)
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Capture ComfyUI screenshots from one trusted browser origin.")
    parser.add_argument("--origin", default="http://127.0.0.1:8188")
    parser.add_argument("--port", type=int, default=8300)
    args = parser.parse_args()
    try:
        capture = create_server(args.origin, args.port)
    except (ValueError, OverflowError) as error:
        parser.error(str(error))
    with capture:
        capture.serve_forever()
