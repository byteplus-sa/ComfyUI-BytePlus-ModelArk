import http.client
import http.server
import importlib.util
import itertools
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock


SERVER_PATH = Path(__file__).resolve().parents[1] / "docs-site/scripts/capture/capture_server.py"
SPEC = importlib.util.spec_from_file_location("byteplus_capture_server_test", SERVER_PATH)
capture_server = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(capture_server)


class CaptureServerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patcher = mock.patch.object(capture_server, "ASSETS", self.directory.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), capture_server.Handler)
        self.server.allowed_origin = "http://127.0.0.1:8188"
        self.server.session_token = "dummy-capture-session-token"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=2)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.headers), response.read()
        finally:
            connection.close()

    def authorized(self, **extra):
        return {
            "Origin": self.server.allowed_origin,
            "X-BytePlus-Capture-Token": self.server.session_token,
            **extra,
        }

    def test_untrusted_origin_or_missing_token_cannot_write_assets(self):
        for headers in (
            {},
            {"Origin": self.server.allowed_origin},
            {"Origin": "http://evil.example", "X-BytePlus-Capture-Token": self.server.session_token},
            {"Origin": "null", "X-BytePlus-Capture-Token": self.server.session_token},
            self.authorized(**{"X-BytePlus-Capture-Token": "wrong-token"}),
            self.authorized(**{"X-BytePlus-Capture-Token": "\xe9"}),
        ):
            with self.subTest(headers=headers):
                status, response_headers, _ = self.request("POST", "/save/nodes/canary.png", b"canary", headers)
                self.assertEqual(status, 403)
                self.assertNotEqual(response_headers.get("Access-Control-Allow-Origin"), "*")
                self.assertEqual(os.listdir(self.directory.name), [])

    def test_session_is_only_disclosed_to_the_configured_origin_and_host(self):
        for headers in ({}, {"Origin": "null"}, {"Origin": "http://evil.example"}):
            status, response_headers, body = self.request("GET", "/session", headers=headers)
            self.assertEqual(status, 403)
            self.assertNotIn(self.server.session_token.encode(), body)
            self.assertNotIn("Access-Control-Allow-Origin", response_headers)
        status, headers, body = self.request("GET", "/session", headers={"Origin": self.server.allowed_origin})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"token": self.server.session_token})
        self.assertEqual(headers["Access-Control-Allow-Origin"], self.server.allowed_origin)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Vary"], "Origin")
        status, _, body = self.request("GET", "/session", headers=self.authorized(Host="evil.example"))
        self.assertEqual(status, 403)
        self.assertNotIn(self.server.session_token.encode(), body)

    def test_authorized_write_and_session_rotation(self):
        status, headers, _ = self.request("POST", "/save/nodes/canary.png", b"first", self.authorized())
        self.assertEqual(status, 200)
        self.assertEqual(headers["Access-Control-Allow-Origin"], self.server.allowed_origin)
        target = Path(self.directory.name) / "nodes/canary.png"
        self.assertEqual(target.read_bytes(), b"first")
        old_headers = self.authorized()
        self.server.session_token = "replacement-dummy-session-token"
        status, _, _ = self.request("POST", "/save/nodes/canary.png", b"second", old_headers)
        self.assertEqual(status, 403)
        self.assertEqual(target.read_bytes(), b"first")
        status, _, _ = self.request("POST", "/save/nodes/canary.png", b"second", self.authorized())
        self.assertEqual(status, 200)
        self.assertEqual(target.read_bytes(), b"second")

    def test_preflight_allows_only_the_configured_origin_methods_and_headers(self):
        headers = {
            "Origin": self.server.allowed_origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-byteplus-capture-token",
        }
        status, response_headers, _ = self.request("OPTIONS", "/save/canary.png", headers=headers)
        self.assertEqual(status, 204)
        self.assertEqual(response_headers["Access-Control-Allow-Origin"], self.server.allowed_origin)
        self.assertIn("X-BytePlus-Capture-Token", response_headers["Access-Control-Allow-Headers"])
        for override in (
            {"Origin": "http://evil.example"},
            {"Access-Control-Request-Method": "DELETE"},
            {"Access-Control-Request-Headers": "authorization"},
            {"Host": "evil.example"},
        ):
            status, _, _ = self.request("OPTIONS", "/save/canary.png", headers={**headers, **override})
            self.assertEqual(status, 403)

    def test_authorization_happens_before_reading_an_oversized_body(self):
        status, _, _ = self.request("POST", "/save/canary.png", b"", {"Content-Length": str(1024 * 1024 * 1024)})
        self.assertEqual(status, 403)
        self.assertEqual(os.listdir(self.directory.name), [])

    def test_invalid_or_oversized_lengths_are_rejected_without_writes(self):
        with mock.patch.object(capture_server, "MAX_BODY_BYTES", 16, create=True):
            for length, expected in (("-1", 400), ("bad", 400), ("17", 413)):
                with self.subTest(length=length):
                    status, _, _ = self.request(
                        "POST", "/save/canary.png", b"", self.authorized(**{"Content-Length": length})
                    )
                    self.assertEqual(status, expected)
                    self.assertEqual(os.listdir(self.directory.name), [])
            status, _, _ = self.request("POST", "/save/canary.png", b"x" * 16, self.authorized())
            self.assertEqual(status, 200)
        status, _, _ = self.request(
            "POST", "/save/chunked.png", b"", self.authorized(**{"Transfer-Encoding": "chunked"})
        )
        self.assertEqual(status, 400)

    def test_paths_outside_assets_are_rejected_even_when_authorized(self):
        for path in (
            "/save/../escape.png",
            "/save/%2e%2e/escape.png",
            "/save/%00.png",
            "/save/nodes/script.js",
            "/save//absolute.png",
            "/save/nodes/.png",
            "/save/" + "a" * 241 + ".png",
        ):
            with self.subTest(path=path):
                status, _, _ = self.request("POST", path, b"canary", self.authorized())
                self.assertEqual(status, 400)
        with tempfile.TemporaryDirectory() as outside:
            os.symlink(outside, Path(self.directory.name) / "linked")
            status, _, _ = self.request("POST", "/save/linked/escape.png", b"canary", self.authorized())
            self.assertEqual(status, 400)
            self.assertEqual(os.listdir(outside), [])

    def test_screenshot_replaces_only_the_requested_directory_entry(self):
        original = Path(self.directory.name) / "original.png"
        original.write_bytes(b"original")
        target = Path(self.directory.name) / "templates/_wf/seedream.png"
        target.parent.mkdir(parents=True)
        os.link(original, target)
        status, _, _ = self.request("POST", "/save/templates/_wf/seedream.png", b"new", self.authorized())
        self.assertEqual(status, 200)
        self.assertEqual(target.read_bytes(), b"new")
        self.assertEqual(original.read_bytes(), b"original")

    def test_only_direct_regular_workflow_files_are_served(self):
        folder = Path(self.directory.name)
        (folder / "example.json").write_text("{}", encoding="utf-8")
        (folder / "linked.json").symlink_to(folder / "example.json")
        with mock.patch.object(capture_server, "WORKFLOWS", self.directory.name):
            for path in ("/workflows/linked.json", "/workflows/nested/example.json"):
                with self.subTest(path=path):
                    status, _, body = self.request("GET", path, headers=self.authorized())
                    self.assertEqual((status, body), (404, b""))

    def test_script_is_public_but_contains_no_session_secret(self):
        status, _, body = self.request("GET", "/capture.js")
        self.assertEqual(status, 200)
        self.assertNotIn(self.server.session_token.encode(), body)
        status, _, _ = self.request("GET", "/capture.js", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)

    def test_workflow_reads_require_origin_and_token(self):
        valid = self.authorized()
        for host, origin, token in itertools.product(
            (None, "other.invalid"),
            (None, "null", valid["Origin"]),
            (None, "expired", valid["X-BytePlus-Capture-Token"]),
        ):
            headers = {"Host": host, "Origin": origin, "X-BytePlus-Capture-Token": token}
            headers = {k: v for k, v in headers.items() if v is not None}
            with self.subTest(host=host, origin=origin, token_supplied=token is not None):
                status, _, body = self.request("GET", "/workflows/seedream.json", headers=headers)
                if headers == valid:
                    self.assertEqual(status, 200)
                    self.assertIsInstance(json.loads(body), dict)
                else:
                    self.assertEqual(status, 403)
                    self.assertEqual(body, b"")

    def test_duplicate_host_or_token_headers_are_rejected(self):
        for header, value in (
            ("Host", f"127.0.0.1:{self.server.server_port}"),
            ("X-BytePlus-Capture-Token", self.server.session_token),
        ):
            with self.subTest(header=header):
                connection = http.client.HTTPConnection(*self.server.server_address, timeout=2)
                try:
                    connection.putrequest("POST", "/save/duplicate.png")
                    connection.putheader("Origin", self.server.allowed_origin)
                    connection.putheader("X-BytePlus-Capture-Token", self.server.session_token)
                    connection.putheader(header, value)
                    connection.putheader("Content-Length", "0")
                    connection.endheaders()
                    response = connection.getresponse()
                    self.assertEqual(response.status, 403)
                    response.read()
                    self.assertEqual(os.listdir(self.directory.name), [])
                finally:
                    connection.close()


class CaptureConfigurationTests(unittest.TestCase):
    def test_origins_are_complete_and_normalized(self):
        for source, expected in (
            ("http://LOCALHOST:8188/", "http://localhost:8188"),
            ("https://comfy.example:443", "https://comfy.example"),
            ("http://[::1]:8188", "http://[::1]:8188"),
        ):
            self.assertEqual(capture_server.normalize_origin(source), expected)
        for origin in (
            "null",
            "",
            "file:///tmp",
            "https://u:p@comfy.example",
            "http://localhost/path",
            "http://localhost?token=x",
            "http://localhost#fragment",
            "http://localhost:0",
            "http://local\nhost",
        ):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                capture_server.normalize_origin(origin)

    def test_each_server_has_a_fresh_unpersisted_session(self):
        with capture_server.create_server(port=0) as first, capture_server.create_server(port=0) as second:
            self.assertEqual(first.server_address[0], "127.0.0.1")
            self.assertEqual(first.allowed_origin, "http://127.0.0.1:8188")
            self.assertGreaterEqual(len(first.session_token), 40)
            self.assertNotEqual(first.session_token, second.session_token)


if __name__ == "__main__":
    unittest.main()
