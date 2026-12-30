"""
Fixes from the 2026-10-17 code review: signed result links in download logs,
retries of permanent download errors, file extensions taken from the query
string, the Ark Files upload cache shared across accounts and regions,
Layer Separation files overwriting each other, check_api_key treating any
non-401 status as accepted, and leftover debug code.

  COMFYUI_ROOT=/path/to/ComfyUI python -m unittest tests.test_hardening
"""

import asyncio
import contextlib
import importlib
import inspect
import io
import json
import os
import re
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.support import COMFY_ROOT, PACKAGE_NAME, PLUGIN_ROOT, isolate_credentials, requires_comfyui

if COMFY_ROOT:
    nodes_shared = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_shared")
    nodes_video = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_video")
    seedream_utils = importlib.import_module(f"{PACKAGE_NAME}.nodes.seedream_utils")
    utils_download = importlib.import_module(f"{PACKAGE_NAME}.nodes.utils_download")


def setUpModule():
    if COMFY_ROOT:
        unittest.addModuleCleanup(isolate_credentials())


SIGNED_URL = "https://cdn.example.com/results/out.mp4?X-Signature=top-secret-token"


class FakeResponse:
    def __init__(self, url, status, body=b"payload"):
        self.url = url
        self.status = status
        self.chunks = [body, b""]
        self.content = SimpleNamespace(read=self._read_chunk)

    async def _read_chunk(self, _size):
        return self.chunks.pop(0)

    async def read(self):
        return self.chunks[0]

    def raise_for_status(self):
        if self.status >= 400:
            import aiohttp

            raise aiohttp.ClientResponseError(
                SimpleNamespace(real_url=self.url), (), status=self.status, message="error"
            )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    """Answers each GET with the next status in the list."""

    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = 0

    def get(self, url, timeout=None, allow_redirects=False):
        self.calls += 1
        return FakeResponse(url, self.statuses.pop(0))


@requires_comfyui
class DownloadLogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = mock.patch.object(utils_download, "DOWNLOAD_RETRY_DELAY_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "out.bin")

    def test_the_raw_aiohttp_error_contains_the_signed_link(self):
        import aiohttp

        error = aiohttp.ClientResponseError(SimpleNamespace(real_url=SIGNED_URL), (), status=503)
        self.assertIn("top-secret-token", str(error))

    async def test_stream_retry_log_hides_the_signed_query(self):
        session = FakeSession([503, 200])
        with self.assertLogs("BytePlus", level="INFO") as logs:
            self.assertTrue(await utils_download._download_to_file_stream_async(session, SIGNED_URL, self.path))
        output = "\n".join(logs.output)
        self.assertNotIn("top-secret-token", output)
        self.assertIn("HTTP 503", output)
        self.assertEqual(session.calls, 2)

    async def test_fetch_retry_log_hides_the_signed_query(self):
        session = FakeSession([500, 200])
        with self.assertLogs("BytePlus", level="INFO") as logs:
            data = await utils_download._fetch_data_from_url_async(session, SIGNED_URL)
        self.assertEqual(data, b"payload")
        self.assertNotIn("top-secret-token", "\n".join(logs.output))

    async def test_permanent_client_errors_are_not_retried(self):
        import aiohttp

        for status in (400, 401, 403, 404, 410):
            for download in (
                lambda s: utils_download._download_to_file_stream_async(s, SIGNED_URL, self.path),
                lambda s: utils_download._fetch_data_from_url_async(s, SIGNED_URL),
            ):
                with self.subTest(status=status):
                    session = FakeSession([status, 200])
                    with self.assertRaises(aiohttp.ClientResponseError):
                        await download(session)
                    self.assertEqual(session.calls, 1)

    async def test_an_invalid_link_is_not_retried(self):
        import aiohttp

        class InvalidLinkSession:
            calls = 0

            def get(self, url, timeout=None):
                self.calls += 1
                raise aiohttp.InvalidURL(url)

        session = InvalidLinkSession()
        with self.assertRaises(aiohttp.InvalidURL):
            await utils_download._fetch_data_from_url_async(session, "not a link")
        self.assertEqual(session.calls, 0)

    async def test_timeouts_and_rate_limits_are_retried(self):
        for status in (408, 429, 502):
            with self.subTest(status=status):
                session = FakeSession([status, 200])
                with self.assertLogs("BytePlus", level="INFO"):
                    self.assertTrue(await utils_download._download_to_file_stream_async(session, SIGNED_URL, self.path))
                self.assertEqual(session.calls, 2)

    async def test_retries_stop_after_the_last_attempt(self):
        import aiohttp

        session = FakeSession([503] * 4)
        with self.assertLogs("BytePlus", level="INFO"):
            with self.assertRaises(aiohttp.ClientResponseError):
                await utils_download._download_to_file_stream_async(session, SIGNED_URL, self.path, retries=3)
        self.assertEqual(session.calls, 4)

    async def test_download_to_file_removes_the_partial_file_on_failure(self):
        async def partial_then_fail(session, url, path, timeout=None, retries=3):
            with open(path, "wb") as handle:
                handle.write(b"partial")
            raise RuntimeError("connection lost")

        with mock.patch.object(utils_download, "_download_to_file_stream_async", partial_then_fail):
            with self.assertRaises(RuntimeError):
                await utils_download.download_to_file(None, SIGNED_URL, self.path)
        self.assertFalse(os.path.exists(self.path))

    async def test_download_to_file_keeps_the_original_error_when_the_file_cannot_be_removed(self):
        async def partial_then_fail(session, url, path, timeout=None, retries=3):
            with open(path, "wb") as handle:
                handle.write(b"partial")
            raise RuntimeError("connection lost")

        with (
            mock.patch.object(utils_download, "_download_to_file_stream_async", partial_then_fail),
            mock.patch.object(utils_download.os, "remove", side_effect=PermissionError("in use")),
        ):
            with self.assertRaisesRegex(RuntimeError, "connection lost"):
                await utils_download.download_to_file(None, SIGNED_URL, self.path)

    async def test_download_to_file_keeps_the_finished_file(self):
        async def write(session, url, path, timeout=None, retries=3):
            with open(path, "wb") as handle:
                handle.write(b"done")
            return True

        with mock.patch.object(utils_download, "_download_to_file_stream_async", write):
            await utils_download.download_to_file(None, SIGNED_URL, self.path)
        with open(self.path, "rb") as handle:
            self.assertEqual(handle.read(), b"done")

    async def test_an_empty_successful_download_does_not_leave_a_video(self):
        session = mock.Mock()
        session.get.return_value = FakeResponse(SIGNED_URL, 204, body=b"")
        with self.assertRaises(ValueError):
            await utils_download.download_to_file(session, SIGNED_URL, self.path)
        self.assertFalse(os.path.exists(self.path))

    async def test_an_oversized_result_is_not_retried_or_kept(self):
        session = FakeSession([200])
        with self.assertRaises(utils_download.DownloadLimitError):
            await utils_download.download_to_file(session, SIGNED_URL, self.path, max_bytes=5)
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(session.calls, 1)

    async def test_buffered_fetch_supports_the_exact_limit(self):
        with mock.patch.object(utils_download, "MAX_IMAGE_DOWNLOAD_BYTES", len(b"payload")):
            data = await utils_download._fetch_data_from_url_async(FakeSession([200]), SIGNED_URL)
        self.assertEqual(data, b"payload")

    async def test_buffered_fetch_refuses_results_beyond_its_limit(self):
        session = FakeSession([200])
        with (
            mock.patch.object(utils_download, "MAX_IMAGE_DOWNLOAD_BYTES", 5),
            self.assertRaises(utils_download.DownloadLimitError),
        ):
            await utils_download._fetch_data_from_url_async(session, SIGNED_URL)
        self.assertEqual(session.calls, 1)

    async def test_download_to_file_does_not_mask_the_error_when_nothing_was_written(self):
        async def fail(session, url, path, timeout=None, retries=3):
            raise RuntimeError("refused")

        with mock.patch.object(utils_download, "_download_to_file_stream_async", fail):
            with self.assertRaisesRegex(RuntimeError, "refused"):
                await utils_download.download_to_file(None, SIGNED_URL, self.path)

    async def test_failure_logs_hide_the_signed_query(self):
        session = FakeSession([403] * 3)
        with (
            self.assertLogs("BytePlus", level="INFO") as logs,
            mock.patch.object(utils_download.folder_paths, "get_temp_directory", lambda: self.tmp.name),
        ):
            self.assertIsNone(await utils_download.download_url_to_image_tensor_async(session, SIGNED_URL))
            self.assertIsNone(await utils_download.download_url_to_rgba_tensor_async(session, SIGNED_URL))
            tensor, path = await utils_download.download_image_to_temp(session, SIGNED_URL, "img", 1, "")
        self.assertEqual((tensor, path), (None, None))
        output = "\n".join(logs.output)
        self.assertNotIn("top-secret-token", output)
        self.assertIn("cdn.example.com", output)
        self.assertNotIn("/results/out.mp4", output)
        self.assertIn("HTTP 403", output)


@requires_comfyui
class DownloadExtensionTests(unittest.IsolatedAsyncioTestCase):
    def test_extension_comes_from_the_link_path(self):
        cases = {
            "https://cdn.example.com/a/out.mp4?sig=a.b": "mp4",
            "https://cdn.example.com/a/out.WEBM": "WEBM",
            "https://cdn.example.com/a/noext?sig=a.b.c": "default",
            "https://cdn.example.com/a/noext": "default",
            "https://cdn.example.com": "default",
            "https://cdn.example.com/a/out.mp4%2F..%2Fx": "default",
            "https://cdn.example.com/a/out.": "default",
            "https://cdn.example.com/a/out.tar.gz#frag.x": "gz",
            "https://[invalid/frame.png": "default",
            "": "default",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(utils_download.url_file_extension(url, "default"), expected)

    async def test_downloads_are_saved_with_the_path_extension(self):
        async def fake_stream(session, url, path, timeout=None, retries=3):
            with open(path, "wb") as handle:
                handle.write(b"video")
            return True

        async def fake_fetch(session, url, timeout=None, retries=3):
            return b"not an image"

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(utils_download.folder_paths, "get_temp_directory", lambda: tmp),
            mock.patch.object(utils_download, "_download_to_file_stream_async", fake_stream),
            mock.patch.object(utils_download, "_fetch_data_from_url_async", fake_fetch),
        ):
            video = await utils_download.download_video_to_temp(
                None, "https://cdn.example.com/v/abc?X-Tos-Signature=a.b", "video", 7, ""
            )
            _tensor, image = await utils_download.download_image_to_temp(
                None, "https://cdn.example.com/i/frame.png?X-Tos-Signature=x.y", "frame", 7, ""
            )
        self.assertTrue(video.endswith(".mp4"))
        self.assertTrue(image.endswith(".png"))


@requires_comfyui
class LeftoverDebugCodeTests(unittest.TestCase):
    COMMENTED_DEBUG = re.compile(r"^\s*#\s*(print\(|log_msg\(|t\d\s*=\s*time\.time\(\))")

    def read(self, name):
        with open(os.path.join(PLUGIN_ROOT, "nodes", name), encoding="utf-8") as handle:
            return handle.read().splitlines()

    def test_no_commented_out_debug_code(self):
        for name in ("utils_download.py", "executor.py", "nodes_video.py"):
            for number, line in enumerate(self.read(name), start=1):
                with self.subTest(file=name, line=number):
                    self.assertIsNone(self.COMMENTED_DEBUG.match(line), line)

    def test_unknown_video_model_uses_the_message_table(self):
        with self.assertRaises(nodes_shared.BytePlusException) as ctx:
            nodes_video.resolve_model_id("no-such-model")
        self.assertEqual(str(ctx.exception), nodes_shared.get_text("err_model_not_supported", model="no-such-model"))

    def test_query_errors_are_logged_not_printed(self):
        def failing_list(**_kwargs):
            raise RuntimeError("listing failed")

        client = SimpleNamespace(
            ark=SimpleNamespace(content_generation=SimpleNamespace(tasks=SimpleNamespace(list=failing_list)))
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), self.assertLogs("BytePlus", level="INFO") as logs:
            asyncio.run(nodes_video.BytePlusVideoQueryTasks.execute(client, 1, 10, "all", "", "", "all", 0))
        self.assertEqual(stdout.getvalue(), "")
        self.assertTrue(any("listing failed" in line for line in logs.output))
        self.assertIn("query_tasks_partial_error", nodes_shared.MESSAGES)


class FakeFiles:
    """Ark Files API: create counts uploads; retrieve answers per file ID."""

    def __init__(self, retrieve_errors=None):
        self.created = []
        self.retrieve_errors = retrieve_errors or {}

    def create(self, **kwargs):
        file_id = f"file-{len(self.created) + 1}"
        self.created.append(file_id)
        return SimpleNamespace(id=file_id, status="active")

    def retrieve(self, file_id):
        import time

        error = self.retrieve_errors.get(file_id)
        if error is not None:
            raise error
        return SimpleNamespace(status="active", expire_at=int(time.time()) + 86400)

    def delete(self, file_id):
        pass


class StatusError(Exception):
    def __init__(self, status_code):
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


@requires_comfyui
class UploadCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache_file = os.path.join(self.tmp.name, "files_upload_cache.json")
        store = nodes_shared.UploadCacheStore(self.cache_file)
        for patcher in (
            mock.patch.object(nodes_shared, "UPLOAD_CACHE_STORE", store),
            mock.patch.object(nodes_shared, "FILE_ACTIVE_POLL_SECONDS", 0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.image = os.path.join(self.tmp.name, "image.jpg")
        with open(self.image, "wb") as handle:
            handle.write(os.urandom(64))

    def client(self, files, api_key="key-a", region="ap-southeast-1"):
        return nodes_shared.BytePlusClients(SimpleNamespace(files=files), api_key=api_key, region=region)

    async def upload(self, client):
        with self.assertLogs("BytePlus", level="INFO"):
            return await nodes_shared.upload_file_to_ark(client, self.image)

    async def test_overlapping_file_uploads_create_once_per_account_and_preprocessing_policy(self):
        import time

        files = FakeFiles()
        clients = [self.client(files, api_key=key) for key in ("a", "b")]
        original_create = files.create

        def create(**kwargs):
            time.sleep(0.01)
            return original_create(**kwargs)

        files.create = create
        cases = [(client, model) for client in clients for model in ("a", "b")]
        outputs = await asyncio.gather(
            *(nodes_shared.upload_file_to_ark(client, self.image, 2, model=model) for client, model in cases * 4)
        )
        self.assertEqual(len(files.created), len(cases))
        self.assertEqual(len(set(outputs)), len(cases))
        self.assertEqual(outputs, outputs[: len(cases)] * 4)

    async def test_upload_lifetimes_do_not_delete_another_active_requests_files(self):
        files = FakeFiles()
        files.delete = mock.Mock()
        client = self.client(files)
        lifetimes = [86400, 604800, 2592000]

        async def uploads():
            return await asyncio.gather(
                *(nodes_shared.upload_file_to_ark(client, self.image, expire_seconds=ttl) for ttl in lifetimes)
            )

        ids = await uploads()
        self.assertEqual(len(set(ids)), len(lifetimes))
        nodes_shared.UPLOAD_CACHE_STORE.load()
        self.assertEqual(await uploads(), ids)
        self.assertCountEqual(files.created, ids)
        files.delete.assert_not_called()

    async def test_eviction_while_persisting_a_refreshed_expiry_cannot_return_a_deleted_id(self):
        files = FakeFiles()
        client = self.client(files)
        old = await self.upload(client)
        store = nodes_shared.UPLOAD_CACHE_STORE
        save = store.save
        started, resume = threading.Event(), threading.Event()

        def delayed_save():
            if not started.is_set():
                started.set()
                resume.wait(10)
            save()

        with mock.patch.object(store, "save", delayed_save):
            pending = asyncio.create_task(nodes_shared.upload_file_to_ark(client, self.image))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                files.retrieve_errors[old] = StatusError(404)
                replacement = await self.upload(client)
            finally:
                resume.set()
            self.assertNotEqual(replacement, old)
            self.assertEqual(await pending, replacement)
            self.assertEqual(files.created, [old, replacement])

    async def test_late_retrieval_cannot_discard_or_reuse_an_obsolete_upload(self):
        for outcome in (404, 503, "timeout", "active"):
            with self.subTest(outcome=outcome):
                await self.check_late_retrieval(outcome)

    async def check_late_retrieval(self, outcome):
        files = FakeFiles()
        client = self.client(files, api_key=f"fixture-{outcome}")
        old = await self.upload(client)
        retrieve = files.retrieve
        started, resume = threading.Event(), threading.Event()

        def stale(file_id):
            if file_id == old:
                if not started.is_set():
                    started.set()
                    resume.wait(10)
                    if outcome == "active":
                        return retrieve(file_id)
                    if outcome == "timeout":
                        raise TimeoutError
                    raise StatusError(outcome)
                raise StatusError(404)
            return retrieve(file_id)

        files.retrieve = stale
        pending = asyncio.create_task(nodes_shared.upload_file_to_ark(client, self.image))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 5))
            replacement = await self.upload(client)
        finally:
            resume.set()
        self.assertNotEqual(replacement, old)
        self.assertEqual(await pending, replacement)
        self.assertEqual(files.created, [old, replacement])

    async def test_cancellation_reclaims_only_the_file_created_by_this_attempt(self):
        for phase in ("create", "activate"):
            files = FakeFiles()
            client = self.client(files, api_key=phase)
            started, resume = threading.Event(), threading.Event()
            files.delete = mock.Mock()
            original = files.create if phase == "create" else files.retrieve

            def delayed(started=started, resume=resume, original=original, **kw):
                started.set()
                resume.wait(10)
                if "file" in kw:
                    kw["file"].read()
                return original(**kw)

            with (
                self.subTest(phase=phase),
                mock.patch.object(files, "create" if phase == "create" else "retrieve", delayed),
            ):
                pending = asyncio.create_task(nodes_shared.upload_file_to_ark(client, self.image))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 5))
                    pending.cancel()
                    await asyncio.sleep(0)
                finally:
                    resume.set()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                files.delete.assert_called_once_with(file_id="file-1")
                self.assertFalse(nodes_shared.UPLOAD_CACHE_STORE.keys())

    async def test_interrupted_upload_stages_never_retry_or_continue(self):
        interrupt = nodes_shared.comfy.model_management.InterruptProcessingException
        for stage in ("create", "activate", "reuse"):
            files = FakeFiles()
            client = self.client(files, api_key=stage)
            if stage == "reuse":
                await self.upload(client)
            method = "create" if stage == "create" else "retrieve"
            with self.subTest(stage=stage), mock.patch.object(files, method, side_effect=interrupt()) as target:
                with self.assertRaises(interrupt):
                    await nodes_shared.upload_file_to_ark(client, self.image)
                self.assertEqual(target.call_count, 1)
                self.assertLessEqual(len(files.created), 1)

    async def test_parallel_uploads_persist_every_file_without_blocking_the_event_loop_on_disk(self):
        caller = threading.get_ident()
        sync = os.fsync
        writers = set()

        def save(fd):
            writers.add(threading.get_ident())
            sync(fd)

        files = FakeFiles()
        clients = [self.client(files, api_key=f"owner-{i}") for i in range(12)]
        with mock.patch.object(os, "fsync", save):
            ids = await asyncio.gather(*(nodes_shared.upload_file_to_ark(client, self.image) for client in clients))
        self.assertTrue(writers)
        self.assertNotIn(caller, writers)
        loaded = nodes_shared.UploadCacheStore(self.cache_file)
        loaded.load()
        keys = loaded.keys()
        self.assertEqual(len(keys), len(clients))
        self.assertCountEqual(ids, [loaded.get(k)["file_id"] for k in keys])

    async def test_malformed_upload_handle_is_never_polled_deleted_or_logged(self):
        for value in (
            "../private",
            "https://example.org/?signature=private",
            "private\nvalue",
            "echoed-upload-key",
            7,
            [],
        ):
            files = FakeFiles()
            files.create = mock.Mock(return_value=SimpleNamespace(id=value, status="active"))
            files.retrieve = mock.Mock(wraps=files.retrieve)
            files.delete = mock.Mock()
            with self.subTest(value=value), self.assertLogs("BytePlus") as logs:
                with self.assertRaises(nodes_shared.BytePlusException) as caught:
                    await nodes_shared.upload_file_to_ark(self.client(files, "echoed-upload-key"), self.image)
                self.assertNotIn("private", str(caught.exception))
                if isinstance(value, str):
                    self.assertNotIn(value, "\n".join(logs.output))
                files.retrieve.assert_not_called()
                files.delete.assert_not_called()
                self.assertFalse(nodes_shared.UPLOAD_CACHE_STORE.keys())

    async def test_bad_file_status_preserves_the_upload_boundary(self):
        for status in (None, "https://example.org/?signature=private", "private", 42, []):
            files = FakeFiles()
            files.create = mock.Mock(return_value=SimpleNamespace(id="file-test", status=status))
            files.retrieve = mock.Mock(side_effect=[SimpleNamespace(status=status), SimpleNamespace(status="active")])
            files.delete = mock.Mock()
            with self.subTest(status=status), self.assertLogs("BytePlus") as logs:
                with self.assertRaises(nodes_shared.BytePlusException) as caught:
                    await nodes_shared.upload_file_to_ark(self.client(files), self.image)
                self.assertNotIn("private", str(caught.exception))
                self.assertFalse(any("signature=private" in row or "Status: private" in row for row in logs.output))
                files.create.assert_called_once()
                files.retrieve.assert_called_once_with(file_id="file-test")
                files.delete.assert_called_once_with(file_id="file-test")
                self.assertFalse(nodes_shared.UPLOAD_CACHE_STORE.keys())

    async def test_file_response_must_belong_to_the_requested_upload(self):
        files = FakeFiles()
        client = self.client(files)
        with mock.patch.object(files, "retrieve", return_value=SimpleNamespace(id="unrelated", status="active")):
            with self.assertRaises(nodes_shared.BytePlusException):
                await nodes_shared.upload_file_to_ark(client, self.image)
        self.assertEqual(nodes_shared.UPLOAD_CACHE_STORE.keys(), [])

    async def test_same_account_reuses_the_upload(self):
        files = FakeFiles()
        first = await self.upload(self.client(files))
        second = await self.upload(self.client(files))
        self.assertEqual((first, second), ("file-1", "file-1"))
        self.assertEqual(files.created, ["file-1"])

    async def test_video_cache_tracks_content_and_preprocessing_across_temporary_paths(self):
        files = FakeFiles()
        client = self.client(files)

        async def upload(path, data, fps=2, model="model-a"):
            with open(path, "wb") as handle:
                handle.write(data)
            return await nodes_shared.upload_file_to_ark(client, path, fps=fps, model=model)

        first = os.path.join(self.tmp.name, "first.mp4")
        second = os.path.join(self.tmp.name, "second.mp4")
        self.assertEqual(await upload(first, b"clip"), "file-1")
        self.assertEqual(await upload(second, b"clip"), "file-1")
        self.assertEqual(await upload(first, b"edit"), "file-2")
        self.assertEqual(await upload(first, b"edit", fps=1), "file-3")
        self.assertEqual(await upload(first, b"edit", model="model-b"), "file-4")
        with open(self.cache_file, encoding="utf-8") as handle:
            self.assertNotIn(self.tmp.name, handle.read())

    async def test_files_api_errors_keep_credentials_and_signed_urls_out_of_diagnostics(self):
        files = FakeFiles()
        message = f"Upload failed at {SIGNED_URL} with headers {{'X-Api-Key': 'private-value'}}"
        files.create = mock.Mock(side_effect=RuntimeError(message))
        with self.assertLogs("BytePlus") as logs, self.assertRaises(nodes_shared.BytePlusException) as caught:
            await nodes_shared.upload_file_to_ark(self.client(files), self.image)
        diagnostics = "\n".join([*logs.output, str(caught.exception)])
        self.assertNotIn("top-secret-token", diagnostics)
        self.assertNotIn("private-value", diagnostics)

    async def test_another_key_uploads_again(self):
        files = FakeFiles()
        await self.upload(self.client(files, api_key="key-a"))
        other = await self.upload(self.client(files, api_key="key-b"))
        self.assertEqual(other, "file-2")
        self.assertEqual(files.created, ["file-1", "file-2"])

    async def test_another_region_uploads_again(self):
        files = FakeFiles()
        await self.upload(self.client(files, region="ap-southeast-1"))
        other = await self.upload(self.client(files, region="eu-west-1"))
        self.assertEqual(other, "file-2")

    async def test_the_cache_file_never_holds_the_key(self):
        await self.upload(self.client(FakeFiles(), api_key="very-secret-api-key"))
        with open(self.cache_file, encoding="utf-8") as handle:
            text = handle.read()
        self.assertNotIn("very-secret-api-key", text)
        self.assertIn(nodes_shared.api_key_fingerprint("very-secret-api-key"), text)

    async def test_a_missing_cached_file_is_uploaded_again(self):
        files = FakeFiles()
        await self.upload(self.client(files))
        for error in (StatusError(404), StatusError(403), StatusError(401)):
            with self.subTest(status=error.status_code):
                files.retrieve_errors = {files.created[-1]: error}
                fresh = await self.upload(self.client(files))
                self.assertEqual(fresh, files.created[-1])
                self.assertNotIn(fresh, files.retrieve_errors)

    async def test_a_transient_retrieve_error_keeps_the_cached_file(self):
        import httpx
        from byteplussdkarkruntime._exceptions import ArkAPIConnectionError, ArkAPITimeoutError

        request = httpx.Request("GET", "https://ark.example/api/v3/files/file-1")
        files = FakeFiles()
        await self.upload(self.client(files))
        for error in (
            StatusError(429),
            StatusError(500),
            StatusError(503),
            ArkAPIConnectionError(request=request, request_id="r"),
            ArkAPITimeoutError(request=request, request_id="r"),
        ):
            with self.subTest(error=type(error).__name__):
                files.retrieve_errors = {"file-1": error}
                self.assertEqual(await self.upload(self.client(files)), "file-1")
        self.assertEqual(files.created, ["file-1"])

    def test_cache_entries_without_an_account_are_dropped(self):
        import time

        expire_at = int(time.time()) + 86400
        old_entries = {
            json.dumps([self.image, None]): {"file_id": "old-1", "expire_at": expire_at},
            json.dumps([self.image, None, 604800]): {"file_id": "old-2", "expire_at": expire_at},
        }
        with open(self.cache_file, "w", encoding="utf-8") as handle:
            json.dump(old_entries, handle)
        store = nodes_shared.UploadCacheStore(self.cache_file)
        store.load()
        self.assertEqual(store.keys(), [])

    def test_upload_takes_no_return_meta(self):
        self.assertNotIn("return_meta", inspect.signature(nodes_shared.upload_file_to_ark).parameters)


@requires_comfyui
class LayerFileTests(unittest.TestCase):
    def save(self, count):
        import PIL.Image

        base = PIL.Image.new("RGBA", (8, 8), (255, 0, 0, 255))
        layers = [PIL.Image.new("RGBA", (4, 4), (0, 0, 255 - i, 255)) for i in range(count)]
        with mock.patch.object(seedream_utils.folder_paths, "get_output_directory", lambda: self.tmp.name):
            return seedream_utils._save_layer_pngs("BytePlus/Test/Layers", base, layers, "png")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_concurrent_exports_given_the_same_counter_do_not_overwrite_a_layer_set(self):
        # Two simultaneous runs can both observe the same next counter.
        with mock.patch.object(
            seedream_utils.folder_paths, "get_save_image_path", return_value=(self.tmp.name, "Layers", 1, "", "")
        ):
            first = self.save(2)
            second = self.save(2)
        self.assertTrue(set(first).isdisjoint(second))
        self.assertEqual(set(os.listdir(self.tmp.name)), set(first + second))

    def test_a_reused_counter_skips_other_base_formats_and_orphan_layers(self):
        old = ["Layers_00001_base.jpg", "Layers_00002_layer01.png"]
        for name in old:
            with open(os.path.join(self.tmp.name, name), "xb") as handle:
                handle.write(b"existing")
        with mock.patch.object(
            seedream_utils.folder_paths, "get_save_image_path", return_value=(self.tmp.name, "Layers", 1, "", "")
        ):
            saved = self.save(1)
        self.assertEqual(saved, ["Layers_00003_base.png", "Layers_00003_layer01.png"])
        self.assertEqual(set(os.listdir(self.tmp.name)), set(old + saved))

    def test_every_layer_keeps_its_own_file_and_the_base_is_not_overwritten(self):
        import PIL.Image

        saved = self.save(4)
        self.assertEqual(len(saved), 5)
        self.assertEqual(len(set(saved)), 5)
        self.assertTrue(saved[0].endswith("_base.png"))
        for position, relative in enumerate(saved[1:], start=1):
            self.assertTrue(relative.endswith(f"_layer{position:02d}.png"), relative)
        for relative in saved:
            self.assertTrue(os.path.exists(os.path.join(self.tmp.name, relative)))
        with PIL.Image.open(os.path.join(self.tmp.name, saved[0])) as base:
            self.assertEqual(base.size, (8, 8))
            self.assertEqual(base.getpixel((0, 0)), (255, 0, 0, 255))
        with PIL.Image.open(os.path.join(self.tmp.name, saved[2])) as second:
            self.assertEqual(second.getpixel((0, 0)), (0, 0, 254, 255))


@requires_comfyui
class CheckApiKeyTests(unittest.TestCase):
    def check(self, status=None, error=None):
        http_requests = importlib.import_module(f"{PACKAGE_NAME}.nodes.http_requests")

        async def fake_get(*_args, **_kwargs):
            if error is not None:
                raise error
            return status, {}, b""

        with (
            mock.patch.object(http_requests, "send_http_request", fake_get),
            self.assertLogs("BytePlus", level="INFO") if error is not None else contextlib.nullcontext(),
        ):
            return nodes_shared.check_api_key("key", nodes_shared.REGION_BASE_URLS["ap-southeast-1"])

    def test_validation_uses_the_authenticated_models_endpoint_in_the_selected_region(self):
        http_requests = importlib.import_module(f"{PACKAGE_NAME}.nodes.http_requests")
        for base_url in nodes_shared.REGION_BASE_URLS.values():
            with (
                self.subTest(base_url=base_url),
                mock.patch.object(http_requests, "send_http_request", return_value=(200, {}, b'{"data":[]}')) as send,
            ):
                self.assertIs(nodes_shared.check_api_key("key", base_url), True)
                method, url, headers, body, _ = send.await_args.args
                self.assertEqual((method, url, body), ("GET", f"{base_url}/models", None))
                self.assertEqual(headers["Authorization"], "Bearer key")

    def test_successful_responses_confirm_the_key(self):
        for status in (200, 204):
            with self.subTest(status=status):
                self.assertIs(self.check(status), True)

    def test_unauthorized_and_forbidden_are_rejected(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.assertIs(self.check(status), False)

    def test_inconclusive_responses_leave_the_key_unchecked(self):
        for status in (301, 302, 307, 308, 400, 404, 405, 408, 429, 500, 502, 503):
            with self.subTest(status=status):
                self.assertIsNone(self.check(status))

    def test_an_unreachable_endpoint_leaves_the_key_unchecked(self):
        self.assertIsNone(self.check(error=OSError("network down")))


if __name__ == "__main__":
    unittest.main()
