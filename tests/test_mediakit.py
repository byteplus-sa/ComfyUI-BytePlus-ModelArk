"""
BytePlus VOD AI MediaKit: vCube Video Enhance (the UI
shape of ComfyUI core's ByteDanceVideoEnhanceNode, this pack's requests to
MediaKit, task polling, and the before/after comparison) and Video Smoothness
Enhance (requests, limits, pass-through without a repair, side-by-side video)
and Image Quality Enhance (requests, per-version limits, uploads, batches).

Needs a ComfyUI checkout and a Python env with torch, PyAV and the BytePlus SDK:
  COMFYUI_ROOT=/path/to/ComfyUI python -m unittest tests.test_mediakit
"""

import asyncio
import importlib
import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.support import COMFY_ROOT, PACKAGE_NAME, isolate_credentials, partner_core, requires_comfyui

if COMFY_ROOT:
    import comfy.model_management

    nodes_mediakit = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_mediakit")
    nodes_shared = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_shared")
    nodes_video = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_video")
    from comfy_execution.graph_utils import ExecutionBlocker


def setUpModule():
    if COMFY_ROOT:
        unittest.addModuleCleanup(isolate_credentials())


STANDARD = {"tool_version": "standard", "scene": "aigc", "enhance_style": "hd"}
PROFESSIONAL = {"tool_version": "professional", "enhance_style": "natural"}
EXTRAS = ["video_url", "bitrate", "comparison", "compare_time"]
REPAIR = {"periodic_stutter": "repair", "align_source_fps": False, "insert_frame_indices": ""}
DETECT = {"periodic_stutter": "detect only"}


def make_video(path, width, height, fps, seconds, channel, *, offset=0, audio=False):
    import av
    import numpy

    with av.open(path, "w") as container:
        stream = container.add_stream("libx264", rate=fps)
        stream.width, stream.height, stream.pix_fmt = width, height, "yuv420p"
        if audio:
            sound = container.add_stream("aac", rate=16000)
            sound.layout = "mono"
        for i in range(int(fps * seconds)):
            frame = numpy.zeros((height, width, 3), numpy.uint8)
            frame[..., channel] = 60 + (i * 5) % 150
            video = av.VideoFrame.from_ndarray(frame, format="rgb24")
            video.pts = i + offset
            for packet in stream.encode(video):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
        if audio:
            samples = numpy.zeros((1, int(seconds * 16000)), numpy.int16)
            block = av.AudioFrame.from_ndarray(samples, format="s16", layout="mono")
            block.sample_rate = 16000
            for packet in (*sound.encode(block), *sound.encode()):
                container.mux(packet)


class FakeMediaKit:
    """Replaces nodes_mediakit._send: records calls, answers from scripted responses."""

    VCUBE_RESULT = {"video_url": "https://cdn.example/enhanced.mp4?auth_key=x", "resolution": "1080p", "fps": 24}

    def __init__(self, task_statuses=("running", "completed"), submit=None, result=None):
        self.calls = []
        self.timeouts = []
        self.statuses = list(task_statuses)
        self.submit = submit or (200, {"success": True, "task_id": "amk-tool-enhance-video-1", "request_id": "r1"})
        self.result = self.VCUBE_RESULT if result is None else result

    async def __call__(self, client, method, path, body=None, timeout_seconds=None):
        self.calls.append((method, path, body))
        self.timeouts.append(timeout_seconds)
        if method == "POST":
            return self.submit
        status = self.statuses.pop(0) if self.statuses else "completed"
        if isinstance(status, tuple):  # (http_status, body)
            return status
        task = {"success": True, "task_id": path.rsplit("/", 1)[-1], "status": status}
        if status == "completed":
            task["result"] = self.result
        if status == "failed":
            task["error"] = {"code": "InvalidVideo", "message": "decode failed"}
        return 200, task


@requires_comfyui
class SchemaTests(unittest.TestCase):
    def test_matches_core_vcube_node(self):
        core = partner_core("ByteDanceVideoEnhanceNode")
        ours = nodes_mediakit.BytePlusVideoEnhance.GET_NODE_INFO_V1()
        theirs = core.ByteDanceVideoEnhanceNode.GET_NODE_INFO_V1()
        self.assertEqual(ours["display_name"], "BytePlus vCube Video Enhance")
        self.assertEqual(ours["description"], theirs["description"])
        our_inputs = {**ours["input"]["required"], **ours["input"].get("optional", {})}
        core_inputs = {**theirs["input"]["required"], **theirs["input"].get("optional", {})}
        # Core's inputs in core's order; this pack's extras last.
        schema = nodes_mediakit.BytePlusVideoEnhance.define_schema()
        self.assertEqual(
            [i.id for i in schema.inputs],
            [*core_inputs, *EXTRAS],
        )
        for name, spec in core_inputs.items():
            with self.subTest(input=name):
                mine = our_inputs[name]
                self.assertEqual(mine[0], spec[0])
                a, b = dict(mine[1] if len(mine) > 1 else {}), dict(spec[1] if len(spec) > 1 else {})
                if name == "video":
                    # Ours is optional (video_url is the alternative) and names the upload.
                    for key in ("tooltip",):
                        a.pop(key, None), b.pop(key, None)
                self.assertEqual(a, b)
        self.assertIn("video", ours["input"]["optional"])
        for name in EXTRAS:
            self.assertTrue(our_inputs[name][1]["advanced"], name)
        self.assertEqual(ours["output"][:1], theirs["output"])
        # Not an output node, like core's: an unconnected node does not run (and is not billed).
        self.assertEqual(ours["output_node"], theirs["output_node"])
        self.assertFalse(ours["output_node"])
        self.assertEqual(ours["output_name"], ["VIDEO", "comparison", "source_frame", "enhanced_frame", "response"])


@requires_comfyui
class RequestTests(unittest.TestCase):
    URL = "https://cdn.example/source.mp4"

    def build(
        self,
        tool=STANDARD,
        resolution=None,
        fps="source",
        bitrate_level="medium",
        bitrate=0,
        size=(1280, 720),
        source_fps=24.0,
    ):
        return nodes_mediakit.build_enhance_request(
            self.URL, tool, resolution or {"resolution": "1080p"}, fps, bitrate_level, bitrate, size, source_fps
        )

    def test_standard_and_professional(self):
        self.assertEqual(
            self.build(),
            {
                "video_url": self.URL,
                "tool_version": "standard",
                "scene": "aigc",
                "enhance_style": "hd",
                "resolution": "1080p",
                "fps": 24.0,
                "bitrate_level": "medium",
            },
        )
        pro = self.build(tool={**PROFESSIONAL, "scene": "aigc"})
        self.assertNotIn("scene", pro)  # scene only applies to the Standard version
        self.assertEqual((pro["tool_version"], pro["enhance_style"]), ("professional", "natural"))

    def test_resolution_options(self):
        self.assertEqual(self.build(resolution={"resolution": "4k"})["resolution"], "4k")
        for resolution in ("240p", "360p", "480p", "540p", "6k"):
            with self.subTest(resolution=resolution):
                direct = self.build(resolution={"resolution": resolution})
                self.assertEqual(direct["resolution"], resolution)
                self.assertNotIn("resolution_limit", direct)
        custom = self.build(resolution={"resolution": "custom", "short_side": 1440})
        self.assertEqual(custom["resolution_limit"], 1440)
        self.assertNotIn("resolution", custom)
        self.assertEqual(self.build(resolution={"resolution": "source"}, size=(960, 540))["resolution_limit"], 540)
        # Unknown source size (video_url): keep the source size by sending nothing.
        unknown = self.build(resolution={"resolution": "source"}, size=None)
        self.assertNotIn("resolution", unknown)
        self.assertNotIn("resolution_limit", unknown)

    def test_fps_and_bitrate(self):
        self.assertEqual(self.build(source_fps=29.97)["fps"], 29.97)
        self.assertEqual(self.build(source_fps=240.0)["fps"], 120.0)
        self.assertNotIn("fps", self.build(source_fps=10.0))  # below 15: keep the source rate
        self.assertNotIn("fps", self.build(source_fps=None))
        self.assertEqual(self.build(fps="60")["fps"], 60.0)
        self.assertEqual(self.build(bitrate=8000)["bitrate"], 8000)
        self.assertNotIn("bitrate", self.build(bitrate=0))

    def test_vcube_boundaries_defaults_and_inactive_fields(self):
        for short, fps, bitrate in ((128, "15", 10), ("4320", 120, "150000"), (480, "29.97", 8000)):
            with self.subTest(short=short, fps=fps, bitrate=bitrate):
                body = self.build(resolution={"resolution": "custom", "short_side": short}, fps=fps, bitrate=bitrate)
                self.assertEqual(body["resolution_limit"], int(short))
                self.assertEqual(body["fps"], float(fps))
                self.assertEqual(body["bitrate"], int(bitrate))
        self.assertEqual(self.build(tool={})["tool_version"], "standard")
        self.assertEqual(self.build(resolution={"resolution": "custom"})["resolution_limit"], 1080)
        self.assertNotIn("bitrate", self.build(bitrate=None))
        self.assertNotIn("fps", self.build(source_fps=float("inf")))
        body = self.build(
            tool={**PROFESSIONAL, "scene": "unused"},
            resolution={"resolution": "720p", "short_side": 0},
        )
        self.assertEqual(body["resolution"], "720p")
        self.assertNotIn("resolution_limit", body)
        self.assertNotIn("scene", body)
        for tool in ({**STANDARD, "scene": "general"}, PROFESSIONAL):
            styles = ["hd", "natural", "balanced", "clear"]
            if tool == PROFESSIONAL:
                styles.append("soft")
            for style in styles:
                with self.subTest(tool=tool, style=style):
                    body = self.build(tool={**tool, "enhance_style": style})
                    self.assertEqual(body["enhance_style"], style)
                    self.assertEqual(body.get("scene"), tool.get("scene"))

    def test_source_video_limits(self):
        video = SimpleNamespace(get_duration=lambda: 30.0, get_dimensions=lambda: (2560, 1440))
        self.assertEqual(nodes_mediakit.validate_source_video(video), (2560, 1440))
        with self.assertRaisesRegex(Exception, "at most 2560x1440"):
            nodes_mediakit.validate_source_video(
                SimpleNamespace(get_duration=lambda: 30.0, get_dimensions=lambda: (3840, 2160))
            )
        with self.assertRaisesRegex(Exception, "at most 600s"):
            nodes_mediakit.validate_source_video(
                SimpleNamespace(get_duration=lambda: 601.0, get_dimensions=lambda: (1280, 720))
            )


@requires_comfyui
class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = nodes_mediakit.MediaKitClient("test-key")

    def test_all_error_fields_hide_signed_urls_and_headers(self):
        for field in ("message", "param", "code", "request_id"):
            for value in ("https://cdn.example/private?auth=hidden", "Authorization: Bearer hidden"):
                with self.subTest(field=field, value=value):
                    error = {field: value}
                    message = nodes_mediakit.describe_mediakit_error(error, 400, error.get("request_id"))
                    self.assertNotIn("hidden", message)

    async def test_missing_or_malformed_status_does_not_poll_forever(self):
        for status in (None, "", " ", 7, [], {}):
            fake = FakeMediaKit(task_statuses=[(200, {"success": True, "status": status}), "completed"])
            with self.subTest(status=status), mock.patch.object(nodes_mediakit, "_send", fake):
                with self.assertRaises(nodes_shared.BytePlusException):
                    await nodes_mediakit.wait_for_mediakit_task(self.client, "t1", poll_seconds=0)
                self.assertEqual(len(fake.calls), 1)

    async def test_media_errors_and_recovered_results_never_echo_the_service_key(self):
        key = self.client.api_key
        error = {"message": f"Rejected credential {key}", "param": key}
        for reply in ((403, {"error": error}), (200, {"status": "failed", "error": error})):
            with self.subTest(status=reply[0]), mock.patch.object(nodes_mediakit, "_send", FakeMediaKit([reply])):
                with self.assertRaises(nodes_shared.BytePlusException) as failure:
                    await nodes_mediakit.wait_for_mediakit_task(self.client, "t1", poll_seconds=0)
                self.assertNotIn(key, str(failure.exception))

        result = {**FakeMediaKit.VCUBE_RESULT, "diagnostics": [{f"echo-{key}": key, "note": key, "TOKEN": "private"}]}
        with mock.patch.object(nodes_mediakit, "_send", FakeMediaKit(["completed"], result=result)):
            task = await nodes_mediakit.wait_for_mediakit_task(self.client, "t1", poll_seconds=0)
        metadata = nodes_mediakit.task_response(task)
        self.assertNotIn(key, metadata)
        self.assertNotIn("private", metadata)
        self.assertEqual(json.loads(metadata)["result"]["video_url"], result["video_url"])

    async def test_unknown_task_status_is_private_and_stops_without_resubmitting(self):
        for status in ("cancelled", "Expired", "private-state", "https://cdn.example/?signature=private"):
            fake = FakeMediaKit(task_statuses=[status, "completed"])
            with (
                self.subTest(status=status),
                mock.patch.object(nodes_mediakit, "_send", fake),
                mock.patch.object(nodes_mediakit, "send_node_text") as progress,
                mock.patch.object(nodes_mediakit, "sleep_interruptible") as delay,
            ):
                with self.assertRaises(nodes_shared.BytePlusException) as error:
                    await nodes_mediakit.submit_and_wait(
                        self.client, "/tools/enhance-video", {}, None, "vcube_task_submitted"
                    )
                self.assertNotIn(status, str(error.exception))
                self.assertIn(fake.submit[1]["task_id"], str(error.exception))
                self.assertEqual([method for method, *_ in fake.calls], ["POST", "GET"])
                progress.assert_not_called()
                delay.assert_not_awaited()

    async def test_poll_normalizes_progress_aliases_and_terminal_states(self):
        aliases = ("queued", "pending", "running", "processing")
        for terminal in ("completed", "failed"):
            final = {"success": terminal == "completed", "status": f" {terminal.upper()} "}
            states = [f" {status.title()} " for status in aliases]
            fake = FakeMediaKit(task_statuses=[*states, (200, final)])
            with (
                self.subTest(terminal=terminal),
                mock.patch.object(nodes_mediakit, "_send", fake),
                mock.patch.object(nodes_mediakit, "send_node_text") as progress,
            ):
                poll = nodes_mediakit.wait_for_mediakit_task(self.client, "t1", poll_seconds=0)
                if terminal == "failed":
                    with self.assertRaisesRegex(nodes_shared.BytePlusException, "task t1 failed"):
                        await poll
                else:
                    self.assertEqual((await poll)["status"], terminal)
                self.assertEqual(len(fake.calls), len(states) + 1)
                for status, call in zip(aliases, progress.call_args_list, strict=True):
                    self.assertIn(status, call.args[1])

    async def test_rejected_task_ids_are_never_logged_polled_or_resubmitted(self):
        for value in (
            None,
            4,
            True,
            ["id"],
            {"id": "x"},
            "",
            " ",
            ".",
            "..",
            "a/b",
            "a%2Fb",
            "a?b",
            "a#b",
            "a\nb",
            "https://cdn.example/task",
            f"echo-{self.client.api_key}",
        ):
            fake = FakeMediaKit(task_statuses=["completed"], submit=(200, {"success": True, "task_id": value}))
            with (
                self.subTest(value=value),
                mock.patch.object(nodes_mediakit, "_send", fake),
                mock.patch.object(nodes_mediakit, "log_msg") as log,
            ):
                with self.assertRaises(nodes_shared.BytePlusException) as error:
                    await nodes_mediakit.submit_and_wait(
                        self.client, "/tools/enhance-video", {}, None, "vcube_task_submitted"
                    )
                with self.assertRaises(nodes_shared.BytePlusException):
                    await nodes_mediakit.wait_for_mediakit_task(self.client, value, poll_seconds=0)
                if isinstance(value, str) and len(value) > 2:
                    self.assertNotIn(value, str(error.exception))
                self.assertEqual([method for method, *_ in fake.calls], ["POST"])
                log.assert_not_called()

    async def test_unreserved_task_id_is_polled_verbatim(self):
        for task_id in ("t1", "amk-1_x.v2~", ".part", "~token"):
            fake = FakeMediaKit(task_statuses=["completed"], submit=(200, {"success": True, "task_id": task_id}))
            with self.subTest(task_id=task_id), mock.patch.object(nodes_mediakit, "_send", fake):
                task = await nodes_mediakit.submit_and_wait(
                    self.client, "/tools/enhance-video-smoothness", {}, None, "smooth_task_submitted"
                )
                self.assertEqual(task["task_id"], task_id)
                self.assertEqual(fake.calls[-1][:2], ("GET", f"/tasks/{task_id}"))

    async def test_poll_cannot_reassign_the_submitted_task(self):
        for status in ("running", "failed", "completed"):
            for other in ("unrelated-task", "", 42):
                reply = {"success": True, "task_id": other, "status": status}
                fake = FakeMediaKit(task_statuses=[(200, reply), "completed"])
                with (
                    self.subTest(status=status, other=other),
                    mock.patch.object(nodes_mediakit, "_send", fake),
                    mock.patch.object(nodes_mediakit, "sleep_interruptible"),
                ):
                    with self.assertRaisesRegex(nodes_shared.BytePlusException, "task_id") as failure:
                        await nodes_mediakit.submit_and_wait(
                            self.client, "/tools/enhance-video", {}, None, "vcube_task_submitted"
                        )
                    self.assertIn(fake.submit[1]["task_id"], str(failure.exception))
                    self.assertNotIn("unrelated-task", str(failure.exception))
                    self.assertEqual([method for method, *_ in fake.calls], ["POST", "GET"])

    async def test_completed_poll_without_id_preserves_the_accepted_task_in_metadata(self):
        for fields in ({}, {"task_id": None}):
            reply = {"status": "completed", "result": FakeMediaKit.VCUBE_RESULT, **fields}
            fake = FakeMediaKit([(200, reply)])
            with self.subTest(fields=fields), mock.patch.object(nodes_mediakit, "_send", fake):
                task = await nodes_mediakit.submit_and_wait(
                    self.client, "/tools/enhance-video", {}, None, "vcube_task_submitted"
                )
                response = json.loads(nodes_mediakit.task_response(task))
                self.assertEqual(response.get("task_id"), fake.submit[1]["task_id"])
                self.assertEqual([method for method, *_ in fake.calls], ["POST", "GET"])

    async def test_image_retry_never_replays_an_ambiguous_failure_after_throttling(self):
        for throttles in range(nodes_mediakit.IMAGE_RATE_LIMIT_RETRIES + 1):
            for failure in (400, 408, 409, 500, 503):
                with self.subTest(throttles=throttles, failure=failure):
                    replies = [(429, {})] * throttles + [(failure, {}), (200, {"success": True})]
                    with (
                        mock.patch.object(nodes_mediakit, "_send", side_effect=replies) as send,
                        mock.patch.object(nodes_mediakit, "sleep_interruptible"),
                        self.assertRaises(nodes_mediakit.RetryableRequestError) as raised,
                    ):
                        await nodes_mediakit.enhance_image_request(self.client, {})
                    self.assertEqual(raised.exception.status, failure)
                    self.assertEqual(send.await_count, throttles + 1)

    async def test_errors_are_readable(self):
        fake = FakeMediaKit(
            submit=(
                400,
                {
                    "success": False,
                    "request_id": "req-9",
                    "error": {
                        "code": "InvalidParameter",
                        "message": "Parameter `resolution` is invalid.",
                        "param": "resolution",
                    },
                },
            )
        )
        with mock.patch.object(nodes_mediakit, "_send", fake):
            with self.assertRaises(Exception) as ctx:
                await nodes_mediakit.mediakit_request(self.client, "POST", "/tools/enhance-video", {})
        message = str(ctx.exception)
        for part in ("InvalidParameter", "(param: resolution)", "is invalid", "req-9"):
            self.assertIn(part, message)
        fake = FakeMediaKit(submit=(401, {"success": False, "error": {"code": "Unauthorized", "message": "bad key"}}))
        with mock.patch.object(nodes_mediakit, "_send", fake):
            with self.assertRaisesRegex(Exception, "Check the MediaKit API key"):
                await nodes_mediakit.mediakit_request(self.client, "POST", "/tools/enhance-video", {})

    async def test_polling(self):
        fake = FakeMediaKit(task_statuses=["running", "running", "completed"])
        with mock.patch.object(nodes_mediakit, "_send", fake):
            task = await nodes_mediakit.wait_for_mediakit_task(self.client, "t1", poll_seconds=0)
        self.assertEqual(task["status"], "completed")
        self.assertEqual([c[:2] for c in fake.calls], [("GET", "/tasks/t1")] * 3)
        self.assertEqual(nodes_mediakit.task_result(task)["resolution"], "1080p")
        # The API page shows the result as "output" in one example.
        self.assertEqual(nodes_mediakit.task_result({"output": {"video_url": "u"}}), {"video_url": "u"})

        with mock.patch.object(nodes_mediakit, "_send", FakeMediaKit(task_statuses=["failed"])):
            with self.assertRaisesRegex(Exception, "MediaKit task t1 failed: .*InvalidVideo"):
                await nodes_mediakit.wait_for_mediakit_task(self.client, "t1", poll_seconds=0)

        # Transient query errors are retried; five in a row give up.
        flaky = FakeMediaKit(task_statuses=[(502, {"success": False}), "completed"])
        with mock.patch.object(nodes_mediakit, "_send", flaky):
            self.assertEqual(
                (await nodes_mediakit.wait_for_mediakit_task(self.client, "t1", poll_seconds=0))["status"], "completed"
            )
        down = FakeMediaKit(task_statuses=[(502, {"success": False})] * 5)
        with mock.patch.object(nodes_mediakit, "_send", down):
            with self.assertRaisesRegex(Exception, "HTTP 502"):
                await nodes_mediakit.wait_for_mediakit_task(self.client, "t1", poll_seconds=0)
        self.assertEqual(len(down.calls), 5)

    async def test_interrupted_status_queries_keep_the_accepted_task_recoverable(self):
        for status, attempts in ((502, nodes_mediakit.MEDIAKIT_MAX_POLL_ERRORS), (401, 1)):
            response = {"success": False, "error": {"message": "https://cdn.example/?signature=private"}}
            service = FakeMediaKit(task_statuses=[(status, response)] * attempts + ["completed"])
            with (
                self.subTest(status=status),
                mock.patch.object(nodes_mediakit, "_send", service),
                mock.patch.object(nodes_mediakit, "MEDIAKIT_POLL_SECONDS", 0),
            ):
                with self.assertRaises(nodes_mediakit.RetryableRequestError) as failure:
                    await nodes_mediakit.submit_and_wait(
                        self.client, "/tools/enhance-video", {}, None, "vcube_task_submitted"
                    )
                error = failure.exception
                task_id = service.submit[1]["task_id"]
                self.assertIn(task_id, str(error))
                self.assertNotIn("private", str(error))
                self.assertEqual((error.status, error.retryable), (status, status == 502))
                task = await nodes_mediakit.wait_for_mediakit_task(self.client, task_id)
                self.assertEqual(task["status"], "completed")
                self.assertEqual([method for method, *_ in service.calls], ["POST"] + ["GET"] * (attempts + 1))

    async def test_failed_task_and_bad_key_stop_polling(self):
        # A failed task reported with success: false is a task failure, not a retryable error.
        failed = FakeMediaKit(
            task_statuses=[
                (200, {"success": False, "status": "failed", "error": {"code": "InvalidVideo", "message": "bad"}})
            ]
        )
        with mock.patch.object(nodes_mediakit, "_send", failed):
            with self.assertRaisesRegex(Exception, "MediaKit task t1 failed: .*InvalidVideo"):
                await nodes_mediakit.wait_for_mediakit_task(self.client, "t1", poll_seconds=0)
        self.assertEqual(len(failed.calls), 1)
        revoked = FakeMediaKit(task_statuses=[(401, {"success": False, "error": {"code": "Unauthorized"}})] * 5)
        with mock.patch.object(nodes_mediakit, "_send", revoked):
            with self.assertRaisesRegex(Exception, "Check the MediaKit API key"):
                await nodes_mediakit.wait_for_mediakit_task(self.client, "t1", poll_seconds=0)
        self.assertEqual(len(revoked.calls), 1)
        throttled = FakeMediaKit(task_statuses=[(429, {"success": False}), "completed"])
        with mock.patch.object(nodes_mediakit, "_send", throttled):
            await nodes_mediakit.wait_for_mediakit_task(self.client, "t1", poll_seconds=0)
        self.assertEqual(len(throttled.calls), 2)

    async def test_submit_sends_a_fresh_client_token_and_retries_with_it(self):
        # Without a token MediaKit would return an earlier task for the same video,
        # tool_version and resolution (24 h), whatever else changed.
        fake = FakeMediaKit()
        with (
            mock.patch.object(nodes_mediakit, "_send", fake),
            mock.patch.object(nodes_mediakit, "MEDIAKIT_POLL_SECONDS", 0),
        ):
            await nodes_mediakit.submit_and_wait(
                self.client, "/tools/enhance-video", {"video_url": "u"}, None, "vcube_task_submitted"
            )
            await nodes_mediakit.submit_and_wait(
                self.client, "/tools/enhance-video", {"video_url": "u"}, None, "vcube_task_submitted"
            )
        tokens = [body["client_token"] for method, _path, body in fake.calls if method == "POST"]
        self.assertEqual(len(tokens), 2)
        self.assertNotEqual(tokens[0], tokens[1])
        self.assertTrue(all(len(t) <= 64 for t in tokens))

        # A transient failure is retried with the same token, so no second task is created.
        submits = [(502, {"success": False}), (200, {"success": True, "task_id": "t9"})]

        async def flaky_submit(client, method, path, body=None, timeout_seconds=None):
            if method == "POST":
                flaky_submit.bodies.append(body)
                return submits.pop(0)
            return 200, {"success": True, "task_id": "t9", "status": "completed", "result": {}}

        flaky_submit.bodies = []
        with (
            mock.patch.object(nodes_mediakit, "_send", flaky_submit),
            mock.patch.object(nodes_mediakit, "sleep_interruptible", mock.AsyncMock()),
        ):
            task = await nodes_mediakit.submit_and_wait(
                self.client, "/tools/enhance-video", {"video_url": "u"}, None, "vcube_task_submitted"
            )
        self.assertEqual(task["task_id"], "t9")
        self.assertEqual(len(flaky_submit.bodies), 2)
        self.assertEqual(flaky_submit.bodies[0]["client_token"], flaky_submit.bodies[1]["client_token"])

        # A bad request is not retried.
        rejected = FakeMediaKit(submit=(400, {"success": False, "error": {"code": "InvalidParameter"}}))
        with mock.patch.object(nodes_mediakit, "_send", rejected):
            with self.assertRaisesRegex(Exception, "InvalidParameter"):
                await nodes_mediakit.submit_and_wait(
                    self.client, "/tools/enhance-video", {}, None, "vcube_task_submitted"
                )
        self.assertEqual(len(rejected.calls), 1)

    async def test_timeout_message(self):
        async def slow(client, method, path, body=None, timeout_seconds=None):
            raise asyncio.TimeoutError()

        with mock.patch.object(nodes_mediakit, "_send", slow):
            with self.assertRaisesRegex(Exception, "did not answer within 600s.*billed"):
                await nodes_mediakit.mediakit_request(
                    self.client, "POST", "/tools-sync/enhance-image", {}, timeout_seconds=600
                )


@requires_comfyui
class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_smoothness_keeps_task_id_when_local_storage_is_unavailable(self):
        fake = FakeMediaKit(["completed"])
        node = nodes_mediakit.BytePlusVideoSmoothness
        with (
            mock.patch.object(nodes_mediakit, "_send", fake),
            mock.patch.object(nodes_mediakit, "_temp_path", side_effect=PermissionError("private path")),
            mock.patch.object(node, "hidden", SimpleNamespace(unique_id="8", prompt={})),
            self.assertRaises(nodes_shared.BytePlusException) as error,
        ):
            await node.execute(
                nodes_mediakit.MediaKitClient("test-key"),
                periodic_stutter=REPAIR,
                duplicate_frames="remove",
                video_url="https://cdn.example/source.mp4",
            )
        self.assertIn(fake.submit[1]["task_id"], str(error.exception))
        self.assertNotIn("private path", str(error.exception))
        self.assertNotIn("auth_key", str(error.exception))
        self.assertEqual([method for method, *_ in fake.calls], ["POST", "GET"])

    async def test_errors_hide_the_signed_query(self):
        import aiohttp

        utils_download = importlib.import_module(f"{PACKAGE_NAME}.nodes.utils_download")
        seen = {}

        async def fake_stream(session, url, path, timeout=None, retries=3):
            seen["timeout"] = timeout
            raise aiohttp.ClientResponseError(SimpleNamespace(real_url=url), (), status=403, message="Forbidden")

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(utils_download, "_download_to_file_stream_async", fake_stream),
            mock.patch.object(nodes_mediakit, "_temp_path", lambda prefix, ext="mp4": os.path.join(tmp, "f")),
        ):
            with self.assertRaises(Exception) as ctx:
                await nodes_mediakit._download("https://cdn.example/out.mp4?auth_key=secret", "vcube_enhanced")
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(ctx.exception.__suppress_context__)
        message = str(ctx.exception)
        self.assertIn("cdn.example (HTTP 403)", message)
        self.assertNotIn("/out.mp4", message)
        self.assertNotIn("secret", message)
        # Large results: no total time limit, only a stall limit.
        self.assertIsNone(seen["timeout"].total)
        self.assertEqual(seen["timeout"].sock_read, 120)

    async def test_stream_helper_takes_a_client_timeout(self):
        import aiohttp

        utils_download = importlib.import_module(f"{PACKAGE_NAME}.nodes.utils_download")
        used = []

        class Response:
            def __init__(self):
                self.status = 200
                self.content = SimpleNamespace(read=self.read)
                self.chunks = [b"abc", b""]

            async def read(self, size):
                return self.chunks.pop(0)

            def raise_for_status(self):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class Session:
            def get(self, url, timeout=None, allow_redirects=False):
                used.append(timeout)
                return Response()

        stall_only = aiohttp.ClientTimeout(total=None, sock_read=120)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out.bin")
            self.assertTrue(
                await utils_download._download_to_file_stream_async(
                    Session(), "https://cdn.example/video.mp4", path, timeout=stall_only
                )
            )
            self.assertTrue(
                await utils_download._download_to_file_stream_async(
                    Session(), "https://cdn.example/video.mp4", path, timeout=30
                )
            )
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"abc")
        self.assertIs(used[0], stall_only)
        self.assertEqual(used[1].total, 30)


class NodeFixture(unittest.IsolatedAsyncioTestCase):
    """Synthetic source (red, 320x180, 12 fps) and result (blue, 640x360, 24 fps) clips; fake downloads."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.source = os.path.join(self.tmp.name, "source.mp4")
        self.enhanced = os.path.join(self.tmp.name, "enhanced.mp4")
        make_video(self.source, 320, 180, 12, 1, 0)
        make_video(self.enhanced, 640, 360, 24, 1, 2)
        self.downloads = []
        self.copies = []
        test = self
        counter = iter(range(1000))

        async def fake_download(url, prefix, ext="mp4"):
            test.downloads.append((url, prefix))
            fixture = test.enhanced if prefix in ("vcube_enhanced", "smooth_repaired") else test.source
            copy = os.path.join(test.tmp.name, f"download_{prefix}_{next(counter)}.{ext}")
            shutil.copy(fixture, copy)
            test.copies.append((prefix, copy))
            return copy

        self._patches = [
            mock.patch.object(nodes_mediakit, "_download", fake_download),
            mock.patch.object(nodes_mediakit, "MEDIAKIT_POLL_SECONDS", 0),
            # Keep test files out of the ComfyUI install's temp folder.
            mock.patch.object(
                nodes_mediakit,
                "_temp_path",
                lambda prefix, ext="mp4": os.path.join(self.tmp.name, f"{prefix}_{next(counter)}.{ext}"),
            ),
        ]
        for patcher in self._patches:
            patcher.start()
        self.client = nodes_mediakit.MediaKitClient("test-key")

    def tearDown(self):
        for patcher in self._patches:
            patcher.stop()
        self.tmp.cleanup()


@requires_comfyui
class NodeTests(NodeFixture):
    def setUp(self):
        super().setUp()
        self.node = nodes_mediakit.BytePlusVideoEnhance
        self.node.hidden = SimpleNamespace(unique_id="7", prompt={})

    async def run_node(self, **kwargs):
        args = dict(tool_version=STANDARD, resolution={"resolution": "1080p"}, fps="source", bitrate_level="medium")
        args.update(kwargs)
        return await self.node.execute(self.client, **args)

    async def test_missing_result_and_download_errors_preserve_the_paid_task(self):
        for result in ({}, FakeMediaKit.VCUBE_RESULT):
            fake = FakeMediaKit(["completed"], result=result)
            with (
                self.subTest(has_url=bool(result)),
                mock.patch.object(nodes_mediakit, "_send", fake),
                mock.patch.object(nodes_mediakit, "_download", side_effect=nodes_shared.BytePlusException("HTTP 502")),
            ):
                with self.assertRaises(nodes_shared.BytePlusException) as failure:
                    await self.run_node(video_url="https://cdn.example/source.mp4")
                self.assertIn(fake.submit[1]["task_id"], str(failure.exception))
                self.assertNotIn("auth_key", str(failure.exception))
                self.assertEqual([method for method, *_ in fake.calls], ["POST", "GET"])

    async def test_video_url_with_comparison(self):
        fake = FakeMediaKit()
        with mock.patch.object(nodes_mediakit, "_send", fake):
            result = await self.run_node(video_url="https://cdn.example/source.mp4")
        method, path, body = fake.calls[0]
        self.assertEqual((method, path), ("POST", "/tools/enhance-video"))
        self.assertEqual(body["video_url"], "https://cdn.example/source.mp4")
        self.assertNotIn("fps", body)  # source rate unknown for a link: MediaKit keeps it
        enhanced, comparison, source_frame, enhanced_frame, response = result.args
        self.assertEqual(enhanced.get_dimensions(), (640, 360))
        self.assertEqual(comparison.get_dimensions(), (640, 360))
        self.assertEqual(tuple(source_frame.shape), (1, 360, 640, 3))
        self.assertEqual(tuple(enhanced_frame.shape), (1, 360, 640, 3))
        self.assertEqual(json.loads(response)["status"], "completed")
        self.assertEqual([p for _u, p in self.downloads], ["vcube_enhanced", "vcube_source"])
        # The downloaded source was only needed for the comparison.
        self.assertFalse(os.path.exists(dict(self.copies)["vcube_source"]))

    async def test_comparison_failure_keeps_the_result(self):
        def broken(*args):
            raise MemoryError("8K stills")

        with (
            mock.patch.object(nodes_mediakit, "_send", FakeMediaKit()),
            mock.patch.object(nodes_mediakit, "build_comparison", broken),
        ):
            result = await self.run_node(video_url="https://cdn.example/source.mp4")
        enhanced, comparison, source_frame, enhanced_frame, _response = result.args
        self.assertEqual(enhanced.get_dimensions(), (640, 360))  # the paid result is not lost
        for blocked in (comparison, source_frame, enhanced_frame):
            self.assertIsInstance(blocked, ExecutionBlocker)
        self.assertFalse(os.path.exists(dict(self.copies)["vcube_source"]))

    async def test_interrupted_comparison_deletes_the_enhanced_download(self):
        async def interrupted(*args):
            raise comfy.model_management.InterruptProcessingException()

        with (
            mock.patch.object(nodes_mediakit, "_send", FakeMediaKit()),
            mock.patch.object(nodes_mediakit, "make_comparison", interrupted),
        ):
            with self.assertRaises(comfy.model_management.InterruptProcessingException):
                await self.run_node(video_url="https://cdn.example/source.mp4")
        self.assertFalse(os.path.exists(dict(self.copies)["vcube_enhanced"]))

    async def test_connected_video_comparison_copy_is_removed(self):
        from comfy_api.input_impl import VideoFromFile

        async def fake_upload(cls, videos, **keys):
            return ["https://storage.example/upload.mp4"]

        with (
            mock.patch.object(nodes_video, "upload_videos_to_comfy_storage_cached", fake_upload),
            mock.patch.object(nodes_mediakit, "_send", FakeMediaKit()),
        ):
            result = await self.run_node(video=VideoFromFile(self.source))
        self.assertEqual(result.args[1].get_dimensions(), (640, 360))
        leftovers = [name for name in os.listdir(self.tmp.name) if name.startswith("vcube_source")]
        self.assertEqual(leftovers, [])

    async def test_bitrate_range(self):
        with mock.patch.object(nodes_mediakit, "_send", FakeMediaKit()) as fake:
            with self.assertRaisesRegex(Exception, "10-150000 kbps, got 5"):
                await self.run_node(video_url="https://cdn.example/source.mp4", bitrate=5)
        self.assertEqual(fake.calls, [])

    async def test_vcube_direct_calls_keep_optional_defaults_and_numeric_flags(self):
        for version, flag in ((None, 0), ({"scene": None, "enhance_style": ""}, 1)):
            fake = FakeMediaKit()
            with (
                self.subTest(tool_version=version, comparison=flag),
                mock.patch.object(nodes_mediakit, "_send", fake),
                mock.patch.object(nodes_mediakit, "make_comparison", return_value=None) as compare,
            ):
                await self.run_node(
                    video_url="https://cdn.example/source.mp4", tool_version=version, resolution=None, comparison=flag
                )
                body = fake.calls[0][2]
                self.assertEqual((body["tool_version"], body["resolution"]), ("standard", "1080p"))
                self.assertNotIn("scene", body)
                self.assertNotIn("enhance_style", body)
                self.assertEqual(compare.await_count, flag)

    async def test_malformed_linked_vcube_options_stop_before_upload_or_submission(self):
        private = "https://cdn.example/clip?signature=private"
        invalid = {
            "tool_version": ([], "professional", {"tool_version": "unsupported"}),
            "scene": ({"scene": private},),
            "enhance_style": ({"enhance_style": ["hd"]},),
            "resolution": (False, {"resolution": "unknown"}),
            "short_side": (127, 4321, 128.5, True, float("nan"), private),
            "fps": (14.99, 120.01, False, float("nan"), "inf", private),
            "bitrate_level": ("unknown", []),
            "bitrate": (-1, 9, 150001, 10.5, False, float("inf"), private),
            "comparison": ("false",),
            "compare_time": (float("nan"), 601),
        }
        video = SimpleNamespace(get_duration=lambda: 1, get_dimensions=lambda: (320, 180), get_frame_rate=lambda: 24)
        for field, values in invalid.items():
            for value in values:
                options = {field: value}
                if field == "short_side":
                    options = {"resolution": {"resolution": "custom", "short_side": value}}
                elif field in ("scene", "enhance_style"):
                    options = {"tool_version": value}
                fake = FakeMediaKit()
                with (
                    self.subTest(field=field, value=value),
                    mock.patch.object(
                        nodes_mediakit, "upload_source", return_value="https://storage.example/v.mp4"
                    ) as upload,
                    mock.patch.object(nodes_mediakit, "_send", fake),
                    mock.patch.object(nodes_mediakit, "make_comparison", return_value=None),
                ):
                    with self.assertRaisesRegex(nodes_shared.BytePlusException, field) as raised:
                        await self.run_node(video=video, **options)
                    self.assertNotIn("private", str(raised.exception))
                    upload.assert_not_awaited()
                    self.assertEqual(fake.calls, [])

    async def test_custom_128_terminal_error_never_submits_another_resolution(self):
        failed = {"success": False, "status": "failed", "error": {"code": "InternalError"}}
        fake = FakeMediaKit(task_statuses=[(200, failed)])
        with mock.patch.object(nodes_mediakit, "_send", fake):
            with self.assertRaisesRegex(nodes_shared.BytePlusException, "InternalError"):
                await self.run_node(
                    video_url="https://cdn.example/source.mp4", resolution={"resolution": "custom", "short_side": 128}
                )
        self.assertEqual([method for method, *_ in fake.calls], ["POST", "GET"])
        self.assertEqual(fake.calls[0][2]["resolution_limit"], 128)
        self.assertEqual(self.downloads, [])

    async def test_connected_video_is_uploaded(self):
        from comfy_api.input_impl import VideoFromFile

        uploads = []

        async def fake_upload(cls, videos, **keys):
            uploads.append(keys)
            return ["https://storage.example/upload.mp4"]

        fake = FakeMediaKit()
        with (
            mock.patch.object(nodes_video, "upload_videos_to_comfy_storage_cached", fake_upload),
            mock.patch.object(nodes_mediakit, "_send", fake),
        ):
            result = await self.run_node(
                video=VideoFromFile(self.source), comparison=False, resolution={"resolution": "source"}, bitrate=6000
            )
        body = fake.calls[0][2]
        self.assertEqual(body["video_url"], "https://storage.example/upload.mp4")
        self.assertEqual((body["resolution_limit"], body["bitrate"]), (180, 6000))
        self.assertNotIn("fps", body)  # 12 fps source: below 15, so core keeps the source rate
        self.assertEqual(uploads[0]["failed_key"], "err_comfy_video_upload_failed_mediakit")
        # Comparison off: nodes using those outputs are skipped silently, not fed None.
        for blocked in result.args[1:4]:
            self.assertIsInstance(blocked, ExecutionBlocker)
            self.assertIsNone(blocked.message)

    async def test_source_validation(self):
        from comfy_api.input_impl import VideoFromFile

        with mock.patch.object(nodes_mediakit, "_send", FakeMediaKit()) as fake:
            with self.assertRaisesRegex(Exception, "not both"):
                await self.run_node(video=VideoFromFile(self.source), video_url="https://cdn.example/a.mp4")
            with self.assertRaisesRegex(Exception, "Connect a video"):
                await self.run_node()
            with self.assertRaisesRegex(Exception, "public http"):
                await self.run_node(video_url="ftp://cdn.example/a.mp4")
        self.assertEqual(fake.calls, [])

    def test_comparison_frames_and_sweep(self):
        path, source_frame, enhanced_frame = nodes_mediakit.build_comparison(self.source, self.enhanced, 0.5)
        import av

        with av.open(path) as container:
            stream = container.streams.video[0]
            frames = [f.to_ndarray(format="rgb24") for f in container.decode(stream)]
        self.assertEqual(len(frames), 24)  # the enhanced clip's timing
        # Left of the divider is the source (red), right is the enhanced clip (blue).
        first = frames[0]
        self.assertGreater(first[180, 10, 0], first[180, 10, 2])
        self.assertGreater(first[180, 630, 2], first[180, 630, 0])
        self.assertEqual(tuple(source_frame.shape), tuple(enhanced_frame.shape))
        self.assertAlmostEqual(nodes_mediakit.sweep_position(0.0), 0.1)
        self.assertAlmostEqual(nodes_mediakit.sweep_position(2.0), 0.9)
        self.assertEqual(nodes_mediakit.comparison_size(3840, 2160), (1920, 1080))
        self.assertEqual(nodes_mediakit.comparison_size(640, 360), (640, 360))

    def test_preview_pair_selects_the_next_frame_even_when_the_video_skips_it(self):
        import av
        import numpy

        # Fast source and slow output. Some source frames never appear in the
        # video, and the desired still can even be beyond the output duration.
        make_video(self.source, 160, 128, 30, 2, 0)
        make_video(self.enhanced, 320, 256, 12, 1, 2)
        with av.open(self.source) as source, av.open(self.enhanced) as result:
            streams = [list(clip.decode(video=0)) for clip in (source, result)]
        for target in (None, -1.0, 0, 0.01, 1 / 12, 0.51, 1.25, 4):
            with self.subTest(target=target):
                _, *stills = nodes_mediakit.build_comparison(self.source, self.enhanced, target)
                time = 0.5 if target is None or target < 0 else target
                for frames, still in zip(streams, stills, strict=True):
                    chosen = next((frame for frame in frames if frame.time >= time), frames[-1])
                    rgb = chosen.reformat(width=320, height=256, format="rgb24").to_ndarray()
                    numpy.testing.assert_array_equal(still.numpy(), rgb[None].astype(numpy.float32) / 255)

    def test_independent_container_timestamps_do_not_shift_comparisons_or_stills(self):
        import av
        import numpy

        draw_labels = nodes_mediakit._draw_labels

        def render(left, right):
            make_video(self.source, 160, 128, 24, 1, 0, offset=left)
            make_video(self.enhanced, 160, 128, 24, 1, 2, offset=right)
            composed = []

            def record_frame(frame):
                rgb = draw_labels(frame)
                composed.append(rgb.copy())
                return rgb

            # Identical RGB frames can produce slightly different lossy YUV on
            # different x264 paths. Keep CRF 18 and fix the CPU path for this test.
            encoder_options = {"threads": "1", "x264-params": "asm=0:cpu-independent=1"}
            with (
                mock.patch.dict(nodes_mediakit.COMPARISON_ENCODER_OPTIONS, encoder_options),
                mock.patch.object(nodes_mediakit, "_draw_labels", record_frame),
            ):
                path, before, after = nodes_mediakit.build_comparison(self.source, self.enhanced, 0.5)
            with av.open(path) as clip:
                frames = list(clip.decode(video=0))
            self.assertEqual((len(composed), len(frames)), (24, 24))
            self.assertEqual([f.pts * f.time_base * 24 for f in frames], list(range(24)))
            return {
                "composed RGB": numpy.stack(composed),
                "decoded YUV": numpy.stack([f.to_ndarray(format="yuv420p") for f in frames]),
                "decoded RGB": numpy.stack([f.to_ndarray(format="rgb24") for f in frames]),
                "source still": before.numpy(),
                "result still": after.numpy(),
            }

        baseline = render(0, 0)
        for left, right in ((1, 2), (12, 0), (0, 12), (12, 12), (24, 12)):
            with self.subTest(source=left, result=right):
                rendered = render(left, right)
                for stage, expected in baseline.items():
                    numpy.testing.assert_array_equal(rendered[stage], expected, err_msg=stage)

    def test_audio_can_start_before_the_video_without_losing_the_last_frames(self):
        import av
        import numpy

        make_video(self.source, 160, 128, 24, 1, 0)
        make_video(self.enhanced, 160, 128, 24, 1, 2, offset=12, audio=True)
        path, _, still = nodes_mediakit.build_comparison(self.source, self.enhanced, 0.5)
        with av.open(self.enhanced) as clip:
            first = next(clip.decode(video=0))
            self.assertEqual(first.time, 0.5)
            self.assertEqual(clip.streams.audio[0].start_time, 0)
            numpy.testing.assert_array_equal(
                still.numpy(), first.to_ndarray(format="rgb24")[None].astype(numpy.float32) / 255
            )
        with av.open(path) as clip:
            self.assertEqual(sum(1 for _ in clip.decode(video=0)), 36)

    async def test_comparison_source_copy_failure_removes_only_the_partial_file(self):
        for error in (OSError, comfy.model_management.InterruptProcessingException):

            def fail(path, error=error):
                with open(path, "wb") as partial:
                    partial.write(b"partial")
                raise error()

            with self.subTest(error=error), self.assertRaises(error):
                await nodes_mediakit.source_file(SimpleNamespace(save_to=fail), "", "comparison")
            self.assertEqual(set(os.listdir(self.tmp.name)), {"source.mp4", "enhanced.mp4"})

    def test_frame_without_timestamp_has_a_clear_comparison_error(self):
        for timestamp in (None, float("inf"), float("-inf"), float("nan")):
            frame = SimpleNamespace(time=timestamp)
            container = SimpleNamespace(seek=lambda offset: None, decode=mock.Mock(return_value=iter([frame])))
            with (
                self.subTest(timestamp=timestamp),
                self.assertRaisesRegex(nodes_mediakit.BytePlusException, "without a valid timestamp"),
            ):
                next(nodes_mediakit._comparison_frames(container, object()))

    def test_comparison_frame_budget_stops_unbounded_decoders(self):
        for count in (239, 240, 241):
            frames = [SimpleNamespace(time=i / 240) for i in range(count)]
            container = SimpleNamespace(seek=lambda offset: None, decode=mock.Mock(return_value=iter(frames)))
            with self.subTest(count=count), mock.patch.object(nodes_mediakit, "COMPARISON_MAX_DURATION_SECONDS", 1):
                decoded = nodes_mediakit._comparison_frames(container, object())
                self.assertEqual([next(decoded) for _ in range(min(count, 240))], frames[:240])
                with self.assertRaises(StopIteration if count <= 240 else nodes_mediakit.BytePlusException):
                    next(decoded)


@requires_comfyui
class SmoothnessRequestTests(unittest.TestCase):
    URL = "https://cdn.example/source.mp4"

    def test_schema(self):
        info = nodes_mediakit.BytePlusVideoSmoothness.GET_NODE_INFO_V1()
        self.assertEqual(info["display_name"], "BytePlus Video Smoothness Enhance")
        schema = nodes_mediakit.BytePlusVideoSmoothness.define_schema()
        self.assertEqual(
            [i.id for i in schema.inputs],
            ["video", "periodic_stutter", "duplicate_frames", "video_url", "comparison"],
        )
        optional = info["input"]["optional"]
        for name in ("video_url", "comparison"):
            self.assertTrue(optional[name][1]["advanced"], name)
        self.assertIn("video", optional)
        options = info["input"]["required"]["periodic_stutter"][1]["options"]
        self.assertEqual([o["key"] for o in options], ["repair", "detect only"])
        self.assertEqual(info["input"]["required"]["duplicate_frames"][1]["options"], ["remove", "detect only"])
        self.assertEqual(
            info["output_name"], ["VIDEO", "comparison", "inserted_frame_count", "duplicate_frame_count", "response"]
        )
        self.assertFalse(info["output_node"])  # runs only when something uses its outputs, like vCube

    def test_default_request_repairs_both(self):
        body = nodes_mediakit.build_smoothness_request(self.URL, REPAIR, "remove")
        self.assertEqual(
            body,
            {
                "video_url": self.URL,
                "periodic_stutter_detect": {"periodic_stutter_repair": True, "align_source_fps": False},
                "duplicate_frame_detect": {"duplicate_frame_repair": True},
            },
        )
        self.assertTrue(nodes_mediakit.smoothness_repairs(body))

    def test_detect_only_and_options(self):
        body = nodes_mediakit.build_smoothness_request(self.URL, DETECT, "detect only")
        self.assertEqual(body["periodic_stutter_detect"], {"periodic_stutter_repair": False})
        self.assertEqual(body["duplicate_frame_detect"], {"duplicate_frame_repair": False})
        self.assertFalse(nodes_mediakit.smoothness_repairs(body))
        body = nodes_mediakit.build_smoothness_request(
            self.URL, {**REPAIR, "align_source_fps": True, "insert_frame_indices": "120, 80"}, "detect only"
        )
        self.assertEqual(
            body["periodic_stutter_detect"],
            {"periodic_stutter_repair": True, "align_source_fps": True, "insert_frame_indices": [80, 120]},
        )
        self.assertTrue(nodes_mediakit.smoothness_repairs(body))

    def test_repair_controls_are_independent_and_inactive_settings_are_ignored(self):
        stale = {**DETECT, "align_source_fps": "false", "insert_frame_indices": "bad"}
        for settings, repair in (({}, True), (REPAIR, True), (stale, False)):
            for duplicate in ("remove", "detect only"):
                with self.subTest(settings=settings, duplicate=duplicate):
                    body = nodes_mediakit.build_smoothness_request(self.URL, settings, duplicate)
                    flags = {"periodic_stutter_repair": repair}
                    if repair:
                        flags["align_source_fps"] = False
                    self.assertEqual(body["periodic_stutter_detect"], flags)
                    self.assertEqual(body["duplicate_frame_detect"]["duplicate_frame_repair"], duplicate == "remove")
                    self.assertEqual(nodes_mediakit.smoothness_repairs(body), repair or duplicate == "remove")

    def test_frame_indices(self):
        self.assertEqual(nodes_mediakit.parse_frame_indices(" 3 1,2 "), [1, 2, 3])
        self.assertEqual(nodes_mediakit.parse_frame_indices(""), [])
        for bad in ("80, 80", "-1", "1.5", "a"):
            with self.subTest(value=bad), self.assertRaisesRegex(Exception, "insert_frame_indices"):
                nodes_mediakit.parse_frame_indices(bad)

    def test_source_limits(self):
        def video(seconds, size):
            return SimpleNamespace(get_duration=lambda: seconds, get_dimensions=lambda: size)

        nodes_mediakit.validate_smoothness_source(video(35.0, (3840, 2160)), repair=True)
        nodes_mediakit.validate_smoothness_source(video(600.0, (1280, 720)), repair=False)  # detection: no limit
        with self.assertRaisesRegex(Exception, "up to 35s"):
            nodes_mediakit.validate_smoothness_source(video(35.5, (1280, 720)), repair=True)
        with self.assertRaisesRegex(Exception, "at most 4096x2160"):
            nodes_mediakit.validate_smoothness_source(video(5.0, (4320, 2160)), repair=True)


@requires_comfyui
class SmoothnessNodeTests(NodeFixture):
    REPAIRED = {
        "video_url": "https://cdn.example/repaired.mp4?auth_key=x",
        "duration": 1.0,
        "inserted_frames_detail": {"inserted_frame_count": 3},
        "duplicate_frames_detail": {"duplicate_frame_count": 2},
    }

    def setUp(self):
        super().setUp()
        self.node = nodes_mediakit.BytePlusVideoSmoothness
        self.node.hidden = SimpleNamespace(unique_id="8", prompt={})

    async def run_node(self, **kwargs):
        args = dict(periodic_stutter=REPAIR, duplicate_frames="remove")
        args.update(kwargs)
        return await self.node.execute(self.client, **args)

    async def test_video_url_with_comparison(self):
        fake = FakeMediaKit(result=self.REPAIRED)
        with mock.patch.object(nodes_mediakit, "_send", fake):
            result = await self.run_node(video_url="https://cdn.example/source.mp4")
        method, path, body = fake.calls[0]
        self.assertEqual((method, path), ("POST", "/tools/enhance-video-smoothness"))
        self.assertEqual(body["video_url"], "https://cdn.example/source.mp4")
        repaired, comparison, inserted, duplicates, response = result.args
        self.assertEqual((inserted, duplicates), (3, 2))
        self.assertEqual(repaired.get_dimensions(), (640, 360))
        self.assertEqual(comparison.get_dimensions(), (1280, 360))  # two halves
        self.assertEqual(json.loads(response)["result"]["duplicate_frames_detail"], {"duplicate_frame_count": 2})
        self.assertEqual([p for _u, p in self.downloads], ["smooth_repaired", "smooth_source"])

    async def test_comparison_failure_keeps_the_result(self):
        def broken(*args):
            raise RuntimeError("decoder error")

        with (
            mock.patch.object(nodes_mediakit, "_send", FakeMediaKit(result=self.REPAIRED)),
            mock.patch.object(nodes_mediakit, "build_side_by_side", broken),
        ):
            result = await self.run_node(video_url="https://cdn.example/source.mp4")
        self.assertEqual(result.args[0].get_dimensions(), (640, 360))
        self.assertIsInstance(result.args[1], ExecutionBlocker)
        self.assertEqual(result.args[2:4], (3, 2))

    async def test_no_repair_passes_the_source_through(self):
        from comfy_api.input_impl import VideoFromFile

        detected = {
            "duration": 1.0,
            "inserted_frames_detail": {"inserted_frame_count": 4},
            "duplicate_frames_detail": {"duplicate_frame_count": 0},
        }
        with mock.patch.object(nodes_mediakit, "_send", FakeMediaKit(result=detected)):
            result = await self.run_node(
                video_url="https://cdn.example/source.mp4", periodic_stutter=DETECT, duplicate_frames="detect only"
            )
        output, comparison, inserted, duplicates, _response = result.args
        self.assertEqual(output.get_dimensions(), (320, 180))  # the downloaded source
        self.assertIsInstance(comparison, ExecutionBlocker)
        self.assertEqual((inserted, duplicates), (4, 0))
        self.assertEqual([p for _u, p in self.downloads], ["smooth_source"])

        # A connected video is returned as is: nothing to download.
        self.downloads.clear()
        source = VideoFromFile(self.source)

        async def fake_upload(cls, videos, **keys):
            return ["https://storage.example/upload.mp4"]

        with (
            mock.patch.object(nodes_video, "upload_videos_to_comfy_storage_cached", fake_upload),
            mock.patch.object(nodes_mediakit, "_send", FakeMediaKit(result={})),
        ):
            result = await self.run_node(video=source)
        self.assertIs(result.args[0], source)
        self.assertEqual(result.args[2:4], (0, 0))
        self.assertEqual(self.downloads, [])

    async def test_failed_pass_through_download_keeps_the_detection_results(self):
        async def unreachable(url, prefix, ext="mp4"):
            raise nodes_mediakit.BytePlusException("[BytePlus] link expired")

        detected = {"duration": 1.0, "inserted_frames_detail": {"inserted_frame_count": 4}}
        with (
            mock.patch.object(nodes_mediakit, "_send", FakeMediaKit(result=detected)),
            mock.patch.object(nodes_mediakit, "_download", unreachable),
        ):
            result = await self.run_node(video_url="https://cdn.example/source.mp4", periodic_stutter=DETECT)
        output, comparison, inserted, duplicates, response = result.args
        self.assertIsInstance(output, ExecutionBlocker)
        self.assertIn("link expired", output.message)
        self.assertIsInstance(comparison, ExecutionBlocker)
        self.assertEqual((inserted, duplicates), (4, 0))
        self.assertEqual(json.loads(response)["status"], "completed")

    async def test_interrupted_comparison_deletes_the_repaired_download(self):
        async def interrupted(*args):
            raise comfy.model_management.InterruptProcessingException()

        with (
            mock.patch.object(nodes_mediakit, "_send", FakeMediaKit(result=self.REPAIRED)),
            mock.patch.object(nodes_mediakit, "make_comparison", interrupted),
        ):
            with self.assertRaises(comfy.model_management.InterruptProcessingException):
                await self.run_node(video_url="https://cdn.example/source.mp4")
        self.assertFalse(os.path.exists(dict(self.copies)["smooth_repaired"]))

    async def test_failed_render_deletes_the_partial_comparison(self):
        compose = nodes_mediakit.compose_side_by_side_frame
        frames = []

        def fails_on_second_frame(before, after):
            frames.append(1)
            if len(frames) > 1:
                raise RuntimeError("encoder died")
            return compose(before, after)

        with (
            mock.patch.object(nodes_mediakit, "_send", FakeMediaKit(result=self.REPAIRED)),
            mock.patch.object(nodes_mediakit, "compose_side_by_side_frame", fails_on_second_frame),
        ):
            result = await self.run_node(video_url="https://cdn.example/source.mp4")
        self.assertIsInstance(result.args[1], ExecutionBlocker)
        self.assertGreater(len(frames), 1)
        leftovers = [name for name in os.listdir(self.tmp.name) if name.startswith("smooth_comparison")]
        self.assertEqual(leftovers, [])

    async def test_connected_video_is_uploaded(self):
        from comfy_api.input_impl import VideoFromFile

        uploads = []

        async def fake_upload(cls, videos, **keys):
            uploads.append(keys)
            return ["https://storage.example/upload.mp4"]

        fake = FakeMediaKit(result=self.REPAIRED)
        with (
            mock.patch.object(nodes_video, "upload_videos_to_comfy_storage_cached", fake_upload),
            mock.patch.object(nodes_mediakit, "_send", fake),
        ):
            result = await self.run_node(video=VideoFromFile(self.source), comparison=False)
        self.assertEqual(fake.calls[0][2]["video_url"], "https://storage.example/upload.mp4")
        self.assertEqual(uploads[0]["failed_key"], "err_comfy_video_upload_failed_mediakit")
        self.assertIsInstance(result.args[1], ExecutionBlocker)
        self.assertEqual([p for _u, p in self.downloads], ["smooth_repaired"])

    async def test_source_validation(self):
        from comfy_api.input_impl import VideoFromFile

        long_video = SimpleNamespace(get_duration=lambda: 40.0, get_dimensions=lambda: (1280, 720))
        with mock.patch.object(nodes_mediakit, "_send", FakeMediaKit()) as fake:
            with self.assertRaisesRegex(Exception, "not both"):
                await self.run_node(video=VideoFromFile(self.source), video_url="https://cdn.example/a.mp4")
            with self.assertRaisesRegex(Exception, "Connect a video"):
                await self.run_node()
            with self.assertRaisesRegex(Exception, "up to 35s"):
                await self.run_node(video=long_video)
            with self.assertRaisesRegex(Exception, "insert_frame_indices"):
                await self.run_node(
                    video_url="https://cdn.example/a.mp4", periodic_stutter={**REPAIR, "insert_frame_indices": "5, 5"}
                )
        self.assertEqual(fake.calls, [])

    async def test_invalid_controls_cannot_turn_detection_into_a_paid_repair(self):
        video = SimpleNamespace(get_duration=lambda: 2.0, get_dimensions=lambda: (1280, 720))
        with (
            mock.patch.object(nodes_mediakit, "upload_source", side_effect=AssertionError("uploaded")) as upload,
            mock.patch.object(nodes_mediakit, "submit_and_wait", side_effect=AssertionError("submitted")) as submit,
        ):
            for bad in ("detect_only", False, [], 2):
                for settings, duplicates in (
                    (bad, "detect only"),
                    ({"periodic_stutter": bad}, "detect only"),
                    (DETECT, bad),
                ):
                    with (
                        self.subTest(settings=settings, duplicates=duplicates),
                        self.assertRaises(nodes_shared.BytePlusException),
                    ):
                        await self.run_node(video=video, periodic_stutter=settings, duplicate_frames=duplicates)
            for bad in ("false", 2, []):
                with self.subTest(align_source_fps=bad), self.assertRaises(nodes_shared.BytePlusException):
                    await self.run_node(video=video, periodic_stutter={**REPAIR, "align_source_fps": bad})
            upload.assert_not_called()
            submit.assert_not_called()

    def test_side_by_side(self):
        path = nodes_mediakit.build_side_by_side(self.source, self.enhanced)
        import av

        with av.open(path) as container:
            frames = []
            for index, frame in enumerate(container.decode(container.streams.video[0])):
                self.assertAlmostEqual(frame.time, index / 24)
                frames.append(frame.to_ndarray(format="rgb24"))
        self.assertEqual(len(frames), 24)  # the repaired clip's timing (source is 12 fps)
        first = frames[0]
        self.assertEqual(first.shape, (360, 1280, 3))
        self.assertGreater(first[300, 100, 0], first[300, 100, 2])  # left: source (red)
        self.assertGreater(first[300, 1100, 2], first[300, 1100, 0])  # right: repaired (blue)
        self.assertEqual(nodes_mediakit.side_by_side_size(3840, 2160), (1920, 1080))
        self.assertEqual(nodes_mediakit.side_by_side_size(1080, 1920), (1080, 1920))
        self.assertEqual(nodes_mediakit.side_by_side_size(2560, 1080), (1920, 810))


def write_image(path, width, height, channel):
    import numpy
    from PIL import Image

    array = numpy.zeros((height, width, 3), numpy.uint8)
    array[..., channel] = 200
    Image.fromarray(array).save(path)


def solid(width, height, channel, batch=1):
    import torch

    image = torch.zeros((batch, height, width, 3))
    image[..., channel] = 0.8
    return image


@requires_comfyui
class ImageEnhanceRequestTests(unittest.TestCase):
    URL = "https://cdn.example/source.jpg"
    TWO_X = {"output_size": "multiple", "multiple": 2.0}

    def build(self, tool=None, size=None):
        return nodes_mediakit.build_image_enhance_request(
            self.URL, tool or {"tool_version": "standard"}, size or self.TWO_X
        )

    def plan(self, version, size=None, output=None, **tool):
        body = self.build({"tool_version": version, **tool}, output)
        return nodes_mediakit.plan_image_enhance(body, size)

    def test_schema(self):
        info = nodes_mediakit.BytePlusImageEnhance.GET_NODE_INFO_V1()
        self.assertEqual(info["display_name"], "BytePlus Image Quality Enhance")
        schema = nodes_mediakit.BytePlusImageEnhance.define_schema()
        self.assertEqual([i.id for i in schema.inputs], ["image", "tool_version", "output_size", "image_url"])
        self.assertTrue(info["input"]["optional"]["image_url"][1]["advanced"])
        versions = info["input"]["required"]["tool_version"][1]["options"]
        self.assertEqual([o["key"] for o in versions], ["standard", "professional", "max"])
        sizes = info["input"]["required"]["output_size"][1]["options"]
        self.assertEqual([o["key"] for o in sizes], ["multiple", "target size"])
        self.assertEqual(info["output_name"], ["IMAGE", "original", "response"])

    def test_requests(self):
        self.assertEqual(self.build(), {"image_url": self.URL, "tool_version": "standard", "multiple": 2.0})
        # Options of other versions left in the DynamicCombo value are not sent.
        stale = self.build({"tool_version": "standard", "generative_enhance_mode": "fidelity_first"})
        self.assertNotIn("generative_enhance_mode", stale)
        pro = self.build(
            {"tool_version": "professional", "generative_enhance_mode": "fidelity_first", "enable_correct_color": False}
        )
        self.assertEqual(pro["generative_enhance_mode"], "fidelity_first")
        self.assertNotIn("enable_correct_color", pro)
        best = self.build(
            {"tool_version": "max", "generative_enhance_mode": "generative_first", "enable_correct_color": False},
            {"output_size": "multiple", "multiple": 2.5},
        )
        self.assertEqual((best["enable_correct_color"], best["multiple"]), (False, 2.5))
        width_only = self.build(size={"output_size": "target size", "target_width": 1920, "target_height": 0})
        self.assertEqual(width_only, {"image_url": self.URL, "tool_version": "standard", "target_width": 1920})
        both = self.build(size={"output_size": "target size", "target_width": 1200, "target_height": 900})
        self.assertEqual((both["target_width"], both["target_height"]), (1200, 900))
        self.assertNotIn("multiple", both)

    def test_image_request_defaults_and_enabled_controls_only(self):
        self.assertEqual(nodes_mediakit.build_image_enhance_request(self.URL, {}, {}), self.build())
        for version in ("standard", "professional", "max"):
            for mode in ("generative_first", "fidelity_first"):
                with self.subTest(version=version, mode=mode):
                    tool = {"tool_version": version, "generative_enhance_mode": mode}
                    size = {"output_size": "target size", "target_width": "1024", "target_height": 0, "multiple": -1}
                    expected = {"image_url": self.URL, "tool_version": version, "target_width": 1024}
                    if version != "standard":
                        expected["generative_enhance_mode"] = mode
                    if version == "max":
                        expected["enable_correct_color"] = True
                    self.assertEqual(self.build(tool, size), expected)
        self.assertEqual(self.build(size={"multiple": "2.456", "target_width": -1})["multiple"], 2.46)

    def test_version_limits(self):
        self.assertEqual(self.plan("standard", (1000, 800)), (2000, 1600))
        with self.assertRaisesRegex(Exception, "16-1440 px on the short side"):
            self.plan("standard", (1500, 1500))
        with self.assertRaisesRegex(Exception, "would be 4320x6480"):
            self.plan("standard", (1440, 2160), {"output_size": "multiple", "multiple": 3.0})
        with self.assertRaisesRegex(Exception, "between 1 and 8 for the standard"):
            self.plan("standard", (100, 100), {"output_size": "multiple", "multiple": 9.0})
        with self.assertRaisesRegex(Exception, "at least 256 px"):
            self.plan("professional", (200, 400))
        with self.assertRaisesRegex(Exception, "at most 2048 px"):
            self.plan("professional", (300, 2100))
        self.assertEqual(
            self.plan("professional", (256, 341), {"output_size": "multiple", "multiple": 30.0}), (7680, 10230)
        )
        with self.assertRaisesRegex(Exception, "ratio up to 32:1"):
            self.plan("max", (66, 2178))
        with self.assertRaisesRegex(Exception, "long side of at most 10240"):
            self.plan("max", (1000, 1000), {"output_size": "multiple", "multiple": 11.0})

    def test_target_size_limits(self):
        target = lambda w=0, h=0: {"output_size": "target size", "target_width": w, "target_height": h}
        # Both sides: the largest size inside the box at the source aspect ratio.
        self.assertEqual(self.plan("professional", (400, 400), target(1200, 900)), (900, 900))
        self.assertEqual(self.plan("standard", (500, 250), target(h=1000)), (2000, 1000))
        with self.assertRaisesRegex(Exception, "target_width must be between 500 and 6144"):
            self.plan("standard", (500, 500), target(400))
        with self.assertRaisesRegex(Exception, "between 1 and 8"):
            self.plan("standard", (500, 500), target(4500))  # 9x
        with self.assertRaisesRegex(Exception, "Set target_width, target_height or both"):
            self.plan("max", (500, 500), target())
        # image_url: the source size is unknown, so only the ranges are checked.
        self.assertIsNone(self.plan("professional", None, target(1920)))
        with self.assertRaisesRegex(Exception, "between 64 and 10240"):
            self.plan("max", None, target(50))

    def test_upload_encoding(self):
        import torch

        torch.manual_seed(0)
        image = torch.rand(48, 64, 3)  # noise: the PNG is bigger than a JPEG
        data, name, mime = nodes_mediakit.encode_image_for_upload(image)
        self.assertEqual((name, mime), ("image.png", "image/png"))
        self.assertTrue(data.startswith(b"\x89PNG"))
        data, name, mime = nodes_mediakit.encode_image_for_upload(image, max_bytes=len(data) - 1)
        self.assertEqual((name, mime), ("image.jpg", "image/jpeg"))
        with self.assertRaisesRegex(Exception, "larger than 10 MB"):
            nodes_mediakit.encode_image_for_upload(image, max_bytes=10)


@requires_comfyui
class ImageEnhanceNodeTests(unittest.IsolatedAsyncioTestCase):
    RESULT = {
        "image_url": "https://cdn.example/out.png?auth_key=x",
        "image_size": 100,
        "image_format": "png",
        "image_width": 80,
        "image_height": 60,
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.enhanced = os.path.join(self.tmp.name, "enhanced.png")
        self.source = os.path.join(self.tmp.name, "source.png")
        write_image(self.enhanced, 80, 60, 2)
        write_image(self.source, 40, 30, 0)
        self.downloads, self.uploads = [], []
        test = self

        async def fake_download(url, prefix, ext="mp4"):
            test.downloads.append((prefix, ext))
            copy = os.path.join(test.tmp.name, f"download_{len(test.downloads)}.{ext}")
            shutil.copy(test.enhanced if prefix == "image_enhanced" else test.source, copy)
            return copy

        async def fake_upload(cls, data, filename, mime_type, wait_label=None):
            test.uploads.append((len(data.getvalue()), filename, mime_type))
            return f"https://storage.example/{len(test.uploads)}.png"

        self._patches = [
            mock.patch.object(nodes_mediakit, "_download", fake_download),
            mock.patch("comfy_api_nodes.util.upload_file_to_comfyapi", fake_upload, create=True),
            mock.patch.dict(nodes_shared.COMFY_UPLOAD_CACHE, clear=True),
        ]
        for patcher in self._patches:
            patcher.start()
        self.node = nodes_mediakit.BytePlusImageEnhance
        self.node.hidden = SimpleNamespace(unique_id="9", prompt={}, api_key_comfy_org="mock-storage-key")
        self.client = nodes_mediakit.MediaKitClient("test-key")
        self.fake = FakeMediaKit(
            submit=(
                200,
                {
                    "success": True,
                    "task_id": "amk-tool-enhance-image-1",
                    "task_type": "enhance-image",
                    "request_id": "r1",
                    "result": self.RESULT,
                    "expires_at": 1,
                },
            )
        )

    def tearDown(self):
        for patcher in self._patches:
            patcher.stop()
        self.tmp.cleanup()

    async def run_node(self, **kwargs):
        args = dict(tool_version={"tool_version": "standard"}, output_size={"output_size": "multiple", "multiple": 2.0})
        args.update(kwargs)
        with mock.patch.object(nodes_mediakit, "_send", self.fake):
            return await self.node.execute(self.client, **args)

    async def test_connected_batch(self):
        import torch

        batch = torch.cat([solid(96, 72, 0), solid(96, 72, 1)])  # max: short side at least 64 px
        tool = {"tool_version": "max", "generative_enhance_mode": "fidelity_first", "enable_correct_color": True}
        result = await self.run_node(image=batch, tool_version=tool)
        enhanced, original, response = result.args
        self.assertEqual(tuple(enhanced.shape), (2, 60, 80, 3))
        self.assertEqual(tuple(original.shape), (2, 60, 80, 3))  # resized for Compare Images
        self.assertGreater(float(original[0, 30, 40, 0]), 0.7)  # first input: red
        self.assertGreater(float(original[1, 30, 40, 1]), 0.7)  # second input: green
        self.assertEqual(len(json.loads(response)), 2)
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual({c[1] for c in self.fake.calls}, {"/tools-sync/enhance-image"})
        bodies = sorted(c[2]["image_url"] for c in self.fake.calls)
        self.assertEqual(bodies, ["https://storage.example/1.png", "https://storage.example/2.png"])
        self.assertEqual(self.fake.calls[0][2]["generative_enhance_mode"], "fidelity_first")
        self.assertEqual(set(self.fake.timeouts), {nodes_mediakit.MEDIAKIT_SYNC_TIMEOUT_SECONDS})
        self.assertEqual([d for d in self.downloads if d[0] != "image_enhanced"], [])
        # The same images again reuse the uploads.
        await self.run_node(image=batch, tool_version=tool)
        self.assertEqual(len(self.uploads), 2)

    async def test_image_url(self):
        result = await self.run_node(image_url="https://cdn.example/in.jpg")
        enhanced, original, response = result.args
        self.assertEqual(self.fake.calls[0][2]["image_url"], "https://cdn.example/in.jpg")
        self.assertEqual(tuple(original.shape), tuple(enhanced.shape))
        self.assertEqual(json.loads(response)["task_id"], "amk-tool-enhance-image-1")
        self.assertEqual([d[0] for d in self.downloads], ["image_enhanced", "image_source"])
        self.assertEqual(self.uploads, [])
        # Downloaded images are deleted once loaded.
        self.assertEqual([n for n in os.listdir(self.tmp.name) if n.startswith("download_")], [])

    async def test_bad_optional_image_id_does_not_hide_paid_result_or_reach_metadata(self):
        for value in ("private/segment", self.client.api_key):
            self.fake.submit[1]["task_id"] = value
            with self.subTest(value=value):
                with self.assertLogs(nodes_shared.logger, level="INFO") as logs:
                    enhanced, _, response = (await self.run_node(image_url="https://cdn.example/in.jpg")).args
                self.assertEqual(tuple(enhanced.shape), (1, 60, 80, 3))
                self.assertNotIn("task_id", json.loads(response))
                self.assertNotIn(value, str(logs.output))

    async def test_remote_format_cannot_select_the_video_limit_or_control_a_file_path(self):
        for reported in ("mp4", "nested/path", "PNG", "image/jpeg"):
            with self.subTest(reported=reported):
                self.fake.submit[1]["result"] = {**self.RESULT, "image_format": reported}
                result = await self.run_node(image_url="https://cdn.example/in.jpg")
                self.assertEqual(tuple(result.args[0].shape), (1, 60, 80, 3))
                _, ext = self.downloads[-2]
                self.assertNotEqual(ext, "mp4")
                self.assertTrue(ext.isalnum())

    async def test_invalid_image_controls_stop_before_upload_or_billing(self):
        image = solid(256, 256, 0)
        for bad in ("unknown", False, [], 2):
            for fields in (
                {"tool_version": bad},
                {"tool_version": {"tool_version": bad}},
                {"output_size": bad},
                {"output_size": {"output_size": bad}},
            ):
                with self.subTest(fields=fields), self.assertRaises(nodes_shared.BytePlusException):
                    await self.run_node(image=image, **fields)
        for field in ("target_width", "target_height"):
            for bad in (-1, 630.5, True, float("inf"), [], "invalid"):
                size = {"output_size": "target size", "target_width": 1024, "target_height": 1024, field: bad}
                with self.subTest(size=size), self.assertRaises(nodes_shared.BytePlusException):
                    await self.run_node(image=image, output_size=size)
        for bad in (True, [], "invalid", float("nan"), 0.999, 31):
            with self.subTest(multiple=bad), self.assertRaises(nodes_shared.BytePlusException):
                await self.run_node(image=image, output_size={"multiple": bad})
        for bad in ("false", 2, []):
            for field in ("enable_correct_color", "generative_enhance_mode"):
                with self.subTest(field=field, bad=bad), self.assertRaises(nodes_shared.BytePlusException):
                    await self.run_node(image=image, tool_version={"tool_version": "max", field: bad})
        self.assertEqual((self.fake.calls, self.uploads), ([], []))

    async def test_checks_before_any_upload(self):
        with self.assertRaisesRegex(Exception, "not both"):
            await self.run_node(image=solid(40, 30, 0), image_url="https://cdn.example/in.jpg")
        with self.assertRaisesRegex(Exception, "Connect an image"):
            await self.run_node()
        with self.assertRaisesRegex(Exception, "image_url must be a public http"):
            await self.run_node(image_url="file:///tmp/a.png")
        with self.assertRaisesRegex(Exception, "16-1440 px on the short side"):
            await self.run_node(image=solid(1500, 1500, 0))
        for width, height, batch in ((40, 30, 0), (0, 30, 1), (40, 0, 1)):
            with (
                self.subTest(width=width, height=height, batch=batch),
                self.assertRaises(nodes_shared.BytePlusException),
            ):
                await self.run_node(image=solid(width, height, 0, batch=batch), tool_version={"tool_version": "max"})
        self.assertEqual((self.fake.calls, self.uploads), ([], []))

    async def test_failure_is_readable(self):
        self.fake.submit = (
            200,
            {
                "success": False,
                "request_id": "r2",
                "error": {
                    "code": "AbilityError",
                    "message": "super resolution multiple ratio should be between 0 and 8",
                },
            },
        )
        with self.assertRaisesRegex(Exception, "AbilityError.*between 0 and 8.*r2"):
            await self.run_node(image_url="https://cdn.example/in.jpg")

    async def test_stop_before_the_first_image_cannot_start_billing(self):
        import comfy.model_management as mm

        mm.interrupt_current_processing()
        try:
            with self.assertRaises(mm.InterruptProcessingException):
                await self.run_node(image_url="https://storage.example/upload.png")
            self.assertFalse(self.fake.calls)
        finally:
            mm.interrupt_current_processing(False)

    async def test_stop_with_waiting_images_never_reaches_a_second_paid_call(self):
        import comfy.model_management

        for batch in (2, 6):
            for signal in (comfy.model_management.InterruptProcessingException, asyncio.CancelledError):
                ready = asyncio.Event()
                uploaded = []
                billed = []

                async def stage(*args, ready=ready, uploaded=uploaded, batch=batch):
                    uploaded.append(1)
                    if len(uploaded) == min(batch, nodes_mediakit.IMAGE_MAX_PARALLEL):
                        ready.set()
                    return "https://storage.example/upload.png"

                async def send(*args, ready=ready, billed=billed, signal=signal, **kwargs):
                    billed.append(1)
                    await ready.wait()
                    raise signal()

                with (
                    self.subTest(batch=batch, signal=signal),
                    mock.patch.object(nodes_mediakit, "upload_image_source", stage),
                    mock.patch.object(self, "fake", send),
                    self.assertRaises(signal),
                ):
                    await asyncio.wait_for(self.run_node(image=solid(40, 30, 0, batch=batch)), 5)
                self.assertEqual(len(billed), 1)
                self.assertFalse(nodes_mediakit.IMAGE_SYNC_LOCKS)

    async def test_an_interrupt_stops_the_rest_of_the_batch(self):
        import comfy.model_management
        import torch

        started = []

        async def send(client, method, path, body=None, timeout_seconds=None):
            started.append(1)
            await asyncio.sleep(0.01)
            raise comfy.model_management.InterruptProcessingException()

        batch = torch.cat([solid(40, 30, 0), solid(40, 30, 1), solid(40, 30, 2)])
        with mock.patch.object(nodes_mediakit, "_send", send):
            with self.assertRaises(comfy.model_management.InterruptProcessingException):
                await asyncio.wait_for(
                    self.node.execute(
                        self.client,
                        tool_version={"tool_version": "standard"},
                        output_size={"output_size": "multiple", "multiple": 2.0},
                        image=batch,
                    ),
                    5,
                )
        # Enhance calls run one at a time, so the other images were never sent (or billed).
        self.assertEqual(len(started), 1)
        self.assertEqual(nodes_mediakit.IMAGE_SYNC_LOCKS, {})

    async def test_interrupt_cancels_the_request(self):
        import comfy.model_management

        started = asyncio.Event()

        async def slow_send(client, method, path, body=None, timeout_seconds=None):
            started.set()
            await asyncio.sleep(30)

        async def interrupt_soon():
            await started.wait()
            comfy.model_management.interrupt_current_processing(True)

        try:
            with mock.patch.object(nodes_mediakit, "_send", slow_send):
                waiter = asyncio.ensure_future(interrupt_soon())
                with self.assertRaises(comfy.model_management.InterruptProcessingException):
                    await nodes_mediakit.mediakit_request(self.client, "POST", "/tools-sync/enhance-image", {})
                await waiter
        finally:
            comfy.model_management.interrupt_current_processing(False)


if __name__ == "__main__":
    unittest.main()
