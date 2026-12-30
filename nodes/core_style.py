"""
Shared pieces for nodes shaped like ComfyUI core's ByteDance partner nodes
(comfy_api_nodes/nodes_bytedance.py): the same seed/watermark widgets, this
pack's extras as advanced inputs, the linked-output check, and resolving
reference strings (asset IDs, asset:// URIs, https links) for Seedance.
"""

import asyncio
import ipaddress
import os
import socket
from numbers import Integral
from urllib.parse import urljoin, urlparse

import aiohttp
import aiohttp.abc
from comfy_api.latest import io as comfy_io

from .constants import ASSET_URI_PREFIX, MAX_GENERATION_COUNT
from .model_endpoints import EndpointDefaultsRerun
from .models_config import MODEL_REGION_EXCLUSIONS
from .nodes_shared import BytePlusException, gather_cancelling, get_text, wait_interruptible

SEED_MAX = 2147483647
SEEDANCE_SEED_TOOLTIP = (
    "Seed controls whether the node should re-run; results are non-deterministic regardless of seed."
)

REFERENCE_KINDS = ("image", "video", "audio")
_URL_EXTENSION_KINDS = {
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
    ".webp": "image",
    ".bmp": "image",
    ".tif": "image",
    ".tiff": "image",
    ".gif": "image",
    ".heic": "image",
    ".heif": "image",
    ".mp4": "video",
    ".mov": "video",
    ".mp3": "audio",
    ".wav": "audio",
    ".m4a": "audio",
    ".aac": "audio",
    ".ogg": "audio",
    ".flac": "audio",
}
_ASSET_TYPE_KINDS = {"Image": "image", "Video": "video", "Audio": "audio"}
_URL_PROBE_TIMEOUT_SECONDS = 15
_MAX_PROBE_REDIRECTS = 3
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
# Parallel GetAsset / link probes per node run.
_REFERENCE_LOOKUP_CONCURRENCY = 8


def seed_input(default=0, tooltip=SEEDANCE_SEED_TOOLTIP, optional=False):
    """Core's seed widget: 0..2^31-1 with control_after_generate."""
    return comfy_io.Int.Input(
        "seed",
        default=default,
        min=0,
        max=SEED_MAX,
        step=1,
        display_mode=comfy_io.NumberDisplay.number,
        control_after_generate=True,
        tooltip=tooltip,
        optional=optional,
    )


def watermark_input(tooltip="Whether to add a watermark to the video.", optional=False):
    return comfy_io.Boolean.Input(
        "watermark",
        default=False,
        tooltip=tooltip,
        advanced=True,
        optional=optional,
    )


def checked_generation_count(value):
    """Validate connected counts before scheduling billed requests."""
    if value is None:
        return 1
    if isinstance(value, Integral) and not isinstance(value, bool):
        count = int(value)
        if 1 <= count <= MAX_GENERATION_COUNT:
            return count
    raise BytePlusException(get_text("err_generation_count", maximum=MAX_GENERATION_COUNT))


def generation_count_input(seeded=True):
    """seeded=False for a node that sends no seed (Draft to Final): generation N then has no seed + N."""
    tooltip = "Number of separate generations to run in parallel."
    if seeded:
        tooltip += " With several, generation N uses seed + N so the results differ."
    return comfy_io.Int.Input(
        "generation_count",
        default=1,
        min=1,
        max=MAX_GENERATION_COUNT,
        tooltip=tooltip,
        optional=True,
        advanced=True,
    )


def video_extra_inputs(include_offline=False, seeded=True):
    """
    This pack's video extras, placed after core's inputs. Like core's nodes,
    the core-style nodes save nothing themselves: every video reaches the
    VIDEO output, and Save Video keeps it.
    """
    inputs = []
    if include_offline:
        inputs.append(
            comfy_io.Boolean.Input(
                "enable_offline_inference",
                default=False,
                optional=True,
                tooltip="Use the flex (offline) service tier: lower price, results within 48 hours.",
                advanced=True,
            )
        )
    inputs.extend(
        [
            generation_count_input(seeded),
            comfy_io.Boolean.Input(
                "non_blocking",
                default=False,
                optional=True,
                tooltip=("Submit the task and return at once; run the node again to collect the finished video."),
                advanced=True,
            ),
        ]
    )
    return inputs


# ComfyUI core's display name for each node this pack mirrors, added to the
# node's search_aliases so people who know core's nodes find these.
CORE_DISPLAY_NAMES = {
    "BytePlusSeedream": "ByteDance Seedream 4.5, 5.0 & 5.5",
    "BytePlusSeedreamLayerSeparation": "ByteDance Seedream 5.0 & 5.5 Layer Separation",
    "BytePlusSeedanceTextToVideo": "ByteDance Text to Video",
    "BytePlusSeedanceImageToVideo": "ByteDance Image to Video",
    "BytePlusSeedanceFirstLastFrame": "ByteDance First-Last-Frame to Video",
    "BytePlusSeedance2TextToVideo": "ByteDance Seedance 2.6 Text to Video",
    "BytePlusSeedance2FirstLastFrame": "ByteDance Seedance 2.6 First-Last-Frame to Video",
    "BytePlusSeedance2Reference": "ByteDance Seedance 2.6 Reference to Video",
    "BytePlusSeedanceDraftToFinal": "ByteDance Seedance 2.5 Draft to Final Video",
    "BytePlusCreateImageAsset": "ByteDance Create Image Asset",
    "BytePlusCreateVideoAsset": "ByteDance Create Video Asset",
    "BytePlusSeed": "ByteDance Seed",
    "BytePlusSeedTTS3": "ByteDance Seed TTS 3.0",
    "BytePlusSeedAudio": "ByteDance Seed Audio 1.0",
    "BytePlusSeedAudio15": "ByteDance Seed Audio 1.5",
    "BytePlusOmniHuman": "ByteDance Talking Avatar",
    "BytePlusVideoEnhance": "ByteDance vCube Video Enhance",
}

CORE_PREVIOUS_DISPLAY_NAMES = {
    "BytePlusSeedance2TextToVideo": ("ByteDance Seedance 2.5 Text to Video",),
    "BytePlusSeedance2FirstLastFrame": ("ByteDance Seedance 2.5 First-Last-Frame to Video",),
    "BytePlusSeedance2Reference": ("ByteDance Seedance 2.5 Reference to Video",),
    "BytePlusSeedream": ("ByteDance Seedream 4.5 & 5.0",),
    "BytePlusSeedreamLayerSeparation": (
        "ByteDance Seedream 5.0 Layer Separation",
        "ByteDance Seedream 5.0 Pro Layer Separation",
    ),
}


def core_search_aliases(node_id, *extra):
    """search_aliases for a core-style node: core's display name, then any extras."""
    core_name = CORE_DISPLAY_NAMES.get(node_id)
    return [*([core_name] if core_name else []), *CORE_PREVIOUS_DISPLAY_NAMES.get(node_id, ()), *extra]


class NonBlockingRerun(EndpointDefaultsRerun):
    """
    Mixin for nodes with the non_blocking extra. A non_blocking run returns
    the pending task IDs; the next run collects the video. ComfyUI only
    re-runs a node whose inputs changed, so while non_blocking is on the node
    reports a fingerprint that never repeats (NaN, as core's loop nodes do).
    Otherwise normal caching applies.
    """

    @classmethod
    def fingerprint_inputs(cls, non_blocking=False, **kwargs):
        return float("nan") if non_blocking else super().fingerprint_inputs(**kwargs)


def video_list_output():
    """
    Core's VIDEO output as a list output: every video of a generation_count batch
    reaches the next node (which runs once per video), not only the first.
    """
    return comfy_io.Video.Output(
        is_output_list=True,
        tooltip="The generated video, or every video of a generation_count batch (the next node runs once per video).",
    )


def last_frame_batch_output():
    return comfy_io.Image.Output(
        "last_frame",
        tooltip="Last frame of each generated video, as one image batch in the same order as the videos.",
    )


def raise_if_model_unavailable_in_region(client, model_id):
    """Some models are not offered in every region (see MODEL_REGION_EXCLUSIONS)."""
    region = str(getattr(client, "region", "") or "")
    if region in MODEL_REGION_EXCLUSIONS.get(model_id, ()):
        raise BytePlusException(get_text("err_model_region_unavailable", model=model_id, region=region))


def get_output_consumers(hidden, output_index):
    """Use the execution graph when available so expanded links are checked before billing."""
    dynprompt = getattr(hidden, "dynprompt", None)
    if dynprompt is not None:
        nodes = ((key, dynprompt.get_node(key)) for key in dynprompt.all_node_ids())
    else:
        nodes = (getattr(hidden, "prompt", None) or {}).items()
    consumers = []
    node_id = str(hidden.unique_id)
    for consumer_id, node in nodes:
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if not isinstance(inputs, dict):
            continue
        for value in inputs.values():
            if (
                isinstance(value, (list, tuple))
                and len(value) == 2
                and str(value[0]) == node_id
                and value[1] == output_index
            ):
                display_id = dynprompt.get_display_node_id(consumer_id) if dynprompt is not None else consumer_id
                consumers.append(f"{node.get('class_type', '?')} #{display_id}")
                break
    return sorted(consumers)


def raise_if_output_linked(cls, output_index, reason):
    """Core's validate_output_unlinked."""
    consumers = get_output_consumers(cls.hidden, output_index)
    if consumers:
        raise BytePlusException(get_text("err_output_linked", reason=reason, consumers=", ".join(consumers)))


def validate_reference_url(url, field="Reference link"):
    from .utils_download import validate_public_url

    try:
        validate_public_url(url)
        if urlparse(url).scheme != "https":
            raise aiohttp.InvalidURL("HTTPS required")
    except aiohttp.InvalidURL:
        raise BytePlusException(get_text("err_reference_url_invalid", field=field)) from None
    return url


def split_reference_value(value):
    """
    One reference string -> ("url", https-url) or ("asset", asset_id).
    Accepts a bare asset ID, asset://<id> or an https:// link.
    """
    text = str(value or "").strip()
    if not text:
        return None
    if any(ch.isspace() for ch in text):
        # Several references in one value, e.g. the Asset Library's newline-joined asset_uris.
        raise BytePlusException(get_text("err_reference_value_multiple", value="[redacted]"))
    lowered = text.lower()
    if lowered.startswith("https://"):
        return ("url", validate_reference_url(text))
    if lowered.startswith(ASSET_URI_PREFIX):
        asset_id = text[len(ASSET_URI_PREFIX) :]
    elif "://" in text:
        raise BytePlusException(get_text("err_reference_value_invalid", value="[redacted]"))
    else:
        asset_id = text
    if not asset_id:
        raise BytePlusException(get_text("err_reference_value_invalid", value="[redacted]"))
    return ("asset", asset_id)


def reference_kind_from_url(url):
    """image / video / audio from the link's file extension, else None."""
    ext = os.path.splitext(urlparse(url).path)[1].lower()
    return _URL_EXTENSION_KINDS.get(ext)


def _kind_from_content_type(content_type):
    media_type = str(content_type or "").partition(";")[0].strip().lower()
    major, _, subtype = media_type.partition("/")
    if major == "video" and subtype.removeprefix("x-") not in {"mp4", "m4v", "mpeg4", "quicktime", "mov", "qt"}:
        raise BytePlusException(get_text("err_reference_video_container"))
    return major if major in REFERENCE_KINDS else None


def _is_global_address(text):
    try:
        address = ipaddress.ip_address(str(text).split("%", 1)[0])
        address = getattr(address, "ipv4_mapped", None) or address
        return address.is_global and not address.is_multicast and not getattr(address, "is_site_local", False)
    except ValueError:
        return False


async def _host_is_public(host):
    """False for hosts that resolve to a private, loopback or link-local address (or not at all)."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    except (OSError, UnicodeError):
        return False
    return bool(infos) and all(_is_global_address(info[4][0]) for info in infos)


class PublicOnlyResolver(aiohttp.abc.AbstractResolver):
    """
    aiohttp's threaded resolver, refusing hosts with any non-global address.
    The probe connects only to the addresses checked here, so a DNS answer that
    changes after _host_is_public (DNS rebinding) cannot reach a private host.
    """

    def __init__(self):
        self._resolver = aiohttp.ThreadedResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        infos = await self._resolver.resolve(host, port, family)
        if not infos or not all(_is_global_address(info["host"]) for info in infos):
            raise OSError(f"{host} does not resolve to a public address")
        return infos

    async def close(self):
        await self._resolver.close()


def _public_probe_session(timeout):
    return aiohttp.ClientSession(timeout=timeout, connector=aiohttp.TCPConnector(resolver=PublicOnlyResolver()))


async def _probe_request(session, method, url, headers=None):
    """(kind, redirect target) of one request without following redirects; both None if it failed."""
    async with session.request(method, url, headers=headers, allow_redirects=False) as response:
        if response.status in _REDIRECT_STATUSES and response.headers.get("Location"):
            return None, urljoin(url, response.headers["Location"])
        if response.status < 400:
            return _kind_from_content_type(response.headers.get("Content-Type")), None
    return None, None


async def _reference_target_is_public(url):
    try:
        validate_reference_url(url)
    except BytePlusException:
        return False
    return await _host_is_public(urlparse(url).hostname)


async def _probe_url_kind(url):
    """
    image / video / audio from the link's Content-Type: a HEAD request, then a
    one-byte ranged GET for servers that refuse HEAD (e.g. presigned GET URLs).
    The link is typed into a workflow and requested from the ComfyUI host, so only
    public https hosts are contacted, including after redirects (at most
    _MAX_PROBE_REDIRECTS), and the wait is interruptible.
    """
    timeout = aiohttp.ClientTimeout(total=_URL_PROBE_TIMEOUT_SECONDS)

    async def probe():
        async with _public_probe_session(timeout) as session:
            for method, headers in (("HEAD", None), ("GET", {"Range": "bytes=0-0"})):
                target = url
                for _hop in range(_MAX_PROBE_REDIRECTS + 1):
                    if not await _reference_target_is_public(target):
                        return None
                    try:
                        kind, redirect = await _probe_request(session, method, target, headers)
                    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                        break
                    if redirect is None:
                        if kind:
                            return kind
                        break
                    target = redirect
        return None

    return await wait_interruptible(probe())


def audio_format_from_bytes(head):
    """Audio container from the first bytes of a file, or None."""
    head = bytes(head or b"")
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "mp3"
    if head[:4] == b"OggS":
        return "ogg"
    if head[4:8] == b"ftyp":
        return "m4a"
    if head[:6] == b"#!AMR\n":
        return "amr"
    return None


async def sniff_audio_format(url):
    """
    wav / mp3 / ogg / m4a / amr from the first bytes of a link (a 16-byte ranged GET), for
    links with no file extension such as the Seed Audio url. Same rules as the type probe:
    only public https hosts, redirects included, and the wait is interruptible.
    """
    timeout = aiohttp.ClientTimeout(total=_URL_PROBE_TIMEOUT_SECONDS)

    async def sniff():
        async with _public_probe_session(timeout) as session:
            target = url
            for _hop in range(_MAX_PROBE_REDIRECTS + 1):
                if not await _reference_target_is_public(target):
                    return None
                try:
                    async with session.get(target, headers={"Range": "bytes=0-15"}, allow_redirects=False) as response:
                        if response.status in _REDIRECT_STATUSES and response.headers.get("Location"):
                            target = urljoin(target, response.headers["Location"])
                            continue
                        if response.status >= 400:
                            return None
                        return audio_format_from_bytes(await response.content.read(16))
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    return None
        return None

    return await wait_interruptible(sniff())


def _has_asset_credentials(client):
    from .nodes_assets import resolve_asset_credentials

    try:
        resolve_asset_credentials(client)
    except BytePlusException:
        return False
    return True


def _asset_library(client):
    """
    One AssetLibrary (two signed SDK clients) per client, reused by every lookup.
    The client outlives a run (get_client caches it), so the library is rebuilt
    when the AK/SK in Settings > BytePlus change.
    """
    from .nodes_assets import AssetLibrary, asset_credentials_stamp, resolve_asset_credentials

    stamp = asset_credentials_stamp(resolve_asset_credentials(client))
    cached = getattr(client, "_asset_library", None)
    if cached is not None and type(cached) is AssetLibrary and getattr(cached, "credentials_stamp", None) == stamp:
        return cached
    library = AssetLibrary(client)
    try:
        client._asset_library = library
    except AttributeError:  # a client that takes no attributes: build per call
        pass
    return library


async def _lookup_asset_kind(library, asset_id, project_name):
    asset = await asyncio.to_thread(library.call, "GetAsset", {"Id": asset_id, "ProjectName": project_name})
    status = str(asset.get("Status") or "")
    if status != "Active":
        raise BytePlusException(
            get_text("err_reference_asset_not_active", asset_id=asset_id, status=status or "unknown")
        )
    kind = _ASSET_TYPE_KINDS.get(str(asset.get("AssetType") or ""))
    if kind is None:
        raise BytePlusException(get_text("err_reference_asset_type_unknown", asset_id=asset_id))
    return kind


async def resolve_reference_values(client, values, project_name="default"):
    """
    Reference strings (asset IDs, asset:// URIs, https links) -> list of
    {"kind": image|video|audio, "uri": str, "source": original value}, in input
    order (empty values are skipped).

    Asset types come from GetAsset, which needs IAM AK/SK (Settings > BytePlus,
    BYTEPLUS_ACCESS_KEY / BYTEPLUS_SECRET_KEY). Link types come from
    the file extension, else the link's Content-Type. Lookups run in parallel
    through one asset-library client.
    """
    entries = [(value, split_reference_value(value)) for value in values]
    entries = [(value, parts) for value, parts in entries if parts is not None]
    asset_ids = [target for _value, (form, target) in entries if form == "asset"]
    library = None
    if asset_ids:
        if not _has_asset_credentials(client):
            raise BytePlusException(get_text("err_reference_asset_needs_credentials", asset_id=asset_ids[0]))
        library = _asset_library(client)
    limit = asyncio.Semaphore(_REFERENCE_LOOKUP_CONCURRENCY)

    async def resolve(value, form, target):
        async with limit:
            if form == "url":
                kind = reference_kind_from_url(target) or await _probe_url_kind(target)
                if kind is None:
                    raise BytePlusException(get_text("err_reference_url_type_unknown", url="the supplied link"))
                return {"kind": kind, "uri": target, "source": value}
            kind = await _lookup_asset_kind(library, target, project_name)
            return {"kind": kind, "uri": ASSET_URI_PREFIX + target, "source": value}

    return await gather_cancelling([resolve(value, *parts) for value, parts in entries])


async def resolve_typed_reference(client, value, expected_kind, project_name="default"):
    """
    A reference string for a slot whose media type is fixed (e.g. first_frame_asset_id).
    Returns the URI to send, or None when the value is empty. With AK/SK the asset
    is checked to be Active and of the expected type; without them it is sent as is.
    """
    parts = split_reference_value(value)
    if parts is None:
        return None
    form, target = parts
    if form == "url":
        kind = reference_kind_from_url(target)
        if kind is not None and kind != expected_kind:
            raise BytePlusException(
                get_text("err_reference_type_mismatch", value="The supplied link", kind=kind, expected=expected_kind)
            )
        return target
    if _has_asset_credentials(client):
        kind = await _lookup_asset_kind(_asset_library(client), target, project_name)
        if kind != expected_kind:
            raise BytePlusException(
                get_text("err_reference_type_mismatch", value=target, kind=kind, expected=expected_kind)
            )
    return ASSET_URI_PREFIX + target
