"""
HTTP routes behind Settings > BytePlus: show which default credentials are set
and save or remove them in ComfyUI's user/.env.

Settings manages server-wide credentials from a loopback connection in
single-user mode. A same-host authenticated reverse proxy can opt in with
an explicit HTTPS origin.
"""

import asyncio
import ipaddress
import json
import logging
import os
from urllib.parse import urlsplit

from aiohttp import web
from comfy.cli_args import args

from . import credentials
from .constants import REGION_BASE_URLS
from .nodes_assets import BytePlusAssetLibrary
from .nodes_shared import BytePlusException, check_api_key, get_text, plain_text
from .nodes_video import BytePlusProgressTest, BytePlusVideoQueryTasks

logger = logging.getLogger("BytePlus")

ROUTE = "/byteplus/credentials"
MAX_BODY_BYTES = 16 * 1024
BODY_TIMEOUT_SECONDS = 10
ALLOWED_ORIGIN_ENV = "BYTEPLUS_CREDENTIALS_ALLOWED_ORIGIN"
_PRIVATE_READS = {cls.__name__: cls for cls in (BytePlusVideoQueryTasks, BytePlusAssetLibrary, BytePlusProgressTest)}
FORWARDED_HEADERS = ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-Port")


def _json(payload, status=200):
    return web.json_response(
        payload, status=status, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    )


def _error(message_key, status=400, **kwargs):
    return _json({"error": plain_text(message_key, **kwargs)}, status=status)


def _origin(value):
    if any(character.isspace() or ord(character) < 32 for character in value) or "?" in value or "#" in value:
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.path not in ("", "/")
        or port == 0
    ):
        return None
    return parts.scheme, parts.hostname, port or (443 if parts.scheme == "https" else 80)


def _loopback_address(host):
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (getattr(address, "ipv4_mapped", None) or address).is_loopback


def _request_allowed(request, *, write=False):
    """Use the actual loopback peer and explicit origin, never forwarding headers as authority."""
    if args.multi_user or request.transport is None:
        return False
    peer = request.transport.get_extra_info("peername")
    if not isinstance(peer, tuple) or not peer or not _loopback_address(peer[0]):
        return False

    hosts = request.headers.getall("Host", [])
    origins = request.headers.getall("Origin", [])
    fetch_sites = request.headers.getall("Sec-Fetch-Site", [])
    if len(hosts) != 1 or "/" in hosts[0] or len(origins) > 1 or len(fetch_sites) > 1:
        return False
    if fetch_sites and fetch_sites[0] != "same-origin":
        return False

    configured = os.environ.get(ALLOWED_ORIGIN_ENV)
    if configured is None:
        if any(header in request.headers for header in FORWARDED_HEADERS):
            return False
        scheme = "https" if request.transport.get_extra_info("sslcontext") else "http"
        expected = _origin(f"{scheme}://{hosts[0]}")
        if not expected or (expected[1] != "localhost" and not _loopback_address(expected[1])):
            return False
    else:
        expected = _origin(configured)
        if not expected or expected[0] != "https" or _origin(f"https://{hosts[0]}") != expected:
            return False

    # Same-origin browser GETs commonly omit Origin. POSTs must include it.
    return _origin(origins[0]) == expected if origins else not write


async def _read_body(request):
    body = bytearray()
    async for chunk in request.content.iter_chunked(4096):
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY_BYTES, actual_size=len(body) + len(chunk))
        body.extend(chunk)
    return body


async def handle_status(request):
    if not _request_allowed(request):
        return _error("cred_forbidden_origin", 403)
    return _json(credentials.credential_status())


async def handle_save(request):
    """
    Body: {"credential": "modelark" | "speech" | "mediakit" | "omnihuman" | "iam",
           "value": "<key>", "access_key": "...", "secret_key": "...",
           "region": "ap-southeast-1", "clear": true}
    ("iam" is the AK/SK pair for the asset library; "region" belongs to modelark.)
    Endpoint: {"credential": "endpoint", "endpoint": <ENDPOINT_VARS key>,
               "value": "ep-..."}; empty value or clear restores the built-in model.
    """
    if not _request_allowed(request, write=True):
        return _error("cred_forbidden_origin", 403)
    encoding = request.headers.get("Content-Encoding", "identity").lower()
    if request.content_type != "application/json" or encoding != "identity":
        return _error("cred_bad_request", 415)
    if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
        return _error("cred_bad_request", 413)
    try:
        raw = await asyncio.wait_for(_read_body(request), timeout=BODY_TIMEOUT_SECONDS)
        body = json.loads(raw)
    except web.HTTPRequestEntityTooLarge:
        return _error("cred_bad_request", 413)
    except asyncio.TimeoutError:
        return _error("cred_bad_request", 408)
    except Exception:
        return _error("cred_bad_request")
    if not isinstance(body, dict) or not isinstance(body.get("clear", False), bool):
        return _error("cred_bad_request")

    credential = body.get("credential")
    clear = body.get("clear") is True
    updates = {}
    message_key = "cred_cleared" if clear else "cred_saved"

    if credential == "endpoint":
        endpoint = body.get("endpoint")
        if not isinstance(endpoint, str) or endpoint not in credentials.ENDPOINT_VARS:
            return _error("cred_bad_request")
        variable = credentials.ENDPOINT_VARS[endpoint]
        value = body.get("value", "" if clear else None)
        if not isinstance(value, str):
            return _error("cred_bad_request")
        value = "" if clear else value.strip()
        if value and not credentials.valid_endpoint_id(value):
            return _error("cred_endpoint_invalid")
        if (
            value
            and credentials.setting_source(variable) == "environment"
            and value != credentials.get_setting(variable)
        ):
            return _error("cred_endpoint_env_conflict", 409, variable=variable)
        updates[variable] = value
        message_key = "cred_endpoint_saved" if value else "cred_endpoint_cleared"
    elif credential in ("modelark", "speech", "mediakit", "omnihuman"):
        variable = credentials.CREDENTIAL_VARS[credential]
        if clear:
            updates[variable] = ""
        else:
            value = body.get("value")
            if not isinstance(value, str):
                return _error("cred_bad_request")
            value = value.strip()
            if not value:
                return _error("cred_empty")
            if not credentials.valid_api_key(value):
                return _error("cred_bad_request")
            if credential == "modelark":
                env_region = credentials.get_default_region()
                region = body.get("region", env_region)
                if not isinstance(region, str) or region not in REGION_BASE_URLS:
                    return _error("cred_bad_request")
                if credentials.setting_source(credentials.REGION_ENV) == "environment" and region != env_region:
                    # The key would be checked against one region and used against another.
                    return _error("cred_region_env_conflict", 409, region=env_region)
                if (
                    region != env_region
                    and credentials.setting_source(variable) == "environment"
                    and value != credentials.get_setting(variable)
                ):
                    # Saving a shadowed file key must not reroute the active environment key.
                    return _error("cred_key_env_conflict", 409, region=env_region)
                # A 401 from the region endpoint; blocking, so off the event loop.
                accepted = await asyncio.to_thread(check_api_key, value, REGION_BASE_URLS[region])
                if accepted is False:
                    return _error("cred_key_rejected", 422)
                if accepted is None:
                    # Unreachable is not rejected: save, and say the key is unchecked.
                    message_key = "cred_key_unchecked"
                updates[credentials.REGION_ENV] = region
            updates[variable] = value
    elif credential == "iam":
        # A session token belongs to the old pair (STS), so it goes with it.
        updates[credentials.SESSION_TOKEN_ENV] = ""
        if clear:
            updates[credentials.CREDENTIAL_VARS["access_key"]] = ""
            updates[credentials.CREDENTIAL_VARS["secret_key"]] = ""
        else:
            access_key, secret_key = body.get("access_key"), body.get("secret_key")
            if not isinstance(access_key, str) or not isinstance(secret_key, str):
                return _error("cred_pair_incomplete")
            access_key, secret_key = access_key.strip(), secret_key.strip()
            if not access_key or not secret_key:
                return _error("cred_pair_incomplete")
            if not credentials.valid_api_key(access_key) or not credentials.valid_api_key(secret_key):
                return _error("cred_bad_request")
            updates[credentials.CREDENTIAL_VARS["access_key"]] = access_key
            updates[credentials.CREDENTIAL_VARS["secret_key"]] = secret_key
            # A partial process override hides the entire file pair. Do not report a
            # successful save that would leave IAM unusable and replace a working backup.
            if credentials.get_asset_credentials(updates) is None:
                return _error("cred_iam_env_conflict", 409)
    else:
        return _error("cred_unknown")

    try:
        path = await asyncio.to_thread(credentials.update_env_file, updates)
    except credentials.DuplicateEndpointError:
        return _error("cred_endpoint_duplicate")
    except ValueError:  # e.g. a value with a line break
        return _error("cred_bad_request")
    except OSError as e:
        logger.error(get_text("cred_write_failed", path=credentials.env_file_path(), e=type(e).__name__))
        return _error("cred_write_failed", 500, path=credentials.env_file_path(), e=type(e).__name__)

    logger.info(get_text("cred_saved_log", path=path, names=", ".join(sorted(updates))))
    result = credentials.credential_status()
    result["message"] = plain_text(message_key, path=path)
    return _json(result)


def _refresh_private_queries(request):
    # Replace any replayed fingerprint at submission. The executor can start
    # much later, and with --cache-none it never computes one of its own.
    prompt = request.get("prompt") if isinstance(request, dict) else None
    if not isinstance(prompt, dict):
        return request
    for node in prompt.values():
        kind = node.get("class_type") if isinstance(node, dict) else None
        if not isinstance(kind, str) or kind not in _PRIVATE_READS:
            continue
        node.pop("is_changed", None)
        inputs = node.get("inputs")
        if not isinstance(inputs, dict) or not inputs:
            continue
        try:
            marker = _PRIVATE_READS[kind].fingerprint_inputs(model_version=inputs.get("model_version"))
        except BytePlusException:
            # Report invalid endpoint settings on the node. A later Settings
            # change must not turn an invalid submission into a live lookup.
            marker = None
        node["is_changed"] = [marker]
    return request


def register():
    """
    Add the routes to ComfyUI's server. Without a server (tests, tools) it
    logs why and returns False, so the nodes still load.
    """
    try:
        from server import PromptServer

        routes = PromptServer.instance.routes
    except Exception as e:
        logger.warning(get_text("init_credentials_routes_failed", e=e))
        return False
    routes.get(ROUTE)(handle_status)
    routes.post(ROUTE)(handle_save)
    if hasattr(PromptServer.instance, "add_on_prompt_handler"):
        PromptServer.instance.add_on_prompt_handler(_refresh_private_queries)
    return True
