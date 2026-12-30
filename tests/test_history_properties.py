"""Generated regression cases for historical workflow, lifecycle and archive defects."""

import asyncio
import io
import itertools
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import test_core_style_seedance2 as seedance
from tests.support import COMFY_ROOT, requires_comfyui
from tests.test_publication_security import checker

if COMFY_ROOT:
    import comfy.model_management as mm
    from byteplus_plugin_test.nodes import (
        executor,
        nodes_3d,
        nodes_mediakit,
        nodes_seed,
        nodes_seedance2,
        nodes_shared,
        nodes_video,
        utils_download,
    )
    from tests.test_3d import fake_tasks
    from tests.test_core_style_seed import FakeResponses, reply


def setUpModule():
    if COMFY_ROOT:
        from tests.support import isolate_credentials

        unittest.addModuleCleanup(isolate_credentials())


@requires_comfyui
class StatusAndErrorTests(unittest.TestCase):
    def test_terminal_status_survives_empty_provider_messages(self):
        for status, message, wrap in itertools.product(
            ("cancelled", "expired", "failed"), (None, "", "provider reason"), (dict, SimpleNamespace)
        ):
            with self.subTest(status=status, message=message, shape=wrap):
                task = SimpleNamespace(status=status, error=wrap(message=message))
                _, detail = executor._failed_task_info("task", task)
                self.assertIn(message or status.capitalize(), detail)
                self.assertEqual(detail.count("[BytePlus]"), 1)

    def test_media_timeouts_are_recognized_when_asyncio_uses_a_distinct_class(self):
        # On 3.11+ the two classes are aliases. Exercise the separate 3.10 paths on every interpreter.
        class AsyncTimeout(Exception):
            pass

        with mock.patch.object(utils_download, "asyncio", TimeoutError=AsyncTimeout):
            for error_type in (TimeoutError, AsyncTimeout):
                with self.subTest(timeout=error_type):
                    error = error_type("https://cdn.example/private.mp4?signature=fixture")
                    self.assertEqual(utils_download.describe_download_error(error), "timed out")

    def test_long_waits_warn_about_unconfirmed_cancellation_for_every_pending_state(self):
        threshold = executor.LONG_WAIT_HINT_SECONDS
        for (running, queued), elapsed, remaining in itertools.product(
            ((0, 1), (1, 0), (1, 2)), (threshold - 1, threshold, threshold * 2), (0, 30)
        ):
            with self.subTest(running=running, queued=queued, elapsed=elapsed, remaining=remaining):
                text = executor._poll_node_status_text(running, queued, 1, running + queued + 1, elapsed, remaining)
                self.assertNotIn("queued tasks are cancelled", text.lower())
                self.assertEqual("Video Query Tasks" in text, elapsed >= threshold)
                if elapsed >= threshold:
                    self.assertIn("billed", text.lower())
                    self.assertIn("before retrying", text.lower())


@requires_comfyui
class EditTargetTests(seedance._ExecutorHarness):
    async def edit(self, model, durations, remote=False):
        nodes_video.NON_BLOCKING_TASK_CACHE.clear()
        references = {f"video_{i}": seedance.FakeVideo(duration=d) for i, d in enumerate(durations, 1)}
        settings = {
            "model": model,
            "prompt": "Change the light on the target.",
            "task_type": "edit",
            "resolution": "720p",
            "duration": 5,
            "ratio": "16:9",
            "reference_assets": {"asset_1": "https://cdn.example/target.mp4"} if remote else {},
            "reference_videos": references,
        }
        await self.run_node(nodes_seedance2.BytePlusSeedance2Reference, model=settings)

    async def test_edit_rejects_only_when_all_possible_targets_are_known_to_be_short(self):
        models = ("Seedance 2.5", "Seedance 2.5 Flash", *seedance.SEEDANCE26_IDS)
        for label, duration in itertools.product(models, (2, 3.99, 4, 5, None)):
            for clips in itertools.permutations((duration, 2.5)):
                with (
                    self.subTest(model=label, clips=clips),
                    mock.patch.object(
                        nodes_video, "upload_video_to_comfy_storage", return_value="https://storage.example/clip.mp4"
                    ) as upload,
                ):
                    before = len(self.submitted)
                    short = duration is not None and duration < 4
                    if short:
                        with self.assertRaisesRegex(nodes_shared.BytePlusException, "at least 4"):
                            await self.edit(label, clips)
                        upload.assert_not_called()
                        self.assertEqual(len(self.submitted), before)
                    # A remote clip could be the target even when every measured clip is short.
                    await self.edit(label, clips, remote=short)
                    self.assertEqual(len(self.submitted), before + 1)
                    request = self.submitted[-1]
                    self.assertEqual(request["omni_reference_task_type"], "edit")
                    self.assertEqual(sum(i.get("role") == "reference_video" for i in request["content"]), 2 + short)

    async def test_unknown_duration_does_not_bypass_video_limits(self):
        for unknown in (None, "unknown", float("nan")):
            for oversized in (True, False):
                clips = [unknown] if oversized else [16, 16, unknown]
                with (
                    self.subTest(unknown=unknown, oversized=oversized),
                    mock.patch.object(
                        nodes_seedance2, "video_source_size_bytes", return_value=2**31 if oversized else 1
                    ),
                    mock.patch.object(
                        nodes_video, "upload_video_to_comfy_storage", return_value="https://storage.example/clip.mp4"
                    ) as upload,
                ):
                    with self.assertRaises(nodes_shared.BytePlusException):
                        await self.edit("Seedance 2.6", clips)
                    upload.assert_not_called()
                    self.assertFalse(self.submitted)


@requires_comfyui
class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_during_a_file_write_cannot_leave_a_late_copy(self):
        for phase in ("source", "side_by_side", "sweep", "llm"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as folder:
                await self._cancel_writer(phase, folder)

    async def _cancel_writer(self, phase, folder):
        loop = asyncio.get_running_loop()
        started, finished = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        missing_parent = []

        def write(path, **kwargs):
            loop.call_soon_threadsafe(started.set)
            try:
                if not release.wait(5):
                    raise TimeoutError("Writer was never released")
                if not Path(path).parent.is_dir():
                    missing_parent.append(path)
                Path(path).write_bytes(b"local video")
            finally:
                loop.call_soon_threadsafe(finished.set)

        def render(source):
            path = Path(folder, "comparison.mp4")
            write(path)
            return (path, None, None) if phase == "sweep" else path

        with (
            mock.patch.object(nodes_mediakit.folder_paths, "get_temp_directory", return_value=folder),
            mock.patch.object(nodes_seed, "_media_staging_parent", return_value=folder),
            mock.patch.object(nodes_seed, "upload_file_to_ark") as upload,
        ):
            video = SimpleNamespace(save_to=write)
            if phase == "llm":
                job = nodes_seed._upload_seed_media(
                    None, [], [video], [], detail="auto", fps=1, expire_seconds=86400, model_id="fixture"
                )
            else:
                if phase != "source":
                    video.save_to = lambda path: Path(path).write_bytes(b"source")
                job = nodes_mediakit.make_comparison(render, video, "", "source")
            task = asyncio.create_task(job)
            try:
                await asyncio.wait_for(started.wait(), 5)
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0)
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(finished.wait(), 5)
            upload.assert_not_called()
        self.assertFalse(missing_parent)
        self.assertFalse([p for p in Path(folder).rglob("*") if p.is_file()])

    async def test_cleanup_never_replaces_download_or_comparison_failures(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder, "partial")
            for operation, error, busy in itertools.product(
                ("download", "comparison"),
                (mm.InterruptProcessingException, asyncio.CancelledError, OSError),
                (False, True),
            ):
                file.write_bytes(b"partial")
                failure = mock.AsyncMock(side_effect=error("original"))
                with (
                    self.subTest(operation=operation, error=error, busy=busy),
                    mock.patch(
                        "os.remove", wraps=utils_download.os.remove, side_effect=PermissionError if busy else None
                    ),
                    self.assertRaises(error) as raised,
                ):
                    if operation == "comparison":
                        await nodes_mediakit._removing_on_interrupt(file, failure())
                    else:
                        with mock.patch.object(utils_download, "_download_to_file_stream_async", failure):
                            await utils_download.download_to_file(None, "https://cdn.example/file", file)
                # Python 3.10 drops the cancellation message across asyncio task boundaries.
                if error is not asyncio.CancelledError:
                    self.assertEqual(str(raised.exception), "original")
                self.assertEqual(file.exists(), busy)

    async def test_cancel_failures_keep_one_prefix_and_omit_signed_addresses(self):
        client, _ = fake_tasks([])
        for code in (None, "InvalidParameter", "UnknownCode"):
            error = RuntimeError("Rejected https://cdn.example/video?signature=private")
            if code:
                error.code = code
            client.ark.content_generation.tasks.delete = mock.Mock(side_effect=error)
            with self.subTest(code=code), self.assertLogs("BytePlus", "INFO") as logs:
                await nodes_3d.cancel_task(client, "example-task")
                detail = "\n".join(logs.output)
                self.assertIn("example-task", detail)
                self.assertNotIn("private", detail)
                self.assertEqual(detail.count("[BytePlus]"), 1)

    async def test_continuation_requires_the_same_session_node_key_region_and_model(self):
        async def turn(session, node, key, region, model):
            responses = FakeResponses([reply()])
            client = SimpleNamespace(api_key=key, region=region, ark=SimpleNamespace(responses=responses))
            with (
                mock.patch.object(nodes_seed, "workflow_client_id", return_value=session),
                mock.patch.object(nodes_seed.BytePlusSeed, "hidden", SimpleNamespace(unique_id=node), create=True),
            ):
                await nodes_seed.BytePlusSeed.execute(client, "Describe it.", {"model": model}, turns=2)
            self.assertNotIn(key, repr(nodes_seed.SEED_LAST_RESPONSES))
            return responses.calls[0].get("previous_response_id")

        original = ("a", "7", "key-a", "ap-southeast-1", "Seed 2.0 Pro")
        alternate = ("b", "8", "key-b", "eu-west-1", "Seed 2.0 Lite")
        with mock.patch.object(nodes_seed, "is_local_single_user", return_value=True):
            for second in itertools.product(*zip(original, alternate, strict=True)):
                with self.subTest(second=second), mock.patch.object(nodes_seed, "SEED_LAST_RESPONSES", {}):
                    self.assertIsNone(await turn(*original))
                    self.assertEqual(await turn(*second), "resp-1" if second == original else None)


class PublicationTests(unittest.TestCase):
    def test_registry_archive_detects_same_size_changes_across_members_and_compression(self):
        files = {"module.py": b"abcde", "web/ui.js": b"vwxyz"}
        inventory = {
            name: ("100644", checker.blob_id(io.BytesIO(data), len(data), "sha1")) for name, data in files.items()
        }
        with (
            mock.patch.object(checker, "registry_inventory", return_value=inventory),
            mock.patch.object(checker, "git", return_value=b"sha1"),
        ):
            for method, target, offset in itertools.product(
                (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED), files, (None, 0, 2, 4)
            ):
                with self.subTest(method=method, target=target, offset=offset):
                    package = io.BytesIO()
                    with zipfile.ZipFile(package, "w", method) as archive:
                        for name, data in files.items():
                            archive.writestr(
                                name,
                                data if name != target or offset is None else data[:offset] + b"!" + data[offset + 1 :],
                            )
                    if offset is None:
                        checker.check_registry_archive(None, "tested", package)
                    else:
                        with self.assertRaisesRegex(checker.PublicationError, "differs from the tested commit"):
                            checker.check_registry_archive(None, "tested", package)
