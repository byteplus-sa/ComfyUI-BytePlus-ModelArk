import os
import io
import ipaddress
import math
import functools
import inspect
import base64
import contextlib
from collections.abc import Mapping
from contextvars import ContextVar
from numbers import Real
import hashlib
import json
import re
import stat
import tempfile
import time
import uuid
import numpy
import PIL.Image
import torch
import torch.nn.functional as F
import httpx
import asyncio
import threading
import weakref
import comfy.model_management
from byteplussdkarkruntime import Ark, _exceptions as ark_errors
from byteplussdkarkruntime._exceptions import ArkAPIConnectionError


import logging

from .constants import MESSAGES, ERROR_TEXT_MATCH_RULES, REGION_BASE_URLS, DEFAULT_REGION
from . import credentials

LOG_PREFIX = "[BytePlus] "


def patch_log_messages():
    """
    Prefix console messages with LOG_PREFIX.
    """
    ignore_keys = {"api_errors"}

    for key, value in MESSAGES.items():
        if key in ignore_keys or key.startswith("est_"):
            continue

        if isinstance(value, str):
            if value.strip().startswith("-"):
                continue

            if value.startswith("\n"):
                if LOG_PREFIX.strip() not in value:
                    MESSAGES[key] = "\n" + LOG_PREFIX + value[1:]
            else:
                if not value.startswith(LOG_PREFIX):
                    MESSAGES[key] = LOG_PREFIX + value


patch_log_messages()

logger = logging.getLogger("BytePlus")
if not logger.handlers:
    handler = logging.StreamHandler()
    formatter = logging.Formatter("%(message)s")
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False

GLOBAL_CATEGORY = "BytePlus ModelArk"

byteplus_api_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES_UPLOAD_CACHE_FILE = os.path.join(byteplus_api_dir, "files_upload_cache.json")

_PRIVATE_REFERENCE = re.compile(r"(?:https?://|tos://|asset://|data:)\S+", re.IGNORECASE)
_CREDENTIAL_HEADER = re.compile(
    r"""(\b(?:Authorization|X-Api-Key|X-Security-Token)["']?\s*[:=]\s*["']?|\bBearer\s+)(?:Bearer\s+)?[^\s,'"}\]]+""",
    re.IGNORECASE,
)
_PRIVATE_SDK_CALL = ContextVar("byteplus_private_sdk_call", default=False)


def _filter_sdk_diagnostics(record):
    return not _PRIVATE_SDK_CALL.get() or record.levelno > logging.DEBUG


@contextlib.contextmanager
def private_sdk_logging(*loggers):
    """Suppress SDK wire diagnostics for this call without changing global log levels."""
    for sdk_logger in loggers:
        sdk_logger.addFilter(_filter_sdk_diagnostics)
    token = _PRIVATE_SDK_CALL.set(True)
    try:
        yield
    finally:
        _PRIVATE_SDK_CALL.reset(token)


def is_resource_id(value, client=None):
    """Only opaque, unreserved URL segments can be logged or used in task and file routes."""
    key = getattr(client, "api_key", None)
    return (
        isinstance(value, str)
        and value not in (".", "..")
        and re.fullmatch(r"[A-Za-z0-9_.~-]+", value) is not None
        and not (isinstance(key, str) and key and key in value)
    )


def submitted_task_id(task, client):
    value = getattr(task, "id", None)
    return value if is_resource_id(value, client) else None


def redact(value, api_key=""):
    """Keep JSON result URLs for recovery, but never expose an echoed credential."""
    if isinstance(value, dict):
        return {
            key: "[redacted]"
            if key.lower() in ("authorization", "api_key", "apikey", "token")
            else redact(item, api_key)
            for key, item in value.items()
            if not api_key or api_key not in key
        }
    if isinstance(value, list):
        return [redact(item, api_key) for item in value]
    if isinstance(value, str) and api_key:
        return value.replace(api_key, "[redacted]")
    return value


def safe_diagnostic(value):
    """Remove capability-bearing references and credential headers from error text."""
    text = _PRIVATE_REFERENCE.sub("[redacted reference]", str(value))
    return _CREDENTIAL_HEADER.sub(r"\1[redacted]", text)[:1500]


def get_text(key, **kwargs):
    """
    Return the message for key, formatted with kwargs when given.
    """
    msg = MESSAGES.get(key, key)
    if kwargs:
        try:
            formatted = {
                name: safe_diagnostic(value) if name in ("e", "reason", "detail", "message") else value
                for name, value in kwargs.items()
            }
            msg = msg.format(**formatted)
        except Exception:
            pass
    # An inserted error text often ends with a full stop already ("...{e}. Log in ...").
    return re.sub(r"(?<!\.)\.\.(?=\s|$)", ".", msg)


def log_msg(key, default_msg="", **kwargs):
    """
    Log the message for key.
    """
    msg = MESSAGES.get(key, default_msg)
    if msg:
        kwargs.pop("raw_api_response", None)
        try:
            msg = msg.format(**kwargs)
        except Exception:
            pass
        logger.info("%s", safe_diagnostic(msg))


def get_node_count_in_workflow(class_type, prompt=None):
    """
    Count nodes of the given class in the current workflow.
    """
    try:
        if prompt is None:
            from server import PromptServer

            prompt = PromptServer.instance.prompt

        if not prompt:
            return 0

        count = 0
        for value in prompt.values():
            if value.get("class_type") == class_type:
                count += 1
        return count
    except Exception:
        return 0


def format_api_error(e):
    """
    Format an API error.
    Extracts the error code and returns the matching readable description.
    """
    error_map = MESSAGES.get("api_errors", {})

    # SDK errors and task error objects carry the code (and request ID) as
    # attributes; plain strings and other exceptions are parsed from the text.
    typed_code = typed_msg = None
    if isinstance(e, dict):
        typed_code, typed_msg = e.get("code"), e.get("message")
    elif not isinstance(e, (str, bytes)):
        typed_code = getattr(e, "code", None)
        if not isinstance(e, BaseException):
            typed_msg = getattr(e, "message", None)
    if not isinstance(typed_code, str) or not typed_code:
        typed_code = None
    request_id = getattr(e, "request_id", None) if isinstance(e, BaseException) else None
    request_suffix = (
        f" Request ID: {request_id}."
        if isinstance(request_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id)
        else ""
    )

    err_code = typed_code
    err_msg = str(typed_msg) if typed_msg else str(e)
    detected_code = None

    code_match = re.search(r"'code':\s*'([^']+)'", err_msg)
    if code_match and not err_code:
        err_code = code_match.group(1)

    msg_match = re.search(r"'message':\s*'([^']+)'", err_msg)
    if msg_match:
        extracted_msg = msg_match.group(1)
        if len(extracted_msg) > 0:
            err_msg = extracted_msg

    for keyword, mapped_code in ERROR_TEXT_MATCH_RULES.items():
        if keyword.lower() in err_msg.lower():
            detected_code = mapped_code
            break

    def _known(code):
        return bool(code) and (code in error_map or any(str(code).startswith(key) for key in error_map))

    # The API's own code wins; a text rule only adds detail to that same code
    # (InvalidParameter -> InvalidParameter.TaskTypeConstraint) or fills in when
    # the code is missing or unknown.
    if detected_code and err_code and str(detected_code).startswith(str(err_code)):
        final_code = detected_code
    elif _known(err_code):
        final_code = err_code
    else:
        final_code = detected_code or err_code

    if isinstance(final_code, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{0,127}", final_code):
        matched_msg = None

        if final_code in error_map:
            matched_msg = error_map[final_code]

        if not matched_msg:
            for key in error_map:
                if final_code.startswith(key):
                    matched_msg = error_map[key]
                    break

        if matched_msg:
            return f"{LOG_PREFIX}{matched_msg} (Code: {final_code}){request_suffix}"
        return f"{LOG_PREFIX}Provider request failed (Code: {final_code}).{request_suffix}"
    if isinstance(e, (dict, ArkAPIConnectionError)) or request_id or hasattr(e, "code"):
        return f"{LOG_PREFIX}Provider request failed.{request_suffix}"
    return f"{LOG_PREFIX}Error: {safe_diagnostic(err_msg)}{request_suffix}"


def plain_api_error(error):
    """Keep a single product prefix when embedding an error in a larger message."""
    return format_api_error(error).removeprefix(LOG_PREFIX)


def check_api_key(api_key: str, base_url: str):
    """
    Check the key with the region's authenticated, read-only Models API.
    A successful response confirms it, 401/403 rejects it, and other responses
    leave it unchecked. In Singapore on 2026-12-12 the same valid key returned
    200 for /models and 404 for the bare API root.
    https://docs.byteplus.com/en/docs/ModelArk/models-api
    """
    from .http_requests import send_http_request

    if base_url not in REGION_BASE_URLS.values() or not credentials.valid_api_key(api_key):
        return None
    try:
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        status, _, _ = asyncio.run(send_http_request("GET", f"{base_url}/models", headers, None, 10))
    except Exception as e:
        logger.error("API key validation error: %s", type(e).__name__)
        return None
    if status in (401, 403):
        return False
    return True if 200 <= status < 300 else None


def _normalize_expire_seconds(expire_seconds):
    expire_seconds = int(expire_seconds if expire_seconds is not None else 604800)
    return max(86400, min(expire_seconds, 2592000))


def _normalize_cache_key(cache_key):
    """(account, file identity, fps, expire seconds), or None for anything else."""
    if isinstance(cache_key, str):
        try:
            cache_key = json.loads(cache_key)
        except ValueError:
            return None
    if not isinstance(cache_key, (list, tuple)) or len(cache_key) != 4:
        return None
    account, file_identity, fps, expire_seconds = cache_key
    if not (isinstance(account, str) and account and isinstance(file_identity, str) and file_identity):
        return None
    try:
        normalized_fps = float(fps) if fps is not None else None
        normalized_expire_seconds = _normalize_expire_seconds(expire_seconds)
    except (TypeError, ValueError, OverflowError):
        return None
    if normalized_fps is not None and not math.isfinite(normalized_fps):
        return None
    return (account, file_identity, normalized_fps, normalized_expire_seconds)


def _active_uploads(entries):
    """Malformed cache records must not discard unrelated active uploads."""
    now = int(time.time())
    for raw_key, entry in entries.items():
        key = _normalize_cache_key(raw_key)
        if key is None or not isinstance(entry, dict):
            continue
        file_id = entry.get("file_id")
        try:
            expiry = int(entry.get("expire_at", 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if is_resource_id(file_id) and expiry > now:
            yield key, {"file_id": file_id, "expire_at": expiry}


def _serialize_cache_key(cache_key):
    return json.dumps(list(cache_key), ensure_ascii=False)


def _compute_file_sha256(file_path):
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


class UploadCacheStore:
    def __init__(self, cache_file):
        self.cache_file = cache_file
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._save_pending = threading.Event()
        self._data = {}

    def load(self):
        loaded_data = {}
        if os.path.exists(self.cache_file):
            try:
                if os.path.islink(self.cache_file):
                    return
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                with os.fdopen(os.open(self.cache_file, flags), encoding="utf-8") as f:
                    metadata = os.fstat(f.fileno())
                    if not stat.S_ISREG(metadata.st_mode) or (
                        os.name == "posix" and (metadata.st_uid != os.getuid() or metadata.st_mode & 0o077)
                    ):
                        return
                    cache_data = json.load(f)
                if isinstance(cache_data, dict):
                    loaded_data = dict(_active_uploads(cache_data))
            except Exception as e:
                logger.error("Failed to load upload cache: %s", type(e).__name__)
        with self._lock:
            self._data = loaded_data

    def save(self):
        # Waiters share the next snapshot. Clearing before the copy means
        # mutations during a write always request a subsequent snapshot.
        self._save_pending.set()
        with self._write_lock:
            if self._save_pending.is_set():
                self._save_pending.clear()
                self._save_snapshot()

    def _save_snapshot(self):
        with self._lock:
            snapshot = self._data.copy()
        serializable_data = {_serialize_cache_key(key): entry for key, entry in _active_uploads(snapshot)}
        temp_path = None
        try:
            parent = os.path.dirname(os.path.abspath(self.cache_file))
            if os.path.islink(self.cache_file):
                return
            with tempfile.NamedTemporaryFile(mode="w", dir=parent, encoding="utf-8", delete=False) as f:
                temp_path = f.name
                json.dump(serializable_data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, self.cache_file)
            temp_path = None
        except Exception as e:
            self._save_pending.set()
            logger.error("Failed to save upload cache: %s", type(e).__name__)
        finally:
            if temp_path:
                with contextlib.suppress(OSError):
                    os.unlink(temp_path)

    def get(self, cache_key):
        with self._lock:
            return self._data.get(cache_key)

    def set(self, cache_key, entry):
        with self._lock:
            self._data[cache_key] = entry

    def replace_if_current(self, key, previous, replacement):
        """Apply a completed remote lookup only to the upload it actually checked."""
        with self._lock:
            if self._data.get(key) is not previous:
                return False
            if replacement is None:
                del self._data[key]
            else:
                self._data[key] = replacement
            return True

    def pop(self, cache_key, default=None):
        with self._lock:
            return self._data.pop(cache_key, default)

    def keys(self):
        with self._lock:
            return list(self._data.keys())


UPLOAD_CACHE_STORE = UploadCacheStore(FILES_UPLOAD_CACHE_FILE)


def load_files_upload_cache():
    UPLOAD_CACHE_STORE.load()


def save_files_upload_cache():
    UPLOAD_CACHE_STORE.save()


load_files_upload_cache()


def _upload_account(client):
    """Uploaded files belong to one account and region: a fingerprint of both, never the key."""
    api_key = getattr(client, "api_key", None) or ""
    region = getattr(client, "region", None) or ""
    return f"{api_key_fingerprint(api_key) if api_key else 'no-key'}@{region}"


def _retrieve_error_is_transient(error):
    """A timeout, throttle, network failure or server error cannot establish that the file is gone."""
    status = getattr(error, "status_code", None)
    if isinstance(status, int):
        return status >= 500 or status in (408, 429)
    return isinstance(error, (ArkAPIConnectionError, asyncio.TimeoutError, TimeoutError, ConnectionError))


def _file_status(info, expected_id):
    if getattr(info, "id", expected_id) != expected_id:
        raise BytePlusException(get_text("err_file_identity"))
    status = getattr(info, "status", None)
    if status not in ("active", "processing", "failed"):
        raise BytePlusException(get_text("err_file_bad_status", id=expected_id))
    return status


async def _cached_file_id(client, cache_key, now_ts):
    """The cached file ID when the file is still usable, else None (and the entry is dropped)."""
    store = UPLOAD_CACHE_STORE
    entry = store.get(cache_key)
    if entry is None:
        return None
    file_id = entry.get("file_id") if isinstance(entry, dict) else None
    expiry = 0
    if is_resource_id(file_id, client):
        try:
            info = await asyncio.to_thread(client.ark.files.retrieve, file_id=file_id)
        except Exception as error:
            if _retrieve_error_is_transient(error):
                expiry = entry.get("expire_at", 0)
        else:
            if _file_status(info, file_id) == "active":
                try:
                    expiry = int(getattr(info, "expire_at", 0) or 0)
                except (TypeError, ValueError, OverflowError):
                    raise BytePlusException(get_text("err_file_bad_status", id=file_id)) from None

    if expiry > max(now_ts, time.time()):
        if expiry == entry.get("expire_at"):
            # Most hits confirm the same expiry. Avoid rewriting every account's uploads.
            return file_id if store.get(cache_key) is entry else None
        replacement = {"file_id": file_id, "expire_at": expiry}
    else:
        replacement = None
    if not store.replace_if_current(cache_key, entry, replacement):
        return None
    await asyncio.to_thread(store.save)
    return file_id if replacement and store.get(cache_key) is replacement else None


_FILE_UPLOAD_LOCKS: dict = {}


async def upload_file_to_ark(client, file_path, fps=None, expire_seconds=604800, model=None):
    """
    Upload a file with client.ark.files.create (cached by content, account and
    region). For videos (fps set), `model` selects the frame-sampling strategy
    of that model; without it ModelArk uses the strategy of models older than
    seed-1-8.
    """
    expire_seconds = _normalize_expire_seconds(expire_seconds)
    if fps is None:
        model = None
    # Videos, like images and audio, are staged under a fresh random path on every run.
    try:
        file_identity = f"sha256:{await run_file_worker(_compute_file_sha256, file_path)}"
    except OSError as error:
        raise BytePlusException(get_text("err_file_upload_failed", e=type(error).__name__)) from None
    if model:
        # Preprocessing depends on the model, so the upload is cached per model.
        file_identity = f"{file_identity}|model={model}"
    cache_key = (_upload_account(client), file_identity, float(fps) if fps is not None else None, expire_seconds)
    if not hasattr(client.ark, "files"):
        raise BytePlusException(get_text("err_files_api_missing"))
    cached_file_id = await _cached_file_id(client, cache_key, int(time.time()))
    if cached_file_id:
        log_msg("visual_found_file", path=file_path)
        return cached_file_id

    # A caller can still be staging other inputs. Never delete its active
    # file to satisfy another request with a different retention period.
    async with keyed_lock(_FILE_UPLOAD_LOCKS, cache_key):
        uploaded = UPLOAD_CACHE_STORE.get(cache_key)
        if uploaded and uploaded["expire_at"] > time.time():
            return uploaded["file_id"]
        return await _create_upload(client, file_path, cache_key, model)


async def _create_upload(client, file_path, cache_key, model):
    _, _, fps, expire_seconds = cache_key
    expire_at = int(time.time()) + expire_seconds
    try:
        log_msg("visual_uploading", path=file_path)
        with open(file_path, "rb") as f:
            upload_kwargs = {
                "file": f,
                "purpose": "user_data",
                # BytePlus SDK name (the returned file object uses expire_at)
                "expires_at": expire_at,
            }
            if fps is not None:
                video_config = {"fps": float(fps)}
                if model:
                    video_config["model"] = model
                upload_kwargs["preprocess_configs"] = {"video": video_config}
            creation = asyncio.create_task(asyncio.to_thread(client.ark.files.create, **upload_kwargs))
            try:
                file_obj = await wait_interruptible(asyncio.shield(creation))
            except (asyncio.CancelledError, comfy.model_management.InterruptProcessingException):
                # The SDK still owns the open file until the worker finishes.
                # Reclaim an accepted upload before releasing the per-content lock.
                late = (await finish_cleanup(asyncio.gather(creation, return_exceptions=True)))[0]
                if not isinstance(late, BaseException) and getattr(late, "id", None):
                    await finish_cleanup(_delete_file_quietly(client, late.id))
                raise

        file_id = getattr(file_obj, "id", None)
        if not is_resource_id(file_id, client):
            raise BytePlusException(get_text("err_file_no_id"))
        status = getattr(file_obj, "status", None)
        log_msg(
            "visual_uploaded", id=file_id, status=status if status in ("active", "processing", "failed") else "unknown"
        )

        try:
            await wait_for_file_active(client, file_id)
        except (BytePlusException, asyncio.CancelledError, comfy.model_management.InterruptProcessingException):
            # The caller never received this new file, so it cannot be reused.
            await finish_cleanup(_delete_file_quietly(client, file_id))
            raise

        UPLOAD_CACHE_STORE.set(cache_key, {"file_id": file_id, "expire_at": expire_at})
        await asyncio.to_thread(save_files_upload_cache)
        return file_id
    except BytePlusException:
        raise
    except Exception as e:
        logger.error("Upload failed: %s", type(e).__name__)
        raise BytePlusException(get_text("err_file_upload_failed", e=plain_api_error(e))) from None


async def _delete_file_quietly(client, file_id):
    if not is_resource_id(file_id, client):
        return
    try:
        await asyncio.to_thread(client.ark.files.delete, file_id=file_id)
    except Exception as e:
        logger.warning("Could not delete file %s: %s", safe_diagnostic(file_id), type(e).__name__)


FILE_ACTIVE_POLL_SECONDS = 1
FILE_ACTIVE_MAX_WAIT_SECONDS = 600
FILE_ACTIVE_MAX_RETRIEVE_ERRORS = 5


async def wait_for_file_active(client, file_id, max_wait_seconds=FILE_ACTIVE_MAX_WAIT_SECONDS):
    """
    Poll the Files API until the file is "active". Raises on "failed", on a
    timeout, after repeated retrieve errors, or when the user interrupts.
    """
    if not is_resource_id(file_id, client):
        raise BytePlusException(get_text("err_file_no_id"))
    log_msg("visual_wait_active", id=file_id)
    deadline = time.monotonic() + max_wait_seconds
    retrieve_errors = 0

    while True:
        comfy.model_management.throw_exception_if_processing_interrupted()
        try:
            file_info = await asyncio.to_thread(client.ark.files.retrieve, file_id=file_id)
        except Exception as e:
            retrieve_errors += 1
            logger.error("Error checking file status: %s", type(e).__name__)
            if retrieve_errors >= FILE_ACTIVE_MAX_RETRIEVE_ERRORS:
                raise BytePlusException(get_text("err_file_status_check", id=file_id, e=plain_api_error(e))) from None
        else:
            retrieve_errors = 0
            status = _file_status(file_info, file_id)
            log_msg("visual_file_status", id=file_id, status=status)
            if status == "active":
                return True
            if status == "failed":
                error = getattr(file_info, "error", None)
                reason = getattr(error, "message", None) or error or "unknown error"
                raise BytePlusException(get_text("err_file_processing_failed", id=file_id, reason=reason))

        if time.monotonic() >= deadline:
            raise BytePlusException(get_text("err_file_processing_timeout", id=file_id, seconds=max_wait_seconds))
        await asyncio.sleep(FILE_ACTIVE_POLL_SECONDS)


def _pil_to_tensor(pil_image, mode=None):
    """Make a fresh HWC float buffer before scaling the pixels in place."""
    if mode and pil_image.mode != mode:
        pil_image = pil_image.convert(mode)
    pixels = numpy.array(pil_image, dtype=numpy.float32)
    pixels /= 255.0
    return torch.from_numpy(pixels)


def _tensor_to_uint8(tensor):
    scaled = tensor.cpu().numpy() * 255.0
    return scaled.clip(0, 255.0, out=scaled).astype(numpy.uint8)


def _tensor2images(tensor: torch.Tensor) -> list:
    return [PIL.Image.fromarray(frame) for frame in _tensor_to_uint8(tensor)]


def _first_rgb_image(image: torch.Tensor) -> PIL.Image.Image:
    """Convert just the first frame. Seedream takes transparency from a separate mask."""
    frame = image.unsqueeze(0) if image.ndim == 3 else image[:1]
    picture = _tensor2images(frame.detach())[0]
    return picture if picture.mode == "RGB" else picture.convert("RGB")


def _image_to_base64(image: torch.Tensor | None) -> str | None:
    """Encode the first frame as Base64 JPEG, preserving disconnected inputs."""
    if image is None:
        return None
    with io.BytesIO() as bytes_io:
        _first_rgb_image(image).save(bytes_io, format="JPEG")
        data_bytes = bytes_io.getvalue()
    return base64.b64encode(data_bytes).decode("utf-8")


def safe_cat_tensors(tensors, dim=0):
    """
    Concatenate tensors, resizing any that differ from the first.
    Adaptive sizes can return images of different dimensions.
    """
    if not isinstance(tensors, list):
        return tensors
    if not tensors:
        return None

    target_tensor = tensors[0]
    target_h, target_w = target_tensor.shape[1], target_tensor.shape[2]

    processed_tensors = []
    for t in tensors:
        if t.shape[1] != target_h or t.shape[2] != target_w:
            t_permuted = t.permute(0, 3, 1, 2)
            t_resized = F.interpolate(t_permuted, size=(target_h, target_w), mode="bilinear", align_corners=False)
            t_final = t_resized.permute(0, 2, 3, 1)
            processed_tensors.append(t_final)
        else:
            processed_tensors.append(t)

    return torch.cat(processed_tensors, dim=dim)


def video_variant(video):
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


def encode_video_mp4(video):
    """Use the same format and codec as ComfyUI's video uploader."""
    from comfy_api.latest import Types

    with io.BytesIO() as buffer:
        video.save_to(buffer, format=Types.VideoContainer.MP4, codec=Types.VideoCodec.H264)
        return buffer.getvalue()


def video_source_size_bytes(video):
    """
    Size in bytes of a VIDEO's own file (path or in-memory buffer), without
    encoding anything. None when it has no source or is trimmed, since the
    uploaded file is then a re-encode of unknown size.
    """
    from comfy_api.latest import InputImpl

    # Calling get_stream_source() on generated frames or a concatenation
    # would encode the entire video, even when collecting a pending task.
    if isinstance(video, (InputImpl.VideoFromComponents, getattr(InputImpl, "VideoFromList", ()))):
        return None
    try:
        if video_variant(video) != "":
            return None
        source = video.get_stream_source()
    except Exception:
        return None
    if isinstance(source, str):
        try:
            return os.path.getsize(source)
        except OSError:
            return None
    if hasattr(source, "getbuffer"):
        return source.getbuffer().nbytes
    return None


def extract_last_frame_tensor(path):
    """
    Decode the last frame of a local video as an IMAGE tensor [1, H, W, 3],
    or None. Seeks close to the end first so long videos are not fully decoded.
    """
    try:
        import av

        with av.open(path) as container:
            stream = container.streams.video[0]
            if container.duration and container.duration > 2 * av.time_base:
                container.seek(int(container.duration - 2 * av.time_base), backward=True, any_frame=False)
            last = None
            for frame in container.decode(stream):
                last = frame
            if last is None:
                return None
            image = last.to_ndarray(format="rgb24").astype(numpy.float32) / 255.0
            return torch.from_numpy(image)[None,]
    except Exception as e:
        logger.warning(f"Failed to extract the last frame locally: {e}")
        return None


class BytePlusException(Exception):
    """
    Plugin exception whose traceback is suppressed in the console
    (byteplus_suppress_traceback = True); only the message is shown.
    """

    def __init__(self, message):
        super().__init__(message)
        self.byteplus_suppress_traceback = True


def slot_number(key):
    """The number an Autogrow slot key ends with (image_3 -> 3); keys without one sort last."""
    match = re.search(r"(\d+)$", str(key))
    return int(match.group(1)) if match else 10**6


def ordered_slot_values(values, name="media"):
    """Return connected Autogrow values in numeric slot order."""
    if values is None:
        return []
    if not isinstance(values, Mapping):
        raise BytePlusException(get_text("err_media_slots", name=name))
    return [values[key] for key in sorted(values, key=slot_number) if values[key] is not None]


def checked_choice(name, value, options):
    if not isinstance(value, str) or value not in options:
        raise BytePlusException(get_text("err_control_choice", name=name))
    return value


def checked_number(name, value, minimum, maximum, *, integer=True):
    """Check linked widget values without rounding fractions or treating booleans as counts."""
    if not isinstance(value, bool) and isinstance(value, (str, Real)):
        try:
            parsed = int(value) if integer else float(value)
        except (ValueError, OverflowError):
            pass
        else:
            if minimum <= parsed <= maximum and (not integer or isinstance(value, str) or parsed == value):
                return parsed
    key = "err_control_integer" if integer else "err_control_number"
    raise BytePlusException(get_text(key, name=name, min=minimum, max=maximum))


async def finish_cleanup(awaitable):
    """Drain an SDK worker or cleanup even on a second Stop. Callers re-raise the original interrupt."""
    task = asyncio.ensure_future(awaitable)
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


async def wait_interruptible(awaitable, poll_seconds=0.5):
    """Await while honouring ComfyUI interrupts (cancels the request, then re-raises)."""
    task = asyncio.ensure_future(awaitable)
    if task.done():
        return task.result()
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=poll_seconds)
            if done:
                return task.result()
            comfy.model_management.throw_exception_if_processing_interrupted()
    except BaseException:
        if task.cancel():
            await asyncio.gather(task, return_exceptions=True)
        raise


async def sleep_interruptible(seconds):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while True:
        comfy.model_management.throw_exception_if_processing_interrupted()
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        await asyncio.sleep(min(0.5, remaining))


_BATCH_STOP: ContextVar[threading.Event | None] = ContextVar("byteplus_batch_stop", default=None)


async def run_file_worker(operation, /, *args, discard=None):
    """Keep temporary files alive until their worker has closed them, even on repeated cancellation."""
    stop = _BATCH_STOP.get() or threading.Event()
    token = _BATCH_STOP.set(stop)
    try:
        worker = asyncio.create_task(asyncio.to_thread(operation, *args))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            stop.set()
            # Cancelling to_thread cannot stop a write. Reclaim any output that arrived too late.
            (result,) = await finish_cleanup(asyncio.gather(worker, return_exceptions=True))
            if discard is not None and not isinstance(result, BaseException):
                discard(result)
            raise
    finally:
        _BATCH_STOP.reset(token)


async def gather_cancelling(awaitables, return_exceptions=False):
    """
    asyncio.gather that never leaves siblings running. ComfyUI clears its
    interrupt flag when the first request raises InterruptProcessingException,
    so the other requests would not see it and the node would wait for all of
    them (paid work included). Here an interrupt, or any error unless
    return_exceptions is set, cancels the rest before it is re-raised.
    With return_exceptions, other errors are returned in place of results.
    """
    # Child coroutines inherit the same Stop signal, including sends queued
    # between an interrupted child and the next turn of the waiting parent.
    stop = _BATCH_STOP.get() or threading.Event()
    token = _BATCH_STOP.set(stop)
    tasks = []
    try:
        for awaitable in awaitables:
            tasks.append(asyncio.ensure_future(awaitable))
        comfy.model_management.throw_exception_if_processing_interrupted()
        pending = set(tasks)
        while pending:
            # FIRST_EXCEPTION waits past a child cancellation. Calling
            # exception() on a cancelled task propagates CancelledError.
            done, pending = await asyncio.wait(pending, timeout=0.5, return_when=asyncio.FIRST_COMPLETED)
            comfy.model_management.throw_exception_if_processing_interrupted()
            for task in done:
                error = task.exception()
                if error is not None and (not return_exceptions or not isinstance(error, Exception)):
                    raise error
    except BaseException as error:
        if isinstance(error, (comfy.model_management.InterruptProcessingException, asyncio.CancelledError)):
            stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    finally:
        _BATCH_STOP.reset(token)
    return [failure if (failure := task.exception()) is not None else task.result() for task in tasks]


_QUEUE_LOCK = threading.Lock()


def _grant_turn(waiter):
    if not waiter.done():
        waiter.set_result(None)


@contextlib.asynccontextmanager
async def keyed_lock(locks, key):
    """Queue by content across worker loops. Only the waiting loop touches its future."""
    loop = asyncio.get_running_loop()
    waiter = loop.create_future()
    with _QUEUE_LOCK:
        queue = locks.setdefault(key, {})
        if not queue:
            waiter.set_result(None)
        queue[waiter] = None
    try:
        await wait_interruptible(waiter)
        yield
    finally:
        # Cancellation can arrive before, during or after the handoff. The
        # front of the queue owns the turn even if it has not woken up yet.
        with _QUEUE_LOCK:
            first = next(iter(queue)) is waiter
            del queue[waiter]
            if not queue:
                del locks[key]
            elif first:
                successor = next(iter(queue))
                if successor.get_loop() is loop:
                    _grant_turn(successor)
                else:
                    successor.get_loop().call_soon_threadsafe(_grant_turn, successor)


def plain_text(key, **kwargs):
    """A message without the console prefix, for use inside another message or on a node."""
    return get_text(key, **kwargs).removeprefix(LOG_PREFIX)


def workflow_client_id(ps_instance=None):
    """The current WebSocket session, when the server can identify it."""
    try:
        if ps_instance is None:
            from server import PromptServer

            ps_instance = PromptServer.instance
        client_id = getattr(ps_instance, "client_id", None)
        if not isinstance(client_id, str) or not client_id:
            return None
        try:
            from comfy_execution.utils import get_executing_context
        except ImportError:
            return client_id
        context = get_executing_context()
        current_prompt = getattr(ps_instance, "last_prompt_id", None)
        if context and current_prompt and context.prompt_id != current_prompt:
            return None
        return client_id
    except (ImportError, AttributeError):
        return None


def is_local_single_user():
    """Whether the current server is suitable for state shared between workflow runs."""
    from comfy.cli_args import args

    if args.multi_user:
        return False
    try:
        hosts = (part.strip().lower() for part in args.listen.split(","))
        return all(host == "localhost" or ipaddress.ip_address(host).is_loopback for host in hosts)
    except (AttributeError, ValueError):
        return False


def send_node_text(node_id, text, ps_instance=None):
    """Send progress text only to the current workflow's WebSocket client."""
    if not node_id:
        return
    try:
        if ps_instance is None:
            from server import PromptServer

            ps_instance = PromptServer.instance
        client_id = workflow_client_id(ps_instance)
        if client_id:
            ps_instance.send_progress_text(safe_diagnostic(text).replace(LOG_PREFIX, "", 1), node_id, sid=client_id)
    except Exception:
        pass


_STORAGE_UPLOAD_LOCKS: dict = {}
_STORAGE_CACHE_LOCK = threading.Lock()
COMFY_UPLOAD_CACHE: dict[tuple, tuple[str, float]] = {}
COMFY_UPLOAD_CACHE_TTL_SECONDS = 12 * 3600  # Comfy.org links last about 24 h
COMFY_UPLOAD_CACHE_MAX_ENTRIES = 128


def _reserve_upload(cache_key):
    # A missing identity disables both reuse and coordination.
    return keyed_lock(_STORAGE_UPLOAD_LOCKS, cache_key) if cache_key else contextlib.nullcontext()


def _cache_upload(cache, key, entry, limit):
    # Different keys can finish on different worker loops. Eviction and
    # refresh must update the same insertion order atomically.
    with _STORAGE_CACHE_LOCK:
        cache.pop(key, None)
        cache[key] = entry
        while len(cache) > limit:
            cache.pop(next(iter(cache)))


def comfy_storage_principal(node_cls):
    """Fingerprint the effective Comfy.org credential, or disable cache reuse."""
    hidden = getattr(node_cls, "hidden", None)
    for name in ("auth_token_comfy_org", "api_key_comfy_org"):
        value = getattr(hidden, name, None)
        if isinstance(value, str) and value:
            return hashlib.sha256(f"{name}:{value}".encode()).hexdigest()
    return None


async def upload_bytes_to_comfy_storage(
    node_cls,
    data,
    filename,
    mime_type,
    *,
    cache_kind,
    unavailable_key,
    failed_key,
    done_key=None,
    **message_kwargs,
):
    """
    Comfy.org storage URL for media an API only takes as a public link,
    reused for the same storage credential and content within
    COMFY_UPLOAD_CACHE_TTL_SECONDS. Needs a Comfy.org login; the helper is
    internal to ComfyUI and missing with --disable-api-nodes. Message keys get
    message_kwargs plus e.
    """
    principal = comfy_storage_principal(node_cls)
    cache_key = None
    if principal:
        # Hashing a large batch of audio and image payloads blocks Stop.
        digest = await asyncio.to_thread(hashlib.sha256, data) if len(data) >= 1024 * 1024 else hashlib.sha256(data)
        cache_key = (principal, cache_kind, mime_type, digest.hexdigest())
    async with _reserve_upload(cache_key):
        cached = (
            COMFY_UPLOAD_CACHE.get(cache_key) if cache_key and comfy_storage_principal(node_cls) == principal else None
        )
        if cached and time.time() - cached[1] < COMFY_UPLOAD_CACHE_TTL_SECONDS:
            return cached[0]
        try:
            from comfy_api_nodes.util import upload_file_to_comfyapi
        except Exception as e:
            raise BytePlusException(get_text(unavailable_key, e=e, **message_kwargs)) from e
        try:
            # A repeated name can overwrite the object behind an earlier signed URL.
            object_name = uuid.uuid4().hex + os.path.splitext(filename)[1]
            url = await upload_file_to_comfyapi(node_cls, io.BytesIO(data), object_name, mime_type, wait_label=None)
        except comfy.model_management.InterruptProcessingException:
            raise
        except Exception as e:
            raise BytePlusException(get_text(failed_key, e=e, **message_kwargs)) from None
        if cache_key and comfy_storage_principal(node_cls) == principal:
            _cache_upload(COMFY_UPLOAD_CACHE, cache_key, (url, time.time()), COMFY_UPLOAD_CACHE_MAX_ENTRIES)
        if done_key:
            log_msg(done_key, **message_kwargs)
        return url


class BytePlusClients:
    """
    The Ark client with its API key, region and (optional) asset-library IAM
    credentials. Never serialized into outputs.
    billed_ark: the same client without automatic retries, for calls that
    start paid work (see call_billed).
    """

    def __init__(self, ark_client, api_key=None, region=DEFAULT_REGION, asset_credentials=None, billed_ark=None):
        self.ark = ark_client
        self.billed_ark = billed_ark
        self.api_key = api_key
        self.region = region
        self.asset_credentials = asset_credentials


# The ModelArk client every node uses: the key and region saved in Settings >
# BytePlus (BYTEPLUS_API_KEY / BYTEPLUS_REGION, from the environment or
# user/.env; see credentials.py). Rebuilt when the key or region changes, so a
# new key needs no restart. Mutated in place; holds at most the current client.
_CLIENT_CACHE: dict[str, BytePlusClients] = {}


def _make_ark_client(api_key, base_url, **options):
    from byteplussdkarkruntime._constants import DEFAULT_CONNECTION_LIMITS, DEFAULT_TIMEOUT

    http = httpx.Client(timeout=DEFAULT_TIMEOUT, limits=DEFAULT_CONNECTION_LIMITS, follow_redirects=False)
    try:
        ark = Ark(api_key=api_key, base_url=base_url, http_client=http, **options)
    except BaseException:
        http.close()
        raise
    request = getattr(ark, "request", None)
    if request is not None:
        sdk_logger = logging.getLogger("byteplussdkarkruntime._base_client")
        ark.request = private_sdk_logging(sdk_logger)(request)
        weakref.finalize(ark, http.close)
    return ark


def _query_identity(key, region, scope):
    return hashlib.sha256(json.dumps([key, region, scope], sort_keys=True).encode()).hexdigest()


def query_fingerprint(settings, scope):
    """Partition private listings by the credentials and route selected at queue time."""
    key = credentials.get_setting(credentials.MODELARK_KEY_ENV, file_values=settings)
    return _query_identity(key, credentials.get_default_region(settings), scope)


def check_query_owner(node, client, scope, *, refresh_scope=None):
    # ComfyUI computes is_changed before dependencies run and caches under that
    # key even if the user changes credentials while a dependency is running.
    hidden = getattr(node, "hidden", None)
    graph = getattr(hidden, "dynprompt", None)
    if graph is None:
        return
    cached = graph.get_node(hidden.unique_id).get("is_changed")
    if cached is None:
        return  # No fingerprint when the host skips cache setup.
    marker = cached[0] if isinstance(cached, list) and len(cached) == 1 else None
    if refresh_scope is not None and isinstance(marker, (list, tuple)) and len(marker) == 2:
        marker, _nonce = marker
        scope = refresh_scope
    if marker != _query_identity(client.api_key, client.region, scope):
        raise BytePlusException(get_text("err_query_settings_changed"))


def get_client():
    """BytePlusClients for the saved ModelArk key; raises when none is set."""
    # Use a single file snapshot even if Settings rotates credentials during this call.
    file_values = credentials.read_env_file()
    api_key = credentials.get_setting(credentials.MODELARK_KEY_ENV, file_values=file_values)
    if not api_key:
        raise BytePlusException(get_text("err_no_api_key", path=credentials.env_file_path()))
    if not credentials.valid_api_key(api_key):
        raise BytePlusException(get_text("err_invalid_modelark_key"))
    asset_credentials = credentials.get_asset_credentials(file_values)
    region = credentials.get_default_region(file_values)
    cached = _CLIENT_CACHE.get("client")
    if cached is not None and (cached.api_key, cached.region) == (api_key, region):
        if cached.asset_credentials == asset_credentials:
            return cached
        # Keep the SDK connection pools, but leave in-flight nodes' IAM identity alone.
        ark, billed = cached.ark, cached.billed_ark
    else:
        base_url = REGION_BASE_URLS[region]
        ark = _make_ark_client(api_key, base_url)
        billed = _make_ark_client(api_key, base_url, max_retries=0)
    client = BytePlusClients(ark, api_key, region, asset_credentials, billed_ark=billed)
    _CLIENT_CACHE["client"] = client
    return client


def with_client(param, factory):
    """
    Decorator for a node's ``execute`` (put it under ``@classmethod``): the
    client is not a node input, so ``factory()`` supplies it as ``param``.
    Tests pass their own client, positionally or by keyword.
    """

    def decorate(fn):
        def inject(args, kwargs):
            if args or kwargs.get(param) is not None:
                return kwargs
            return {**kwargs, param: factory()}

        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def wrapper(cls, *args, **kwargs):
                return await fn(cls, *args, **inject(args, kwargs))
        else:

            @functools.wraps(fn)
            def wrapper(cls, *args, **kwargs):
                return fn(cls, *args, **inject(args, kwargs))

        return wrapper

    return decorate


# The Ark SDK retries a failed request up to twice: on timeouts, 408, 409, 429
# and 5xx. For a call that starts paid work (task creation, image generation,
# LLM responses) a retry after a timeout or server error can create and bill
# the same work twice: the first request may have gone through, and ModelArk
# has no idempotency key (ComfyUI core sends Idempotency-Key to its proxy for
# the same reason). Those calls use billed_ark (no SDK retries) via
# call_billed, which only retries rate limits: a 429 means nothing started.
BILLED_RATE_LIMIT_RETRIES = 2

# If a future SDK omits this exception, an empty tuple catches nothing.
ArkRateLimitError = getattr(ark_errors, "ArkRateLimitError", ())


def billed_ark(client):
    """The Ark client for calls that start paid work: no automatic retries."""
    return getattr(client, "billed_ark", None) or client.ark


_BILLED_INTERRUPT_LOCK = threading.Lock()


def check_batch_stop(stop=None):
    if stop is None:
        stop = _BATCH_STOP.get()
    # ComfyUI clears Stop when the first worker observes it. Propagate it to
    # the batch before another worker can start or retry a paid operation.
    with _BILLED_INTERRUPT_LOCK:
        if stop is not None and stop.is_set():
            raise comfy.model_management.InterruptProcessingException()
        if comfy.model_management.processing_interrupted():
            if stop is not None:
                stop.set()
            comfy.model_management.throw_exception_if_processing_interrupted()
            # A concurrent observer may already have consumed the global flag.
            raise comfy.model_management.InterruptProcessingException()


def call_billed(create, /, *, _stop=None, **kwargs):
    """
    Run a call that starts paid work (blocking; call it in a worker thread).
    Only rate limits are retried, after 1 s and 2 s.
    """
    for attempt in range(BILLED_RATE_LIMIT_RETRIES + 1):
        check_batch_stop(_stop)
        try:
            return create(**kwargs)
        except ArkRateLimitError:
            if attempt >= BILLED_RATE_LIMIT_RETRIES:
                raise
            check_batch_stop(_stop)
            time.sleep(2**attempt)


async def call_billed_interruptible(create, /, *, _stop=None, **kwargs):
    """Cancel local waiting and prevent a worker in rate-limit backoff from retrying."""
    stop = _stop if _stop is not None else threading.Event()
    try:
        return await wait_interruptible(asyncio.to_thread(call_billed, create, _stop=stop, **kwargs))
    except (comfy.model_management.InterruptProcessingException, asyncio.CancelledError):
        # Cancelling asyncio.to_thread alone cannot stop a running SDK thread.
        stop.set()
        raise


def api_key_fingerprint(api_key):
    """Short one-way fingerprint of a key, to tell keys apart without storing them."""
    return hashlib.sha256(api_key.strip().encode("utf-8")).hexdigest()[:16]


def client_owner(client):
    """(key fingerprint, region): work started with one key and region only exists there."""
    api_key = getattr(client, "api_key", None) or ""
    return (api_key_fingerprint(api_key) if api_key else "", getattr(client, "region", None))
