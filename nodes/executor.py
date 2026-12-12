import asyncio
import hashlib
import threading
import time
import math
import datetime
import json
import random
from byteplussdkarkruntime.types.responses.response_completed_event import ResponseCompletedEvent
from byteplussdkarkruntime.types.responses.response_reasoning_summary_text_delta_event import (
    ResponseReasoningSummaryTextDeltaEvent,
)
from byteplussdkarkruntime.types.responses.response_output_item_added_event import ResponseOutputItemAddedEvent
from byteplussdkarkruntime.types.responses.response_text_delta_event import ResponseTextDeltaEvent
from byteplussdkarkruntime.types.responses.response_text_done_event import ResponseTextDoneEvent

try:
    from byteplussdkarkruntime.types.responses.response_reasoning_text_delta_event import (
        ResponseReasoningTextDeltaEvent,
    )
except ImportError:
    ResponseReasoningTextDeltaEvent = None

import comfy.model_management
from server import PromptServer
from .nodes_shared import (
    BytePlusException,
    billed_ark,
    call_billed,
    call_billed_interruptible,
    client_owner,
    format_api_error,
    plain_text,
    gather_cancelling,
    get_text,
    keyed_lock,
    log_msg,
    safe_cat_tensors,
    send_node_text,
    wait_interruptible,
    workflow_client_id,
    is_local_single_user,
)
from .ark_tasks import FAILED_TASK_STATUSES, poll_error_is_permanent, poll_failure_is_final
from .constants import SEEDANCE_REQUEST_MAX_BYTES, VIDEO_MAX_SEED
from .models_config import VIDEO_MODEL_MAP, VIDEO_2_UI_OPTIONS
from .model_endpoints import canonical_model_id, request_model_id
from .utils_download import b64_image_to_tensor_async, public_download_session

# Seedance task polling: interval, and how many failed polls in a row are
# tolerated before a task is reported as lost (about 30 s of errors).
SEEDANCE_POLL_SECONDS = 2
SEEDANCE_MAX_POLL_ERRORS = 15
_NON_BLOCKING_TASK_LOCKS = {}


def _task_error(task, fallback):
    """A failed task's error with its code when it has one (better messages), else the text."""
    error = getattr(task, "error", None)
    code = error.get("code") if isinstance(error, dict) else getattr(error, "code", None)
    if isinstance(code, str) and code:
        message = error.get("message") if isinstance(error, dict) else getattr(error, "message", None)
        return {"code": code, "message": message or fallback}
    return fallback


def _task_fail_reason(task):
    """The reason a task that ended unsuccessfully gives, else its status."""
    error = getattr(task, "error", None)
    if error:
        if hasattr(error, "message"):
            return error.message
        if isinstance(error, dict) and "message" in error:
            return error["message"]
        return str(error)
    if task.status == "cancelled":
        return "Cancelled"
    if task.status == "expired":
        return "Expired"
    return "Failed"


def _failed_task_info(task_id, task):
    """(task ID, message for the user) of a failed, cancelled or expired task."""
    reason = _task_fail_reason(task)
    return (task_id, format_api_error(_task_error(task, reason)))


DEFAULT_FALLBACK_PER_SEC = 12
DEFAULT_FALLBACK_BASE = 20
HISTORY_PAGE_SIZE = 50
MIN_DATA_POINTS = 3
OUTLIER_STD_DEV_FACTOR = 2.0
RECENT_TASK_COUNT = 5
RECENT_SPIKE_FACTOR = 1.1


def _json_request_default(value):
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return model_dump(exclude_none=True)
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8")
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def compact_json_size_bytes(payload) -> int:
    return len(
        json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            default=_json_request_default,
        ).encode("utf-8")
    )


def request_fingerprint(client, request_kwargs, generation_count):
    """
    One-way hash of a video request and the key and region sending it (never the key itself).
    The seed is left out: the seed widget's control_after_generate changes it after every run,
    and the re-queue that collects a pending task would otherwise submit a new one.
    """
    request = {key: value for key, value in request_kwargs.items() if key != "seed"}
    payload = json.dumps(
        [request, generation_count, client_owner(client)],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=_json_request_default,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_seedance_request_size(payload, max_bytes=SEEDANCE_REQUEST_MAX_BYTES):
    request_bytes = compact_json_size_bytes(payload)
    if request_bytes > max_bytes:
        raise BytePlusException(
            get_text("err_request_body_too_large").format(max_bytes=max_bytes, current_bytes=request_bytes)
        )
    return request_bytes


def _update_node_progress(node_id, value, max_value, ps_instance=None):
    client_id = workflow_client_id(ps_instance)
    if not node_id or not client_id:
        return
    try:
        from comfy_execution.progress import get_progress_state

        get_progress_state().update_progress(str(node_id), float(value), float(max_value))
    except Exception:
        pass
    ps_instance.send_sync(
        "progress",
        {"value": int(value), "max": int(max_value), "node": node_id},
        sid=client_id,
    )


def _finish_node_progress(node_id, ps_instance=None):
    client_id = workflow_client_id(ps_instance)
    if not node_id or not client_id:
        return
    try:
        from comfy_execution.progress import get_progress_state

        get_progress_state().finish_progress(str(node_id))
    except Exception:
        pass
    ps_instance.send_sync("progress", {"value": 0, "max": 100, "node": node_id}, sid=client_id)


def _contains_reference_video(content) -> bool:
    if content is None:
        return False
    if isinstance(content, list):
        return any(_contains_reference_video(item) for item in content)
    if isinstance(content, dict):
        item_type = str(content.get("type", "")).strip().lower()
        role = str(content.get("role", "")).strip().lower()
        if item_type in {"video_url", "reference_video"}:
            return True
        if role == "reference_video":
            return True
        if "video_url" in content:
            return True
        return any(_contains_reference_video(v) for v in content.values())
    return False


async def _get_api_estimated_time_async(
    ark_client, model_name: str, duration: int, resolution: str, content=None
) -> (int, str):
    """
    Estimate task duration from recent task history (mean, linear regression,
    or recent-load adjustment), falling back to defaults.
    """
    fallback_per_sec = DEFAULT_FALLBACK_PER_SEC
    model_name_lc = str(model_name).lower()

    v2_model_ids = set(VIDEO_2_UI_OPTIONS)
    for m in VIDEO_2_UI_OPTIONS:
        if m in VIDEO_MODEL_MAP:
            v2_model_ids.add(VIDEO_MODEL_MAP[m])

    is_seedance2 = model_name in v2_model_ids or "seedance-2-" in model_name_lc
    request_has_ref_video = _contains_reference_video(content) if is_seedance2 else False
    seedance2_expected_with_video_per_sec = None
    seedance2_expected_without_video_per_sec = None

    if is_seedance2:
        seedance2_with_video_per_sec = {
            "4k": 90,
            "1080p": 60,
            "720p": 40,
            "480p": 20,
        }
        fallback_per_sec = seedance2_with_video_per_sec.get(str(resolution).lower(), 40)
        if "fast" in model_name_lc:
            fallback_per_sec = fallback_per_sec / 2
        seedance2_expected_with_video_per_sec = float(fallback_per_sec)
        seedance2_expected_without_video_per_sec = float(fallback_per_sec / 2)
        if not request_has_ref_video:
            fallback_per_sec = fallback_per_sec / 2
    elif resolution == "720p":
        fallback_per_sec = 6
    elif resolution == "480p":
        fallback_per_sec = 3

    fallback_time = (int(duration) * fallback_per_sec) + DEFAULT_FALLBACK_BASE
    try:
        resp = await asyncio.to_thread(
            ark_client.content_generation.tasks.list,
            status="succeeded",
            model=model_name,
            page_size=HISTORY_PAGE_SIZE,
        )
        if not resp.items:
            return (fallback_time, "est_fallback")

        exact_timings = []
        recent_exact_timings = []
        all_data_points = []

        for item in resp.items:
            if not (item.status == "succeeded" and hasattr(item, "resolution") and item.resolution == resolution):
                continue

            item_duration = getattr(item, "duration", 0)
            t_start = item.created_at
            t_end = item.updated_at
            if hasattr(t_start, "timestamp"):
                t_start = t_start.timestamp()
            if hasattr(t_end, "timestamp"):
                t_end = t_end.timestamp()

            raw_diff = float(t_end) - float(t_start)
            try:
                local_offset = datetime.datetime.now().astimezone().utcoffset().total_seconds()
            except Exception:
                local_offset = 0

            fixed_diff = raw_diff - local_offset
            task_time = fixed_diff if fixed_diff > 0 and abs(fixed_diff) < abs(raw_diff) else raw_diff

            if task_time <= 0 or item_duration <= 0:
                continue

            # Task history does not say whether a reference video was used; for 2.x, infer it from the per-second time before filtering samples.
            if is_seedance2:
                observed_per_sec = float(task_time) / float(item_duration)
                delta_with_video = abs(observed_per_sec - seedance2_expected_with_video_per_sec)
                delta_without_video = abs(observed_per_sec - seedance2_expected_without_video_per_sec)
                inferred_has_ref_video = delta_with_video <= delta_without_video
                if inferred_has_ref_video != request_has_ref_video:
                    continue

            all_data_points.append((float(item_duration), float(task_time)))
            if item_duration == int(duration):
                exact_timings.append(task_time)
                if len(recent_exact_timings) < RECENT_TASK_COUNT:
                    recent_exact_timings.append(task_time)

        if len(exact_timings) >= MIN_DATA_POINTS:
            mean = sum(exact_timings) / len(exact_timings)
            variance = sum([(x - mean) ** 2 for x in exact_timings]) / len(exact_timings)
            std_dev = math.sqrt(variance)
            threshold = std_dev * OUTLIER_STD_DEV_FACTOR
            filtered_timings = [t for t in exact_timings if abs(t - mean) < threshold]

            if not filtered_timings:
                return (fallback_time, "est_fallback")

            historical_avg_time = sum(filtered_timings) / len(filtered_timings)
            recent_avg_time = 0
            if recent_exact_timings:
                recent_avg_time = sum(recent_exact_timings) / len(recent_exact_timings)

            if recent_avg_time > historical_avg_time * RECENT_SPIKE_FACTOR:
                return (int(recent_avg_time), "est_recent")

            return (int(historical_avg_time), "est_history")

        if len(all_data_points) < MIN_DATA_POINTS:
            return (fallback_time, "est_fallback")

        all_times = [t for d, t in all_data_points]
        mean_t = sum(all_times) / len(all_times)
        std_dev_t = math.sqrt(sum([(t - mean_t) ** 2 for t in all_times]) / len(all_times))
        threshold_t = std_dev_t * OUTLIER_STD_DEV_FACTOR
        filtered_data_points = [(d, t) for d, t in all_data_points if abs(t - mean_t) < threshold_t]

        if len(filtered_data_points) < MIN_DATA_POINTS:
            return (fallback_time, "est_fallback")

        x_list = [d for d, t in filtered_data_points]
        y_list = [t for d, t in filtered_data_points]
        n = float(len(x_list))
        mean_x = sum(x_list) / n
        mean_y = sum(y_list) / n
        numer = sum((x_list[i] - mean_x) * (y_list[i] - mean_y) for i in range(int(n)))
        denom = sum((x_list[i] - mean_x) ** 2 for i in range(int(n)))

        if denom == 0:
            return (fallback_time, "est_fallback")

        m = numer / denom
        b = mean_y - (m * mean_x)
        predicted_time = m * float(duration) + b

        if predicted_time < b or predicted_time < DEFAULT_FALLBACK_BASE:
            predicted_time = max(b, DEFAULT_FALLBACK_BASE)

        return (int(predicted_time), "est_regression")
    except Exception:
        return (fallback_time, "est_fallback")


LONG_WAIT_HINT_SECONDS = 20 * 60


def _poll_console_text(
    generation_count, pending_ids, done, total, running, queued, elapsed, estimated_total, waiting_status=None
):
    """The console progress line: estimated_total is known only while tasks run, waiting_status only when none do."""
    if generation_count == 1 and running > 0:
        return get_text("polling_single").format(task_id=pending_ids[0], elapsed=elapsed, max=estimated_total)
    if generation_count == 1:
        return get_text("polling_single_waiting").format(task_id=pending_ids[0], status=waiting_status, queued=queued)
    return get_text("polling_batch_stats").format(
        done=done,
        total=total,
        pending=len(pending_ids),
        elapsed=elapsed,
        max=estimated_total if running > 0 else elapsed + 10,
        running=running,
        queued=queued,
    )


def _poll_node_status_text(running, queued, done, total, waited_seconds, remaining_seconds):
    remaining = plain_text("node_poll_remaining", seconds=remaining_seconds) if remaining_seconds > 0 else ""
    long_wait = (
        plain_text("node_poll_long_wait", minutes=waited_seconds // 60)
        if waited_seconds >= LONG_WAIT_HINT_SECONDS
        else ""
    )
    return (
        get_text(
            "node_poll_status",
            running=running,
            queued=queued,
            done=done,
            total=total,
            elapsed=waited_seconds,
            remaining=remaining,
        )
        + long_wait
    )


class BytePlusGenerationExecutor:
    """
    Runs generation requests.
    1. Async tasks for video (submit -> poll -> results)
    2. Parallel direct requests for images (concurrent requests -> results)
    """

    def __init__(self, client, node_id=None, ignore_errors=False):
        self.client = client
        self.ark_client = client.ark
        self.billed_ark = billed_ark(client)  # task creation: no automatic retries
        self.node_id = node_id
        self.ignore_errors = ignore_errors
        # With ignore_errors, the failure the node reports on its blocked outputs.
        self.ignored_failure = None
        self.ps_instance = PromptServer.instance

    def _log_batch_task_failure(self, error_message, task_id=None):
        log_msg(
            "err_task_fail_msg",
            tid=task_id or "N/A",
            msg=error_message,
        )

    def _should_skip_failure_log_before_raise(self, successful_tasks, failed_tasks_info):
        """
        A single final failure is raised to the UI popup; it is not logged again to the console.
        """
        return (not self.ignore_errors) and (not successful_tasks) and len(failed_tasks_info) == 1

    def _create_failure_json(self, error_message, task_id=None):
        """
        Raise a failure exception with a readable message.
        """
        clean_msg = error_message
        prefix = "[BytePlus]"
        if clean_msg.strip().startswith(prefix):
            clean_msg = clean_msg.strip()[len(prefix) :].strip()
        if clean_msg.startswith("Error:"):
            clean_msg = clean_msg[6:].strip()

        if task_id:
            display_msg = get_text("popup_task_failed").format(task_id=task_id, msg=clean_msg)
        else:
            display_msg = get_text("popup_req_failed").format(msg=clean_msg)

        if self.ignore_errors:
            clean_display_msg = display_msg
            if clean_display_msg.startswith("[BytePlus] "):
                clean_display_msg = clean_display_msg[11:].strip()

            if clean_display_msg.startswith("[BytePlus] "):
                clean_display_msg = clean_display_msg[11:].strip()

            log_msg("err_task_fail_ignored", node_id=self.node_id or "N/A", msg=clean_display_msg)
            self.ignored_failure = display_msg
            return

        raise BytePlusException(display_msg)

    async def _cancel_tasks(self, task_ids):
        """Cancel tasks after an interrupt; a running task cannot be cancelled (it is billed)."""
        if not task_ids:
            return
        ark_client = self.ark_client

        async def _cancel_task_safe(tid):
            try:
                await asyncio.to_thread(ark_client.content_generation.tasks.delete, task_id=tid)
                return True, None
            except Exception as ex:
                err_msg = format_api_error(ex)

                clean_msg = err_msg.replace("[BytePlus] ", "").strip()
                return False, clean_msg

        results = await asyncio.gather(*[_cancel_task_safe(tid) for tid in task_ids])

        cancel_stats = {"success": 0, "failed_counts": {}}
        running_ids = [
            tid
            for tid, (ok, msg) in zip(task_ids, results, strict=True)
            if not ok and "cannot be cancelled" in (msg or "")
        ]
        for success, msg in results:
            if success:
                cancel_stats["success"] += 1
            else:
                cancel_stats["failed_counts"][msg] = cancel_stats["failed_counts"].get(msg, 0) + 1

        if len(task_ids) == 1:
            if cancel_stats["success"] > 0:
                log_msg("cancel_task_success", task_id=task_ids[0])
            else:
                first_fail_msg = next(iter(cancel_stats["failed_counts"]))
                log_msg(
                    "cancel_task_failed",
                    task_id=task_ids[0],
                    msg=first_fail_msg,
                )
        else:
            failed_total = sum(cancel_stats["failed_counts"].values())
            log_msg(
                "cancel_batch_summary",
                success=cancel_stats["success"],
                failed=failed_total,
            )
            if failed_total > 0:
                for msg, count in cancel_stats["failed_counts"].items():
                    log_msg("cancel_batch_reason", msg=msg, count=count)

        if running_ids:
            log_msg("cancel_running_billed", count=len(running_ids), ids=", ".join(running_ids))
            send_node_text(self.node_id, get_text("cancel_running_progress", count=len(running_ids)), self.ps_instance)

    def _build_task_request(
        self, model_name, content, service_tier, execution_expires_after, extra_api_params, return_last_frame
    ):
        request_kwargs = {
            "model": model_name,
            "content": content,
            "return_last_frame": return_last_frame,
        }
        if service_tier:
            request_kwargs["service_tier"] = service_tier
        if execution_expires_after is not None:
            request_kwargs["execution_expires_after"] = execution_expires_after

        if extra_api_params:
            request_kwargs.update(extra_api_params)

        if "seedance-2-" in str(model_name).lower():
            request_kwargs.pop("service_tier", None)
            request_kwargs.pop("execution_expires_after", None)
        return request_kwargs

    async def run_batch_tasks(
        self,
        model_name,
        content,
        estimation_duration,
        resolution,
        generation_count,
        non_blocking,
        non_blocking_cache_dict,
        poll_interval=None,
        service_tier="default",
        execution_expires_after=None,
        extra_api_params=None,
        return_last_frame=True,
        on_tasks_created=None,
        use_default_endpoint=True,
    ):
        """
        Run a batch of video tasks: create, poll with progress estimates, handle errors.
        With several tasks, task i sends seed + i, so the videos differ.
        Succeeded tasks are returned in submission order (polling finds them in
        completion order).
        """
        ark_client = self.ark_client

        request_model = request_model_id(model_name) if use_default_endpoint else model_name
        model_name = canonical_model_id(model_name)
        request_kwargs = self._build_task_request(
            model_name, content, service_tier, execution_expires_after, extra_api_params, return_last_frame
        )
        request_kwargs["model"] = request_model

        cache_key = self._pending_cache_key()
        if non_blocking and cache_key is None:
            raise BytePlusException(get_text("err_non_blocking_session_required"))

        # Keep another session's pending handles independent even when node IDs match.
        async with keyed_lock(_NON_BLOCKING_TASK_LOCKS, (id(non_blocking_cache_dict), cache_key)):
            cached_data = non_blocking_cache_dict.get(cache_key) if cache_key is not None else None
            fingerprint = request_fingerprint(self.client, request_kwargs, generation_count) if non_blocking else None
            if cached_data and (not non_blocking or cached_data["request"] != fingerprint):
                del non_blocking_cache_dict[cache_key]
                log_msg("non_blocking_dropped", ids=", ".join(cached_data["task_ids"]))
                cached_data = None

            if cached_data:
                task_ids = cached_data["task_ids"]
                results = await self._collect_pending_tasks(task_ids)
                if isinstance(results, dict):
                    return results
                del non_blocking_cache_dict[cache_key]
                successful, failures = results
                if not self._should_skip_failure_log_before_raise(successful, failures):
                    for task_id, message in failures:
                        self._log_batch_task_failure(message, task_id)
                if not successful:
                    if failures:
                        task_id, message = failures[0]
                        self._create_failure_json(message, task_id=task_id)
                    else:
                        self._create_failure_json(get_text("err_batch_fail_all"))
                return successful

            if non_blocking:
                tasks = await self._create_tasks(model_name, content, request_kwargs, generation_count)
                if not tasks:
                    return []
                task_ids = [task.id for task in tasks]
                non_blocking_cache_dict[cache_key] = {"task_ids": task_ids, "request": fingerprint}
                self._notify_tasks_created(on_tasks_created, tasks)
                send_node_text(
                    self.node_id, get_text("progress_non_blocking_submitted", count=len(task_ids)), self.ps_instance
                )
                return self._pending_state(task_ids, "submitted")

        tasks_to_poll = await self._create_tasks(model_name, content, request_kwargs, generation_count)
        if not tasks_to_poll:
            return []
        self._notify_tasks_created(on_tasks_created, tasks_to_poll)

        poll_interval = SEEDANCE_POLL_SECONDS if poll_interval is None else poll_interval

        est_resolution = resolution
        if extra_api_params and extra_api_params.get("draft"):
            est_resolution = "480p"

        try:
            estimated_single_task_time, method_key = await wait_interruptible(
                _get_api_estimated_time_async(
                    ark_client, model_name, estimation_duration, est_resolution, content=content
                )
            )
        except comfy.model_management.InterruptProcessingException:
            await self._cancel_tasks([task.id for task in tasks_to_poll])
            raise
        if estimated_single_task_time <= 0:
            estimated_single_task_time = 1

        method_name = get_text(method_key)
        if tasks_to_poll:
            log_msg("task_submitted_est", time=estimated_single_task_time, method=method_name)

        if generation_count == 1 and tasks_to_poll:
            log_msg("task_info_simple", task_id=tasks_to_poll[0].id, model=model_name)

        successful_tasks, failed_tasks_info = await self._poll_tasks(
            tasks_to_poll, generation_count, poll_interval, estimated_single_task_time
        )
        return self._finish_batch(tasks_to_poll, successful_tasks, failed_tasks_info, generation_count)

    def _pending_cache_key(self):
        if not self.node_id or not is_local_single_user():
            return None
        return (self.node_id, *client_owner(self.client), workflow_client_id(self.ps_instance))

    @staticmethod
    def _notify_tasks_created(callback, tasks):
        if callback:
            try:
                callback(tasks)
            except Exception as error:
                log_msg("err_on_tasks_created", e=type(error).__name__)

    @staticmethod
    def _pending_state(task_ids, status):
        return {"non_blocking": True, "status": status, "task_ids": task_ids, "pending_count": len(task_ids)}

    async def _collect_pending_tasks(self, task_ids):
        """Keep polling handles until every task has a known outcome."""
        log_msg("check_status", count=len(task_ids))
        comfy.model_management.throw_exception_if_processing_interrupted()
        get_task = self.ark_client.content_generation.tasks.get
        results = await wait_interruptible(
            asyncio.gather(
                *(asyncio.to_thread(get_task, task_id=task_id) for task_id in task_ids), return_exceptions=True
            )
        )
        # A fast response may arrive before the next interrupt poll. Keep the
        # cache intact if Stop was pressed so a requeue collects the same tasks.
        comfy.model_management.throw_exception_if_processing_interrupted()
        successful_tasks, failures, pending = [], [], []
        for task_id, result in zip(task_ids, results, strict=True):
            if isinstance(result, comfy.model_management.InterruptProcessingException):
                raise result
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                if poll_error_is_permanent(result):
                    failures.append((task_id, format_api_error(result)))
                else:
                    pending.append((task_id, "unknown"))
                continue
            status = getattr(result, "status", None)
            if status == "succeeded":
                successful_tasks.append(result)
            elif status in FAILED_TASK_STATUSES:
                failures.append(_failed_task_info(task_id, result))
            else:
                pending.append((task_id, status if status in ("queued", "running") else "unknown"))

        if pending:
            send_node_text(
                self.node_id, get_text("progress_non_blocking_pending", count=len(pending)), self.ps_instance
            )
            return self._pending_state([task_id for task_id, _ in pending], pending[0][1])
        return successful_tasks, failures

    async def _create_tasks(self, model_name, content, request_kwargs, generation_count):
        """Create the batch's tasks; returns the created ones ([] when every creation failed and errors are ignored)."""
        if generation_count > 1:
            log_msg("batch_submit_start", count=generation_count, model=model_name)

        is_multi_content = isinstance(content, list) and len(content) > 0 and isinstance(content[0], list)

        requests = []
        for i in range(generation_count):
            task_kwargs = request_kwargs.copy()
            # Same seed, same prompt: the tasks would be near-duplicates. Offset a
            # fixed seed per task like Seedream does; -1 (random) and no seed stay as is.
            seed = task_kwargs.get("seed")
            if generation_count > 1 and isinstance(seed, int) and seed >= 0:
                task_kwargs["seed"] = (seed + i) % (VIDEO_MAX_SEED + 1)
            if is_multi_content:
                task_kwargs["content"] = content[i % len(content)]
            if "seedance-2-" in str(model_name).lower():
                validate_seedance_request_size(task_kwargs)
            requests.append(task_kwargs)

        comfy.model_management.throw_exception_if_processing_interrupted()
        create = self.billed_ark.content_generation.tasks.create
        stop = threading.Event()
        results = await asyncio.gather(
            *(asyncio.to_thread(call_billed, create, _stop=stop, **kwargs) for kwargs in requests),
            return_exceptions=True,
        )

        # An interrupt during a rate-limit wait stops one creation; the others may have
        # created (and started billing) tasks, which are cancelled before re-raising.
        aborted = next(
            (res for res in results if isinstance(res, BaseException) and not isinstance(res, Exception)),
            None,
        )
        try:
            if aborted is not None:
                raise aborted
            # The SDK may have accepted tasks while Stop was pressed. Check
            # before returning a non-blocking handle or starting more work.
            comfy.model_management.throw_exception_if_processing_interrupted()
        except BaseException:
            log_msg("interrupted")
            await self._cancel_tasks([res.id for res in results if not isinstance(res, BaseException)])
            raise

        tasks_to_poll = []
        creation_errors = []
        creation_error_counts = {}

        for res in results:
            if isinstance(res, Exception):
                creation_errors.append(res)
                err_text = format_api_error(res)
                if err_text.startswith("[BytePlus] "):
                    err_text = err_text[11:]

                creation_error_counts[err_text] = creation_error_counts.get(err_text, 0) + 1
            else:
                tasks_to_poll.append(res)

        failed_count = len(creation_errors)
        created_count = len(tasks_to_poll)

        if generation_count > 1:
            log_msg(
                "batch_submit_result",
                created=created_count,
                failed=failed_count,
            )
            if failed_count > 0 and created_count > 0:
                log_msg("batch_failed_summary", count=failed_count)
                for err_msg, count in creation_error_counts.items():
                    log_msg("batch_failed_reason", msg=err_msg, count=count)

        if not tasks_to_poll:
            final_error_msg = get_text("err_batch_fail_all")
            if creation_errors:
                final_error_msg = format_api_error(creation_errors[0])
            self._create_failure_json(final_error_msg)
            return []
        return tasks_to_poll

    async def _poll_tasks(self, tasks_to_poll, generation_count, poll_interval, estimated_single_task_time):
        """Poll until every task has finished: (succeeded tasks, failure infos); cancels them on interrupt."""
        ark_client = self.ark_client
        ps_instance = self.ps_instance
        node_id = self.node_id

        accumulated_running_time = 0.0
        max_concurrency_seen = 0
        running_task_start_times = {}
        last_loop_time = time.time()
        extra_tail_seconds = poll_interval
        extended_est_total = estimated_single_task_time + extra_tail_seconds
        extended_est_applied = False

        successful_tasks = []
        failed_tasks_info = []
        tasks_to_poll_ids = [t.id for t in tasks_to_poll]
        total_tasks_count = len(tasks_to_poll_ids)
        poll_errors = {}  # failed polls in a row, per task
        poll_started = time.time()

        try:
            while tasks_to_poll_ids:
                now = time.time()
                loop_delta = now - last_loop_time
                last_loop_time = now

                comfy.model_management.throw_exception_if_processing_interrupted()

                get_coroutines = [
                    asyncio.to_thread(ark_client.content_generation.tasks.get, task_id=tid) for tid in tasks_to_poll_ids
                ]
                results = await wait_interruptible(asyncio.gather(*get_coroutines, return_exceptions=True))

                next_poll_ids = []
                current_running_ids = []
                current_queued_count = 0
                single_task_status_for_display = "queued"

                for i, res in enumerate(results):
                    current_task_id = tasks_to_poll_ids[i]
                    if isinstance(res, BaseException) and not isinstance(res, Exception):
                        raise res
                    if isinstance(res, Exception):
                        # Transient errors are retried; a permanent one (revoked key,
                        # unknown or expired task) or too many in a row end the wait,
                        # instead of polling until the user interrupts.
                        poll_errors[current_task_id] = poll_errors.get(current_task_id, 0) + 1
                        if poll_failure_is_final(res, poll_errors[current_task_id], SEEDANCE_MAX_POLL_ERRORS):
                            running_task_start_times.pop(current_task_id, None)
                            lost = get_text(
                                "err_task_poll_failed",
                                task_id=current_task_id,
                                count=poll_errors[current_task_id],
                                reason=format_api_error(res),
                            )
                            failed_tasks_info.append((current_task_id, lost))
                            continue
                        next_poll_ids.append(current_task_id)
                        current_queued_count += 1
                        single_task_status_for_display = "unknown"
                    else:
                        poll_errors.pop(current_task_id, None)
                        if res.status == "succeeded":
                            successful_tasks.append(res)
                            if current_task_id in running_task_start_times:
                                del running_task_start_times[current_task_id]
                        elif res.status in FAILED_TASK_STATUSES:
                            if current_task_id in running_task_start_times:
                                del running_task_start_times[current_task_id]

                            failed_tasks_info.append(_failed_task_info(current_task_id, res))
                        else:
                            next_poll_ids.append(current_task_id)
                            if res.status == "running":
                                current_running_ids.append(current_task_id)
                                if current_task_id not in running_task_start_times:
                                    running_task_start_times[current_task_id] = now
                            else:
                                current_queued_count += 1
                                single_task_status_for_display = res.status

                tasks_to_poll_ids = next_poll_ids

                if not tasks_to_poll_ids:
                    break

                running_count = len(current_running_ids)

                if running_count > max_concurrency_seen:
                    max_concurrency_seen = running_count

                if running_count > 0:
                    accumulated_running_time += loop_delta

                    if generation_count == 1:
                        if not extended_est_applied:
                            current_max = int(estimated_single_task_time)
                            if accumulated_running_time >= 0.95 * estimated_single_task_time:
                                extended_est_applied = True
                        if extended_est_applied:
                            if accumulated_running_time > extended_est_total:
                                extended_est_total = accumulated_running_time + extra_tail_seconds
                            current_max = int(extended_est_total)
                        else:
                            if accumulated_running_time > current_max:
                                current_max = int(accumulated_running_time)
                    else:
                        running_remainings = []
                        for tid in current_running_ids:
                            start_ts = running_task_start_times.get(tid, now)
                            elapsed_for_task = now - start_ts
                            rem = max(1.0, estimated_single_task_time - elapsed_for_task)
                            running_remainings.append(rem)

                        max_running_rem = max(running_remainings) if running_remainings else estimated_single_task_time
                        effective_concurrency = max(max_concurrency_seen, 1)
                        queue_est_time = (current_queued_count * estimated_single_task_time) / effective_concurrency

                        future_est = max_running_rem + queue_est_time
                        current_max = int(accumulated_running_time + future_est)

                    _update_node_progress(
                        node_id,
                        int(accumulated_running_time),
                        current_max,
                        ps_instance,
                    )

                    print(
                        _poll_console_text(
                            generation_count,
                            tasks_to_poll_ids,
                            len(successful_tasks) + len(failed_tasks_info),
                            total_tasks_count,
                            running_count,
                            current_queued_count,
                            int(accumulated_running_time),
                            current_max,
                        ),
                        end="\r",
                    )
                else:
                    print(
                        _poll_console_text(
                            generation_count,
                            tasks_to_poll_ids,
                            len(successful_tasks) + len(failed_tasks_info),
                            total_tasks_count,
                            0,
                            current_queued_count,
                            int(accumulated_running_time),
                            None,
                            single_task_status_for_display,
                        ),
                        end="\r",
                    )

                # Status on the node itself: queued tasks show no progress bar, and
                # the Flex tier can queue for hours.
                remaining_seconds = int(current_max - accumulated_running_time) if running_count > 0 else 0
                send_node_text(
                    node_id,
                    _poll_node_status_text(
                        running_count,
                        current_queued_count,
                        len(successful_tasks) + len(failed_tasks_info),
                        total_tasks_count,
                        int(time.time() - poll_started),
                        remaining_seconds,
                    ),
                    ps_instance,
                )

                await asyncio.sleep(poll_interval)

        except comfy.model_management.InterruptProcessingException:
            log_msg("interrupted")
            await self._cancel_tasks(tasks_to_poll_ids)
            raise

        finally:
            print()
            _finish_node_progress(node_id, ps_instance)

        return successful_tasks, failed_tasks_info

    def _finish_batch(self, tasks_to_poll, successful_tasks, failed_tasks_info, generation_count):
        if not self._should_skip_failure_log_before_raise(successful_tasks, failed_tasks_info):
            for tid, error_msg in failed_tasks_info:
                self._log_batch_task_failure(error_msg, tid)

        if generation_count == 1:
            if successful_tasks:
                log_msg("task_finished_single")
        else:
            log_msg(
                "batch_finished_stats",
                success=len(successful_tasks),
                failed=len(failed_tasks_info),
            )

        if not successful_tasks:
            if failed_tasks_info:
                first_tid, first_msg = failed_tasks_info[0]
                self._create_failure_json(first_msg, task_id=first_tid)
            else:
                self._create_failure_json(get_text("err_batch_fail_all"))

        submission_order = {task.id: index for index, task in enumerate(tasks_to_poll)}
        successful_tasks.sort(key=lambda task: submission_order.get(task.id, len(submission_order)))
        return successful_tasks

    async def run_parallel_requests(self, generation_count, request_func, **kwargs):
        """
        Run image requests concurrently via request_func and collect results.

        request_func: async function(index, session) -> (result_tensor, result_metadata)
        """
        async with public_download_session() as session:
            # An interrupt cancels the other requests and is re-raised; other errors are collected.
            results = await gather_cancelling(
                [request_func(i, session) for i in range(generation_count)],
                return_exceptions=True,
            )

        valid_results = []
        error_counts = {}
        first_exception = None

        for res in results:
            if isinstance(res, BaseException):
                msg = str(res)
                prefix = "[BytePlus] "
                if msg.startswith(prefix):
                    msg = msg[len(prefix) :]

                error_counts[msg] = error_counts.get(msg, 0) + 1
                if first_exception is None:
                    first_exception = res
            else:
                valid_results.append(res)

        if generation_count > 1:
            log_msg(
                "batch_finished_stats",
                success=len(valid_results),
                failed=sum(error_counts.values()),
            )
            if error_counts:
                log_msg("batch_failed_summary", count=sum(error_counts.values()))
                for msg, count in error_counts.items():
                    log_msg("batch_failed_reason", msg=msg, count=count)

        if not valid_results:
            if self.ignore_errors:
                msg = format_api_error(first_exception) if first_exception else get_text("err_batch_fail_all")
                self._create_failure_json(msg)
                return [], []

            if generation_count > 1:
                log_msg("err_batch_fail_all")
            if first_exception:
                raise first_exception
            raise BytePlusException(get_text("err_batch_fail_all"))

        valid_results.sort(key=lambda x: x[1].get("batch_index", 0))

        tensors = [r[0] for r in valid_results]
        metadata = [r[1] for r in valid_results]

        return tensors, metadata

    async def stream_generation_helper(
        self,
        session,
        ark_client,
        kwargs,
        idx,
        enable_group_generation,
        generation_count,
        partial_failures=None,
        stop=None,
    ):
        """
        Handle a streaming image request and its events.
        partial_failures: optional list; each image_generation.partial_failed
        event is appended as {"batch_index", "index", "code", "message"}.
        """
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        if stop is None:
            stop = threading.Event()

        def _producer_thread():
            try:
                kwargs["stream"] = True
                stream = call_billed(ark_client.images.generate, _stop=stop, **kwargs)

                for event in stream:
                    if stop.is_set():
                        close = getattr(stream, "close", None)
                        if callable(close):
                            close()
                        break
                    if event is None:
                        continue

                    if event.type == "image_generation.partial_succeeded":
                        b64_json = getattr(event, "b64_json", None)
                        if event.error is None and b64_json:
                            data = {
                                "type": "b64_image",
                                "b64_json": b64_json,
                                "index": event.image_index + 1,
                                "size": getattr(event, "size", None),
                            }
                            loop.call_soon_threadsafe(queue.put_nowait, data)

                    elif event.type == "image_generation.partial_failed":
                        error_msg = event.error.message if event.error else "Unknown Error"
                        if partial_failures is not None:
                            partial_failures.append(
                                {
                                    "batch_index": idx,
                                    "index": event.image_index + 1,
                                    "code": getattr(event.error, "code", None),
                                    "message": error_msg,
                                }
                            )
                        loop.call_soon_threadsafe(
                            queue.put_nowait,
                            {
                                "type": "log",
                                "key": "stream_partial_fail",
                                "kwargs": {
                                    "index": event.image_index + 1,
                                    "msg": error_msg,
                                },
                            },
                        )
                        if event.error and hasattr(event.error, "code") and event.error.code == "InternalServiceError":
                            raise BytePlusException(f"Critical API Error: {event.error.message}")

                    elif event.type == "image_generation.completed":
                        loop.call_soon_threadsafe(
                            queue.put_nowait,
                            {
                                "type": "completed",
                                # SDK model -> dict, so the node's response JSON can be serialized
                                "usage": (
                                    event.usage.model_dump() if hasattr(event.usage, "model_dump") else event.usage
                                ),
                                "model": event.model,
                                "created": event.created,
                            },
                        )

            except comfy.model_management.InterruptProcessingException:
                loop.call_soon_threadsafe(queue.put_nowait, {"type": "interrupted"})
            except Exception as e:
                loop.call_soon_threadsafe(queue.put_nowait, {"type": "error", "error": e})
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, {"type": "done"})

        asyncio.create_task(asyncio.to_thread(_producer_thread))

        decode_tasks = []
        final_metadata = {
            "batch_index": idx,
            "created": int(time.time()),
            "usage": {},
            "images": [],
        }

        try:
            while True:
                comfy.model_management.throw_exception_if_processing_interrupted()

                item = await wait_interruptible(queue.get())

                if item["type"] == "done":
                    break
                elif item["type"] == "interrupted":
                    raise comfy.model_management.InterruptProcessingException()
                elif item["type"] == "error":
                    raise BytePlusException(format_api_error(item["error"]))
                elif item["type"] == "log":
                    if enable_group_generation and generation_count == 1:
                        key = item.get("key")
                        log_kwargs = item.get("kwargs", {})
                        log_msg(key, **log_kwargs)
                elif item["type"] == "b64_image":
                    idx_in_group = item["index"]
                    b64_json = item.get("b64_json")
                    if b64_json:
                        if enable_group_generation and generation_count == 1:
                            log_msg("stream_recv_image", index=idx_in_group)

                        async def _decode_b64_wrapper(d_idx, d_b64, d_size):
                            tensor = await b64_image_to_tensor_async(d_b64)
                            return (d_idx, tensor, d_size)

                        decode_tasks.append(
                            asyncio.create_task(_decode_b64_wrapper(idx_in_group, b64_json, item.get("size")))
                        )
                elif item["type"] == "completed":
                    final_metadata["usage"] = item["usage"]
                    if "model" in item:
                        final_metadata["model"] = item["model"]
                    if "created" in item:
                        final_metadata["created"] = item["created"]

            if not decode_tasks:
                raise BytePlusException(get_text("err_batch_fail_all"))

            results = await asyncio.gather(*decode_tasks)
            valid_results = [r for r in results if r[1] is not None]

            if not valid_results:
                raise BytePlusException(get_text("err_download_img"))

            valid_results.sort(key=lambda x: x[0])

            output_tensors = []
            for v_idx, tensor, size in valid_results:
                output_tensors.append(tensor)
                final_metadata["images"].append({"index": v_idx, "size": size, "source": "b64_json"})

            return safe_cat_tensors(output_tensors), final_metadata

        except (comfy.model_management.InterruptProcessingException, asyncio.CancelledError):
            stop.set()
            raise
        except Exception as e:
            raise BytePlusException(str(e)) from e


class BytePlusVisualExecutor:
    """
    Runs visual understanding requests (Responses API).
    """

    def __init__(self, client):
        self.client = client
        self.ark_client = billed_ark(client)  # responses only: no automatic retries
        self.api_key = client.api_key
        self._results_cache = {}

    async def create_response_task(self, payload):
        """
        Create a response (non-streaming).
        """
        payload["stream"] = False

        log_msg("visual_task_created")
        task_id = "N/A"

        try:
            response = await call_billed_interruptible(self.ark_client.responses.create, **payload)

            task_id = getattr(response, "id", "N/A")
            self._results_cache[task_id] = response

            log_msg("visual_task_complete", id=task_id)
            return task_id

        except Exception as e:
            formatted_error = format_api_error(e)
            log_msg(
                "visual_task_failed",
                id=task_id,
                msg=formatted_error,
            )
            raise BytePlusException(formatted_error) from e

    async def poll_response_result(self, task_id):
        """
        Fetch the response result.
        """
        try:
            if task_id in self._results_cache:
                response = self._results_cache.pop(task_id)
                if hasattr(response, "model_dump"):
                    return response.model_dump()
                else:
                    return response.dict()

            raise BytePlusException(f"Task result not found for ID: {task_id}")
        except Exception as e:
            formatted_error = format_api_error(e)
            log_msg(
                "visual_task_failed",
                id=task_id,
                msg=formatted_error,
            )
            raise BytePlusException(formatted_error) from e

    async def stream_response_task(self, payload, is_single_node=True):
        """
        Create a streaming response and handle its events.
        """
        payload["stream"] = True

        log_msg("visual_stream_start")

        full_content = ""
        final_json = {}

        # Short task label to tell concurrent streams apart in the console
        task_short_id = "Main"
        if "previous_response_id" in payload:
            task_short_id = str(payload["previous_response_id"])[-4:]
        else:
            task_short_id = f"{random.randint(1000, 9999)}"

        line_buffer = ""

        def _print_chunk(text):
            if is_single_node:
                print(text, end="", flush=True)
                return

            nonlocal line_buffer
            line_buffer += text
            if "\n" in line_buffer:
                lines = line_buffer.split("\n")
                # Print all complete lines; keep the trailing partial line
                for line in lines[:-1]:
                    print(f"\033[94m[Visual-{task_short_id}]\033[0m {line}")
                line_buffer = lines[-1]

        stop = threading.Event()  # set when the node is interrupted

        def _run_stream():
            nonlocal full_content, final_json
            try:
                stream = call_billed(self.ark_client.responses.create, _stop=stop, **payload)

                for event in stream:
                    if stop.is_set():
                        close = getattr(stream, "close", None)
                        if callable(close):
                            close()
                        break
                    if isinstance(event, ResponseReasoningSummaryTextDeltaEvent):
                        delta = event.delta
                        if delta:
                            _print_chunk(delta)

                    if ResponseReasoningTextDeltaEvent and isinstance(event, ResponseReasoningTextDeltaEvent):
                        delta = event.delta
                        if delta:
                            _print_chunk(delta)

                    if isinstance(event, ResponseOutputItemAddedEvent):
                        pass

                    if isinstance(event, ResponseTextDeltaEvent):
                        delta = event.delta
                        if delta:
                            _print_chunk(delta)
                            full_content += delta

                    if isinstance(event, ResponseTextDoneEvent):
                        if not is_single_node and line_buffer:
                            print(f"\033[94m[Visual-{task_short_id}]\033[0m {line_buffer}")
                        elif is_single_node:
                            print("")

                    if isinstance(event, ResponseCompletedEvent):
                        if hasattr(event.response, "model_dump"):
                            final_json = event.response.model_dump()
                        else:
                            final_json = event.response.dict()

            except Exception as e:
                formatted_error = format_api_error(e)
                log_msg(
                    "visual_task_failed",
                    id=task_short_id,
                    msg=formatted_error,
                )
                raise BytePlusException(formatted_error) from e

        try:
            await wait_interruptible(asyncio.to_thread(_run_stream))
        except (comfy.model_management.InterruptProcessingException, asyncio.CancelledError):
            stop.set()
            raise

        if not final_json:
            final_json = {"status": "completed (stream)", "output": full_content}

        return full_content, json.dumps(final_json, indent=2, ensure_ascii=False)
