"""
The request helpers Seed Speech and AI MediaKit share (nodes/http_requests.py).

  COMFYUI_ROOT=/path/to/ComfyUI python -m unittest tests.test_http_requests
"""

import asyncio
import importlib
import sys
import types
import unittest
from unittest import mock

from tests.support import COMFY_ROOT, PACKAGE_NAME, isolate_credentials, requires_comfyui

if COMFY_ROOT:
    http_requests = importlib.import_module(f"{PACKAGE_NAME}.nodes.http_requests")
    speech_api = importlib.import_module(f"{PACKAGE_NAME}.nodes.speech_api")
    nodes_mediakit = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_mediakit")


def setUpModule():
    if COMFY_ROOT:
        unittest.addModuleCleanup(isolate_credentials())


@requires_comfyui
class AwaitRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_preexisting_stop_blocks_speech_even_for_an_immediate_response(self):
        import comfy.model_management as mm

        client = types.SimpleNamespace(api_key="fake", base_url="https://speech.example")
        self.addCleanup(mm.interrupt_current_processing, False)
        mm.interrupt_current_processing()
        with (
            mock.patch.object(speech_api, "send_http_request", return_value=(200, {}, b"{}")) as send,
            self.assertRaises(mm.InterruptProcessingException),
        ):
            await speech_api.speech_post(client, "/create", {}, operation="TTS")
        send.assert_not_called()

    async def test_stop_during_the_first_speech_send_blocks_queued_siblings(self):
        import comfy.model_management as mm

        client = types.SimpleNamespace(api_key="fake", base_url="https://speech.example")
        self.addCleanup(mm.interrupt_current_processing, False)
        shared = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_shared")
        for count in (3, 5):
            sends = []

            async def stop_after_one(*args, sends=sends):
                sends.append(1)
                if len(sends) == 1:
                    mm.interrupt_current_processing()
                return 200, {}, b"{}"

            with self.subTest(count=count), mock.patch.object(speech_api, "send_http_request", stop_after_one):
                calls = [speech_api.speech_post(client, "/create", {}, operation="TTS") for _ in range(count)]
                with self.assertRaises(mm.InterruptProcessingException):
                    await shared.gather_cancelling(calls, return_exceptions=True)
                self.assertEqual(len(sends), 1)
                self.assertFalse(mm.processing_interrupted())

    async def test_returns_the_result(self):
        async def send():
            return "ok"

        self.assertEqual(await http_requests.await_request(send(), "slow", str), "ok")

    async def test_timeouts_are_retryable_with_the_given_text(self):
        async def send():
            raise asyncio.TimeoutError()

        with self.assertRaises(http_requests.RetryableRequestError) as ctx:
            await http_requests.await_request(send(), "took too long", str)
        self.assertTrue(ctx.exception.retryable)
        self.assertIn("took too long", str(ctx.exception))

    async def test_network_errors_are_retryable_and_use_the_error_text(self):
        import aiohttp

        async def send():
            raise aiohttp.ClientConnectionError("reset")

        with self.assertRaises(http_requests.RetryableRequestError) as ctx:
            await http_requests.await_request(send(), "slow", lambda e: f"network: {e}")
        self.assertTrue(ctx.exception.retryable)
        self.assertIn("network: reset", str(ctx.exception))

    async def test_other_errors_pass_through(self):
        async def send():
            raise ValueError("bug")

        with self.assertRaises(ValueError):
            await http_requests.await_request(send(), "slow", str)


@requires_comfyui
class RetryTransientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = mock.patch.object(http_requests, "sleep_interruptible", mock.AsyncMock())
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_retryable_statuses(self):
        for status, expected in ((200, False), (400, False), (404, False), (429, True), (500, True), (503, True)):
            with self.subTest(status=status):
                self.assertEqual(http_requests.is_retryable_status(status), expected)

    async def test_transient_failures_are_retried_then_succeed(self):
        calls = []

        async def request():
            calls.append(1)
            if len(calls) < 3:
                raise http_requests.RetryableRequestError("busy", retryable=True)
            return "done"

        self.assertEqual(await http_requests.retry_transient(request, max_errors=5, poll_seconds=1), "done")
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.sleep.await_count, 2)

    async def test_permanent_failures_are_raised_at_once(self):
        calls = []

        async def request():
            calls.append(1)
            raise http_requests.RetryableRequestError("bad key", retryable=False, status=401)

        with self.assertRaises(http_requests.RetryableRequestError) as ctx:
            await http_requests.retry_transient(request, max_errors=5, poll_seconds=1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(ctx.exception.status, 401)

    async def test_gives_up_after_max_errors_in_a_row(self):
        calls = []

        async def request():
            calls.append(1)
            raise http_requests.RetryableRequestError("busy", retryable=True)

        with self.assertRaises(http_requests.RetryableRequestError):
            await http_requests.retry_transient(request, max_errors=4, poll_seconds=1)
        self.assertEqual(len(calls), 4)

    async def test_other_exceptions_are_not_retried(self):
        async def request():
            raise ValueError("bug")

        with self.assertRaises(ValueError):
            await http_requests.retry_transient(request, max_errors=5, poll_seconds=1)
        self.sleep.assert_not_awaited()


@requires_comfyui
class ArkTaskPollTests(unittest.TestCase):
    def setUp(self):
        self.ark_tasks = importlib.import_module(f"{PACKAGE_NAME}.nodes.ark_tasks")

    def test_client_errors_other_than_throttling_are_permanent(self):
        for status, expected in ((401, True), (403, True), (404, True), (408, False), (409, False), (429, False)):
            with self.subTest(status=status):
                error = types.SimpleNamespace(status_code=status)
                self.assertEqual(self.ark_tasks.poll_error_is_permanent(error), expected)

    def test_server_and_network_errors_are_transient(self):
        self.assertFalse(self.ark_tasks.poll_error_is_permanent(types.SimpleNamespace(status_code=503)))
        self.assertFalse(self.ark_tasks.poll_error_is_permanent(ConnectionError("reset")))

    def test_transient_failures_end_the_wait_only_at_the_limit(self):
        error = ConnectionError("reset")
        self.assertFalse(self.ark_tasks.poll_failure_is_final(error, 2, 3))
        self.assertTrue(self.ark_tasks.poll_failure_is_final(error, 3, 3))

    def test_permanent_failures_end_the_wait_at_once(self):
        self.assertTrue(self.ark_tasks.poll_failure_is_final(types.SimpleNamespace(status_code=401), 1, 15))


@requires_comfyui
class ComfyUploadCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.nodes_shared = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_shared")
        self.uploads = []
        self.node = types.SimpleNamespace(hidden=types.SimpleNamespace(api_key_comfy_org="fake-comfy-key"))

        async def upload_file_to_comfyapi(node_cls, file_bytes_io, filename, mime_type, wait_label=None):
            self.uploads.append(file_bytes_io.getvalue())
            return f"https://storage.example/{len(self.uploads)}"

        fake_util = types.ModuleType("comfy_api_nodes.util")
        fake_util.upload_file_to_comfyapi = upload_file_to_comfyapi
        patchers = [
            mock.patch.dict(sys.modules, {"comfy_api_nodes.util": fake_util}),
            mock.patch.dict(self.nodes_shared.COMFY_UPLOAD_CACHE, clear=True),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def upload(self, data, cache_kind):
        return await self.nodes_shared.upload_bytes_to_comfy_storage(
            self.node,
            data,
            "f.bin",
            "application/octet-stream",
            cache_kind=cache_kind,
            unavailable_key="",
            failed_key="",
        )

    async def test_the_same_content_of_one_kind_is_uploaded_once(self):
        first = await self.upload(b"abc", "speech-audio")
        again = await self.upload(b"abc", "speech-audio")
        self.assertEqual(first, again)
        self.assertEqual(len(self.uploads), 1)

    async def test_the_same_content_of_another_kind_is_uploaded_again(self):
        await self.upload(b"abc", "speech-audio")
        await self.upload(b"abc", "asset-audio")
        self.assertEqual(len(self.uploads), 2)

    async def test_each_cached_link_still_serves_its_own_media_after_subsequent_uploads(self):
        # Comfy storage can sign the same object repeatedly. A different URL
        # alone does not imply that the earlier link still serves the same bytes.
        objects = {}

        async def store(node, payload, filename, mime, wait_label=None):
            objects[filename] = payload.getvalue()
            return f"https://storage.example/{filename}?revision={len(objects)}"

        async def upload(name, mime, data):
            return await self.nodes_shared.upload_bytes_to_comfy_storage(
                self.node, data, name, mime, cache_kind=mime, unavailable_key="", failed_key=""
            )

        with mock.patch.object(sys.modules["comfy_api_nodes.util"], "upload_file_to_comfyapi", store):
            for name, mime in (("reference.mp4", "video/mp4"), ("asr.wav", "audio/wav"), ("image.png", "image/png")):
                with self.subTest(name=name):
                    first = await upload(name, mime, b"first")
                    second = await upload(name, mime, b"second")
                    self.assertEqual(await upload(name, mime, b"first"), first)
                    for url, expected in ((first, b"first"), (second, b"second")):
                        key = url.split("?")[0].rsplit("/", 1)[-1]
                        self.assertTrue(key.endswith(name[name.index(".") :]))
                        self.assertEqual(objects[key], expected)

    async def test_upload_is_never_reused_across_credentials_or_anonymous_calls(self):
        first = await self.upload(b"abc", "speech-audio")
        self.node.hidden.api_key_comfy_org = "other-fake-comfy-key"
        second = await self.upload(b"abc", "speech-audio")
        self.assertNotEqual(first, second)
        self.node = None
        await self.upload(b"abc", "speech-audio")
        await self.upload(b"abc", "speech-audio")
        self.assertEqual(len(self.uploads), 4)

    async def test_the_oldest_entries_are_dropped_beyond_the_limit(self):
        with mock.patch.object(self.nodes_shared, "COMFY_UPLOAD_CACHE_MAX_ENTRIES", 2):
            for data in (b"1", b"2", b"3"):
                await self.upload(data, "mediakit-image")
            self.assertEqual(len(self.nodes_shared.COMFY_UPLOAD_CACHE), 2)
            await self.upload(b"1", "mediakit-image")
        self.assertEqual(len(self.uploads), 4)


@requires_comfyui
class SlotNumberTests(unittest.TestCase):
    def test_slots_sort_by_their_trailing_number_not_as_text(self):
        slot_number = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_shared").slot_number
        keys = ["image_10", "image_2", "image_1", "other"]
        self.assertEqual(sorted(keys, key=slot_number), ["image_1", "image_2", "image_10", "other"])


@requires_comfyui
class ScopedDiagnosticsTests(unittest.TestCase):
    def test_progress_is_sent_only_to_an_identified_session(self):
        shared = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_shared")
        server = types.SimpleNamespace(client_id=None, send_progress_text=mock.Mock())
        shared.send_node_text("1", "working", server)
        server.send_progress_text.assert_not_called()
        server.client_id = "owner-session"
        shared.send_node_text("1", "working", server)
        server.send_progress_text.assert_called_once_with("working", "1", sid="owner-session")

    def test_redaction_handles_header_dictionaries(self):
        shared = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_shared")
        diagnostic = shared.safe_diagnostic(
            {"Authorization": "Bearer dummy-model-key", "X-Api-Key": "dummy-speech-key"}
        )
        self.assertNotIn("dummy-model-key", diagnostic)
        self.assertNotIn("dummy-speech-key", diagnostic)

    def test_unknown_provider_errors_do_not_include_request_content(self):
        shared = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_shared")
        text = shared.format_api_error({"code": "OtherError", "message": "private user prompt"})
        self.assertIn("OtherError", text)
        self.assertNotIn("private user prompt", text)


@requires_comfyui
class ServiceErrorTextTests(unittest.IsolatedAsyncioTestCase):
    async def test_speech_log_id_keeps_trace_ids_but_never_echoes_the_key(self):
        client = speech_api.SeedSpeechClient("test-secret")
        for header in ("trace_123", client.api_key, f"trace_{client.api_key}_1"):
            for status in (200, 403):
                with self.subTest(header=header, status=status):
                    response = speech_api.SpeechResponse(status, {"X-Tt-Logid": header}, b"{}")
                    with mock.patch.object(speech_api, "_send", return_value=response):
                        if status == 200:
                            reply = await speech_api.speech_post(client, "/p", {}, operation="ASR")
                            detail = str(speech_api.speech_error("ASR", reply, code=45000001))
                        else:
                            with self.assertRaises(http_requests.RetryableRequestError) as ctx:
                                await speech_api.speech_post(client, "/p", {}, operation="ASR")
                            detail = str(ctx.exception)
                    self.assertNotIn(client.api_key, detail)
                    self.assertEqual("trace_123" in detail, header == "trace_123")

    async def test_speech_timeout_names_the_operation_and_is_retryable(self):
        async def slow(method, url, headers, body, timeout):
            raise asyncio.TimeoutError()

        client = speech_api.SeedSpeechClient("key")
        with mock.patch.object(speech_api, "_send", slow):
            with self.assertRaises(http_requests.RetryableRequestError) as ctx:
                await speech_api.speech_post(client, "/p", {}, operation="TTS", timeout=7)
        self.assertTrue(ctx.exception.retryable)
        self.assertIn("Seed Speech TTS timed out after 7 s", str(ctx.exception))

    async def test_speech_server_errors_are_retryable_and_client_errors_are_not(self):
        client = speech_api.SeedSpeechClient("key")
        for status, retryable in ((503, True), (429, True), (400, False), (401, False)):
            with self.subTest(status=status):

                async def answer(method, url, headers, body, timeout, status=status):
                    return speech_api.SpeechResponse(status, {}, b"{}")

                with mock.patch.object(speech_api, "_send", answer):
                    with self.assertRaises(http_requests.RetryableRequestError) as ctx:
                        await speech_api.speech_post(client, "/p", {}, operation="TTS")
                self.assertEqual(ctx.exception.retryable, retryable)

    async def test_mediakit_network_error_is_retryable_and_names_the_cause(self):
        import aiohttp

        async def down(client, method, path, body=None, timeout_seconds=None):
            raise aiohttp.ClientConnectionError("reset")

        client = nodes_mediakit.MediaKitClient("key")
        with mock.patch.object(nodes_mediakit, "_send", down):
            with self.assertRaises(http_requests.RetryableRequestError) as ctx:
                await nodes_mediakit.mediakit_request(client, "GET", "/tasks/t1")
        self.assertTrue(ctx.exception.retryable)
        self.assertIn("Could not reach AI MediaKit", str(ctx.exception))

    async def test_mediakit_http_errors_carry_the_status_and_the_api_message(self):
        async def answer(client, method, path, body=None, timeout_seconds=None):
            return 429, {"success": False, "error": {"code": "Throttled", "message": "slow down"}}

        client = nodes_mediakit.MediaKitClient("key")
        with mock.patch.object(nodes_mediakit, "_send", answer):
            with self.assertRaises(http_requests.RetryableRequestError) as ctx:
                await nodes_mediakit.mediakit_request(client, "POST", "/tools/enhance-video", {})
        self.assertEqual(ctx.exception.status, 429)
        self.assertTrue(ctx.exception.retryable)
        self.assertIn("slow down", str(ctx.exception))

    async def test_mediakit_non_json_answer_is_unexpected(self):
        async def answer(client, method, path, body=None, timeout_seconds=None):
            return 502, None

        client = nodes_mediakit.MediaKitClient("key")
        with mock.patch.object(nodes_mediakit, "_send", answer):
            with self.assertRaises(http_requests.RetryableRequestError) as ctx:
                await nodes_mediakit.mediakit_request(client, "GET", "/tasks/t1")
        self.assertEqual(ctx.exception.status, 502)
        self.assertTrue(ctx.exception.retryable)


@requires_comfyui
class AssetApiErrorTests(unittest.TestCase):
    def test_asset_errors_follow_the_shared_retry_contract(self):
        nodes_assets = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_assets")
        error = nodes_assets.AssetApiError("[BytePlus] throttled", True)
        self.assertIsInstance(error, http_requests.RetryableRequestError)
        self.assertTrue(error.retryable)
        self.assertFalse(nodes_assets.AssetApiError("[BytePlus] denied").retryable)
