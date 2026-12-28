"""Deterministic property tests for paid task recovery, polling, and ordering."""

import asyncio
import datetime
import io
import itertools
import json
import tempfile
import threading
import unittest
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.support import COMFY_ROOT, file_video_key, requires_comfyui
from tests.test_interrupt_fixes import FakeVideoTasks, QuietServer, run_videos, video_client

if COMFY_ROOT:
    import comfy.model_management as mm
    from comfy.cli_args import args as server_args
    from comfy_api.latest import InputImpl, Types
    import torch
    from byteplus_plugin_test.nodes import (
        ark_tasks,
        constants,
        credentials,
        executor,
        nodes_3d,
        nodes_assets,
        nodes_seed,
        nodes_shared,
        nodes_video,
    )
    from comfy_execution.graph_utils import ExecutionBlocker


def setUpModule():
    if COMFY_ROOT:
        from tests.support import isolate_credentials

        unittest.addModuleCleanup(isolate_credentials())


@requires_comfyui
class LifecycleProperties(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patch = mock.patch.object(executor.PromptServer, "instance", QuietServer(), create=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(mm.interrupt_current_processing, False)

    def test_poll_policy_across_http_statuses_and_retry_boundary(self):
        limit = executor.SEEDANCE_MAX_POLL_ERRORS
        for code in range(100, 600):
            error = SimpleNamespace(status_code=code)
            permanent = 400 <= code < 500 and code not in (408, 409, 429)
            for count in (1, limit - 1, limit, limit + 1):
                self.assertEqual(
                    ark_tasks.poll_failure_is_final(error, count, limit), permanent or count >= limit, (code, count)
                )

    async def test_partial_images_survive_false_valued_exceptions(self):
        class Rejected(nodes_shared.BytePlusException):
            def __bool__(self):
                return False

        for failed, ignore in itertools.product(itertools.product((False, True), repeat=3), (False, True)):
            with self.subTest(failed=failed, ignore=ignore):
                runner = executor.BytePlusGenerationExecutor(video_client(FakeVideoTasks()), "7", ignore)

                async def request(index, session, failed=failed):
                    if failed[index]:
                        raise Rejected(f"[BytePlus] rejected image {index}")
                    return index, {"batch_index": index}

                pending = runner.run_parallel_requests(len(failed), request)
                if all(failed) and not ignore:
                    with self.assertRaisesRegex(Rejected, "rejected image 0"):
                        await pending
                    continue
                images, metadata = await pending
                expected = [i for i, rejected in enumerate(failed) if not rejected]
                self.assertEqual(images, expected)
                self.assertEqual([item["batch_index"] for item in metadata], expected)
                if not expected:
                    self.assertIn("rejected image 0", runner.ignored_failure)

    async def test_every_seeded_request_fits_before_any_submission(self):
        # Compare the batch check with independently serialized payloads near decimal and wrap boundaries.
        maximum = constants.VIDEO_MAX_SEED
        validate = executor.validate_seedance_request_size
        content = [{"type": "text", "text": 'A "quote"\n\u2603'}]
        models = ("dreamina-seedance-2-5-260628", "dreamina-seedance-2-6-261215", "dreamina-seedance-2-6-flash-261215")
        for model_id, seed in itertools.product(models, (None, -1, 0, 8, 98, 9999, maximum - 1, maximum)):
            count = 4
            seeds = [seed if seed in (None, -1) else (seed + i) % (maximum + 1) for i in range(count)]
            base = {"model": model_id, "content": content}
            expected = [base if s is None else {**base, "seed": s} for s in seeds]
            size = max(len(json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode()) for r in expected)
            tasks = FakeVideoTasks()
            runner = executor.BytePlusGenerationExecutor(video_client(tasks), "7")

            args = base["model"], content, expected[0], count

            with self.subTest(model=model_id, seed=seed):
                with mock.patch.object(
                    executor, "validate_seedance_request_size", lambda r, size=size: validate(r, size - 1)
                ):
                    with self.assertRaises(nodes_shared.BytePlusException):
                        await runner._create_tasks(*args)
                    self.assertFalse(tasks.created)
                with mock.patch.object(
                    executor, "validate_seedance_request_size", lambda r, size=size: validate(r, size)
                ):
                    await runner._create_tasks(*args)
                self.assertCountEqual(tasks.created, expected)

    async def test_multi_draft_size_limit_is_per_request_before_any_paid_work(self):
        validate = executor.validate_seedance_request_size
        tasks = FakeVideoTasks()
        runner = executor.BytePlusGenerationExecutor(video_client(tasks), "7")
        for large in range(3):
            content, count = nodes_video.build_draft_final_content(
                ["d" * (300 if index == large else 10) for index in range(3)], 1
            )
            with mock.patch.object(executor, "validate_seedance_request_size", lambda r: validate(r, 200)):
                with self.assertRaises(nodes_shared.BytePlusException):
                    await runner._create_tasks("dreamina-seedance-2-5-260628", content, {"content": content}, count)
            self.assertFalse(tasks.created)

    async def test_one_reservation_per_key_across_worker_event_loops(self):
        locks = {}
        main_loop = asyncio.get_running_loop()
        entered = []

        async def use(label, queued):
            # Announce after this coroutine first yields, while the holder still owns the key.
            asyncio.get_running_loop().call_soon(main_loop.call_soon_threadsafe, queued.set)
            async with nodes_shared.keyed_lock(locks, "same"):
                entered.append(label)

        for remote_first in (False, True):
            entered.clear()
            workers = []
            async with nodes_shared.keyed_lock(locks, "same"):
                for remote in (remote_first, not remote_first):
                    queued = asyncio.Event()
                    worker = use(remote, queued)
                    workers.append(asyncio.create_task(asyncio.to_thread(asyncio.run, worker) if remote else worker))
                    await asyncio.wait_for(queued.wait(), 5)
                self.assertFalse(entered)
            await asyncio.wait_for(asyncio.gather(*workers), 5)
            self.assertEqual(entered, [remote_first, not remote_first])
            self.assertEqual(locks, {})

    async def test_cancellation_at_lock_handoff_does_not_strand_next_waiter(self):
        locks = {}
        entered = []
        wait = nodes_shared.wait_interruptible

        async def use(label):
            async with nodes_shared.keyed_lock(locks, "node"):
                entered.append(label)

        async def cancel_after_acquire(awaitable):
            result = await wait(awaitable)
            if asyncio.current_task() is first:
                raise asyncio.CancelledError()
            return result

        with mock.patch.object(nodes_shared, "wait_interruptible", cancel_after_acquire):
            first = asyncio.create_task(use("cancelled"))
            next_user = asyncio.create_task(use("next"))
            with self.assertRaises(asyncio.CancelledError):
                await first
            await asyncio.wait_for(next_user, timeout=2)
        self.assertEqual(entered, ["next"])
        self.assertEqual(locks, {})

    async def test_cancellation_during_sdk_create_cleans_up_late_acceptance(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        tasks = FakeVideoTasks()
        create = tasks.create

        def create_when_released(**kwargs):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(timeout=5):
                raise TimeoutError("SDK never released")
            return create(**kwargs)

        tasks.create = create_when_released
        job = asyncio.create_task(run_videos(video_client(tasks), {}))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            job.cancel()
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertEqual(tasks.deleted, ["task-1"])

    async def test_repeated_cancellation_keeps_worker_inputs_alive_and_reclaims_late_acceptance(self):
        loop = asyncio.get_running_loop()
        for kind in ("video", "mesh", "upload"):
            started, resume = asyncio.Event(), threading.Event()

            def submit(started=started, resume=resume, **kwargs):
                loop.call_soon_threadsafe(started.set)
                if not resume.wait(timeout=5):
                    raise TimeoutError
                if "file" in kwargs:
                    kwargs["file"].read()
                return SimpleNamespace(id="accepted")

            tasks = FakeVideoTasks()
            tasks.create = submit
            client = video_client(tasks)
            with (
                tempfile.TemporaryDirectory() as directory,
                self.subTest(kind=kind),
                mock.patch.object(
                    nodes_shared, "UPLOAD_CACHE_STORE", nodes_shared.UploadCacheStore(Path(directory) / "cache")
                ),
            ):
                if kind == "upload":
                    path = Path(directory) / "fixture"
                    path.write_bytes(b"synthetic upload")
                    client.ark.files = SimpleNamespace(
                        create=submit, delete=lambda file_id, tasks=tasks: tasks.deleted.append(file_id)
                    )
                    operation = nodes_shared.upload_file_to_ark(client, path)
                elif kind == "mesh":
                    operation = nodes_3d.submit_task(client, {"model": "mesh", "content": []})
                else:
                    operation = run_videos(client, {})
                job = asyncio.create_task(operation)
                try:
                    await asyncio.wait_for(started.wait(), 5)
                    for _ in range(3):
                        job.cancel()
                        await asyncio.sleep(0)
                finally:
                    resume.set()
                with self.assertRaises(asyncio.CancelledError):
                    await job
                self.assertEqual(tasks.deleted, ["accepted"])

    async def test_stop_during_parallel_rate_limit_wait_retries_nothing(self):
        class Throttled(Exception):
            pass

        for count in (2, 3, 4):
            tasks = FakeVideoTasks()
            ready = threading.Barrier(count, action=mm.interrupt_current_processing)
            tasks.create = mock.Mock(
                side_effect=[Throttled() for _ in range(count)] + [SimpleNamespace(id="unexpected")] * count
            )
            with (
                self.subTest(count=count),
                mock.patch.object(nodes_shared, "ArkRateLimitError", Throttled),
                mock.patch.object(nodes_shared.time, "sleep", lambda _, ready=ready: ready.wait(timeout=5)),
                self.assertRaises(mm.InterruptProcessingException),
            ):
                await run_videos(video_client(tasks), {}, generation_count=count)
            self.assertEqual(tasks.create.call_count, count)

    async def test_client_id_alone_cannot_authorize_non_blocking_collection_or_creation(self):
        for session in (None, "browser"):
            executor.PromptServer.instance.client_id = session
            cache = {}
            tasks = FakeVideoTasks(status="succeeded")
            client = video_client(tasks)
            with mock.patch.multiple(server_args, multi_user=False, listen="127.0.0.1"):
                submitted = await run_videos(client, cache)
            with mock.patch.multiple(server_args, multi_user=False, listen="localhost,0.0.0.0"):
                for node in ("7", "another"):
                    with self.assertRaises(nodes_shared.BytePlusException):
                        await run_videos(client, cache, node_id=node)
            self.assertEqual(len(tasks.created), 1)
            with mock.patch.multiple(server_args, multi_user=False, listen="127.0.0.1"):
                collected = await run_videos(client, cache)
            self.assertEqual([task.id for task in collected], submitted["task_ids"])
            self.assertEqual(len(tasks.created), 1)

    async def test_mismatched_task_lookup_cannot_consume_handles_or_return_another_video(self):
        for non_blocking in (True, False):
            for count in (1, 3):
                tasks = FakeVideoTasks(status="succeeded")
                client, cache = video_client(tasks), {}
                if non_blocking:
                    await run_videos(client, cache, generation_count=count)
                wrong = SimpleNamespace(id="another", status="succeeded")
                with (
                    mock.patch.object(tasks, "get", return_value=wrong),
                    self.assertRaises(nodes_shared.BytePlusException),
                ):
                    await run_videos(client, cache, non_blocking=non_blocking, generation_count=count)
                if non_blocking:
                    completed = await run_videos(client, cache, generation_count=count)
                    self.assertCountEqual([t.id for t in completed], [f"task-{i + 1}" for i in range(count)])
                self.assertEqual(len(tasks.created), count)

    async def test_access_errors_preserve_the_entire_batch_until_permissions_return(self):
        for code, count in itertools.product((401, 403), (1, 3)):
            tasks = FakeVideoTasks(status="succeeded")
            client, cache = video_client(tasks), {}
            submitted = await run_videos(client, cache, generation_count=count)
            first = submitted["task_ids"][0]
            denied = PermissionError("access denied")
            denied.status_code = code
            get = tasks.get

            def lookup(task_id, first=first, denied=denied, get=get):
                if task_id == first:
                    raise denied
                return get(task_id)

            with mock.patch.object(tasks, "get", lookup), self.assertRaisesRegex(nodes_shared.BytePlusException, first):
                await run_videos(client, cache, generation_count=count)
            results = await run_videos(client, cache, generation_count=count)
            self.assertEqual(len(tasks.created), count)
            self.assertEqual([task.id for task in results], submitted["task_ids"])

    async def test_requeue_after_interrupted_or_transient_lookup_collects_same_tasks(self):
        for count in (1, 2, 4):
            tasks = FakeVideoTasks(status="succeeded")
            cache = {}
            client = video_client(tasks)
            submitted = await run_videos(client, cache, generation_count=count, seed=13)
            get = tasks.get

            def stop_after_lookup(task_id, get=get):
                mm.interrupt_current_processing(True)
                return get(task_id)

            with mock.patch.object(tasks, "get", stop_after_lookup), self.assertRaises(mm.InterruptProcessingException):
                await run_videos(client, cache, generation_count=count, seed=19)
            with mock.patch.object(tasks, "get", side_effect=TimeoutError):
                pending = await run_videos(client, cache, generation_count=count, seed=25)
            self.assertEqual(pending["task_ids"], submitted["task_ids"])
            complete = await run_videos(client, cache, generation_count=count, seed=26)
            self.assertEqual([task.id for task in complete], submitted["task_ids"])
            self.assertEqual(len(tasks.created), count)
            self.assertFalse(tasks.deleted)
            self.assertFalse(cache)

    async def test_all_completion_orders_return_successes_in_submission_order(self):
        submitted = [SimpleNamespace(id=task_id) for task_id in ("b", "a", "c")]
        for order in itertools.permutations(("a", "b", "c")):
            tasks = FakeVideoTasks()
            statuses = {
                task_id: iter(["running"] * index + ["expired" if task_id == "a" else "succeeded"])
                for index, task_id in enumerate(order)
            }

            def lookup(task_id, statuses=statuses):
                return SimpleNamespace(id=task_id, status=next(statuses[task_id]))

            tasks.get = lookup
            with mock.patch.object(executor.BytePlusGenerationExecutor, "_create_tasks", return_value=submitted):
                results = await run_videos(video_client(tasks), {}, non_blocking=False, generation_count=3)
            self.assertEqual([task.id for task in results], ["b", "c"], order)

    async def test_omitted_echo_cannot_shuffle_videos_or_lose_the_known_task_id(self):
        for order in itertools.permutations(("a", "b", "c")):
            tasks = FakeVideoTasks()
            attempts = {key: count for count, key in enumerate(order)}

            def lookup(task_id, attempts=attempts):
                attempts[task_id] -= 1
                status = "running" if attempts[task_id] >= 0 else "succeeded"
                return SimpleNamespace(id=None, status=status, seed=ord(task_id))

            tasks.get = lookup
            submitted = [SimpleNamespace(id=k) for k in "bca"]
            with mock.patch.object(executor.BytePlusGenerationExecutor, "_create_tasks", return_value=submitted):
                results = await run_videos(video_client(tasks), {}, non_blocking=False, generation_count=3)
            self.assertEqual([(t.seed, t.id) for t in results], [(ord(k), k) for k in "bca"], order)

    async def test_invalid_submissions_never_start_a_lookup_or_another_paid_attempt(self):
        for identifier in (None, "", "  ", [], 42, "../unexpected", "https://example.org/task", "echoed-key-one"):
            for non_blocking in (True, False):
                tasks = FakeVideoTasks(status="succeeded")
                tasks.create = mock.Mock(return_value=SimpleNamespace(id=identifier))
                tasks.get = mock.Mock(wraps=tasks.get)
                cache = {}
                with self.subTest(identifier=identifier, non_blocking=non_blocking):
                    with self.assertRaises(nodes_shared.BytePlusException):
                        await run_videos(video_client(tasks), cache, non_blocking=non_blocking)
                    self.assertFalse(cache)
                    tasks.get.assert_not_called()
                    tasks.create.assert_called_once()
                    self.assertFalse(tasks.deleted)

    async def test_invalid_status_is_bounded_and_never_resubmits(self):
        for invalid in (None, "", 42, [], "https://example.org/?signature=sample"):
            tasks = FakeVideoTasks()
            bad = SimpleNamespace(id="task-1", status=invalid)
            good = SimpleNamespace(id="task-1", status="succeeded")
            limit = executor.SEEDANCE_MAX_POLL_ERRORS
            tasks.get = mock.Mock(side_effect=[bad] * limit + [good])
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(nodes_shared.BytePlusException, "task-1") as caught:
                    await run_videos(video_client(tasks), {}, non_blocking=False)
                self.assertEqual(str(caught.exception).count("[BytePlus]"), 1)
                self.assertNotIn("signature=sample", str(caught.exception))
                self.assertEqual(tasks.get.call_count, limit)
                self.assertEqual(len(tasks.created), 1)

    async def test_progress_history_uses_the_submission_route_and_keeps_the_model_fallback(self):
        progress = nodes_video.BytePlusProgressTest
        env = credentials.ENDPOINT_VARS["seedance_2_0"]
        model = "dreamina-seedance-2-0"
        with (
            mock.patch.object(progress, "hidden", SimpleNamespace(unique_id="7"), create=True),
            mock.patch.object(credentials, "read_env_file", return_value={env: "ep-route"}),
        ):
            for name in nodes_video.VIDEO_2_UI_OPTIONS:
                with self.subTest(name=name):
                    tasks = FakeVideoTasks(status="succeeded")
                    tasks.list = mock.Mock(return_value=SimpleNamespace(items=[]))
                    client = video_client(tasks)
                    with mock.patch.object(nodes_video, "get_client", return_value=client):
                        result = await progress.execute(5, 1, name, "720p")
                    self.assertGreater(json.loads(result.args[0])["estimated_time"], 0)
                    expected = "ep-route" if name == model else nodes_video.VIDEO_MODEL_MAP[name]
                    self.assertEqual(tasks.list.call_args.kwargs["model"], expected)
                    if name == model:
                        self.assertEqual(
                            json.loads(result.args[0])["estimated_time"], 5 * 20 + executor.DEFAULT_FALLBACK_BASE
                        )
                        await run_videos(client, {}, non_blocking=False)
                        self.assertEqual(len(tasks.created), 1)
                        self.assertEqual(tasks.created[0]["model"], expected)
                        self.assertEqual(tasks.list.call_count, 2)
                        self.assertEqual(tasks.list.call_args.kwargs["model"], expected)

    async def test_bad_history_does_not_lose_accepted_jobs(self):
        rows = [
            SimpleNamespace(status="succeeded", resolution="720p", duration=5, created_at=0, updated_at=t)
            for t in (10**200, 5, 10**190)
        ]
        for history in (1, {}, {"items": []}, SimpleNamespace(items=1), SimpleNamespace(items=rows)):
            tasks = FakeVideoTasks(status="succeeded")
            tasks.list = mock.Mock(return_value=history)
            with self.subTest(kind=type(history)):
                result = await run_videos(video_client(tasks), {}, non_blocking=False)
                self.assertEqual([t.id for t in result], ["task-1"])
                self.assertEqual(len(tasks.created), 1)

    async def test_unrepresentable_history_uses_fallback(self):
        tasks = FakeVideoTasks()
        rows = [
            SimpleNamespace(status="succeeded", resolution="720p", duration=5, created_at=0, updated_at=t)
            for t in (10**200, 5, 10**190)
        ]
        tasks.list = mock.Mock(return_value=SimpleNamespace(items=rows))
        result = await executor._get_api_estimated_time_async(video_client(tasks).ark, "seedance-1-0", 5, "720p")
        self.assertEqual(result[1], "est_fallback")

    async def test_metadata_does_not_discard_a_recoverable_task(self):
        helper = nodes_video.BytePlusVideoBase()
        for extra in (object(), {1}, datetime.datetime(2026, 10, 10), float("nan")):
            task = SimpleNamespace(
                id="fixture",
                content=SimpleNamespace(video_url="x", last_frame_url=None),
                seed=3,
                model_dump=mock.Mock(return_value={"id": "fixture", "created_at": extra}),
            )
            with (
                self.subTest(kind=type(extra)),
                mock.patch.object(nodes_video, "download_video_to_temp", new=mock.AsyncMock(return_value="test.mp4")),
                mock.patch.object(nodes_video, "extract_last_frame_tensor", return_value=torch.zeros(1, 8, 8, 3)),
                mock.patch.object(nodes_video, "VideoFromFile", str),
            ):
                videos, _, data = (await helper._handle_batch_success_async([task], 1, None)).args
                self.assertEqual(videos, ["test.mp4"])
                self.assertEqual(json.loads(data, parse_constant=self.fail)[0]["id"], task.id)

    async def test_interruption_crosses_worker_boundaries(self):
        for operation in ("stream", "query"):
            with self.subTest(operation=operation), self.assertRaises(mm.InterruptProcessingException):
                interrupted = mock.Mock(side_effect=mm.InterruptProcessingException())
                tasks = FakeVideoTasks()
                client = video_client(tasks)
                if operation == "query":
                    tasks.list = interrupted
                    await nodes_video.BytePlusVideoQueryTasks.execute(client, 1, 10, "all", "", "", "all", 0)
                else:
                    client.ark.images = SimpleNamespace(generate=interrupted)
                    runner = executor.BytePlusGenerationExecutor(client, "7")
                    await runner.stream_generation_helper(None, client.ark, {}, 0, False, 1)

    async def test_constant_history_ignores_bad_records_and_timestamp_origin(self):
        tasks = FakeVideoTasks()
        ark = video_client(tasks).ark
        for elapsed in (37, 100, 90000):
            items = [
                SimpleNamespace(
                    id=str(i), status="succeeded", resolution="720p", duration=5, created_at=i, updated_at=i + elapsed
                )
                for i in (0, 2**20, 2**31)
            ]
            items.insert(1, SimpleNamespace(status="succeeded", resolution="720p", duration=None))
            tasks.list = mock.Mock(return_value=SimpleNamespace(items=items))
            estimate = await executor._get_api_estimated_time_async(ark, "seedance-1-0-pro-fast-251015", 5, "720p")
            self.assertEqual(estimate, (elapsed, "est_history"))

    async def test_stopping_one_video_cancels_its_frame_and_other_videos(self):
        for interrupt in (mm.InterruptProcessingException, asyncio.CancelledError):
            with self.subTest(interrupt=interrupt):
                ready = {"frame": asyncio.Event(), "other": asyncio.Event()}
                cancelled = []

                async def download(session, url, *args, ready=ready, cancelled=cancelled, interrupt=interrupt):
                    if url == "stop":
                        for event in ready.values():
                            await event.wait()
                        raise interrupt()
                    ready[url].set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        cancelled.append(url)
                        raise

                tasks = [
                    SimpleNamespace(id=url, content=SimpleNamespace(video_url=url, last_frame_url=frame))
                    for url, frame in (("stop", "frame"), ("other", None))
                ]
                helper = nodes_video.BytePlusVideoBase()
                with (
                    mock.patch.object(nodes_video, "download_video_to_temp", download),
                    mock.patch.object(nodes_video, "download_image_to_temp", download),
                    self.assertRaises(interrupt),
                ):
                    await asyncio.wait_for(helper._handle_batch_success_async(tasks, 2, None), timeout=5)
                self.assertCountEqual(cancelled, ready)

    async def test_missing_artifacts_preserve_task_records_and_frame_alignment(self):
        helper = nodes_video.BytePlusVideoBase()
        frame = torch.zeros(1, 2, 2, 3)
        tasks = [
            SimpleNamespace(
                id=str(i),
                content=SimpleNamespace(video_url=i, last_frame_url="frame"),
                model_dump=lambda i=i: {"id": str(i)},
            )
            for i in range(1, 4)
        ]

        async def unavailable(*_):
            raise OSError("fixture")

        async def video(_session, index, *_):
            if index == missing:
                raise TimeoutError()
            return str(index)

        def extract(path):
            return None if path == missing_frame else frame + int(path)

        with (
            mock.patch.object(nodes_video, "download_video_to_temp", video),
            mock.patch.object(nodes_video, "download_image_to_temp", unavailable),
            mock.patch.object(nodes_video, "extract_last_frame_tensor", extract),
            mock.patch.object(nodes_video, "VideoFromFile", str),
        ):
            for missing in range(4):
                for missing_frame in ("1", "2", "3", ""):
                    videos, frames, data = (await helper._handle_batch_success_async(tasks, 3, None)).args
                    self.assertEqual([t["id"] for t in json.loads(data)], ["1", "2", "3"])
                    self.assertEqual(videos, [str(i) for i in range(1, 4) if i != missing])
                    if missing_frame in videos:
                        self.assertIsInstance(frames, ExecutionBlocker)
                    else:
                        self.assertEqual(frames[:, 0, 0, 0].tolist(), list(map(int, videos)))

    async def test_generated_video_size_probe_never_encodes_and_upload_checks_the_exact_mp4(self):
        import sys

        components = Types.VideoComponents(images=torch.zeros(2, 4, 6, 3), frame_rate=Fraction(24))
        clip = InputImpl.VideoFromComponents(components)
        clips = [clip]
        if hasattr(InputImpl, "VideoFromList"):
            clips.append(InputImpl.VideoFromList([nodes_video.VideoFromFile(io.BytesIO(b"file"))]))
        for video in clips:
            with self.subTest(implementation=type(video).__name__), mock.patch.object(video, "save_to") as save:
                self.assertIsNone(nodes_shared.video_source_size_bytes(video))
                save.assert_not_called()

        for length in (15, 16, 17):
            payload = bytes(range(length))

            async def send(node, data, name, mime, wait_label=None, payload=payload):
                self.assertEqual((mime, data.read()), ("video/mp4", payload))
                return "https://storage.example/ref.mp4"

            def encode(buffer, *, format, codec, payload=payload):
                self.assertEqual((format, codec), (Types.VideoContainer.MP4, Types.VideoCodec.H264))
                buffer.write(payload)

            sent = mock.AsyncMock(side_effect=send)
            api = SimpleNamespace(upload_file_to_comfyapi=sent)
            with (
                self.subTest(length=length),
                mock.patch.dict(sys.modules, {"comfy_api_nodes.util": api}),
                mock.patch.object(nodes_assets, "ASSET_VIDEO_MAX_BYTES", 16),
                mock.patch.object(clip, "save_to", side_effect=encode) as save,
            ):
                if length <= 16:
                    self.assertEqual(
                        await nodes_assets.upload_asset_video(object, clip), "https://storage.example/ref.mp4"
                    )
                    sent.assert_awaited_once()
                else:
                    with self.assertRaises(nodes_shared.BytePlusException):
                        await nodes_assets.upload_asset_video(object, clip)
                    sent.assert_not_called()
                save.assert_called_once()

    def test_component_video_identity_tracks_every_frame_timing_and_encoding(self):
        import comfyui_version

        key = nodes_video.BytePlusVideoBase()._build_comfy_video_upload_cache_key
        frames = torch.zeros((3, 48, 32, 3)).transpose(1, 2)

        def clip(images=frames, rate=Fraction(24), metadata=None, alpha=None, **encoding):
            parts = Types.VideoComponents(images=images, frame_rate=rate, metadata=metadata, alpha=alpha)
            return InputImpl.VideoFromComponents(parts, **encoding)

        def identity(*args, **kwargs):
            return key(clip(*args, **kwargs))

        original = identity()
        self.assertIsNotNone(original)
        self.assertEqual(original, identity(frames.contiguous()))
        # Core only embeds metadata passed explicitly to save_to. Uploads never pass any.
        self.assertEqual(original, identity(metadata={"comment": "not encoded"}))
        keys = {
            original,
            identity(rate=Fraction(24000, 1001)),
            identity(bit_depth=10),
            identity(frames.transpose(1, 2)),
        }
        self.assertEqual(len(keys), 4)
        for index, channel in itertools.product(range(3), repeat=2):
            changed = frames.clone()
            changed[index, -1, -1, channel] = 1e-6
            keys.add(identity(changed))
        self.assertEqual(len(keys), 13)
        self.assertNotIn(None, keys)
        alpha = torch.ones(frames.shape[:-1])
        variations = [identity(frames.bfloat16()), identity(torch.cat((frames, alpha.unsqueeze(-1)), dim=-1))]
        if hasattr(InputImpl.VideoFromComponents, "get_color_space"):
            variations.append(identity(color_space="HDR"))
        if hasattr(InputImpl.VideoFromComponents, "get_chroma_subsampling"):
            variations.append(identity(chroma_subsampling="444"))
        # 0.34 added color-space controls. Separate alpha survives get_components only from 0.35.
        changed = alpha.clone()
        changed[0, 0, 0] = 0
        if tuple(map(int, comfyui_version.__version__.split(".")[:3])) >= (0, 35, 0):
            variations.extend([identity(alpha=alpha), identity(alpha=changed)])
        else:
            from tests.test_video_compat import encoded_frames

            packets = encoded_frames(clip())
            self.assertEqual(len(packets), len(frames))
            self.assertNotEqual(packets, encoded_frames(clip(frames + 1)))
            for video in (clip(alpha=alpha), clip(alpha=changed)):
                self.assertIsNone(video.get_components().alpha)
                self.assertEqual(encoded_frames(video), packets)
                self.assertEqual(key(video), original)
        self.assertNotIn(None, variations)
        self.assertEqual(len(keys.union(variations)), len(keys) + len(variations))
        self.assertEqual(frames.count_nonzero(), 0)
        self.assertEqual(original, identity())

    def test_component_and_list_video_identity_includes_audio_and_order(self):
        key = nodes_video.BytePlusVideoBase()._build_comfy_video_upload_cache_key
        pixels = torch.zeros((2, 4, 6, 3))
        sound = torch.zeros((1, 2, 65537))
        audio = {"sample_rate": 16000, "waveform": sound}

        def create(soundtrack):
            return InputImpl.VideoFromComponents(Types.VideoComponents(pixels, Fraction(24), soundtrack))

        constructors = [create]
        if hasattr(InputImpl, "VideoFromList"):
            clips = [InputImpl.VideoFromFile(io.BytesIO(data)) for data in (b"first", b"second")]
            constructors.append(lambda track: InputImpl.VideoFromList(clips, complete_audio=track))
            self.assertNotEqual(key(InputImpl.VideoFromList(clips)), key(InputImpl.VideoFromList(clips[::-1])))
            with tempfile.TemporaryDirectory() as directory:
                missing = InputImpl.VideoFromFile(str(Path(directory) / "missing.mp4"))
                self.assertIsNone(key(InputImpl.VideoFromList([missing])))
        for make_video in constructors:
            with self.subTest(video_type=type(make_video(None))):
                original = key(make_video(audio))
                self.assertIsNotNone(original)
                self.assertEqual(original, key(make_video(dict(audio, waveform=sound.clone()))))
                variants = [original, key(make_video(None)), key(make_video(dict(audio, sample_rate=48000)))]
                for channel in range(2):
                    sound[0, channel, -1] = 0.25
                    variants.append(key(make_video(audio)))
                    sound.zero_()
                self.assertNotIn(None, variants)
                self.assertEqual(len(set(variants)), len(variants))
                self.assertEqual(original, key(make_video(audio)))
        self.assertIsNone(key(SimpleNamespace(get_components=create(audio).get_components)))
        self.assertIsNone(key(create({"waveform": sound})))

    async def test_concurrent_video_upload_reuses_only_the_same_content_variant_and_credential(self):
        uploads = []
        trims = []
        started = asyncio.Event()
        resume = asyncio.Event()
        independent = asyncio.Event()

        async def upload(node, video, **kwargs):
            uploads.append(node.hidden.api_key_comfy_org)
            trims.append(video.get_active_trim_window()[0])
            slot = len(uploads)
            started.set()
            if "other" in uploads and any(trims):
                independent.set()
            await resume.wait()
            return f"https://storage.example/{slot}"

        async def request(credential, start=0):
            node = SimpleNamespace(hidden=SimpleNamespace(api_key_comfy_org=credential))
            video = nodes_video.VideoFromFile(io.BytesIO(b"clip"), start_time=start, duration=1)
            return await nodes_video.upload_videos_to_comfy_storage_cached(
                node, [video], unavailable_key="", failed_key=""
            )

        with (
            mock.patch.dict(nodes_video.COMFY_VIDEO_UPLOAD_CACHE, clear=True),
            mock.patch.object(nodes_video, "upload_video_to_comfy_storage", upload),
        ):
            first = asyncio.create_task(request("principal"))
            await asyncio.wait_for(started.wait(), 5)
            try:
                others = [asyncio.create_task(request("principal")) for _ in range(5)]
                different = asyncio.create_task(request("principal", 2))
                other_user = asyncio.create_task(request("other"))
                # A separate credential and a different trim must proceed independently.
                await asyncio.wait_for(independent.wait(), 5)
            finally:
                resume.set()
            links = await asyncio.gather(first, *others, different, other_user)
            self.assertEqual(links[:6], [links[0]] * 6)
            self.assertEqual(len({row[0] for row in links}), 3)
            self.assertCountEqual(uploads, ["principal", "principal", "other"])

    def test_cache_distinguishes_principal_content_trim_and_crop_until_expiry(self):
        helper = nodes_video.BytePlusVideoBase()
        keys = set()
        for middle in (b"1", b"2"):
            for start in (0, 0.25):
                for crop in (None, (0, 0, 320, 240)):
                    key = file_video_key(
                        helper, io.BytesIO(b"a" + middle + b"z"), start_time=start, duration=1, crop=crop
                    )
                    self.assertIsNotNone(key)
                    self.assertNotIn(key, keys)
                    keys.add(key)
        with (
            mock.patch.dict(nodes_video.COMFY_VIDEO_UPLOAD_CACHE, clear=True),
            mock.patch.object(nodes_video, "time") as clock,
        ):
            clock.time.return_value = 0
            for key in keys:
                helper._save_cached_comfy_video_url(("a", key), "https://example.invalid/clip")
            for offset in (-1, 0, 1):
                clock.time.return_value = nodes_video.COMFY_VIDEO_UPLOAD_CACHE_TTL_SECONDS + offset
                for key in keys:
                    self.assertIsNone(helper._get_cached_comfy_video_url(("b", key)))
                    self.assertEqual(bool(helper._get_cached_comfy_video_url(("a", key))), offset < 0)

    async def test_query_resolves_all_current_and_retired_task_models(self):
        query = nodes_video.BytePlusVideoQueryTasks
        for model in query.MODELS:
            tasks = SimpleNamespace(list=mock.Mock(return_value=SimpleNamespace(items=[], total=0)))
            await query.execute(video_client(tasks), 1, 10, "all", "", "", model, 0)
            kwargs = tasks.list.call_args.kwargs
            if model == "all":
                self.assertNotIn("model", kwargs)
            elif model in nodes_video.RETIRED_MODELS:
                self.assertEqual(kwargs["model"], nodes_video.RETIRED_MODELS[model][0])
                self.assertNotIn(model, nodes_video.VIDEO_MODEL_MAP)
            else:
                self.assertEqual(kwargs["model"], nodes_video.VIDEO_MODEL_MAP[model])

    async def test_query_matches_the_submission_route_without_broadening_the_filter(self):
        query = nodes_video.BytePlusVideoQueryTasks
        routes = {"dreamina-seedance-2-0": "ep-previous", "dreamina-seedance-2-5": "ep-current"}
        configured = {
            credentials.ENDPOINT_VARS["seedance_2_0"]: routes["dreamina-seedance-2-0"],
            credentials.ENDPOINT_VARS["seedance_2_5"]: routes["dreamina-seedance-2-5"],
        }
        with mock.patch.object(credentials, "read_env_file", return_value=configured):
            for explicit in (*nodes_video.VIDEO_MODEL_MAP.values(), "ep-original"):
                self.assertEqual(nodes_video.resolve_query_models(explicit), [explicit])
            for model in query.MODELS:
                with self.subTest(model=model):
                    row = SimpleNamespace(model_dump=lambda: {"id": "task-1"})
                    tasks = SimpleNamespace(list=mock.Mock(return_value=SimpleNamespace(items=[row], total=1)))
                    await query.execute(video_client(tasks), 1, 1, "succeeded", "default", "task-1", model, 0)
                    tasks.list.assert_called_once()
                    filters = tasks.list.call_args.kwargs
                    self.assertEqual(filters["task_ids"], ["task-1"])
                    self.assertEqual(filters["status"], "succeeded")
                    if model == "all":
                        self.assertNotIn("model", filters)
                    else:
                        dated = nodes_video.RETIRED_MODELS.get(model, (None,))[0] or nodes_video.VIDEO_MODEL_MAP[model]
                        self.assertEqual(filters["model"], routes.get(model, dated))
        tasks = SimpleNamespace(list=mock.Mock())
        configured[credentials.ENDPOINT_VARS["seedance_2_5"]] = "ep-previous"
        with (
            mock.patch.object(credentials, "read_env_file", return_value=configured),
            self.assertRaises(nodes_shared.BytePlusException),
        ):
            await query.execute(video_client(tasks), 1, 1, "all", "default", "", "dreamina-seedance-2-5", 0)
        tasks.list.assert_not_called()

    async def test_query_bounds_apply_to_linked_values_before_lookup(self):
        query = nodes_video.BytePlusVideoQueryTasks
        tasks = SimpleNamespace(list=mock.Mock(return_value=SimpleNamespace(items=[], total=0)))
        client = video_client(tasks)
        for field in ("page_num", "page_size"):
            for bad in (0, 501, False, 1.5, float("nan"), None, "all"):
                with self.subTest(field=field, value=bad):
                    params = {"page_num": 1, "page_size": 10, field: bad}
                    with self.assertRaisesRegex(nodes_shared.BytePlusException, field):
                        await query.execute(
                            client, **params, status="all", service_tier="", task_ids="", model_version="all", seed=0
                        )
        tasks.list.assert_not_called()
        for page, size in ((500, 1), (1, 500)):
            await query.execute(client, page, size, "all", "", "", "all", 0)
            tasks.list.assert_called_with(page_num=page, page_size=size)

    async def test_bad_query_filters_never_expand_into_an_unfiltered_list(self):
        query = nodes_video.BytePlusVideoQueryTasks
        tasks = SimpleNamespace(list=mock.Mock(return_value=SimpleNamespace(items=[], total=0)))
        client = video_client(tasks)
        for status, tier in ((None, "default"), ("", "flex"), ("done", ""), ([], None), ("all", False), ("all", "any")):
            with self.subTest(status=status, tier=tier), self.assertRaises(nodes_shared.BytePlusException):
                await query.execute(client, 1, 10, status, tier, "", "all", 0)
        tasks.list.assert_not_called()
        for status in query.STATUSES:
            for tier in ("default", "flex", "", None):
                await query.execute(client, 1, 10, status, tier, "", "all", 0)
                filters = {"page_num": 1, "page_size": 10}
                if status != "all":
                    filters["status"] = status
                if tier:
                    filters["service_tier"] = tier
                tasks.list.assert_called_with(**filters)

    async def test_other_pages_are_not_reported_as_missing_tasks(self):
        ids = ["task-1", "task-2", "task-3"]
        for size in range(1, len(ids) + 2):
            for offset in range(0, len(ids) + size, size):
                page = offset // size + 1
                subset = ids[offset : offset + size]
                items = [SimpleNamespace(model_dump=lambda tid=tid: {"id": tid}) for tid in subset]
                tasks = SimpleNamespace(list=mock.Mock(return_value=SimpleNamespace(items=items, total=len(ids))))
                with self.subTest(size=size, page=page), mock.patch.object(nodes_video, "log_msg") as log:
                    result = await nodes_video.BytePlusVideoQueryTasks.execute(
                        video_client(tasks), page, size, "all", "", ",".join(ids), "all", 0
                    )
                    self.assertEqual(result.args[1], len(ids))
                    self.assertEqual([t["id"] for t in json.loads(result.args[0])], subset)
                    self.assertNotIn("query_tasks_some_not_found", [call.args[0] for call in log.call_args_list])

    def test_fixed_seed_query_cache_tracks_owner_region_and_selected_endpoint(self):
        query = nodes_video.BytePlusVideoQueryTasks
        endpoint = credentials.ENDPOINT_VARS["seedance_2_5"]

        def fingerprint(model="dreamina-seedance-2-5", **changes):
            settings = {credentials.MODELARK_KEY_ENV: "fixture-owner", endpoint: "ep-first", **changes}
            with mock.patch.object(credentials, "read_env_file", return_value=settings):
                value = query.fingerprint_inputs(model_version=model, seed=7)
            self.assertNotIn("fixture-owner", str(value))
            return value

        original = fingerprint()
        self.assertEqual(original, fingerprint())
        for name, value in (
            (endpoint, "ep-next"),
            (credentials.MODELARK_KEY_ENV, "other"),
            (credentials.REGION_ENV, "eu-west-1"),
        ):
            self.assertNotEqual(original, fingerprint(**{name: value}))
        self.assertEqual(fingerprint("all"), fingerprint("all", **{endpoint: "ep-next"}))
        self.assertEqual(original, fingerprint(**{credentials.ENDPOINT_VARS["seedance_2_0"]: "ep-other"}))
        self.assertNotEqual(fingerprint(None), fingerprint(None))

    async def test_queued_query_cannot_cache_a_later_accounts_tasks(self):
        from comfy_execution.graph import DynamicPrompt

        query = nodes_video.BytePlusVideoQueryTasks
        model = "dreamina-seedance-2-5"
        endpoint = credentials.ENDPOINT_VARS["seedance_2_5"]
        values = {credentials.MODELARK_KEY_ENV: "key-one", endpoint: "ep-first"}
        with mock.patch.object(credentials, "read_env_file", return_value=values):
            fingerprint = query.fingerprint_inputs(model_version=model)
            for expanded in (False, True):
                node = {"class_type": "BytePlusVideoQueryTasks", "is_changed": [fingerprint]}
                graph = DynamicPrompt({} if expanded else {"7": node})
                if expanded:
                    graph.add_ephemeral_node("7", node, "parent", "parent")
                hidden = SimpleNamespace(unique_id="7", dynprompt=graph)
                for change in ("key", "region", "endpoint", "none"):
                    with (
                        self.subTest(expanded=expanded, change=change),
                        mock.patch.object(query, "hidden", hidden, create=True),
                    ):
                        tasks = SimpleNamespace(list=mock.Mock(return_value=SimpleNamespace(items=[], total=0)))
                        client = video_client(tasks)
                        if change == "key":
                            client.api_key = "other-key"
                        if change == "region":
                            client.region = "eu-west-1"
                        values[endpoint] = "ep-next" if change == "endpoint" else "ep-first"
                        pending = query.execute(client, 1, 10, "all", "default", "", model, 0)
                        if change == "none":
                            await pending
                            tasks.list.assert_called_once()
                        else:
                            with self.assertRaises(nodes_shared.BytePlusException):
                                await pending
                            tasks.list.assert_not_called()

    async def test_connected_model_and_progress_keep_the_queued_owner_until_lookup(self):
        from comfy_execution.graph import DynamicPrompt

        model = "dreamina-seedance-2-5"
        endpoint = credentials.ENDPOINT_VARS["seedance_2_5"]
        for node in (nodes_video.BytePlusVideoQueryTasks, nodes_video.BytePlusProgressTest):
            for change in ("key", "region", "endpoint", "none"):
                values = {credentials.MODELARK_KEY_ENV: "key-one", endpoint: "ep-first"}
                record = {"class_type": node.__name__}
                hidden = SimpleNamespace(unique_id="7", dynprompt=DynamicPrompt({"7": record}))
                tasks = SimpleNamespace(list=mock.Mock(return_value=SimpleNamespace(items=[], total=0)))
                client = video_client(tasks)
                with (
                    self.subTest(node=node.__name__, change=change),
                    mock.patch.object(node, "hidden", hidden, create=True),
                    mock.patch.object(credentials, "read_env_file", return_value=values),
                    mock.patch.object(nodes_video, "get_client", return_value=client),
                ):
                    record["is_changed"] = [node.fingerprint_inputs()]
                    if change == "key":
                        client.api_key = "other-key"
                    if change == "region":
                        client.region = "eu-west-1"
                    if change == "endpoint":
                        values[endpoint] = "ep-next"
                    if node is nodes_video.BytePlusVideoQueryTasks:
                        pending = node.execute(client, 1, 10, "all", "default", "", model, 0)
                    else:
                        pending = node.execute(5, 1, model)
                    if change == "none":
                        await pending
                        self.assertEqual(tasks.list.call_args.kwargs["model"], "ep-first")
                        serialized = json.dumps(record["is_changed"], allow_nan=False)
                        self.assertNotIn("key-one", serialized)
                        self.assertNotIn("ep-first", serialized)
                        self.assertNotEqual(record["is_changed"], [node.fingerprint_inputs()])
                    else:
                        with self.assertRaises(nodes_shared.BytePlusException):
                            await pending
                        tasks.list.assert_not_called()

    async def test_only_explicit_all_can_omit_the_model_filter(self):
        query = nodes_video.BytePlusVideoQueryTasks
        for value in (None, False, 0, "", "  ", [], "key-one"):
            tasks = SimpleNamespace(list=mock.Mock(return_value=SimpleNamespace(items=[], total=0)))
            with self.subTest(value=value):
                with self.assertRaises(nodes_shared.BytePlusException):
                    await query.execute(video_client(tasks), 1, 10, "all", "default", "", value, 0)
                tasks.list.assert_not_called()

    async def test_task_filter_and_result_ids_cannot_disclose_the_credentials(self):
        query = nodes_video.BytePlusVideoQueryTasks
        for value in ("key-one", "echo-key-one", "../unexpected", ["unhashable"]):
            items = [SimpleNamespace(model_dump=lambda value=value: {"id": value})]
            tasks = SimpleNamespace(list=mock.Mock(return_value=SimpleNamespace(items=items, total=1)))
            client = video_client(tasks)
            with self.subTest(value=value):
                if isinstance(value, str):
                    with self.assertRaises(nodes_shared.BytePlusException) as error:
                        await query.execute(client, 1, 10, "all", "", value, "all", 0)
                    self.assertNotIn("key-one", str(error.exception))
                    tasks.list.assert_not_called()
                for requested in ("", "requested"):
                    with self.assertRaises(nodes_shared.BytePlusException) as error:
                        await query.execute(client, 1, 10, "all", "", requested, "all", 0)
                    self.assertNotIn("key-one", str(error.exception))

    async def test_task_query_returns_known_subset_in_creation_order_or_reports_missing(self):
        for mask in range(8):
            known = {f"task-{i}": i for i in range(3) if mask & 1 << i}
            items = [
                SimpleNamespace(model_dump=lambda tid=tid, stamp=stamp: {"id": tid, "created_at": stamp})
                for tid, stamp in known.items()
            ]
            tasks = SimpleNamespace(list=mock.Mock(return_value=SimpleNamespace(items=items, total=len(items))))
            query = nodes_video.BytePlusVideoQueryTasks.execute(
                video_client(tasks), 1, 10, "all", "", "task-0\ntask-1\ntask-2", "all", 0
            )
            if not known:
                with self.assertRaises(nodes_shared.BytePlusException):
                    await query
            else:
                result, total = (await query).args
                self.assertEqual(total, len(known))
                self.assertEqual([item["id"] for item in json.loads(result)], list(reversed(known)))

    async def test_seedream_stream_preserves_order_and_serializable_sdk_usage(self):
        from tests.test_core_style_seedream import completed_event, image_event

        client = video_client(FakeVideoTasks())
        runner = executor.BytePlusGenerationExecutor(client, "7")
        for count in (1, 2, 4):
            events = [image_event(i) for i in reversed(range(count))] + [completed_event("model", count)]
            client.ark.images = SimpleNamespace(generate=mock.Mock(return_value=iter(events)))
            images, metadata = await runner.stream_generation_helper(None, client.ark, {}, 0, True, 2)
            data = json.loads(json.dumps(metadata))
            self.assertEqual(images.shape[0], count)
            self.assertEqual(data["usage"]["generated_images"], count)
            self.assertEqual([item["index"] for item in data["images"]], list(range(1, count + 1)))

    async def test_stop_during_llm_rate_limit_wait_prevents_stream_and_direct_retries(self):
        class Throttled(Exception):
            pass

        for streaming in (False, True):
            release, finished = threading.Event(), threading.Event()
            create = mock.Mock(side_effect=[Throttled(), SimpleNamespace(id="unexpected")])
            client = video_client(FakeVideoTasks())
            client.ark.responses = SimpleNamespace(create=create)
            runner = executor.BytePlusVisualExecutor(client)
            run = runner.stream_response_task if streaming else runner.create_response_task
            billed = nodes_shared.call_billed

            def observe_worker(*args, billed=billed, finished=finished, **kwargs):
                try:
                    return billed(*args, **kwargs)
                finally:
                    finished.set()

            def backoff(_, release=release):
                mm.interrupt_current_processing(True)
                release.wait(5)

            with (
                mock.patch.object(nodes_shared, "ArkRateLimitError", Throttled),
                mock.patch.object(nodes_shared.time, "sleep", side_effect=backoff),
                mock.patch.object(executor if streaming else nodes_shared, "call_billed", side_effect=observe_worker),
            ):
                try:
                    with self.assertRaises(mm.InterruptProcessingException):
                        await run({})
                finally:
                    release.set()
                    self.assertTrue(await asyncio.to_thread(finished.wait, 5))
            create.assert_called_once()

    def test_llm_image_files_match_declared_count_and_jpeg_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            for channels, count in itertools.product((3, 4), (1, 3)):
                batch = torch.linspace(0, 1, count * 12 * 16 * channels).reshape(count, 12, 16, channels)
                for images in ([batch], list(batch)):
                    paths = nodes_seed.image_files(images, directory)
                    self.assertEqual(len(paths), nodes_seed.image_count(images))
                    for picture, path in zip(nodes_shared._tensor2images(batch), paths, strict=True):
                        expected = io.BytesIO()
                        picture.convert("RGB").save(expected, format="JPEG", quality=95)
                        self.assertEqual(Path(path).read_bytes(), expected.getvalue())

    async def test_partial_llm_text_cannot_mask_a_stream_failure(self):
        class Delta:
            delta = "partial"

        class Done:
            pass

        client = video_client(FakeVideoTasks())
        visual = executor.BytePlusVisualExecutor(client)
        for signal, done in itertools.product((None, "error", "response.failed", "response.incomplete"), (True, False)):
            events = [SimpleNamespace(type="response.created"), Delta()]
            if done:
                events.append(Done())
            if signal:
                events.append(SimpleNamespace(type=signal, message="private detail"))
            stream = mock.MagicMock()
            stream.__iter__.return_value = iter(events)
            if done:
                stream.close.side_effect = OSError("private detail")
            create = mock.Mock(return_value=stream)
            client.ark.responses = SimpleNamespace(create=create)
            with (
                self.subTest(signal=signal, done=done),
                mock.patch.object(executor, "ResponseTextDeltaEvent", Delta),
                mock.patch.object(executor, "ResponseTextDoneEvent", Done),
                mock.patch.object(executor, "print", create=True),
            ):
                with self.assertRaises(nodes_shared.BytePlusException) as caught:
                    await visual.stream_response_task({})
                self.assertNotIn("private detail", str(caught.exception))
                create.assert_called_once()
                stream.close.assert_called_once()

    async def test_visual_text_is_independent_of_stream_chunking(self):
        class Delta:
            def __init__(self, text):
                self.delta = text

        class Done:
            pass

        client = video_client(FakeVideoTasks())
        visual = executor.BytePlusVisualExecutor(client)
        text = "first\nsecond\nlast"
        for width in (1, 4, len(text)):
            events = [Delta(text[i : i + width]) for i in range(0, len(text), width)] + [Done(), Delta("!"), Done()]
            client.ark.responses = SimpleNamespace(create=mock.Mock(return_value=iter(events)))
            with (
                mock.patch.object(executor, "ResponseTextDeltaEvent", Delta),
                mock.patch.object(executor, "ResponseTextDoneEvent", Done),
                mock.patch.object(executor, "print", create=True) as display,
            ):
                output, metadata = await visual.stream_response_task({}, is_single_node=False)
            self.assertEqual(output, text + "!")
            self.assertEqual(json.loads(metadata)["output"], output)
            self.assertEqual(
                [call.args[0].split(" ", 1)[-1] for call in display.call_args_list], ["first", "second", "last", "!"]
            )


@requires_comfyui
class AssetProperties(unittest.IsolatedAsyncioTestCase):
    async def test_private_list_cache_tracks_the_complete_iam_session(self):
        from comfy_execution.graph import DynamicPrompt

        node = nodes_assets.BytePlusAssetLibrary
        values = {
            credentials.MODELARK_KEY_ENV: "key-one",
            credentials.ACCESS_KEY_ENVS[0]: "access-one",
            credentials.SECRET_KEY_ENVS[0]: "secret-one",
            credentials.SESSION_TOKEN_ENV: "session-one",
        }
        with mock.patch.object(credentials, "read_env_file", return_value=values):
            original = node.fingerprint_inputs()
            self.assertEqual(original, node.fingerprint_inputs())
            for value in values.values():
                self.assertNotIn(value, str(original))
            graph = DynamicPrompt({"7": {"class_type": "BytePlusAssetLibrary", "is_changed": [original]}})
            hidden = SimpleNamespace(unique_id="7", dynprompt=graph)
            with (
                mock.patch.object(node, "hidden", hidden, create=True),
                mock.patch.object(nodes_assets, "_asset_library") as library,
            ):
                library.return_value.call.return_value = {"Items": []}
                for key in tuple(values):
                    with self.subTest(key=key), mock.patch.dict(values, {key: "updated"}):
                        self.assertNotEqual(original, node.fingerprint_inputs())
                        client = video_client(None, api_key=values[credentials.MODELARK_KEY_ENV])
                        client.asset_credentials = credentials.get_asset_credentials(values)
                        with self.assertRaises(nodes_shared.BytePlusException):
                            await node.execute(client)
                library.return_value.call.assert_not_called()
                client = video_client(None)
                client.asset_credentials = credentials.get_asset_credentials(values)
                await node.execute(client)
                library.return_value.call.assert_called_once()

    async def test_image_asset_reuse_depends_on_shape_and_every_uploaded_channel(self):
        from tests.test_core_style_seedance2 import CreateAssetTests

        fixture = CreateAssetTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.statuses = ["Active"]

        async def asset(image):
            result = await fixture.create(nodes_assets.BytePlusCreateImageAsset, image=image, group_id="g")
            return result.args[0]

        for channels in (3, 4):
            original = torch.zeros(1, 300, 400, channels)
            first = await asset(original)
            self.assertEqual(await asset(original.clone()), first)
            self.assertEqual(await asset(original.expand(2, -1, -1, -1)), first)
            self.assertNotEqual(await asset(original.transpose(1, 2)), first)
            for channel in range(channels):
                changed = original.clone()
                changed[0, -1, -1, channel] = 1
                self.assertNotEqual(await asset(changed), first)

    async def test_stop_after_group_lookup_or_asset_poll_stops_before_the_next_action(self):
        self.addCleanup(mm.interrupt_current_processing, False)
        for action in ("ListAssetGroups", "GetAsset"):

            def stop_after_read(operation, _body):
                mm.interrupt_current_processing(True)
                return {"Items": []} if operation == "ListAssetGroups" else {"Id": "asset-1", "Status": "Processing"}

            library = SimpleNamespace(
                call=mock.Mock(side_effect=stop_after_read), account_fingerprint="test", region="ap-southeast-1"
            )
            with self.assertRaises(mm.InterruptProcessingException):
                if action == "GetAsset":
                    await nodes_assets.wait_for_asset(library, "asset-1", "project")
                else:
                    await nodes_assets.find_or_create_group(library, "demo", "project")
            self.assertEqual([call.args[0] for call in library.call.call_args_list], [action])

    async def test_malformed_lookup_never_discards_the_cached_asset(self):
        key = ("digest",)
        for payload in (
            {},
            None,
            {"Status": "Pending"},
            {"Status": "Active", "Id": "other"},
            {"Status": "Failed", "Id": "other"},
        ):
            library = SimpleNamespace(call=mock.Mock(return_value=payload))
            with mock.patch.dict(nodes_assets.ASSET_UPLOAD_CACHE, {key: "asset-1"}):
                with self.assertRaises(nodes_shared.BytePlusException):
                    await nodes_assets.reuse_cached_asset(library, key, "project", False)
                self.assertEqual(nodes_assets.ASSET_UPLOAD_CACHE[key], "asset-1")
                library.call.assert_called_once_with("GetAsset", {"Id": "asset-1", "ProjectName": "project"})

    async def test_only_processing_assets_need_a_followup_lookup(self):
        key = ("digest",)
        for status in ("Active", "Processing", "Failed"):
            for wait in (False, True):
                responses = [{"Status": s, "Id": "asset-1"} for s in (status, "Active")]
                library = SimpleNamespace(call=mock.Mock(side_effect=responses))
                with mock.patch.dict(nodes_assets.ASSET_UPLOAD_CACHE, {key: "asset-1"}):
                    result = await nodes_assets.reuse_cached_asset(library, key, "project", wait)
                    self.assertEqual(library.call.call_count, 2 if status == "Processing" and wait else 1)
                    self.assertEqual(key in nodes_assets.ASSET_UPLOAD_CACHE, status != "Failed")
                    if status == "Failed":
                        self.assertIsNone(result)
                    else:
                        self.assertEqual(result[0]["Status"], "Active" if wait else status)
                        self.assertEqual(result[1], "asset-1")

    async def test_invalid_or_cyclic_group_pages_stop_without_creating_a_group(self):
        pages = [{"Items": [], "NextToken": t} for t in ("a", "b", "a")]
        for bad in (
            [{}],
            [{"Items": None}],
            [{"Items": [{"Name": "demo", "Id": None}]}],
            [{"Items": [], "NextToken": 1}],
            pages,
        ):
            library = SimpleNamespace(
                call=mock.Mock(side_effect=[*bad, {"Items": []}, {"Id": "unexpected"}]),
                account_fingerprint="test",
                region="ap-southeast-1",
            )
            with self.assertRaises(nodes_shared.BytePlusException):
                await nodes_assets.find_or_create_group(library, "demo", "project")
            self.assertEqual([call.args[0] for call in library.call.call_args_list], ["ListAssetGroups"] * len(bad))

    def test_asset_cache_separates_account_region_project_group_content_and_name(self):
        def key(digest, account, region, project, group, name):
            library = SimpleNamespace(account_fingerprint=account, region=region)
            return nodes_assets._asset_cache_key(digest, library, project, group, name)

        inputs = list(itertools.product(("first", "second"), repeat=6))
        self.assertEqual(len({key(*values) for values in inputs}), len(inputs))
        for values in inputs:
            self.assertEqual(key(*values), key(*values[:-1], f" {values[-1]} "))
