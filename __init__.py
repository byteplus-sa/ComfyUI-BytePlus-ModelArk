import sys
import traceback
import logging
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path

from packaging.version import InvalidVersion, Version

from .nodes.constants import MESSAGES

_original_print_exception = traceback.print_exception
_original_format_exception = traceback.format_exception
_original_logging_error = logging.error


def _suppressed_exception(args, kwargs):
    """Handle traceback's (exc) and (type, value, tb) signatures without testing truthiness."""
    exc = args[1] if len(args) > 1 else kwargs.get("value")
    if args and isinstance(args[0], BaseException):
        exc = args[0]
    if isinstance(exc, BaseException) and getattr(exc, "byteplus_suppress_traceback", False):
        return exc
    return None


def _byteplus_print_exception(*args, **kwargs):
    exc = _suppressed_exception(args, kwargs)
    if exc is None:
        return _original_print_exception(*args, **kwargs)
    stream = args[4] if len(args) > 4 else kwargs.get("file")
    print(str(exc), file=sys.stderr if stream is None else stream)


def _byteplus_format_exception(*args, **kwargs):
    exc = _suppressed_exception(args, kwargs)
    if exc is None:
        return _original_format_exception(*args, **kwargs)
    return [f"{exc}\n"]


def _byteplus_logging_error(msg, *args, **kwargs):
    """
    Suppress ComfyUI's "!!! Exception during processing !!!" log line for
    plugin exceptions, whose message is already shown.
    """
    if (
        isinstance(msg, str)
        and msg.startswith("!!! Exception during processing !!!")
        and getattr(sys.exc_info()[1], "byteplus_suppress_traceback", False)
    ):
        return

    return _original_logging_error(msg, *args, **kwargs)


traceback.print_exception = _byteplus_print_exception
traceback.format_exception = _byteplus_format_exception
logging.error = _byteplus_logging_error

if sys.platform == "win32":
    try:
        from asyncio import proactor_events

        _original_call_connection_lost = proactor_events._ProactorBasePipeTransport._call_connection_lost

        def _silenced_call_connection_lost(self, exc):
            """
            Silence asyncio ConnectionResetError / OSError (winerror 10054) on Windows.
            """
            try:
                _original_call_connection_lost(self, exc)
            except ConnectionResetError:
                pass
            except OSError as e:
                if getattr(e, "winerror", None) == 10054:
                    pass
                else:
                    raise

        proactor_events._ProactorBasePipeTransport._call_connection_lost = _silenced_call_connection_lost
    except ImportError:
        pass

from comfy_api.latest import ComfyExtension


def get_init_text(key, **kwargs):
    """
    Return a startup message, formatted with kwargs.
    """
    msg = MESSAGES.get(key, key)

    try:
        return msg.format(**kwargs)
    except Exception:
        return msg


def check_dependencies():
    """
    Check that the BytePlus SDK is installed and recent enough. The plugin never
    installs packages itself (Comfy Registry standard): ComfyUI-Manager installs
    requirements.txt, and a manual install prints the exact command to run.
    """
    distribution_name = "byteplus-python-sdk-v2"
    minimum_version = "3.0.61"
    install_cmd = f'"{sys.executable}" -m pip install -r "{Path(__file__).with_name("requirements.txt")}"'

    try:
        import byteplussdkarkruntime  # noqa: F401
    except ImportError:
        print(get_init_text("init_sdk_not_found", cmd=install_cmd))
        return False
    except Exception as e:
        print(get_init_text("init_dep_check_err", e=e))
        return False

    try:
        current_version = Version(str(package_version(distribution_name)))
    except PackageNotFoundError:
        # The SDK imports but has no package metadata (vendored or --target
        # install): the version can't be checked, so warn and load anyway.
        print(get_init_text("init_sdk_version_unknown", min=minimum_version))
        return True
    except InvalidVersion:
        print(get_init_text("init_sdk_version_invalid", cmd=install_cmd))
        return False
    if current_version < Version(minimum_version):
        print(get_init_text("init_sdk_ver_low", current=current_version, min=minimum_version, cmd=install_cmd))
        return False
    return True


_dependencies_ready = check_dependencies()

if _dependencies_ready:
    from .nodes.nodes_seedream import NODES as SEEDREAM_NODES
    from .nodes.nodes_seedance1 import NODES as SEEDANCE1_NODES
    from .nodes.nodes_seedance2 import NODES as SEEDANCE2_NODES
    from .nodes.nodes_seed import NODES as SEED_LLM_NODES
    from .nodes.nodes_assets import NODES as ASSET_NODES
    from .nodes.nodes_speech import NODES as SPEECH_NODES
    from .nodes.nodes_seed_audio15 import NODES as AUDIO15_NODES
    from .nodes.nodes_seed_tts3 import NODES as TTS3_NODES
    from .nodes.nodes_mediakit import NODES as MEDIAKIT_NODES
    from .nodes.nodes_omnihuman import NODES as OMNIHUMAN_NODES
    from .nodes.nodes_3d import NODES as THREE_D_NODES
    from .nodes.nodes_video import BytePlusVideoQueryTasks, BytePlusProgressTest
    from .nodes import credentials_routes

    # Settings > BytePlus talks to these routes. Without ComfyUI's server,
    # register() logs why and the nodes still load.
    credentials_routes.register()

    _registered_nodes = [
        *SEEDREAM_NODES,
        *SEEDANCE1_NODES,
        *SEEDANCE2_NODES,
        *ASSET_NODES,
        *SEED_LLM_NODES,
        *SPEECH_NODES,
        *AUDIO15_NODES,
        *TTS3_NODES,
        *MEDIAKIT_NODES,
        *OMNIHUMAN_NODES,
        *THREE_D_NODES,
        BytePlusVideoQueryTasks,
        BytePlusProgressTest,
    ]
else:
    _registered_nodes = []


class BytePlusExtension(ComfyExtension):
    """
    Registers the BytePlus ModelArk nodes.
    """

    async def get_node_list(self) -> list[type]:
        if _registered_nodes:
            from .nodes.video_compat import missing_video_nodes

            return [*_registered_nodes, *missing_video_nodes()]
        return _registered_nodes


async def comfy_entrypoint() -> ComfyExtension:
    """
    ComfyUI extension entry point.
    """
    return BytePlusExtension()


WEB_DIRECTORY = "./web"
__all__ = ["WEB_DIRECTORY"]
