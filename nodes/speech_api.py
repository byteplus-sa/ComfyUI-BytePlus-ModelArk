import asyncio
import base64
import binascii
import json
import re
import uuid

import aiohttp

from .constants import (
    DEFAULT_SPEECH_REGION,
    SPEECH_API_KEYS_CONSOLE_URL,
    SPEECH_ERROR_TEXT,
    SPEECH_REGION_BASE_URLS,
    SPEECH_POLL_MAX_ERRORS,
    SPEECH_REQUEST_TIMEOUT_SECONDS,
    SPEECH_SUCCESS_CODES,
)
from .http_requests import RetryableRequestError, await_request, is_retryable_status, retry_transient, send_http_request
from .nodes_shared import (
    BytePlusException,
    check_batch_stop,
    get_text,
    plain_text,
    safe_diagnostic,
    wait_interruptible,
)
from .utils_download import _fetch_data_from_url_async, public_download_session


class SeedSpeechClient:
    """
    Seed Speech API key and endpoint for the region. Never serialized into
    outputs.
    """

    def __init__(self, api_key, region=DEFAULT_SPEECH_REGION):
        self.api_key = api_key
        self.region = region if region in SPEECH_REGION_BASE_URLS else DEFAULT_SPEECH_REGION
        self.base_url = SPEECH_REGION_BASE_URLS[self.region]

    def __repr__(self):
        return f"SeedSpeechClient(region={self.region!r})"


class SpeechResponse:
    def __init__(self, status, headers, body):
        self.status = int(status)
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body = body or b""

    @property
    def logid(self):
        value = self.headers.get("x-tt-logid", "")
        return value if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) else ""

    @property
    def status_code(self):
        """X-Api-Status-Code (ASR), as int, or None."""
        return _as_int(self.headers.get("x-api-status-code"))

    def asr_status(self, body):
        """Read the ASR status before consuming even a partially populated result."""
        status = self.status_code
        if status is not None and status not in SPEECH_SUCCESS_CODES:
            return status
        if isinstance(body, dict):
            for source in (body.get("error"), body.get("header"), body):
                if isinstance(source, dict):
                    code = _as_int(source.get("code", source.get("status_code")))
                    if code is not None and code not in SPEECH_SUCCESS_CODES:
                        return code
        return status

    def text(self):
        return self.body.decode("utf-8", errors="replace")

    def json(self):
        try:
            return json.loads(self.body) if self.body else {}
        except ValueError:
            return None


def _as_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def describe_speech_error(code, message, status=None):
    """Use provider details to select guidance without exposing free-form response text."""
    message = str(message or "").strip()
    lowered = message.lower()
    if status == 401 or code == 45000010 or ("api" in lowered and "key" in lowered and "invalid" in lowered):
        return plain_text("speech_err_auth", url=SPEECH_API_KEYS_CONSOLE_URL)
    if "quota exceeded" in lowered and "concurrency" in lowered:
        return plain_text("speech_err_concurrency")
    if code == 45000000 and "speaker" in lowered:
        return plain_text("speech_err_speaker")
    if code == 40402003 or "exceededtextlimit" in lowered.replace(" ", ""):
        return plain_text("speech_err_text_limit")
    if code == 55000031:
        return plain_text("speech_err_busy")
    if code == 45000001:
        return plain_text("speech_err_params")
    if code == 45000002:
        return plain_text("speech_err_empty_input_audio")
    if code == 45000151:
        return plain_text("speech_err_audio_format")
    if code is None and "snr too low" in lowered:
        return SPEECH_ERROR_TEXT[45001112]
    if code in SPEECH_ERROR_TEXT:
        return SPEECH_ERROR_TEXT[code]
    return plain_text("speech_err_provider")


def speech_error(operation, response=None, code=None, message=None):
    """BytePlusException for a failed Seed Speech call (HTTP, body or header code)."""
    status = response.status if response is not None else 200
    if response is not None and (code is None or message is None):
        body = response.json()
        if isinstance(body, dict):
            nested = body.get("header") if isinstance(body.get("header"), dict) else body.get("error")
            source = nested if isinstance(nested, dict) else body
            if code is None:
                code = _as_int(source.get("code", source.get("status_code")))
            if message is None:
                message = source.get("message") or source.get("msg")
        if code is None:
            code = response.status_code
        if message is None:
            message = response.headers.get("x-api-message")
    logid = response.logid if response is not None else ""
    return BytePlusException(
        get_text(
            "speech_request_failed",
            operation=operation,
            status=status,
            code=code if code is not None else "-",
            message=describe_speech_error(code, message if isinstance(message, str) else "", status),
            logid=f" (log ID: {logid})" if logid else "",
        )
    )


def b64decode_audio(data):
    try:
        return base64.b64decode(data, validate=False)
    except (binascii.Error, ValueError, TypeError) as e:
        raise BytePlusException(get_text("speech_audio_decode_failed", e=e)) from e


def check_code(operation, response, code, message=None):
    code = _as_int(code)
    if code is not None and code not in SPEECH_SUCCESS_CODES:
        raise speech_error(operation, response, code=code, message=message)


async def _send(method, url, headers, body, timeout):
    """One HTTP request; tests replace this function."""
    if method == "GET" and not headers and body is None:
        async with public_download_session() as session:
            data = await _fetch_data_from_url_async(session, url, timeout=timeout)
        return SpeechResponse(200, {}, data)
    check_batch_stop()
    status, response_headers, response_body = await send_http_request(method, url, headers, body, timeout)
    return SpeechResponse(status, response_headers, response_body)


async def speech_post(
    client,
    path,
    body,
    *,
    operation,
    headers=None,
    timeout=SPEECH_REQUEST_TIMEOUT_SECONDS,
    request_id_header="X-Api-Request-Id",
    error_handler=None,
):
    """
    POST JSON to Seed Speech with the X-Api-Key header and a fresh
    X-Api-Request-Id (callers may override it). Raises RetryableRequestError
    for network errors and HTTP errors; the caller checks body/header codes.
    """
    request_headers = {
        "X-Api-Key": client.api_key,
        request_id_header: str(uuid.uuid4()),
        "Content-Type": "application/json",
    }
    request_headers.update(headers or {})
    response = await await_request(
        _send("POST", client.base_url + path, request_headers, body, timeout),
        get_text("speech_timeout", operation=operation, seconds=timeout),
        lambda e: get_text("speech_network_error", operation=operation, e=e),
    )
    # A provider may echo the credential in a syntactically valid trace ID.
    # Drop it before either an HTTP failure or a later body error can display it.
    if client.api_key and client.api_key in response.logid:
        response.headers.pop("x-tt-logid", None)
    if not 200 <= response.status < 300:
        raise RetryableRequestError(
            str(error_handler(response) if error_handler else speech_error(operation, response)),
            retryable=is_retryable_status(response.status),
            status=response.status,
        )
    return response


async def speech_poll(client, path, body, *, operation, poll_seconds, headers=None):
    """speech_post for status queries of a submitted task: transient failures are retried."""
    return await retry_transient(
        lambda: speech_post(client, path, body, operation=operation, headers=headers),
        max_errors=SPEECH_POLL_MAX_ERRORS,
        poll_seconds=poll_seconds,
    )


async def download_bytes(url, operation, timeout=SPEECH_REQUEST_TIMEOUT_SECONDS):
    try:
        response = await wait_interruptible(_send("GET", url, {}, None, timeout))
    except asyncio.TimeoutError:
        raise BytePlusException(get_text("speech_timeout", operation=operation, seconds=timeout)) from None
    except (aiohttp.ClientError, ValueError) as e:
        raise BytePlusException(get_text("speech_network_error", operation=operation, e=safe_diagnostic(e))) from None
    if not 200 <= response.status < 300:
        raise speech_error(operation, response, code=response.status)
    return response.body


def iter_json_objects(text):
    """
    JSON objects from a streamed body: newline-delimited, concatenated, or
    server-sent-event style ("data: {...}") lines.
    """
    text = re.sub(r"(?m)^\s*data:\s*", "", text)
    decoder = json.JSONDecoder()
    index = 0
    while index < len(text):
        while index < len(text) and text[index] not in "{[":
            index += 1
        if index >= len(text):
            return
        try:
            obj, index = decoder.raw_decode(text, index)
        except ValueError:
            # Failing beats returning silently truncated audio.
            raise BytePlusException(get_text("speech_stream_unreadable", position=index)) from None
        if isinstance(obj, dict):
            yield obj
        elif isinstance(obj, list):
            yield from (item for item in obj if isinstance(item, dict))
