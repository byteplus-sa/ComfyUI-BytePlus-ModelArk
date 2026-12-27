import os
import contextlib
import io
import base64
import asyncio
import aiohttp
import torch
import numpy
import PIL.Image
import folder_paths
import tempfile
import urllib.parse
import ipaddress
import comfy.model_management
from yarl import URL
from comfy_api.input_impl import VideoFromFile
from .core_style import PublicOnlyResolver, _is_global_address
from .nodes_shared import log_msg, run_file_worker, wait_interruptible

DEFAULT_DOWNLOAD_TIMEOUT = 60
DEFAULT_DOWNLOAD_RETRIES = 3
DOWNLOAD_RETRY_DELAY_SECONDS = 2
RETRYABLE_CLIENT_STATUSES = (408, 429)
MAX_IMAGE_DOWNLOAD_BYTES = 128 * 1024**2
# MediaKit supports ten minutes at up to 150 Mbps. Allow container and audio overhead.
MAX_MEDIA_DOWNLOAD_BYTES = 16 * 1024**3
# Generated videos can be large: no total time limit, only a stalled connection
# times out (like ComfyUI core's download_url_to_video_output).
VIDEO_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=60, sock_read=120)


def validate_public_url(url: str) -> str:
    if (
        not isinstance(url, str)
        or not url
        or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in url)
    ):
        raise aiohttp.InvalidURL("Expected a public HTTP(S) media URL")
    try:
        parsed = URL(url)
        host = (parsed.raw_host or "").rstrip(".").lower()
        port = parsed.port
    except ValueError:
        raise aiohttp.InvalidURL("Invalid media URL") from None
    if (
        parsed.scheme not in ("http", "https")
        or not host
        or parsed.user is not None
        or parsed.password is not None
        or port == 0
        or host == "localhost"
        or host.endswith((".localhost", ".local"))
    ):
        raise aiohttp.InvalidURL("Expected a public HTTP(S) media URL without credentials")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Some HTTP clients skip DNS for numeric-looking hosts.
        if ":" in host or all(char in "0123456789." for char in host):
            raise aiohttp.InvalidURL("Expected a canonical media IP address") from None
        address = None
    if address is not None and not _is_global_address(address):
        raise aiohttp.InvalidURL("Private media addresses are not allowed")
    return url


def public_download_session(*, timeout=None, force_close=False):
    kwargs = {"timeout": timeout} if timeout is not None else {}
    connector = aiohttp.TCPConnector(resolver=PublicOnlyResolver(), force_close=force_close)
    return aiohttp.ClientSession(connector=connector, cookie_jar=aiohttp.DummyCookieJar(), **kwargs)


@contextlib.asynccontextmanager
async def public_download_response(session, url, timeout):
    current = url
    for _ in range(6):
        validate_public_url(current)
        async with session.get(current, timeout=timeout, allow_redirects=False) as response:
            if response.status in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location:
                    raise aiohttp.InvalidURL("Media redirect has no destination")
                current = urllib.parse.urljoin(current, location)
                continue
            yield response
            return
    raise aiohttp.InvalidURL("Too many media redirects")


class DownloadLimitError(ValueError):
    """A media result exceeded its supported download size."""


def download_host(url: str) -> str:
    """A diagnostic host; a media capability may be carried anywhere else in the URL."""
    if not isinstance(url, str):
        return "[redacted]"
    try:
        return urllib.parse.urlsplit(url).hostname or "[redacted]"
    except (TypeError, ValueError):
        return "[redacted]"


def describe_download_error(error: BaseException) -> str:
    """A short reason without the link (aiohttp's text includes the full signed URL)."""
    if isinstance(error, aiohttp.ClientResponseError):
        return f"HTTP {error.status}"
    # asyncio.TimeoutError and the built-in exception are distinct on Python 3.10.
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return "timed out"
    if isinstance(error, DownloadLimitError):
        return "media download exceeds the size limit"
    return type(error).__name__


def url_file_extension(url: str, default: str) -> str:
    """The extension of the link's path (never its query), letters and digits only."""
    if not isinstance(url, str):
        return default
    try:
        extension = os.path.splitext(urllib.parse.urlparse(url).path)[1][1:]
    except ValueError:
        return default
    return extension if extension.isascii() and extension.isalnum() else default


def _download_error_is_retryable(error: BaseException) -> bool:
    if isinstance(error, aiohttp.ClientResponseError):
        return error.status >= 500 or error.status in RETRYABLE_CLIENT_STATUSES
    return not isinstance(error, aiohttp.InvalidURL)


async def _with_download_retries(attempt_once, retries: int):
    for attempt in range(1, retries + 2):
        try:
            return await attempt_once()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            if attempt > retries or not _download_error_is_retryable(e):
                raise
            log_msg(
                "download_retry",
                attempt=attempt,
                total=retries + 1,
                delay=DOWNLOAD_RETRY_DELAY_SECONDS,
                e=describe_download_error(e),
            )
            await asyncio.sleep(DOWNLOAD_RETRY_DELAY_SECONDS)


async def _bounded_chunks(response, max_bytes):
    if max_bytes <= 0:
        raise DownloadLimitError("Media download limits must be positive.")
    remaining = max_bytes
    while chunk := await response.content.read(min(1024 * 1024, remaining + 1)):
        remaining -= len(chunk)
        if remaining < 0:
            raise DownloadLimitError("Media download exceeds the size limit.")
        yield chunk


def _image_bytes_to_tensor(image_data: bytes, mode: str = "RGB") -> torch.Tensor:
    """Decode RGB or RGBA as a single floating point image in [0, 1]."""
    with PIL.Image.open(io.BytesIO(image_data)) as source:
        pixels = numpy.array(source if source.mode == mode else source.convert(mode), dtype=numpy.float32)
    pixels /= 255.0
    return torch.from_numpy(pixels)[None,]


def _image_bytes_to_rgba_tensor(image_data: bytes) -> torch.Tensor:
    return _image_bytes_to_tensor(image_data, "RGBA")


async def download_url_to_rgba_tensor_async(session: aiohttp.ClientSession, url: str) -> torch.Tensor | None:
    """
    Download an image and convert it to a (1, H, W, 4) RGBA tensor.
    """
    if not url:
        return None
    try:
        image_data = await _fetch_data_from_url_async(session, url)
        return await asyncio.to_thread(_image_bytes_to_rgba_tensor, image_data)
    except Exception as e:
        log_msg("err_download_url", url=download_host(url), e=describe_download_error(e))
        return None


async def image_bytes_to_tensor_async(image_data: bytes) -> torch.Tensor | None:
    if not image_data:
        return None
    try:
        return await asyncio.to_thread(_image_bytes_to_tensor, image_data)
    except Exception as e:
        log_msg("err_convert_tensor", e=e)
        return None


async def b64_image_to_tensor_async(b64_data: str) -> torch.Tensor | None:
    if not b64_data:
        return None
    try:
        image_data = base64.b64decode(b64_data)
    except Exception as e:
        log_msg("err_convert_tensor", e=e)
        return None
    return await image_bytes_to_tensor_async(image_data)


async def _fetch_data_from_url_async(
    session: aiohttp.ClientSession,
    url: str,
    timeout: int | aiohttp.ClientTimeout = DEFAULT_DOWNLOAD_TIMEOUT,
    retries: int = DEFAULT_DOWNLOAD_RETRIES,
    *,
    max_bytes: int | None = None,
) -> bytes:
    """
    Fetch a URL asynchronously, retrying network errors, timeouts, 408, 429
    and 5xx.
    """
    client_timeout = timeout if isinstance(timeout, aiohttp.ClientTimeout) else aiohttp.ClientTimeout(total=timeout)
    limit = MAX_IMAGE_DOWNLOAD_BYTES if max_bytes is None else max_bytes

    async def attempt_once():
        async with public_download_response(session, url, client_timeout) as response:
            response.raise_for_status()
            with io.BytesIO() as data:
                async for chunk in _bounded_chunks(response, limit):
                    data.write(chunk)
                return data.getvalue()

    return await _with_download_retries(attempt_once, retries)


async def download_url_to_image_tensor_async(session: aiohttp.ClientSession, url: str) -> torch.Tensor | None:
    """
    Download an image and convert it to a (B, H, W, C) tensor.
    """
    if not url:
        return None
    try:
        image_data = await _fetch_data_from_url_async(session, url)
        return await image_bytes_to_tensor_async(image_data)
    except Exception as e:
        log_msg("err_download_url", url=download_host(url), e=describe_download_error(e))
        return None


def _temp_download_path(prefix: str, seed: int | None, save_path_name: str, file_ext: str) -> str:
    if seed is not None:
        prefix = f"{prefix}_seed_{seed}"

    output_dir = folder_paths.get_temp_directory()
    if save_path_name:
        output_dir = os.path.join(output_dir, save_path_name)

    (full_output_folder, filename, _, _, _) = folder_paths.get_save_image_path(prefix, output_dir)
    os.makedirs(full_output_folder, exist_ok=True)

    descriptor, path = tempfile.mkstemp(dir=full_output_folder, prefix=f"{filename}_", suffix=f".{file_ext}")
    os.close(descriptor)
    return path


async def _download_to_temp_base(
    session: aiohttp.ClientSession,
    url: str,
    prefix: str,
    seed: int | None,
    save_path_name: str,
    file_ext: str,
) -> tuple[str | None, bytes | None]:
    """
    Download a file into the temp directory.
    """
    if not url:
        return (None, None)

    final_path = None
    keep = False
    try:
        final_path = _temp_download_path(prefix, seed, save_path_name, file_ext)
        data = await _fetch_data_from_url_async(session, url)
        with open(final_path, "wb") as f:
            f.write(data)
        keep = True
        return (final_path, data)
    except comfy.model_management.InterruptProcessingException:
        raise
    except Exception as e:
        log_msg("err_download_url", url=download_host(url), e=describe_download_error(e))
        return (None, None)
    finally:
        if final_path and not keep:
            with contextlib.suppress(OSError):
                os.remove(final_path)


async def _download_to_file_stream_async(
    session: aiohttp.ClientSession,
    url: str,
    file_path: str,
    timeout: int | aiohttp.ClientTimeout = DEFAULT_DOWNLOAD_TIMEOUT,
    retries: int = DEFAULT_DOWNLOAD_RETRIES,
    *,
    max_bytes: int | None = None,
) -> bool:
    """
    Stream a download to a file. timeout is the limit in seconds for each
    attempt, or an aiohttp.ClientTimeout (e.g. no total limit, only a stall
    limit, for large files).
    """
    client_timeout = timeout if isinstance(timeout, aiohttp.ClientTimeout) else aiohttp.ClientTimeout(total=timeout)

    async def attempt_once():
        async with public_download_response(session, url, client_timeout) as response:
            response.raise_for_status()
            with open(file_path, "wb") as f:
                limit = MAX_MEDIA_DOWNLOAD_BYTES if max_bytes is None else max_bytes
                async for chunk in _bounded_chunks(response, limit):
                    f.write(chunk)
                if not f.tell():
                    raise ValueError("Empty media download")
        return True

    return await _with_download_retries(attempt_once, retries)


async def download_to_file(
    session: aiohttp.ClientSession,
    url: str,
    path: str,
    timeout: int | aiohttp.ClientTimeout = VIDEO_DOWNLOAD_TIMEOUT,
    *,
    max_bytes: int | None = None,
) -> None:
    """
    Stream a (possibly very large) download to path, honouring ComfyUI
    interrupts. The partly written file is removed when the download fails or
    is interrupted. Errors are raised as they are; they can carry the signed
    link, so callers describe them with describe_download_error.
    """
    try:
        options = {"max_bytes": max_bytes} if max_bytes is not None else {}
        await wait_interruptible(_download_to_file_stream_async(session, url, path, timeout=timeout, **options))
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(path)
        raise


async def download_video_artifact(url: str, service: str) -> VideoFromFile:
    """Keep the local file only after the video is readable, including on interruption."""
    if not service.isalnum():
        raise ValueError("Expected a single service directory name.")
    directory = os.path.join(folder_paths.get_temp_directory(), "BytePlus", service)
    os.makedirs(directory, exist_ok=True)
    descriptor, path = tempfile.mkstemp(suffix=".mp4", dir=directory)
    try:
        os.close(descriptor)
        async with public_download_session(timeout=VIDEO_DOWNLOAD_TIMEOUT) as session:
            await download_to_file(session, url, path)
        video = VideoFromFile(path)
        await wait_interruptible(run_file_worker(video.get_dimensions))
        return video
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise


async def download_to_temp(
    session: aiohttp.ClientSession,
    url: str,
    prefix: str,
    file_ext: str,
    seed: int | None = None,
    save_path_name: str = "",
    timeout: int | aiohttp.ClientTimeout = VIDEO_DOWNLOAD_TIMEOUT,
) -> str:
    """
    Download a file into the temp directory and return its path.
    """
    path = _temp_download_path(prefix, seed, save_path_name, file_ext)
    await download_to_file(session, url, path, timeout)
    return path


async def download_video_to_temp(
    session: aiohttp.ClientSession,
    url: str,
    prefix: str,
    seed: int | None,
    save_path_name: str,
) -> str | None:
    """
    Download a video into the temp directory and return its path.
    """
    if not url:
        return None

    try:
        return await download_to_temp(
            session, url, prefix, url_file_extension(url, "mp4"), seed=seed, save_path_name=save_path_name
        )
    except comfy.model_management.InterruptProcessingException:
        raise
    except Exception as e:
        log_msg("err_download_url", url=download_host(url), e=describe_download_error(e))
        return None


async def download_image_to_temp(
    session: aiohttp.ClientSession,
    url: str,
    prefix: str,
    seed: int | None,
    save_path_name: str,
) -> tuple[torch.Tensor | None, str | None]:
    """
    Download an image into the temp directory; return its tensor and path.
    """
    if not url:
        return (None, None)

    file_ext = url_file_extension(url, "jpg")
    (path, data) = await _download_to_temp_base(session, url, prefix, seed, save_path_name, file_ext)

    tensor = None
    if path and data:
        tensor = await image_bytes_to_tensor_async(data)

    return (tensor, path)
