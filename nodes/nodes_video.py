import os
import time
import random
import datetime
import asyncio
import json
import logging
import hashlib
import uuid
from functools import partial

import comfy.model_management
from server import PromptServer
import torch

from comfy_api.latest import InputImpl, io as comfy_io
from comfy_api.input_impl import VideoFromFile

from comfy_execution.graph_utils import ExecutionBlocker

from . import credentials
from .audio_utils import audio_to_wav_bytes as audio_to_wav_bytes, audio_waveform as audio_waveform
from .model_endpoints import request_model_id
from .nodes_shared import (
    GLOBAL_CATEGORY,
    LOG_PREFIX,
    _image_to_base64,
    _cache_upload,
    _reserve_upload,
    log_msg,
    get_text,
    is_resource_id,
    gather_cancelling,
    format_api_error,
    get_client,
    query_fingerprint,
    check_query_owner,
    comfy_storage_principal,
    encode_video_mp4,
    upload_bytes_to_comfy_storage,
    with_client,
    BytePlusException,
    get_node_count_in_workflow,
    extract_last_frame_tensor,
    safe_cat_tensors,
    sleep_interruptible,
    wait_interruptible,
)
from .constants import (
    VIDEO_MAX_SEED,
    VIDEO_TASK_LIST_MAX_PAGE,
    IMAGE_MIN_EDGE,
    IMAGE_MAX_EDGE,
    IMAGE_MIN_RATIO,
    IMAGE_MAX_RATIO,
    REF_IMAGE_MAX_SIZE_MB,
    REF_IMAGE_MAX_TOTAL_REQUEST_MB,
)
from .utils_download import (
    describe_download_error,
    download_video_to_temp,
    download_image_to_temp,
    public_download_session,
)

from .executor import (
    BytePlusGenerationExecutor,
    LocalVideoReference,
    _get_api_estimated_time_async,
    _update_node_progress,
    _finish_node_progress,
)
from .models_config import (
    QUERY_TASKS_MODEL_LIST,
    RETIRED_MODELS,
    VIDEO_1_UI_OPTIONS,
    VIDEO_2_UI_OPTIONS,
    VIDEO_MODEL_MAP,
    VIDEO_2_MODEL_RESOLUTIONS,
    VIDEO_2_MODEL_MAX_DURATIONS,
    SEEDANCE_DRAFT_FINAL_RESOLUTIONS,
    SEEDANCE_DRAFT_RESOLUTION,
)

logging.getLogger("byteplussdkarkruntime").setLevel(logging.ERROR)
logging.getLogger("httpx").setLevel(logging.ERROR)


def resolve_model_id(model_version: str) -> str:
    """
    Map the model name selected in the UI to its dated ModelArk model ID.
    """
    if model_version in VIDEO_MODEL_MAP:
        return VIDEO_MODEL_MAP[model_version]

    raise BytePlusException(get_text("err_model_not_supported", model=model_version))


def resolve_query_models(model_version: str, *, file_values=None) -> list:
    """Match the submission route for current names. Leave explicit IDs unchanged."""
    if model_version == "all":
        return [None]
    if model_version in RETIRED_MODELS:
        return [RETIRED_MODELS[model_version][0]]
    if model_version in VIDEO_MODEL_MAP:
        return [request_model_id(VIDEO_MODEL_MAP[model_version], file_values=file_values)]
    return [model_version]


def _video_routes(values):
    return tuple(
        credentials.get_setting(variable, file_values=values)
        for name, variable in credentials.ENDPOINT_VARS.items()
        if name.startswith("seedance_")
    )


def _fresh_video_query(values):
    # A linked selector is unknown until its dependency finishes. Bind both
    # possible overrides now and refresh on each run without writing NaN to JSON.
    return query_fingerprint(values, _video_routes(values)), uuid.uuid4().hex


def _query_target(node, client, model):
    if not is_resource_id(model, client):
        raise BytePlusException(get_text("err_query_model"))
    values = credentials.read_env_file()
    (target,) = resolve_query_models(model, file_values=values)
    check_query_owner(node, client, target, refresh_scope=_video_routes(values))
    return target


def _task_metadata(task):
    """A single malformed SDK record must not hide the other tasks or their paid media."""
    try:
        result = task.model_dump()
        for key in ("created_at", "updated_at"):
            if isinstance(result.get(key), datetime.datetime):
                result[key] = result[key].timestamp()
        json.dumps(result, allow_nan=False)
        return result
    except Exception as error:
        log_msg("err_check_status_batch", e=type(error).__name__)
        return {"id": getattr(task, "id", None)}


def _format_task_timestamps(result):
    for key in ("created_at", "updated_at"):
        stamp = result.get(key)
        if isinstance(stamp, (int, float)):
            try:
                result[key] = datetime.datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")
            except (ValueError, OverflowError, OSError):
                # Keep an unrepresentable provider timestamp without losing the task or its video.
                continue
    return result


NON_BLOCKING_TASK_CACHE: dict[tuple, dict] = {}
COMFY_VIDEO_UPLOAD_CACHE: dict[tuple, dict] = {}
# Comfy.org deletes uploads after about 24h; reuse links for half of that so a
# cached link never expires while ModelArk is still fetching it.
COMFY_VIDEO_UPLOAD_CACHE_TTL_SECONDS = 43200
COMFY_VIDEO_UPLOAD_CACHE_MAX_ENTRIES = 256


async def upload_video_to_comfy_storage(
    node_cls,
    video,
    *,
    unavailable_key,
    failed_key,
    max_bytes=None,
) -> str:
    """
    Upload a reference video to Comfy.org storage and return its public URL.

    Seedance only accepts reference videos as URLs, so local videos go through
    ComfyUI's API-node upload helper. That helper is internal to ComfyUI, needs
    a Comfy.org login or API key, and is missing when API nodes are disabled.
    The message keys name the bypass input of the calling node.
    """
    if max_bytes is not None and callable(getattr(video, "save_to", None)):
        # Measure what we actually send, after trimming, cropping or transcoding.
        comfy.model_management.throw_exception_if_processing_interrupted()
        try:
            data = await wait_interruptible(asyncio.to_thread(encode_video_mp4, video))
        except Exception as error:
            raise BytePlusException(get_text(failed_key, e=type(error).__name__)) from None
        if len(data) > max_bytes:
            raise BytePlusException(
                get_text(
                    "popup_ref_video_size_exceeded", max_mb=max_bytes / 1024**2, size_mb=f"{len(data) / 1024**2:.3f}"
                )
            )
        comfy.model_management.throw_exception_if_processing_interrupted()
        return await wait_interruptible(
            upload_bytes_to_comfy_storage(
                node_cls,
                data,
                "reference.mp4",
                "video/mp4",
                cache_kind="video",
                unavailable_key=unavailable_key,
                failed_key=failed_key,
            )
        )
    try:
        from comfy_api_nodes.util import upload_video_to_comfyapi
    except Exception as e:
        raise BytePlusException(get_text(unavailable_key, e=e)) from e
    try:
        return await upload_video_to_comfyapi(node_cls, video, wait_label=None)
    except comfy.model_management.InterruptProcessingException:
        raise
    except Exception as e:
        raise BytePlusException(get_text(failed_key, e=e)) from None


async def upload_videos_to_comfy_storage_cached(
    node_cls, videos, helper=None, *, unavailable_key, failed_key, defer=False, max_bytes=None
):
    """
    Upload local videos to Comfy.org storage, reusing links only for matching
    content and credentials. For non-blocking Seedance, defer uploads until
    the executor has checked for an existing task.
    """
    helper = helper or BytePlusVideoBase()

    async def upload(v, principal, content_key, done):
        cache_key = (principal, content_key, max_bytes) if principal is not None and content_key is not None else None
        async with _reserve_upload(cache_key):
            if cache_key and comfy_storage_principal(node_cls) != principal:
                cache_key = None
            link = helper._get_cached_comfy_video_url(cache_key)
            if link:
                log_msg("upload_ref_video_cache_hit")
            else:
                log_msg("upload_ref_video_start", done=done, pending=len(videos) - done)
                link = await upload_video_to_comfy_storage(
                    node_cls, v, unavailable_key=unavailable_key, failed_key=failed_key, max_bytes=max_bytes
                )
                if cache_key and comfy_storage_principal(node_cls) == principal:
                    helper._save_cached_comfy_video_url(cache_key, link)
                log_msg("upload_ref_video_done")
            return link

    items = []
    for i, video in enumerate(videos):
        principal = comfy_storage_principal(node_cls)
        key = None
        if defer or principal is not None:
            key = await wait_interruptible(asyncio.to_thread(helper._build_comfy_video_upload_cache_key, video))
        if defer:
            items.append(LocalVideoReference(key, partial(upload, video, principal, key, i)))
        else:
            items.append(await upload(video, principal, key, i))
    return items


def _parse_task_ids(text, client=None) -> list[str]:
    """Validate the whole filter before a lookup. Only a blank filter means list all."""
    if text is None or (isinstance(text, str) and not text.strip()):
        return []
    if not isinstance(text, str):
        raise BytePlusException(get_text("err_invalid_task_id"))
    ids = [line.strip() for line in text.replace(",", "\n").splitlines() if line.strip()]
    if not ids or any(not is_resource_id(tid, client) for tid in ids):
        raise BytePlusException(get_text("err_invalid_task_id"))
    return ids


def build_draft_final_content(draft_ids, generation_count):
    """Content and task count for final videos rendered from draft tasks."""
    drafts = [[{"type": "draft_task", "draft_task": {"id": tid}}] for tid in draft_ids]
    if len(drafts) == 1:
        return drafts[0], generation_count
    return drafts, len(drafts)


def _raise_if_text_params(prompt: str, text_params: list[str]) -> None:
    for i in text_params:
        if f"--{i}" in prompt:
            raise BytePlusException(get_text("popup_param_not_allowed").format(param=i))


def validate_seedance2_resolution(model_version, resolution, draft_mode=False):
    supported_resolutions = VIDEO_2_MODEL_RESOLUTIONS.get(model_version)
    if supported_resolutions is None:
        raise BytePlusException(get_text("err_model_not_supported").format(model=model_version))
    if draft_mode and model_version in SEEDANCE_DRAFT_FINAL_RESOLUTIONS:
        supported_resolutions = [SEEDANCE_DRAFT_RESOLUTION]
    if resolution not in supported_resolutions:
        raise BytePlusException(
            get_text("err_seedance2_resolution_unsupported").format(
                model=model_version,
                resolution=resolution,
                supported=", ".join(supported_resolutions),
            )
        )
    return resolution


def validate_seedance2_duration(model_version, duration, auto_duration=False):
    max_duration = VIDEO_2_MODEL_MAX_DURATIONS.get(model_version)
    if max_duration is None:
        raise BytePlusException(get_text("err_model_not_supported").format(model=model_version))
    if auto_duration:
        return -1
    try:
        duration_value = float(duration)
    except (TypeError, ValueError):
        duration_value = -1.0
    if not duration_value.is_integer() or duration_value < 4 or duration_value > max_duration:
        raise BytePlusException(
            get_text("err_seedance2_duration_unsupported").format(
                model=model_version,
                min=4,
                max=max_duration,
                duration=duration,
            )
        )
    return int(duration_value)


def _tensor_identity(tensor, *, audio=False):
    """Hash exact values in logical order, staging at most a frame or a block of audio on CPU."""
    tensor = tensor.detach()
    if tensor.is_quantized or tensor.layout != torch.strided:
        raise ValueError("Unsupported video tensor layout")
    digest = hashlib.sha256()
    length, step = (tensor.shape[-1], 65536) if audio else (tensor.shape[0], 1)
    for start in range(0, length, step):
        part = tensor[..., start : start + step] if audio else tensor[start]
        digest.update(part.cpu().contiguous().view(torch.uint8).numpy())
    return str(tensor.dtype), tuple(tensor.shape), digest.hexdigest()


class BytePlusVideoBase:
    """
    Base class for the Seedance nodes.
    Shared task submission, result handling and reference-media helpers.
    """

    NON_BLOCKING_TASK_CACHE = NON_BLOCKING_TASK_CACHE

    def _get_service_options(self, enable_offline, timeout_seconds):
        service_tier = "flex" if enable_offline else "default"
        execution_expires_after = timeout_seconds
        return service_tier, execution_expires_after

    def _append_image_content(self, content_list, image, role):
        if image is not None:
            image_b64 = _image_to_base64(image)
            image_b64_size_mb = len(image_b64) / 1024**2
            if image_b64_size_mb > REF_IMAGE_MAX_SIZE_MB:
                raise BytePlusException(
                    get_text("popup_ref_image_size_exceeded").format(
                        max_mb=REF_IMAGE_MAX_SIZE_MB, size_mb=f"{image_b64_size_mb:.3f}"
                    )
                )
            content_list.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"},
                    "role": role,
                }
            )
            return len(image_b64)
        return 0

    def _build_image_content(self, frames):
        """Encode ordered (role, image) pairs and enforce the combined Base64 limit."""
        content = []
        total_bytes = 0
        for role, image in frames:
            total_bytes += self._append_image_content(content, image, role)
        total_mb = total_bytes / 1024**2
        if total_mb > REF_IMAGE_MAX_TOTAL_REQUEST_MB:
            raise BytePlusException(
                get_text(
                    "popup_ref_image_total_size_exceeded",
                    max_mb=REF_IMAGE_MAX_TOTAL_REQUEST_MB,
                    size_mb=f"{total_mb:.3f}",
                )
            )
        return content

    def _extract_image_hw(self, image):
        if isinstance(image, torch.Tensor) and image.ndim in (3, 4):
            return int(image.shape[-2]), int(image.shape[-3])
        raise BytePlusException(
            get_text("popup_ref_image_hw_out_of_range", min=IMAGE_MIN_EDGE, max=IMAGE_MAX_EDGE, width=0, height=0)
        )

    def _validate_reference_image_constraints(self, image, frame_name=None):
        """Check inclusive limits, retaining the named frame errors for Seedance 1."""
        if image is None:
            return
        width, height = self._extract_image_hw(image)
        if not (IMAGE_MIN_EDGE <= width <= IMAGE_MAX_EDGE and IMAGE_MIN_EDGE <= height <= IMAGE_MAX_EDGE):
            key = "err_seedance1_image_size" if frame_name is not None else "popup_ref_image_hw_out_of_range"
            raise BytePlusException(
                get_text(key, name=frame_name, min=IMAGE_MIN_EDGE, max=IMAGE_MAX_EDGE, width=width, height=height)
            )
        ratio = width / height
        if not IMAGE_MIN_RATIO <= ratio <= IMAGE_MAX_RATIO:
            key = "err_seedance1_image_ratio" if frame_name is not None else "popup_ref_image_ratio_out_of_range"
            raise BytePlusException(
                get_text(key, name=frame_name, min=IMAGE_MIN_RATIO, max=IMAGE_MAX_RATIO, ratio=f"{ratio:.4f}")
            )

    @staticmethod
    def _video_variant(video):
        """
        Trim window and crop of a VideoFromFile ("" for neither, None when
        unknown). Core's trim and crop nodes keep the same file, and the upload
        (save_to) applies them, so they must be part of the cache key or a
        trimmed clip would reuse the full clip's link.
        """
        parts = []
        window = getattr(video, "get_active_trim_window", None)
        if callable(window):
            try:
                start, duration = (float(x) for x in window())
            except Exception:
                return None  # unknown variant: do not cache
            if start or duration:
                parts.append(f"trim={start.hex()},{duration.hex()}")
        crop = getattr(video, "_VideoFromFile__crop", None)
        if crop is not None:
            parts.append(f"crop={tuple(crop)}")
        return "".join(f"|{part}" for part in parts)

    def _build_comfy_video_upload_cache_key(self, video):
        try:
            if type(video) is VideoFromFile:
                return self._file_video_key(video)
            return self._composed_video_key(video)
        except (AttributeError, LookupError, TypeError, ValueError, RuntimeError, ArithmeticError, BufferError):
            # Unreadable components must not authorize reuse of another clip.
            return None

    def _composed_video_key(self, video):
        if type(video) is InputImpl.VideoFromComponents:
            # get_stream_source() would encode the whole video. get_components()
            # exposes the source tensors and timing without copying or encoding.
            parts = video.get_components()
            audio = parts.audio
            identity = (
                "frames",
                _tensor_identity(parts.images),
                _tensor_identity(parts.alpha) if parts.alpha is not None else None,
                str(parts.frame_rate),
                video.get_bit_depth(),
                video.get_color_space() if hasattr(video, "get_color_space") else None,
                video.get_chroma_subsampling() if hasattr(video, "get_chroma_subsampling") else None,
            )
        elif type(video) is getattr(InputImpl, "VideoFromList", None):
            # Core normalizes list segments to files and can override their audio.
            clips = [self._build_comfy_video_upload_cache_key(clip) for clip in video.videos]
            if not clips or None in clips:
                return None
            identity = ("clips", clips)
            audio = video.complete_audio
        else:
            return None
        soundtrack = (audio["sample_rate"], _tensor_identity(audio["waveform"], audio=True)) if audio else None
        payload = json.dumps([identity, soundtrack], allow_nan=False)
        return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()

    def _file_video_key(self, video):
        try:
            stream_source = video.get_stream_source()
        except Exception:
            return None
        variant = self._video_variant(video)
        if variant is None:
            return None

        if isinstance(stream_source, str):
            hasher = hashlib.sha256()
            try:
                with open(stream_source, "rb") as source:
                    before = os.fstat(source.fileno())
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        hasher.update(chunk)
                    after = os.fstat(source.fileno())
                current = os.stat(stream_source)
            except OSError:
                return None
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            ) or not os.path.samestat(after, current):
                return None
            digest = hasher.hexdigest()
        elif hasattr(stream_source, "getbuffer"):
            with stream_source.getbuffer() as view:
                digest = hashlib.sha256(view).hexdigest()
        else:
            return None
        return f"sha256:{digest}{variant}"

    def _get_cached_comfy_video_url(self, cache_key):
        if not cache_key:
            return None
        entry = COMFY_VIDEO_UPLOAD_CACHE.get(cache_key)
        if entry and entry["expire_at"] > time.time():
            return entry["url"]
        return None

    def _save_cached_comfy_video_url(self, cache_key, video_url):
        url = (video_url or "").strip()
        if not cache_key or not url:
            return
        entry = {"url": url, "expire_at": time.time() + COMFY_VIDEO_UPLOAD_CACHE_TTL_SECONDS}
        _cache_upload(COMFY_VIDEO_UPLOAD_CACHE, cache_key, entry, COMFY_VIDEO_UPLOAD_CACHE_MAX_ENTRIES)

    def _append_media_url_content(self, content_list, media_url, media_type, role):
        normalized_url = (media_url or "").strip()
        if not normalized_url:
            return
        content_list.append(
            {
                "type": media_type,
                media_type: {"url": normalized_url},
                "role": role,
            }
        )

    @staticmethod
    def _pending_outputs(state):
        """
        A non_blocking run without videos yet: the task IDs in the response. The
        video outputs get ExecutionBlockers (a list output cannot be None), so
        nodes using them are skipped.
        """
        return comfy_io.NodeOutput(
            ExecutionBlocker(None), ExecutionBlocker(None), json.dumps(state, ensure_ascii=False, indent=2)
        )

    @staticmethod
    def _ignored_failure_outputs(runner):
        """
        Every task failed in a workflow with several such nodes: the outputs are
        blocked with the failure, so ComfyUI reports it at the nodes using them
        and the other branches still run (no placeholder gets saved as a result).
        """
        message = runner.ignored_failure or get_text("err_batch_fail_all")
        return comfy_io.NodeOutput(ExecutionBlocker(message), ExecutionBlocker(message), json.dumps({"error": message}))

    async def _handle_batch_success_async(
        self,
        successful_tasks,
        generation_count,
        session,
    ):
        """
        Download the videos and last frames of succeeded tasks and build the
        outputs: every video (for the list VIDEO output) and a batch of their last
        frames in the same order. Nothing is written to the output folder.
        """
        if generation_count > 1:
            log_msg("batch_handling", count=len(successful_tasks))

        temp_save_path = "BytePlus"
        video_prefix = "BytePlus_Vid_Temp"
        frame_prefix = "BytePlus_Frame_Temp"

        async def _process_task(task):
            content = getattr(task, "content", None)
            video_url = getattr(content, "video_url", None)
            if not video_url:
                return None, None
            seed = getattr(task, "seed", None)
            if seed is None:
                seed = random.randint(0, VIDEO_MAX_SEED)
            video = download_video_to_temp(session, video_url, video_prefix, seed, temp_save_path)
            last_frame_url = getattr(content, "last_frame_url", None)
            if not last_frame_url:
                return await video, None
            path, frame = await gather_cancelling(
                (video, download_image_to_temp(session, last_frame_url, frame_prefix, seed, temp_save_path)),
                return_exceptions=True,
            )
            if isinstance(path, Exception):
                raise path
            if isinstance(frame, Exception):
                log_msg("err_download_url", url="last_frame", e=describe_download_error(frame))
                return path, None
            return path, frame[0]

        results = await gather_cancelling((_process_task(t) for t in successful_tasks), return_exceptions=True)
        # Retain every paid task for recovery, including those whose download failed.
        responses = [_format_task_timestamps(_task_metadata(task)) for task in successful_tasks]
        response = json.dumps(responses, indent=2)
        missing = []
        videos = []
        frames = []
        for task, result in zip(successful_tasks, results, strict=True):
            if isinstance(result, Exception):
                log_msg("err_download_url", url="batch_task", e=describe_download_error(result))
                missing.append(str(getattr(task, "id", "?")))
                continue
            path, frame = result
            if not path:
                missing.append(str(getattr(task, "id", "?")))
                continue
            if frame is None:
                frame = await wait_interruptible(asyncio.to_thread(extract_last_frame_tensor, path))
            videos.append(VideoFromFile(path))
            frames.append(frame)
        download_error = None
        if missing and len(missing) == len(successful_tasks):
            # Block the outputs with the reason (ComfyUI reports it at the nodes that use
            # them); the response output still carries the task IDs and video links.
            download_error = get_text("err_video_download_failed", task_ids=", ".join(missing))
            log_msg("err_video_download_failed", task_ids=", ".join(missing))
        elif missing:
            log_msg(
                "batch_video_download_partial",
                done=len(successful_tasks) - len(missing),
                total=len(successful_tasks),
                task_ids=", ".join(missing),
            )

        if download_error:
            return comfy_io.NodeOutput(ExecutionBlocker(download_error), ExecutionBlocker(download_error), response)
        if not videos:
            return comfy_io.NodeOutput(ExecutionBlocker(None), ExecutionBlocker(None), response)
        missing_frames = sum(frame is None for frame in frames)
        if missing_frames:
            # A batch without them would pair last_frame[i] with the wrong video.
            log_msg("batch_last_frame_missing", missing=missing_frames, total=len(frames))
            message = get_text("batch_last_frame_missing", missing=missing_frames, total=len(frames))
            return comfy_io.NodeOutput(videos, ExecutionBlocker(message), response)
        return comfy_io.NodeOutput(videos, safe_cat_tensors(frames), response)

    async def _run_prebuilt_content(
        self,
        client,
        node_id,
        model_name,
        content,
        estimation_duration,
        resolution,
        generation_count,
        non_blocking,
        extra_api_params,
        service_tier=None,
        execution_expires_after=None,
        ignore_errors=False,
        *,
        from_draft=True,
        return_last_frame=True,
        on_tasks_created=None,
    ):
        """Submit and collect the same outputs for ordinary generation and draft finals."""

        async def deliver(tasks):
            async with public_download_session(force_close=from_draft) as session:
                output = await self._handle_batch_success_async(tasks, generation_count, session)
            comfy.model_management.throw_exception_if_processing_interrupted()
            videos, frames, _ = output.args
            complete = (
                isinstance(videos, list) and len(videos) == len(tasks) and not isinstance(frames, ExecutionBlocker)
            )
            return output, complete

        runner = BytePlusGenerationExecutor(client, node_id, ignore_errors=ignore_errors)
        successful_tasks = await runner.run_batch_tasks(
            model_name=model_name,
            content=content,
            estimation_duration=estimation_duration,
            resolution=resolution,
            generation_count=generation_count,
            non_blocking=non_blocking,
            non_blocking_cache_dict=self.NON_BLOCKING_TASK_CACHE,
            service_tier=service_tier,
            execution_expires_after=execution_expires_after,
            extra_api_params=extra_api_params,
            return_last_frame=return_last_frame,
            on_tasks_created=on_tasks_created,
            # A final must keep the model/endpoint recorded on its draft.
            use_default_endpoint=not from_draft,
            deliver_pending=deliver,
        )

        if isinstance(successful_tasks, comfy_io.NodeOutput):
            return successful_tasks
        if isinstance(successful_tasks, dict) and successful_tasks.get("non_blocking"):
            return self._pending_outputs(successful_tasks)

        if not successful_tasks and ignore_errors:
            return self._ignored_failure_outputs(runner)

        output, _ = await deliver(successful_tasks)
        return output

    async def _common_generation_logic(
        self,
        client,
        prompt,
        duration,
        resolution,
        aspect_ratio,
        seed,
        generation_count,
        non_blocking,
        node_id,
        model_name,
        content,
        forbidden_params,
        service_tier="default",
        execution_expires_after=None,
        is_auto_duration=False,
        extra_api_params=None,
        return_last_frame=True,
        on_tasks_created=None,
        node_class_type=None,
        workflow_prompt=None,
    ):
        """
        Shared video generation flow: build parameters, submit, poll and collect results.
        """
        try:
            _raise_if_text_params(prompt, forbidden_params)

            extra_api_params = dict(extra_api_params or {})

            if resolution is not None:
                extra_api_params["resolution"] = resolution
            if aspect_ratio is not None:
                extra_api_params["ratio"] = aspect_ratio
            if seed is not None:
                extra_api_params["seed"] = seed

            estimation_duration = 5
            if is_auto_duration:
                extra_api_params["duration"] = -1
            else:
                extra_api_params["duration"] = int(duration)
                estimation_duration = int(duration)

            if prompt:
                content = [{"type": "text", "text": prompt}, *content]
            comfy.model_management.throw_exception_if_processing_interrupted()

            ignore_errors = False
            if node_class_type:
                node_count = get_node_count_in_workflow(node_class_type, prompt=workflow_prompt)
                ignore_errors = node_count > 1

            return await self._run_prebuilt_content(
                client,
                node_id,
                model_name,
                from_draft=False,
                ignore_errors=ignore_errors,
                content=content,
                estimation_duration=estimation_duration,
                resolution=resolution,
                generation_count=generation_count,
                non_blocking=non_blocking,
                service_tier=service_tier,
                execution_expires_after=execution_expires_after,
                extra_api_params=extra_api_params,
                return_last_frame=return_last_frame,
                on_tasks_created=on_tasks_created,
            )

        except Exception as e:
            s_e = str(e)
            if s_e.startswith("[BytePlus]"):
                raise e
            raise BytePlusException(format_api_error(e)) from e


def build_seedance1_frame_content(helper, first_frame, last_frame):
    """
    Seedance 1.x content items for the first/last frames (base64 data URIs with
    roles first_frame / last_frame), checked against the request size limits.
    """
    if last_frame is not None and first_frame is None:
        raise BytePlusException(get_text("popup_first_frame_missing"))
    return helper._build_image_content((("first_frame", first_frame), ("last_frame", last_frame)))


class BytePlusProgressTest(comfy_io.ComfyNode):
    """
    Dev-only progress bar test node.
    Simulates progress events locally (no generation) to debug the frontend.
    """

    @classmethod
    def fingerprint_inputs(cls, **kwargs):
        # Each progress check needs fresh events or the current account's history.
        return _fresh_video_query(credentials.read_env_file())

    @classmethod
    def define_schema(cls) -> comfy_io.Schema:
        test_model_options = ["None"] + VIDEO_1_UI_OPTIONS + VIDEO_2_UI_OPTIONS

        return comfy_io.Schema(
            node_id="BytePlusProgressTest",
            display_name="BytePlus Progress Test",
            category=GLOBAL_CATEGORY,
            is_output_node=True,
            is_dev_only=True,
            inputs=[
                comfy_io.Int.Input("duration_seconds", default=10, min=1, max=300),
                comfy_io.Int.Input("steps", default=20, min=1, max=600),
                comfy_io.Combo.Input(
                    "test_model",
                    options=test_model_options,
                    default="None",
                    tooltip=(
                        "None simulates progress locally. Pick a model to read your succeeded tasks "
                        "of it (a free ModelArk call with the saved key) and show the time estimate "
                        "instead."
                    ),
                ),
                comfy_io.Combo.Input(
                    "test_resolution",
                    options=["720p", "1080p", "4k", "480p"],
                    default="720p",
                ),
            ],
            hidden=[comfy_io.Hidden.unique_id, comfy_io.Hidden.dynprompt],
            outputs=[
                comfy_io.String.Output(display_name="response"),
            ],
        )

    @classmethod
    async def execute(
        cls,
        duration_seconds,
        steps,
        test_model="None",
        test_resolution="720p",
    ) -> comfy_io.NodeOutput:
        node_id = cls.hidden.unique_id
        ps_instance = PromptServer.instance

        client = None
        if test_model != "None":
            try:
                client = get_client()
            except BytePlusException:
                client = None  # no saved key: simulate without the task-history estimate

        if client and test_model != "None":
            history_model = _query_target(cls, client, test_model)
            real_model_id = VIDEO_MODEL_MAP.get(test_model, test_model)

            history_data: list[dict] = []
            est_time, method = await wait_interruptible(
                _get_api_estimated_time_async(
                    client.ark,
                    real_model_id,
                    duration_seconds,
                    test_resolution,
                    history_data=history_data,
                    history_model=history_model,
                )
            )

            result = {
                "estimated_time": est_time,
                "estimation_method": method,
                "history_samples_count": len(history_data),
                "history_samples_top20": history_data[:20],
            }

            return comfy_io.NodeOutput(json.dumps(result, indent=2))

        total_seconds = max(1, int(duration_seconds))
        total_steps = max(1, int(steps))
        step_interval = float(total_seconds) / float(total_steps)

        elapsed = 0.0
        try:
            for i in range(total_steps + 1):
                comfy.model_management.throw_exception_if_processing_interrupted()
                _update_node_progress(node_id, int(elapsed), int(total_seconds), ps_instance)

                if i < total_steps:
                    await sleep_interruptible(step_interval)
                    elapsed += step_interval
        finally:
            _finish_node_progress(node_id, ps_instance)

        return comfy_io.NodeOutput("BytePlus Progress Test Finished")


class BytePlusVideoQueryTasks(comfy_io.ComfyNode):
    """
    Lists video generation tasks and their status.
    """

    MODELS = QUERY_TASKS_MODEL_LIST
    STATUSES = [
        "all",
        "succeeded",
        "failed",
        "running",
        "queued",
        "cancelled",
        "expired",
    ]

    @classmethod
    def fingerprint_inputs(cls, model_version=None, **kwargs):
        # A fixed seed must not reuse signed task results across accounts or routes.
        values = credentials.read_env_file()
        if not isinstance(model_version, str):
            return _fresh_video_query(values)
        (route,) = resolve_query_models(model_version, file_values=values)
        return query_fingerprint(values, route)

    @classmethod
    def define_schema(cls) -> comfy_io.Schema:
        return comfy_io.Schema(
            node_id="BytePlusVideoQueryTasks",
            display_name="BytePlus Video Query Tasks",
            category=GLOBAL_CATEGORY,
            is_output_node=True,
            hidden=[comfy_io.Hidden.unique_id, comfy_io.Hidden.dynprompt],
            inputs=[
                comfy_io.Int.Input("page_num", default=1, min=1, max=VIDEO_TASK_LIST_MAX_PAGE),
                comfy_io.Int.Input("page_size", default=10, min=1, max=VIDEO_TASK_LIST_MAX_PAGE),
                comfy_io.Combo.Input("status", options=cls.STATUSES, default="all"),
                comfy_io.Combo.Input("service_tier", options=["default", "flex"], default="default"),
                comfy_io.String.Input("task_ids", default=""),
                comfy_io.Combo.Input("model_version", options=cls.MODELS, default="all"),
                comfy_io.Int.Input("seed", default=0, min=0, max=VIDEO_MAX_SEED),
            ],
            outputs=[
                comfy_io.String.Output(display_name="task_list_json"),
                comfy_io.Int.Output(display_name="total_tasks"),
            ],
        )

    @classmethod
    @with_client("client", get_client)
    async def execute(
        cls,
        client,
        page_num,
        page_size,
        status,
        service_tier,
        task_ids,
        model_version,
        seed,
    ) -> comfy_io.NodeOutput:
        ark_client = client.ark
        base_kwargs = {"page_num": page_num, "page_size": page_size}

        if status != "all":
            base_kwargs["status"] = status

        if service_tier:
            base_kwargs["service_tier"] = service_tier

        requested_ids = _parse_task_ids(task_ids, client)
        if requested_ids:
            base_kwargs["task_ids"] = requested_ids

        target_model = _query_target(cls, client, model_version)
        if target_model is not None:
            base_kwargs["model"] = target_model

        try:
            result = await wait_interruptible(
                asyncio.to_thread(ark_client.content_generation.tasks.list, **base_kwargs)
            )
            items = [_task_metadata(task) for task in getattr(result, "items", None) or []]
            if any(not is_resource_id(item.get("id"), client) for item in items):
                raise BytePlusException(get_text("err_query_tasks_invalid_id"))
            items.sort(
                key=lambda item: item["created_at"] if isinstance(item.get("created_at"), (int, float)) else 0,
                reverse=True,
            )
            all_items = [_format_task_timestamps(item) for item in items]
            total = getattr(result, "total", 0)
            if requested_ids:
                found_ids = {item.get("id") for item in all_items}
                if not found_ids.issubset(requested_ids):
                    raise BytePlusException(get_text("err_query_tasks_unrequested"))
                # IDs on another page are still valid, even past the last page.
                if not all_items and total == 0:
                    raise BytePlusException(get_text("err_query_tasks_not_found", ids=", ".join(requested_ids)))
                if page_num == 1 and total == len(found_ids):
                    missing_ids = [tid for tid in requested_ids if tid not in found_ids]
                    if missing_ids:
                        log_msg("query_tasks_some_not_found", ids=", ".join(missing_ids))

            return comfy_io.NodeOutput(json.dumps(all_items, indent=2, ensure_ascii=False), total)
        except BytePlusException:
            raise
        except Exception as e:
            message = format_api_error(e)
            log_msg("query_tasks_partial_error", e=message.removeprefix(LOG_PREFIX))
            return comfy_io.NodeOutput(json.dumps({"error": message}, ensure_ascii=False), 0)
