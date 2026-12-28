import asyncio
import hashlib
import threading
import time
import math
import json
import random
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from byteplussdkarkruntime.types.responses.response_completed_event import ResponseCompletedEvent
from byteplussdkarkruntime.types.responses.response_reasoning_summary_text_delta_event import (
    ResponseReasoningSummaryTextDeltaEvent,
)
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
from .core_style import checked_generation_count
from .nodes_shared import (
    BytePlusException,
    billed_ark,
    call_billed,
    call_billed_interruptible,
    client_owner,
    finish_cleanup,
    format_api_error,
    plain_api_error,
    submitted_task_id,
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
from .ark_tasks import (
    FAILED_TASK_STATUSES,
    known_task_status,
    poll_error_is_permanent,
    poll_failure_is_final,
    task_identity_matches,
)
from .constants import SEEDANCE_REQUEST_MAX_BYTES, VIDEO_MAX_SEED
from .models_config import VIDEO_MODEL_MAP, VIDEO_2_UI_OPTIONS
from .model_endpoints import canonical_model_id, request_model_id
from .utils_download import b64_image_to_tensor_async, public_download_session

# Seedance task polling: interval, and how many failed polls in a row are
# tolerated before a task is reported as lost (about 30 s of errors).
SEEDANCE_POLL_SECONDS = 2
SEEDANCE_MAX_POLL_ERRORS = 15
_NON_BLOCKING_TASK_LOCKS: dict = {}


def _task_error(task, fallback):
    """A failed task's error with its code when it has one (better messages), else the text."""
    error = getattr(task, "error", None)
    code = error.get("code") if isinstance(error, dict) else getattr(error, "code", None)
    if isinstance(code, str) and code:
        return {"code": code, "message": fallback}
    return fallback


def _task_fail_reason(task):
    """The reason a task that ended unsuccessfully gives, else its status."""
    error = getattr(task, "error", None)
    message = error.get("message") if isinstance(error, dict) else getattr(error, "message", error)
    if message and str(message).strip():
        return str(message)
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


@dataclass(frozen=True)
class LocalVideoReference:
    """Content identity for requeue. Only a new submission needs a temporary URL."""

    identity: str | None
    upload: Callable[[], Awaitable[str]]

    async def resolve(self):
        return {"type": "video_url", "video_url": {"url": await self.upload()}, "role": "reference_video"}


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


def _filter_timings(points):
    """Drop outliers, retaining a constant sample when its standard deviation is zero."""
    mean = sum(t for _, t in points) / len(points)
    threshold = OUTLIER_STD_DEV_FACTOR * math.sqrt(sum((t - mean) ** 2 for _, t in points) / len(points))
    return [(d, t) for d, t in points if not threshold or abs(t - mean) < threshold]


async def _get_api_estimated_time_async(
    ark_client, model_name: str, duration: int, resolution: str, content=None, *, history_data=None, history_model=None
) -> tuple[float, str]:
    """Estimate duration and optionally report the same history sample to Progress Test."""
    model_id = VIDEO_MODEL_MAP.get(model_name, model_name).lower()
    is_seedance2 = model_name in VIDEO_2_UI_OPTIONS or "seedance-2-" in model_id
    has_video = is_seedance2 and _contains_reference_video(content)
    with_video_rate: float = {"4k": 90, "1080p": 60, "720p": 40, "480p": 20}.get(str(resolution).lower(), 40)
    if is_seedance2:
        if "fast" in model_id:
            with_video_rate /= 2
        fallback_rate = with_video_rate if has_video else with_video_rate / 2
    else:
        fallback_rate = {"720p": 6, "480p": 3}.get(resolution, DEFAULT_FALLBACK_PER_SEC)
    fallback = int(duration) * fallback_rate + DEFAULT_FALLBACK_BASE, "est_fallback"
    try:
        resp = await asyncio.to_thread(
            ark_client.content_generation.tasks.list,
            status="succeeded",
            # History matches the exact submission route. Fallback rates use the catalog ID.
            model=history_model or model_name,
            page_size=HISTORY_PAGE_SIZE,
        )
    except Exception as error:
        if history_data is not None:
            history_data.append({"error": format_api_error(error)})
        return fallback

    items = getattr(resp, "items", None)
    if not isinstance(items, (list, tuple)):
        return fallback
    points = []
    for item in items:
        if getattr(item, "status", None) != "succeeded" or getattr(item, "resolution", None) != resolution:
            continue
        try:
            start, end = item.created_at, item.updated_at
            # Both timestamps use the same epoch. A local timezone offset cannot affect their difference.
            elapsed = float(end.timestamp() if hasattr(end, "timestamp") else end) - float(
                start.timestamp() if hasattr(start, "timestamp") else start
            )
            seconds = float(item.duration)
        except (AttributeError, TypeError, ValueError, OverflowError, OSError):
            continue
        if not (math.isfinite(elapsed) and elapsed > 0 and math.isfinite(seconds) and seconds > 0):
            continue
        if history_data is not None:
            history_data.append(
                {
                    "task_id": getattr(item, "id", None),
                    "req_duration": item.duration,
                    "actual_time": round(elapsed, 2),
                    "raw_diff": round(elapsed, 2),
                }
            )
        # History omits reference type. At the midpoint between the two expected rates, prefer video.
        if is_seedance2 and (elapsed / seconds >= 0.75 * with_video_rate) != has_video:
            continue
        points.append((seconds, elapsed))

    # History is optional. Even extreme values in a successful HTTP reply
    # must not interrupt collection of a task that has already been billed.
    try:
        return _estimate_from_samples(points, duration, fallback)
    except (ArithmeticError, ValueError):
        return fallback


def _estimate_from_samples(points, duration, fallback):
    if len(points) < MIN_DATA_POINTS:
        return fallback
    exact = [(d, t) for d, t in points if d == int(duration)]
    if len(exact) >= MIN_DATA_POINTS:
        filtered = _filter_timings(exact)
        if not filtered:
            return fallback
        historical = sum(t for _, t in filtered) / len(filtered)
        recent = exact[:RECENT_TASK_COUNT]
        recent_mean = sum(t for _, t in recent) / len(recent)
        if recent_mean > historical * RECENT_SPIKE_FACTOR:
            return int(recent_mean), "est_recent"
        return int(historical), "est_history"

    filtered = _filter_timings(points)
    if len(filtered) < MIN_DATA_POINTS:
        return fallback
    mean_x = sum(d for d, _ in filtered) / len(filtered)
    mean_y = sum(t for _, t in filtered) / len(filtered)
    variance = sum((d - mean_x) ** 2 for d, _ in filtered)
    if not variance:
        return fallback
    slope = sum((d - mean_x) * (t - mean_y) for d, t in filtered) / variance
    intercept = mean_y - slope * mean_x
    return int(max(intercept + slope * duration, intercept, DEFAULT_FALLBACK_BASE)), "est_regression"


# After this long the node status adds a hint (4K tasks and the Flex tier can take an hour or more).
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
            log_msg("err_task_fail_ignored", node_id=self.node_id or "N/A", msg=display_msg.removeprefix("[BytePlus] "))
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
                return False, plain_api_error(ex)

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
        *,
        deliver_pending=None,
    ):
        """
        Run a batch of video tasks: create, poll with progress estimates, handle errors.
        With several tasks, task i sends seed + i, so the videos differ.
        Succeeded tasks are returned in submission order (polling finds them in
        completion order).
        """
        ark_client = self.ark_client

        # Multiple pasted draft IDs each request a final. Only the widget count is bounded.
        if not (
            isinstance(content, list) and content and isinstance(content[0], list) and len(content) == generation_count
        ):
            generation_count = checked_generation_count(generation_count)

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
            local_keys = tuple(item.identity for item in content if isinstance(item, LocalVideoReference))
            fingerprint = None
            if non_blocking:
                # Keep the position of each connected clip. Compare its identity
                # separately so a failed read cannot look like a changed input.
                inputs = request_kwargs
                if local_keys:
                    inputs = dict(
                        request_kwargs,
                        content=[
                            {"connected_video": True} if isinstance(item, LocalVideoReference) else item
                            for item in content
                        ],
                    )
                fingerprint = request_fingerprint(self.client, inputs, generation_count)

            matching = cached_data and non_blocking and cached_data["request"] == fingerprint
            if matching and local_keys:
                prior_keys = cached_data["videos"]
                if None in local_keys or None in prior_keys:
                    raise BytePlusException(
                        get_text("err_pending_video_unknown", ids=", ".join(cached_data["task_ids"]))
                    )
                matching = prior_keys == local_keys
            if matching:
                task_ids = cached_data["task_ids"]
                results = await self._collect_pending_tasks(task_ids)
                if results is None:  # A blocked sibling can retry an inconclusive lookup.
                    return []
                if isinstance(results, dict):
                    return results
                if results[0] and deliver_pending is not None:
                    # A successful status is not delivery. Leave the handles available
                    # after Stop or an incomplete download, still under the session lock.
                    output, complete = await deliver_pending(self._finish_batch(*results))
                    if complete:
                        del non_blocking_cache_dict[cache_key]
                    return output
                del non_blocking_cache_dict[cache_key]
                return self._finish_batch(*results)

            if non_blocking:
                if local_keys:
                    content = [
                        await item.resolve() if isinstance(item, LocalVideoReference) else item for item in content
                    ]
                    request_kwargs["content"] = content
                tasks = await self._create_tasks(model_name, content, request_kwargs, generation_count)
                if not tasks:
                    return []
                task_ids = [task.id for task in tasks]
                if cached_data:
                    log_msg("non_blocking_dropped", ids=", ".join(cached_data["task_ids"]))
                non_blocking_cache_dict[cache_key] = {
                    "task_ids": task_ids,
                    "request": fingerprint,
                    "videos": local_keys,
                }
                self._notify_tasks_created(on_tasks_created, tasks)
                send_node_text(
                    self.node_id, get_text("progress_non_blocking_submitted", count=len(task_ids)), self.ps_instance
                )
                return self._pending_state(task_ids, "submitted")

            if cached_data:
                del non_blocking_cache_dict[cache_key]
                log_msg("non_blocking_dropped", ids=", ".join(cached_data["task_ids"]))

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
                    ark_client,
                    model_name,
                    estimation_duration,
                    est_resolution,
                    content=content,
                    history_model=request_model,
                )
            )
        except (comfy.model_management.InterruptProcessingException, asyncio.CancelledError):
            await finish_cleanup(self._cancel_tasks([task.id for task in tasks_to_poll]))
            raise
        if estimated_single_task_time <= 0:
            estimated_single_task_time = 1

        method_name = get_text(method_key)
        log_msg("task_submitted_est", time=estimated_single_task_time, method=method_name)
        if generation_count == 1:
            log_msg("task_info_simple", task_id=tasks_to_poll[0].id, model=model_name)

        successful_tasks, failed_tasks_info = await self._poll_tasks(
            tasks_to_poll, generation_count, poll_interval, estimated_single_task_time
        )
        return self._finish_batch(successful_tasks, failed_tasks_info, generation_count)

    def _pending_cache_key(self):
        # A browser chooses its own client ID. Only use it to separate local workflows.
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

    async def _lookup_tasks(self, task_ids):
        """Return each status or lookup error alongside its ID in submission order."""
        comfy.model_management.throw_exception_if_processing_interrupted()
        get_task = self.ark_client.content_generation.tasks.get

        def lookup(task_id):
            task = get_task(task_id=task_id)
            if not known_task_status(task):
                raise BytePlusException(plain_text("err_task_status_unavailable"))
            if getattr(task, "id", None) is None:
                # A lookup may omit the echo. Preserve the ID for draft and download recovery.
                task.id = task_id
            return task

        calls = (asyncio.to_thread(lookup, task_id) for task_id in task_ids)
        results = await wait_interruptible(asyncio.gather(*calls, return_exceptions=True))
        return zip(task_ids, results, strict=True)

    async def _collect_pending_tasks(self, task_ids):
        """Keep polling handles until every task has a known outcome."""
        log_msg("check_status", count=len(task_ids))
        results = await self._lookup_tasks(task_ids)
        # A fast lookup can finish between Stop checks. Leave accepted handles in the cache.
        comfy.model_management.throw_exception_if_processing_interrupted()
        successful_tasks, failures, pending = [], [], []
        for task_id, result in results:
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                if getattr(result, "status_code", None) in (401, 403):
                    # A denied read tells us nothing about whether the paid task finished.
                    self._create_failure_json(format_api_error(result), task_id)
                    return None
                if poll_error_is_permanent(result):
                    failures.append((task_id, format_api_error(result)))
                else:
                    pending.append((task_id, "unknown"))
                continue
            if not task_identity_matches(result, task_id):
                self._create_failure_json(get_text("err_task_identity_mismatch", task_id=task_id), task_id)
                return None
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
            requests.append(task_kwargs)

        if requests and "seedance-2-" in str(model_name).lower():
            # Shared content differs only by seed. Among nonnegative integers the largest
            # has the longest JSON encoding, including when the sequence wraps to zero.
            if is_multi_content:
                for request in requests:
                    validate_seedance_request_size(request)
            else:
                validate_seedance_request_size(max(requests, key=lambda req: req.get("seed") or 0))

        comfy.model_management.throw_exception_if_processing_interrupted()
        create = self.billed_ark.content_generation.tasks.create
        stop = threading.Event()
        creation = asyncio.gather(
            *(asyncio.to_thread(call_billed, create, _stop=stop, **kwargs) for kwargs in requests),
            return_exceptions=True,
        )

        try:
            # Cancelling a coroutine cannot stop an SDK thread. Keep its result
            # available so any late task acceptance can still be cancelled.
            results = await asyncio.shield(creation)
            for result in results:
                if isinstance(result, BaseException) and not isinstance(result, Exception):
                    raise result
            # The SDK may have accepted tasks while Stop was pressed. Check
            # before returning a non-blocking handle or starting more work.
            comfy.model_management.throw_exception_if_processing_interrupted()
        except BaseException:
            stop.set()
            log_msg("interrupted")
            results = await finish_cleanup(creation)
            accepted = [
                tid
                for res in results
                if not isinstance(res, BaseException) and (tid := submitted_task_id(res, self.client))
            ]
            await finish_cleanup(self._cancel_tasks(accepted))
            raise

        tasks_to_poll = []
        errors = {}
        for result in results:
            if isinstance(result, Exception):
                message = format_api_error(result)
            elif not submitted_task_id(result, self.client):
                message = get_text("err_task_acceptance_unknown")
            else:
                tasks_to_poll.append(result)
                continue
            errors[message] = errors.get(message, 0) + 1

        if generation_count > 1:
            failed = generation_count - len(tasks_to_poll)
            log_msg("batch_submit_result", created=len(tasks_to_poll), failed=failed)
            if errors and tasks_to_poll:
                log_msg("batch_failed_summary", count=failed)
                for message, count in errors.items():
                    log_msg("batch_failed_reason", msg=message.removeprefix("[BytePlus] "), count=count)

        if not tasks_to_poll:
            self._create_failure_json(next(iter(errors)) if errors else get_text("err_batch_fail_all"))
        return tasks_to_poll

    async def _poll_tasks(self, tasks_to_poll, generation_count, poll_interval, estimated_single_task_time):
        """Poll until every task has finished. Cancel outstanding tasks on interrupt."""
        pending = [task.id for task in tasks_to_poll]
        total = len(pending)
        succeeded, failures = {}, []
        poll_errors = {}  # consecutive errors per task
        started = {}
        poll_started = last_poll = time.monotonic()
        elapsed = 0.0
        peak_running = 0
        estimate = estimated_single_task_time
        extended_total = estimate + poll_interval

        try:
            while pending:
                now = time.monotonic()
                delta = now - last_poll
                last_poll = now
                waiting, running = [], []
                waiting_status = "queued"
                for task_id, result in await self._lookup_tasks(pending):
                    if isinstance(result, BaseException):
                        if not isinstance(result, Exception):
                            raise result
                        count = poll_errors.get(task_id, 0) + 1
                        poll_errors[task_id] = count
                        if poll_failure_is_final(result, count, SEEDANCE_MAX_POLL_ERRORS):
                            reason = get_text(
                                "err_task_poll_failed", task_id=task_id, count=count, reason=plain_api_error(result)
                            )
                            failures.append((task_id, reason))
                            continue
                        waiting_status = "unknown"
                    else:
                        poll_errors.pop(task_id, None)
                        if not task_identity_matches(result, task_id):
                            failures.append((task_id, get_text("err_task_identity_mismatch", task_id=task_id)))
                            continue
                        status = result.status
                        if status == "succeeded":
                            succeeded[task_id] = result
                            continue
                        if status in FAILED_TASK_STATUSES:
                            failures.append(_failed_task_info(task_id, result))
                            continue
                        if status == "running":
                            running.append(task_id)
                            started.setdefault(task_id, now)
                        else:
                            waiting_status = status
                    waiting.append(task_id)

                pending = waiting
                if not pending:
                    break
                done = total - len(pending)
                queued = len(pending) - len(running)
                current_max = None
                if running:
                    elapsed += delta
                    if generation_count == 1:
                        # Extend the estimate near completion and again when the task runs past it.
                        if elapsed >= 0.95 * estimate:
                            if elapsed > extended_total:
                                extended_total = elapsed + poll_interval
                            current_max = int(extended_total)
                        else:
                            current_max = int(estimate)
                    else:
                        peak_running = max(peak_running, len(running))
                        longest_remaining = max(1.0, estimate - (now - max(started[tid] for tid in running)))
                        current_max = int(elapsed + longest_remaining + queued * estimate / peak_running)
                    _update_node_progress(self.node_id, int(elapsed), current_max, self.ps_instance)

                print(
                    _poll_console_text(
                        generation_count,
                        pending,
                        done,
                        total,
                        len(running),
                        queued,
                        int(elapsed),
                        current_max,
                        waiting_status,
                    ),
                    end="\r",
                )
                send_node_text(
                    self.node_id,
                    _poll_node_status_text(
                        len(running),
                        queued,
                        done,
                        total,
                        int(time.monotonic() - poll_started),
                        int(current_max - elapsed) if current_max is not None else 0,
                    ),
                    self.ps_instance,
                )
                await asyncio.sleep(poll_interval)
        except (comfy.model_management.InterruptProcessingException, asyncio.CancelledError):
            log_msg("interrupted")
            await finish_cleanup(self._cancel_tasks(pending))
            raise
        finally:
            print()
            _finish_node_progress(self.node_id, self.ps_instance)
        return [succeeded[task.id] for task in tasks_to_poll if task.id in succeeded], failures

    def _finish_batch(self, successful_tasks, failed_tasks_info, generation_count=None):
        """Handle partial and total failures in both modes. Only blocking runs log polling stats."""
        # A single fatal failure is already shown in the node's popup.
        if self.ignore_errors or successful_tasks or len(failed_tasks_info) != 1:
            for tid, error_msg in failed_tasks_info:
                log_msg("err_task_fail_msg", tid=tid or "N/A", msg=error_msg)

        if generation_count == 1 and successful_tasks:
            log_msg("task_finished_single")
        elif generation_count and generation_count > 1:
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

        valid_results, errors = [], []
        for res in results:
            if isinstance(res, BaseException):
                errors.append(res)
            else:
                valid_results.append(res)

        if generation_count > 1:
            log_msg("batch_finished_stats", success=len(valid_results), failed=len(errors))
            if errors:
                log_msg("batch_failed_summary", count=len(errors))
                error_counts = Counter(str(error).removeprefix("[BytePlus] ") for error in errors)
                for msg, count in error_counts.items():
                    log_msg("batch_failed_reason", msg=msg, count=count)

        if not valid_results:
            if self.ignore_errors:
                msg = format_api_error(errors[0]) if errors else get_text("err_batch_fail_all")
                self._create_failure_json(msg)
                return [], []

            if generation_count > 1:
                log_msg("err_batch_fail_all")
            if errors:
                raise errors[0]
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
        partial_failures records provider errors and images that could not be decoded.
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

                    if event.type in ("image_generation.partial_succeeded", "image_generation.partial_failed"):
                        error = getattr(event, "error", None)
                        index = event.image_index + 1
                        if event.type == "image_generation.partial_failed" or error is not None:
                            code = getattr(error, "code", None)
                            message = error.message if error else "Unknown Error"
                            data = {"type": "failed", "index": index, "code": code, "message": message}
                        else:
                            data = {
                                "type": "b64_image",
                                "b64_json": getattr(event, "b64_json", None),
                                "index": index,
                                "size": getattr(event, "size", None),
                            }
                        loop.call_soon_threadsafe(queue.put_nowait, data)
                        if data.get("code") == "InternalServiceError":
                            raise BytePlusException(f"Critical API Error: {data['message']}")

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

        def record_failure(index, code, message):
            if partial_failures is not None:
                partial_failures.append({"batch_index": idx, "index": index, "code": code, "message": message})
            if enable_group_generation and generation_count == 1:
                log_msg("stream_partial_fail", index=index, msg=message)

        async def decode(item):
            tensor = await b64_image_to_tensor_async(item["b64_json"])
            return item["index"], tensor, item["size"]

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
                elif item["type"] == "failed":
                    record_failure(item["index"], item["code"], item["message"])
                elif item["type"] == "b64_image":
                    if enable_group_generation and generation_count == 1 and item["b64_json"]:
                        log_msg("stream_recv_image", index=item["index"])
                    decode_tasks.append(asyncio.create_task(decode(item)))
                elif item["type"] == "completed":
                    final_metadata["usage"] = item["usage"]
                    if "model" in item:
                        final_metadata["model"] = item["model"]
                    if "created" in item:
                        final_metadata["created"] = item["created"]

            if not decode_tasks:
                raise BytePlusException(get_text("err_batch_fail_all"))

            results = await wait_interruptible(asyncio.gather(*decode_tasks))
            comfy.model_management.throw_exception_if_processing_interrupted()
            output_tensors = []
            for index, tensor, size in sorted(results, key=lambda result: result[0]):
                if tensor is None:
                    record_failure(index, None, get_text("err_download_img"))
                    continue
                output_tensors.append(tensor)
                final_metadata["images"].append({"index": index, "size": size, "source": "b64_json"})

            if not output_tensors:
                raise BytePlusException(get_text("err_download_img"))
            return safe_cat_tensors(output_tensors), final_metadata

        except (comfy.model_management.InterruptProcessingException, asyncio.CancelledError):
            stop.set()
            raise
        except Exception as e:
            raise BytePlusException(str(e)) from e
        finally:
            # A stop or stream error can arrive before we reach the final gather.
            pending = [task for task in decode_tasks if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)


def _visual_error(task_id, error):
    message = format_api_error(error)
    log_msg("visual_task_failed", id=task_id, msg=message)
    return BytePlusException(message)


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

            task_id = submitted_task_id(response, self.client) or "N/A"
            self._results_cache[task_id] = response

            log_msg("visual_task_complete", id=task_id)
            return task_id

        except Exception as e:
            raise _visual_error(task_id, e) from e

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
            raise _visual_error(task_id, e) from e

    async def stream_response_task(self, payload, is_single_node=True):
        """
        Create a streaming response and handle its events.
        """
        payload["stream"] = True

        log_msg("visual_stream_start")

        output_chunks = []
        final_json = {}

        # Short task label to tell concurrent streams apart in the console
        if "previous_response_id" in payload:
            task_short_id = str(payload["previous_response_id"])[-4:]
        else:
            task_short_id = f"{random.randint(1000, 9999)}"

        line_chunks = []

        def _flush_line():
            print(f"\033[94m[Visual-{task_short_id}]\033[0m {''.join(line_chunks)}")
            line_chunks.clear()

        def _print_chunk(text):
            if is_single_node:
                print(text, end="", flush=True)
                return
            *lines, tail = text.split("\n")
            for line in lines:
                line_chunks.append(line)
                _flush_line()
            if tail:
                line_chunks.append(tail)

        stop = threading.Event()  # set when the node is interrupted

        def _run_stream():
            nonlocal final_json
            stream = None
            lifecycle = text_done = False
            try:
                stream = call_billed(self.ark_client.responses.create, _stop=stop, **payload)

                for event in stream:
                    if stop.is_set():
                        return
                    if isinstance(event, ResponseTextDeltaEvent):
                        if event.delta:
                            text_done = False
                            _print_chunk(event.delta)
                            output_chunks.append(event.delta)
                    elif isinstance(event, ResponseReasoningSummaryTextDeltaEvent) or (
                        ResponseReasoningTextDeltaEvent and isinstance(event, ResponseReasoningTextDeltaEvent)
                    ):
                        if event.delta:
                            _print_chunk(event.delta)
                    elif isinstance(event, ResponseTextDoneEvent):
                        text_done = True
                        if not is_single_node and line_chunks:
                            _flush_line()
                        elif is_single_node:
                            print("")
                    elif isinstance(event, ResponseCompletedEvent):
                        if hasattr(event.response, "model_dump"):
                            final_json = event.response.model_dump()
                        else:
                            final_json = event.response.dict()
                        # Do not turn a completed, billed result into a failure
                        # by reading past it on a connection that can still reset.
                        break
                    else:
                        kind = getattr(event, "type", None)
                        if kind in ("error", "response.failed", "response.incomplete"):
                            raise BytePlusException(get_text("seed_llm_incomplete"))
                        if kind in ("response.created", "response.in_progress"):
                            lifecycle = True

                # A text block may finish before the response fails. Only accept
                # text.done alone from streams without response lifecycle events.
                if not final_json and (lifecycle or not text_done):
                    raise BytePlusException(get_text("seed_llm_incomplete"))
            except (BytePlusException, comfy.model_management.InterruptProcessingException):
                raise
            except Exception as e:
                raise _visual_error(task_short_id, e) from e
            finally:
                close = getattr(stream, "close", None)
                if callable(close):
                    try:
                        close()
                    except comfy.model_management.InterruptProcessingException:
                        raise
                    except Exception as error:
                        log_msg("seed_llm_close_failed", e=type(error).__name__)

        try:
            await wait_interruptible(asyncio.to_thread(_run_stream))
        except (comfy.model_management.InterruptProcessingException, asyncio.CancelledError):
            stop.set()
            raise

        full_content = "".join(output_chunks)
        if not final_json:
            final_json = {"status": "completed (stream)", "output": full_content}

        return full_content, json.dumps(final_json, indent=2, ensure_ascii=False)
