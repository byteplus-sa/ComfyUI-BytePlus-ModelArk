"""
Shared test helpers.

isolate_credentials(): the pack reads default credentials from the BYTEPLUS_*
environment variables and from ComfyUI's user/.env (nodes/credentials.py).
A tester who saved a key in Settings > BytePlus has such a file, and without
isolation the tests would see that key: "no key" cases would fail, and code
that is meant to stop at a missing key could call the real API with it. Every
test module that loads the pack calls this from setUpModule.
"""

import importlib
import inspect
import os
import sys
import tempfile
import types
import unittest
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
