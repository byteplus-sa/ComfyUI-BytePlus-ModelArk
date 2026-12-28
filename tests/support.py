"""
Shared test helpers.

isolate_credentials(): the pack reads default credentials from the BYTEPLUS_*
environment variables and from ComfyUI's user/.env (nodes/credentials.py).
A tester who saved a key in Settings > BytePlus has such a file, and without
isolation the tests would see that key: "no key" cases would fail, and code
that is meant to stop at a missing key could call the real API with it. Every
test module that loads the pack calls this from setUpModule.
"""

import hashlib
import importlib
import inspect
import os
import sys
import tempfile
import types
import unittest
from functools import cache
from pathlib import Path
from unittest import mock

PACKAGE_NAME = "byteplus_plugin_test"
COMFY_ROOT = os.environ.get("COMFYUI_ROOT")
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
requires_comfyui = unittest.skipUnless(COMFY_ROOT, "Set COMFYUI_ROOT to a ComfyUI checkout to run these tests.")

if COMFY_ROOT:
    # Preload ComfyUI's utils before any other module can shadow it. Set CPU
    # mode before importing model_management, which otherwise probes CUDA.
    if COMFY_ROOT not in sys.path:
        sys.path.insert(0, COMFY_ROOT)
    importlib.import_module("utils")
    import comfy.cli_args

    comfy.cli_args.args.cpu = True
    if PACKAGE_NAME not in sys.modules:
        package = types.ModuleType(PACKAGE_NAME)
        package.__path__ = [PLUGIN_ROOT]
        sys.modules[PACKAGE_NAME] = package

CREDENTIAL_ENV_VARS = (
    "BYTEPLUS_API_KEY",
    "BYTEPLUS_REGION",
    "BYTEPLUS_SEED_SPEECH_API_KEY",
    "BYTEPLUS_VOD_MEDIAKIT_API_KEY",
    "BYTEPLUS_CV_API_KEY",
    "BYTEPLUS_ACCESS_KEY",
    "BYTEPLUS_ACCESSKEY",
    "BYTEPLUS_SECRET_KEY",
    "BYTEPLUS_SECRETKEY",
    "BYTEPLUS_SESSION_TOKEN",
    "BYTEPLUS_SEEDANCE_2_0_ENDPOINT",
    "BYTEPLUS_SEEDANCE_2_5_ENDPOINT",
    "BYTEPLUS_SEEDREAM_5_0_PRO_ENDPOINT",
)


def isolate_credentials():
    """
    Point the pack's .env at an empty temporary folder and remove the
    BYTEPLUS_* variables. Returns the function that undoes it (pass it to
    unittest.addModuleCleanup).
    """
    credentials = importlib.import_module(f"{PACKAGE_NAME}.nodes.credentials")
    folder = tempfile.TemporaryDirectory()
    patches = [
        mock.patch.object(credentials, "env_file_path", lambda: os.path.join(folder.name, ".env")),
        mock.patch.dict(os.environ),
    ]
    for patch in patches:
        patch.start()
    for name in CREDENTIAL_ENV_VARS:
        os.environ.pop(name, None)
    credentials._read_cache.update(stamp=None, values={})

    def undo():
        for patch in reversed(patches):
            patch.stop()
        credentials._read_cache.update(stamp=None, values={})
        folder.cleanup()

    return undo


def assert_matches_sdk(method, kwargs):
    """Bind requests against the real SDK signature, including decorated methods."""
    fn = inspect.unwrap(method)
    for cell in fn.__closure__ or ():
        if inspect.isfunction(cell.cell_contents) and cell.cell_contents.__name__ == fn.__name__:
            fn = cell.cell_contents
    inspect.signature(fn).bind(None, **kwargs)


# First upstream tags containing these symbols. Never mask a later core regression.
_INTRODUCED = {
    "ByteDance2ReferenceNodeV2": (0, 33, 2),
    "ByteDanceSeedreamNodeV3": (0, 33, 3),
    "ByteDanceVideoEnhanceNode": (0, 33, 4),
    "VideoFromFile.as_cropped": (0, 35, 0),
    "ByteDance2DraftToFinalVideoNode": (0, 37, 3),
    "ByteDanceSeedreamLayerSeparationNodeV2": (0, 37, 3),
    "RECOMMENDED_PRESETS_SEEDREAM_5_5": (0, 45, 0),
    "ByteDanceSeedAudio15Node": (0, 47, 0),
    "ByteDanceTalkingAvatarNode": (0, 47, 1),
    "ByteDanceSeedTTS3Node": (0, 48, 0),
}


def partner_core(*required):
    """Use the running core unless an older release predates the schema under test."""
    core = importlib.import_module("comfy_api_nodes.nodes_bytedance")
    missing = [name for name in required if not hasattr(core, name)]
    if missing:
        # A family can span several releases. The oldest missing symbol is binding.
        return _pinned_partner_modules(_parity_root(min(missing, key=_INTRODUCED.__getitem__)))[0]
    return core


def seedream_55_modules():
    """Layer Separation V2 and Seedream V3 both predate the 5.5 model and presets."""
    core = partner_core("ByteDanceSeedreamNodeV3", "ByteDanceSeedreamLayerSeparationNodeV2")
    api = importlib.import_module("comfy_api_nodes.apis.bytedance")
    if hasattr(api, "RECOMMENDED_PRESETS_SEEDREAM_5_5"):
        return core, api
    return _pinned_partner_modules(_parity_root("RECOMMENDED_PRESETS_SEEDREAM_5_5"))


def _parity_root(required):
    import comfyui_version

    version = comfyui_version.__version__
    if tuple(map(int, version.split(".")[:3])) >= _INTRODUCED[required]:
        raise AssertionError(f"Missing {required} in ComfyUI {version}")
    root = os.environ.get("COMFYUI_PARITY_ROOT")
    if not root:
        raise RuntimeError(
            f"ComfyUI {version} lacks {required}. Set COMFYUI_PARITY_ROOT to a clean ComfyUI v0.50.0 checkout "
            "and keep COMFYUI_ROOT pointing at the runtime under test."
        )
    return _checked_root(Path(root))


@cache
def _checked_root(root):
    # Pin the real v0.50.0 partner definitions and video input implementation.
    video = root / "comfy_api/latest"
    files = (
        root / "comfy_api_nodes/nodes_bytedance.py",
        root / "comfy_api_nodes/apis/bytedance.py",
        video / "_input_impl/video_types.py",
        video / "_util/video_types.py",
        video / "_input/video_types.py",
    )
    if (
        not all(p.is_file() for p in files)
        or hashlib.sha256(b"".join(p.read_bytes().replace(b"\r\n", b"\n") for p in files)).hexdigest()
        != "ee6219390c062564e11882323e6237ca475572c821b58135077959dcd0d4e899"
    ):
        raise RuntimeError("COMFYUI_PARITY_ROOT must point to an unmodified ComfyUI v0.50.0 checkout.")

    return root


@cache
def _pinned_partner_modules(root):
    # Isolate partner imports (including their app helpers), keeping the host's V3 API.
    with mock.patch.dict(sys.modules):
        for name in tuple(sys.modules):
            if name.startswith("comfy_api_nodes.") or name in ("app.comfy_api_env", "app.deploy_environment"):
                del sys.modules[name]
        for name in ("app", "comfy_api_nodes"):
            module = types.ModuleType(name)
            module.__path__ = [str(root / name)]
            sys.modules[name] = module
        return (
            importlib.import_module("comfy_api_nodes.nodes_bytedance"),
            importlib.import_module("comfy_api_nodes.apis.bytedance"),
        )


def crop_video_file(source, **options):
    """Use real upstream crop support on 0.31, whose VideoFromFile predates it."""
    from comfy_api.latest import InputImpl

    cls = InputImpl.VideoFromFile
    if not hasattr(cls, "as_cropped"):
        cls = _pinned_video_class(_parity_root("VideoFromFile.as_cropped"))
    return cls(source, **options)


@cache
def _pinned_video_class(root):
    package = types.ModuleType("_crop_api")
    package.__path__ = [str(root / "comfy_api/latest")]
    with mock.patch.dict(sys.modules, {package.__name__: package}):
        return importlib.import_module("_crop_api._input_impl").VideoFromFile


def file_video_key(helper, source, *, crop=None, **options):
    from byteplus_plugin_test.nodes import nodes_video

    if crop is not None:
        options["crop"] = crop
        if not hasattr(nodes_video.VideoFromFile, "as_cropped"):
            video = crop_video_file(source, **options)
            # Cache dispatch uses exact type identity. Bind only this imported class for this call.
            with mock.patch.object(nodes_video, "VideoFromFile", type(video)):
                return helper._build_comfy_video_upload_cache_key(video)
    return helper._build_comfy_video_upload_cache_key(nodes_video.VideoFromFile(source, **options))
