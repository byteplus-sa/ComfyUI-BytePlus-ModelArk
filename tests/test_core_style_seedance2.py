"""
Seedance 2.x and asset nodes shaped like ComfyUI core's ByteDance nodes.

Needs a ComfyUI checkout and a Python env with torch, PyAV and the BytePlus SDK:
  COMFYUI_ROOT=/path/to/ComfyUI python -m unittest tests.test_core_style_seedance2
The Ark SDK and the asset library are faked; nothing reaches the network.
"""

import asyncio
import base64
import copy
import importlib
import io
import json
import os
import socket
import sys
import types
import unittest
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from fractions import Fraction
from itertools import permutations
from types import SimpleNamespace
from unittest import mock

from tests.support import (
    COMFY_ROOT,
    PACKAGE_NAME,
    PLUGIN_ROOT,
    assert_matches_sdk,
    isolate_credentials,
    partner_core,
    requires_comfyui,
)

if COMFY_ROOT:
    import comfy.model_management

    models_config = importlib.import_module(f"{PACKAGE_NAME}.nodes.models_config")
    executor = importlib.import_module(f"{PACKAGE_NAME}.nodes.executor")
    nodes_video = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_video")
    nodes_assets = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_assets")
    nodes_seedance2 = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_seedance2")
    core_style = importlib.import_module(f"{PACKAGE_NAME}.nodes.core_style")
    nodes_shared = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_shared")
    from comfy_execution.graph import DynamicPrompt  # noqa: E402
    from comfy_execution.graph_utils import ExecutionBlocker  # noqa: E402


def setUpModule():
    if COMFY_ROOT:
        unittest.addModuleCleanup(isolate_credentials())


ASSET_ENV_KEYS = (
    "BYTEPLUS_ACCESS_KEY",
    "BYTEPLUS_SECRET_KEY",
    "BYTEPLUS_ACCESSKEY",
    "BYTEPLUS_SECRETKEY",
    "BYTEPLUS_SESSION_TOKEN",
)
EXTRAS = ["generation_count", "non_blocking"]
ASSET_CONSUMERS = {"BytePlusSeedance2FirstLastFrame", "BytePlusSeedance2Reference"}
SEEDANCE26_IDS = {
    "Seedance 2.6": "dreamina-seedance-2-6-261215",
    "Seedance 2.6 Flash": "dreamina-seedance-2-6-flash-261215",
}
MODEL_LABELS = [
    "Seedance 2.6",
    "Seedance 2.5",
    "Seedance 2.5 Draft",
    "Seedance 2.5 Flash",
    "Seedance 2.6 Flash",
    "Seedance 2.0",
    "Seedance 2.0 Fast",
    "Seedance 2.0 Mini",
]
SEEDANCE_TEXT = ["prompt", "resolution", "ratio", "duration", "generate_audio"]
REFERENCE_TAIL = ["reference_images", "reference_videos", "reference_audios", "reference_assets"]


def v1_inputs(node_cls):
    info = node_cls.GET_NODE_INFO_V1()
    return info, dict(info["input"]["required"]), dict(info["input"].get("optional") or {})


def option_inputs(node_cls, label):
    _info, required, _optional = v1_inputs(node_cls)
    option = next(o for o in required["model"][1]["options"] if o["key"] == label)
    return option["inputs"]


def seedance2_core():
    # The parity checks and mutation tests need all four nodes from the same release.
    return partner_core("ByteDance2ReferenceNodeV2", "ByteDance2DraftToFinalVideoNode")


@contextmanager
def core_enterprise_4k_schemas():
    core = seedance2_core()
    node_classes = (
        core.ByteDance2TextToVideoNode,
        core.ByteDance2FirstLastFrameNode,
        core.ByteDance2ReferenceNodeV2,
        core.ByteDance2DraftToFinalVideoNode,
    )
    schemas = {}
    with ExitStack() as patches:
        for node_cls in node_classes:
            info = copy.deepcopy(node_cls.GET_NODE_INFO_V1())
            if node_cls is core.ByteDance2DraftToFinalVideoNode:
                info["input"].setdefault("optional", {})["resolution"] = (
                    "COMBO",
                    {
                        "options": ["1080p", "4k"],
                        "default": "1080p",
                        "multiselect": False,
                        "tooltip": "Resolution of the final video. 4k is available to enterprise accounts only.",
                    },
                )
            else:
                options = info["input"]["required"]["model"][1]["options"]
                option = next(item for item in options if item["key"] == "Seedance 2.5")
                resolution = option["inputs"]["required"]["resolution"][1]
                resolution["options"] = ["480p", "720p", "1080p", "4k"]
                resolution["tooltip"] = "Resolution of the output video. 4k is available to enterprise accounts only."
            schemas[node_cls] = info
            patches.enter_context(mock.patch.object(node_cls, "GET_NODE_INFO_V1", return_value=info))
        yield schemas


@contextmanager
def core_flash_schemas():
    core = seedance2_core()
    schemas = {}
    with ExitStack() as patches:
        for node_cls in (
            core.ByteDance2TextToVideoNode,
            core.ByteDance2FirstLastFrameNode,
            core.ByteDance2ReferenceNodeV2,
        ):
            info = copy.deepcopy(node_cls.GET_NODE_INFO_V1())
            options = info["input"]["required"]["model"][1]["options"]
            flash = next((option for option in options if option["key"] == "Seedance 2.5 Flash"), None)
            if flash is None:
                flash = copy.deepcopy(next(option for option in options if option["key"] == "Seedance 2.5"))
                flash["key"] = "Seedance 2.5 Flash"
                options.append(flash)
            required = flash["inputs"]["required"]
            required["resolution"][1]["options"] = ["480p", "720p"]
            required["resolution"][1]["tooltip"] = "Resolution of the output video."
            for name, prefix, count in (
                ("reference_images", "image", 10),
                ("reference_videos", "video", 5),
                ("reference_audios", "audio", 5),
                ("reference_assets", "asset", 10),
            ):
                if name in required:
                    required[name][1]["template"]["names"] = [f"{prefix}_{index}" for index in range(1, count + 1)]
            schemas[node_cls] = flash["inputs"]
            patches.enter_context(mock.patch.object(node_cls, "GET_NODE_INFO_V1", return_value=info))
        yield schemas


def image(width, height, value=0.5):
    import torch

    return torch.full((1, height, width, 3), value)


def data_uri_size(uri):
    import PIL.Image

    raw = base64.b64decode(uri.split(",", 1)[1])
    return PIL.Image.open(io.BytesIO(raw)).size


def sine_audio(seconds, sample_rate=16000, channels=1):
    import torch

    t = torch.arange(int(seconds * sample_rate)) / sample_rate
    wave = torch.sin(2 * 3.14159 * 220 * t)[None].repeat(channels, 1)
    return {"waveform": wave[None] * 0.3, "sample_rate": sample_rate}


class FakeVideo:
    def __init__(self, width=1280, height=720, duration=5.0, fps=24):
        self.width, self.height, self.duration, self.fps = width, height, duration, fps

    def get_dimensions(self):
        return self.width, self.height

    def get_duration(self):
        return self.duration

    def get_frame_rate(self):
        return Fraction(self.fps)

    def get_stream_source(self):
        raise RuntimeError("no stream source")

    def get_active_trim_window(self):
        return 0.0, 0.0


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------


@requires_comfyui
class GatherCancellingTests(unittest.IsolatedAsyncioTestCase):
    """Cancel must stop every parallel request, not only the one that saw the interrupt flag."""

    async def _slow(self, log, name):
        try:
            await asyncio.sleep(30)
            log.append(f"{name} finished")
        except asyncio.CancelledError:
            log.append(f"{name} cancelled")
            raise

    async def test_interrupt_cancels_the_other_requests(self):
        interrupt = comfy.model_management.InterruptProcessingException
        log = []

        async def interrupted():
            await asyncio.sleep(0.01)
            raise interrupt()

        with self.assertRaises(interrupt):
            await asyncio.wait_for(
                nodes_shared.gather_cancelling(
                    [interrupted(), self._slow(log, "a"), self._slow(log, "b")], return_exceptions=True
                ),
                5,
            )
        self.assertCountEqual(log, ["a cancelled", "b cancelled"])

    async def test_failed_batch_construction_never_starts_the_earlier_paid_jobs(self):
        create = mock.AsyncMock()

        def jobs():
            yield create()
            raise ValueError("invalid next reference")

        with self.assertRaises(ValueError):
            await nodes_shared.gather_cancelling(jobs())
        await asyncio.sleep(0)
        create.assert_not_awaited()

    async def test_stop_is_checked_on_fast_completion_and_while_all_children_wait(self):
        mm = comfy.model_management
        self.addCleanup(mm.interrupt_current_processing, False)
        for stalled in (False, True):
            mm.interrupt_current_processing(False)

            async def work(stalled=stalled):
                mm.interrupt_current_processing()
                if stalled:
                    await asyncio.Event().wait()

            with self.subTest(stalled=stalled), self.assertRaises(mm.InterruptProcessingException):
                await asyncio.wait_for(nodes_shared.gather_cancelling([work()], return_exceptions=True), 3)

    async def test_other_errors_are_returned_when_collecting(self):
        async def fails():
            raise ValueError("boom")

        async def works(value):
            await asyncio.sleep(0.02)
            return value

        results = await nodes_shared.gather_cancelling([works(1), fails(), works(0)], return_exceptions=True)
        self.assertEqual(results[0], 1)
        self.assertIsInstance(results[1], ValueError)
        self.assertEqual(results[2], 0)  # falsy results stay results

    async def test_first_error_cancels_the_rest_without_return_exceptions(self):
        log = []

        async def fails():
            await asyncio.sleep(0.01)
            raise ValueError("boom")

        with self.assertRaises(ValueError):
            await asyncio.wait_for(nodes_shared.gather_cancelling([fails(), self._slow(log, "a")]), 5)
        self.assertEqual(log, ["a cancelled"])

    async def test_outer_cancellation_cancels_every_request(self):
        log = []
        task = asyncio.ensure_future(nodes_shared.gather_cancelling([self._slow(log, "a"), self._slow(log, "b")]))
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertCountEqual(log, ["a cancelled", "b cancelled"])


@requires_comfyui
class SchemaTests(unittest.TestCase):
    def test_node_ids_and_display_names(self):
        expected = {
            nodes_seedance2.BytePlusSeedance2TextToVideo: (
                "BytePlusSeedance2TextToVideo",
                "BytePlus Seedance 2.5 Text to Video",
            ),
            nodes_seedance2.BytePlusSeedance2FirstLastFrame: (
                "BytePlusSeedance2FirstLastFrame",
                "BytePlus Seedance 2.5 First-Last-Frame to Video",
            ),
            nodes_seedance2.BytePlusSeedance2Reference: (
                "BytePlusSeedance2Reference",
                "BytePlus Seedance 2.5 Reference to Video",
            ),
            nodes_seedance2.BytePlusSeedanceDraftToFinal: (
                "BytePlusSeedanceDraftToFinal",
                "BytePlus Seedance 2.5 Draft to Final Video",
            ),
            nodes_assets.BytePlusCreateImageAsset: ("BytePlusCreateImageAsset", "BytePlus Create Image Asset"),
            nodes_assets.BytePlusCreateVideoAsset: ("BytePlusCreateVideoAsset", "BytePlus Create Video Asset"),
            nodes_assets.BytePlusCreateAudioAsset: ("BytePlusCreateAudioAsset", "BytePlus Create Audio Asset"),
        }
        for node_cls, (node_id, display_name) in expected.items():
            schema = node_cls.define_schema()
            self.assertEqual((schema.node_id, schema.display_name), (node_id, display_name))
            self.assertFalse(schema.is_api_node)
        self.assertEqual(list(nodes_seedance2.NODES), list(expected)[:4])
        self.assertEqual(list(nodes_assets.NODES)[:3], list(expected)[4:])

    def test_premium_is_absent_from_seedance_schemas_and_task_query_choices(self):
        for node_cls in (*nodes_seedance2.NODES, nodes_video.BytePlusVideoQueryTasks):
            with self.subTest(node=node_cls.__name__):
                info = node_cls.GET_NODE_INFO_V1()
                self.assertNotIn("premium", json.dumps(info).lower())

    def test_asset_library_node(self):
        library = nodes_assets.BytePlusAssetLibrary.define_schema()
        self.assertFalse(library.is_deprecated)
        self.assertEqual(library.display_name, "BytePlus Asset Library")

    def test_top_level_input_order(self):
        # Core's inputs, then our extras
        # (the FLF extras are optional so they follow core's optional frame inputs in the UI too).
        cases = {
            nodes_seedance2.BytePlusSeedance2TextToVideo: (["model", "seed", "watermark"], EXTRAS),
            nodes_seedance2.BytePlusSeedance2FirstLastFrame: (
                ["model", "seed", "watermark"],
                ["first_frame", "last_frame", "first_frame_asset_id", "last_frame_asset_id", *EXTRAS, "project_name"],
            ),
            nodes_seedance2.BytePlusSeedance2Reference: (
                ["model", "seed", "watermark"],
                ["reference_images", "reference_videos", "reference_audios", *EXTRAS, "project_name"],
            ),
            nodes_seedance2.BytePlusSeedanceDraftToFinal: (
                ["draft_task_id", "watermark"],
                [*EXTRAS, "resolution"],
            ),
        }
        for node_cls, (required, optional) in cases.items():
            with self.subTest(node=node_cls.NODE_ID):
                _info, req, opt = v1_inputs(node_cls)
                self.assertEqual(list(req), required)
                self.assertEqual(list(opt), optional)
                for name in EXTRAS:
                    spec = (req.get(name) or opt.get(name))[1]
                    self.assertTrue(spec.get("advanced"), name)
                if node_cls.NODE_ID in ASSET_CONSUMERS:
                    kind, project = opt["project_name"]
                    self.assertEqual((kind, project["default"], project["advanced"]), ("STRING", "default", True))
                self.assertTrue((req.get("watermark") or opt.get("watermark"))[1].get("advanced"))

    def test_seed_is_core_seed_widget(self):
        _info, req, _opt = v1_inputs(nodes_seedance2.BytePlusSeedance2TextToVideo)
        seed = req["seed"][1]
        self.assertEqual((seed["default"], seed["min"], seed["max"]), (0, 0, 2147483647))
        self.assertTrue(seed["control_after_generate"])
        self.assertNotIn("enable_random_seed", req)

    def test_new_nodes_default_to_standard_seedance26(self):
        for node_cls in (
            nodes_seedance2.BytePlusSeedance2TextToVideo,
            nodes_seedance2.BytePlusSeedance2FirstLastFrame,
            nodes_seedance2.BytePlusSeedance2Reference,
        ):
            with self.subTest(node=node_cls.NODE_ID):
                _info, req, _opt = v1_inputs(node_cls)
                model = req["model"][1]
                self.assertEqual(model.get("default", model["options"][0]["key"]), "Seedance 2.6")
                self.assertEqual([o["key"] for o in model["options"]], MODEL_LABELS)

    def test_model_options_and_child_order(self):
        for label in MODEL_LABELS:
            omni = label.startswith(("Seedance 2.5", "Seedance 2.6"))
            with self.subTest(label=label):
                flash26 = label == "Seedance 2.6 Flash"
                container = ["output_format"] if omni and not flash26 else []
                text_fields = SEEDANCE_TEXT + container
                t2v = option_inputs(nodes_seedance2.BytePlusSeedance2TextToVideo, label)
                self.assertEqual(list(t2v["required"]), text_fields)
                flf = option_inputs(nodes_seedance2.BytePlusSeedance2FirstLastFrame, label)
                expected_flf = [n for n in text_fields if n != "ratio"] if omni else text_fields
                self.assertEqual(list(flf["required"]), expected_flf)
                ref = option_inputs(nodes_seedance2.BytePlusSeedance2Reference, label)
                text = SEEDANCE_TEXT + (["task_type"] if omni else []) + container
                self.assertEqual(list(ref["required"]), text + ["reference_assets"])
                optional_format = ["output_format"] if flash26 else []
                self.assertEqual(list(ref["optional"]), optional_format + ["auto_downscale", "auto_upscale"])
                self.assertTrue(ref["optional"]["auto_upscale"][1]["advanced"])
                self.assertFalse(ref["optional"]["auto_downscale"][1].get("advanced", False))

    def test_resolutions_durations_and_defaults(self):
        expected = {
            "Seedance 2.5": (["480p", "720p", "1080p", "4k"], "720p", 30, 5),
            "Seedance 2.5 Draft": (["480p"], "480p", 30, 5),
            "Seedance 2.5 Flash": (["480p", "720p"], "720p", 30, 5),
            "Seedance 2.6": (["720p", "1080p", "4k"], "720p", 30, 5),
            "Seedance 2.6 Flash": (["480p", "720p", "1080p"], "720p", 30, 5),
            "Seedance 2.0": (["480p", "720p", "1080p", "4k"], None, 15, 7),
            "Seedance 2.0 Fast": (["480p", "720p"], None, 15, 7),
            "Seedance 2.0 Mini": (["480p", "720p"], None, 15, 7),
        }
        for label, (resolutions, default, max_duration, default_duration) in expected.items():
            with self.subTest(label=label):
                req = option_inputs(nodes_seedance2.BytePlusSeedance2TextToVideo, label)["required"]
                self.assertEqual(req["resolution"][1]["options"], resolutions)
                self.assertEqual(req["resolution"][1].get("default"), default)
                self.assertEqual(req["duration"][1]["max"], max_duration)
                self.assertEqual(req["duration"][1]["default"], default_duration)
                self.assertEqual(req["ratio"][1]["default"], "16:9")
                flf = option_inputs(nodes_seedance2.BytePlusSeedance2FirstLastFrame, label)["required"]
                self.assertEqual(flf["resolution"][1]["options"], resolutions)
                reference = option_inputs(nodes_seedance2.BytePlusSeedance2Reference, label)["required"]
                self.assertEqual(reference["resolution"][1]["options"], resolutions)
                self.assertEqual(reference["ratio"][1]["default"], "adaptive")
                if "ratio" in flf:
                    self.assertEqual(flf["ratio"][1]["default"], "adaptive")

    def test_seedance26_flash_accepts_api_workflows_exported_without_format(self):
        for node in (
            nodes_seedance2.BytePlusSeedance2TextToVideo,
            nodes_seedance2.BytePlusSeedance2FirstLastFrame,
            nodes_seedance2.BytePlusSeedance2Reference,
        ):
            with self.subTest(node=node.NODE_ID):
                inputs = option_inputs(node, "Seedance 2.6 Flash")
                self.assertEqual(inputs["required"]["resolution"][1]["default"], "720p")
                fmt = inputs["optional"]["output_format"][1]
                self.assertEqual(fmt["options"], ["mp4", "mov"])
                self.assertEqual(fmt["default"], "mp4")

    def test_reference_autogrow_caps_per_model(self):
        for label in MODEL_LABELS:
            caps = (
                (10, 5, 5, 20)
                if label.endswith(" Flash")
                else (30, 10, 10, 50)
                if label.startswith(("Seedance 2.5", "Seedance 2.6"))
                else (9, 3, 3, 15)
            )
            with self.subTest(label=label):
                req = {
                    **option_inputs(nodes_seedance2.BytePlusSeedance2Reference, label)["required"],
                    **v1_inputs(nodes_seedance2.BytePlusSeedance2Reference)[2],
                }
                names = []
                for key, prefix in (
                    ("reference_images", "image"),
                    ("reference_videos", "video"),
                    ("reference_audios", "audio"),
                    ("reference_assets", "asset"),
                ):
                    template = req[key][1]["template"]
                    self.assertEqual(template["names"][0], f"{prefix}_1")
                    self.assertEqual(template["min"], 0)
                    names.append(len(template["names"]))
                self.assertEqual(tuple(names), (30, 10, 10, caps[3]))
                actual_caps = models_config.VIDEO_2_MODEL_REFERENCE_LIMITS[nodes_seedance2._model_key(label)]
                self.assertEqual(tuple(actual_caps[k] for k in ("images", "videos", "audios")), caps[:3])

    def test_outputs(self):
        for node_cls in (
            nodes_seedance2.BytePlusSeedance2TextToVideo,
            nodes_seedance2.BytePlusSeedance2FirstLastFrame,
            nodes_seedance2.BytePlusSeedance2Reference,
        ):
            info = node_cls.GET_NODE_INFO_V1()
            self.assertEqual(info["output"], ["VIDEO", "STRING", "IMAGE", "STRING"])
            self.assertEqual(info["output_name"], ["VIDEO", "draft_task_id", "last_frame", "response"])
            # Every video of a generation_count batch; their last frames are one IMAGE batch.
            self.assertEqual(info["output_is_list"], [True, False, False, False])
        info = nodes_seedance2.BytePlusSeedanceDraftToFinal.GET_NODE_INFO_V1()
        self.assertEqual(info["output_name"], ["VIDEO", "last_frame", "response"])
        self.assertEqual(info["output_is_list"], [True, False, False])
        for node_cls in nodes_assets.NODES[:3]:
            info = node_cls.GET_NODE_INFO_V1()
            self.assertEqual(info["output_name"], ["asset_id", "group_id", "asset_uri", "info"])

    def test_asset_node_inputs(self):
        for node_cls, media, url_input in (
            (nodes_assets.BytePlusCreateImageAsset, "image", "image_url"),
            (nodes_assets.BytePlusCreateVideoAsset, "video", "video_url"),
            (nodes_assets.BytePlusCreateAudioAsset, "audio", "audio_url"),
        ):
            with self.subTest(node=node_cls.NODE_ID):
                _info, req, opt = v1_inputs(node_cls)
                self.assertEqual(list(req), ["group_id"])
                self.assertEqual(
                    list(opt), [media, url_input, "group_name", "asset_name", "project_name", "wait_until_active"]
                )
                self.assertFalse(req["group_id"][1].get("advanced", False))
                for name in (url_input, "group_name", "asset_name", "project_name", "wait_until_active"):
                    self.assertTrue(opt[name][1]["advanced"], name)
                schema = node_cls.define_schema()
                self.assertEqual([i.id for i in schema.inputs][:2], [media, "group_id"])

    def test_core_display_names_are_search_aliases(self):
        """Every mirrored node is findable by core's name, and those names are still core's."""
        core = partner_core()
        core_llm = importlib.import_module("comfy_api_nodes.nodes_bytedance_llm")
        partners = partner_core("ByteDanceTalkingAvatarNode", "ByteDanceSeedTTS3Node")
        # ModelArk's 3D catalog lists Hyper3D and Hitem3D only.
        # https://ai.byteplus.com/ark/region:ap-southeast-1/docs/model-list#3d-generation
        unmirrored_ids = {"ByteDanceSeed3DImageToModel", "ByteDanceSeed3DImageToMesh"}
        core_names = set()
        current_names = set()
        extensions = [core.ByteDanceExtension(), core_llm.ByteDanceLLMExtension()]
        if partners is not core:
            extensions.append(partners.ByteDanceExtension())
        for extension in extensions:
            for node in asyncio.run(extension.get_node_list()):
                schema = node.define_schema()
                core_names.add(schema.display_name)
                if partners is not core and schema.node_id == "ByteDanceImageReferenceNode":
                    self.assertEqual(schema.display_name, "ByteDance Reference Images to Video")
                    continue  # This retired 0.31 node has no current counterpart.
                if not schema.is_deprecated and schema.node_id not in unmirrored_ids:
                    current_names.add(schema.display_name)
        ours = {}
        for module_name in (
            "nodes_seedream",
            "nodes_seedance1",
            "nodes_seedance2",
            "nodes_assets",
            "nodes_seed",
            "nodes_speech",
            "nodes_mediakit",
            "nodes_seed_tts3",
            "nodes_seed_audio15",
            "nodes_omnihuman",
        ):
            module = importlib.import_module(f"{PACKAGE_NAME}.nodes.{module_name}")
            for node in getattr(module, "NODES", []):
                ours[node.define_schema().node_id] = node.define_schema()
        speech = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_speech")
        ours["BytePlusSeedAudio"] = speech.BytePlusSeedAudio.define_schema()
        # Detect newly registered upstream nodes even when no local mapping exists yet.
        aliases = {alias for schema in ours.values() for alias in schema.search_aliases or []}
        self.assertFalse(current_names - aliases, f"Missing partner node aliases: {current_names - aliases}")
        core_style = importlib.import_module(f"{PACKAGE_NAME}.nodes.core_style")
        for node_id, core_name in core_style.CORE_DISPLAY_NAMES.items():
            with self.subTest(node=node_id):
                known_names = {core_name, *core_style.CORE_PREVIOUS_DISPLAY_NAMES.get(node_id, ())}
                self.assertTrue(known_names & core_names, node_id)
                self.assertTrue(known_names <= set(ours[node_id].search_aliases), node_id)

    def test_seedream_search_aliases_preserve_previous_and_current_names(self):
        for node_id, names in (
            ("BytePlusSeedream", {"ByteDance Seedream 4.5 & 5.0", "ByteDance Seedream 4.5, 5.0 & 5.5"}),
            (
                "BytePlusSeedreamLayerSeparation",
                {"ByteDance Seedream 5.0 Layer Separation", "ByteDance Seedream 5.0 & 5.5 Layer Separation"},
            ),
        ):
            with self.subTest(node=node_id):
                self.assertTrue(names <= set(core_style.core_search_aliases(node_id)))

    def test_search_aliases_remain_valid_when_core_deprecates_a_node(self):
        core = partner_core()
        schema = core.ByteDanceTextToVideoNode.define_schema()
        schema.is_deprecated = True
        with mock.patch.object(core.ByteDanceTextToVideoNode, "define_schema", return_value=schema):
            self.test_core_display_names_are_search_aliases()

    def test_matches_core_nodes_accepts_enterprise_4k_additions(self):
        with core_enterprise_4k_schemas():
            self.test_matches_core_nodes()

    def test_matches_core_nodes_accepts_removed_enterprise_wording(self):
        core = seedance2_core()
        with core_enterprise_4k_schemas() as schemas:
            for node_cls, info in schemas.items():
                if node_cls is core.ByteDance2DraftToFinalVideoNode:
                    resolution = info["input"]["optional"]["resolution"][1]
                    resolution["tooltip"] = "Resolution of the final video."
                else:
                    options = info["input"]["required"]["model"][1]["options"]
                    option = next(item for item in options if item["key"] == "Seedance 2.5")
                    option["inputs"]["required"]["resolution"][1]["tooltip"] = "Resolution of the output video."
            self.test_matches_core_nodes()

    def test_matches_core_nodes_accepts_known_flash_proxy_schema(self):
        with core_flash_schemas():
            self.test_matches_core_nodes()

    def test_matches_core_nodes_accepts_flash_mov_option(self):
        with core_flash_schemas() as schemas:
            for inputs in schemas.values():
                inputs["required"]["output_format"][1]["options"] = ["mp4", "mov"]
            self.test_matches_core_nodes()

    def test_matches_core_nodes_rejects_other_flash_proxy_schema_changes(self):
        for name, field, value in (
            ("output_format", "options", ["mp4", "avi"]),
            ("output_format", "default", "mov"),
            ("output_format", "tooltip", "Changed container guidance"),
            ("duration", "max", 31),
            ("resolution", "options", ["480p", "720p", "1080p"]),
        ):
            with self.subTest(input=name, field=field), core_flash_schemas() as schemas:
                for inputs in schemas.values():
                    inputs["required"][name][1][field] = value
                with self.assertRaises(AssertionError):
                    self.test_matches_core_nodes()
        core = seedance2_core()
        for name in REFERENCE_TAIL:
            for field, value in (
                ("names", ["unexpected_1"]),
                ("min", 1),
                ("input", {"required": {"unexpected": ("STRING", {})}}),
            ):
                with self.subTest(input=name, field=field), core_flash_schemas() as schemas:
                    schemas[core.ByteDance2ReferenceNodeV2]["required"][name][1]["template"][field] = value
                    with self.assertRaises(AssertionError):
                        self.test_matches_core_nodes()
        with core_flash_schemas() as schemas:
            for inputs in schemas.values():
                inputs["required"]["unexpected"] = ("BOOLEAN", {"default": False})
            with self.assertRaises(AssertionError):
                self.test_matches_core_nodes()

    def test_matches_core_nodes_rejects_other_reference_defaults_and_tooltips(self):
        core = seedance2_core()
        for name, field, value in (
            ("ratio", "default", "4:3"),
            ("ratio", "tooltip", "Changed ratio guidance"),
            ("duration", "default", 11),
            ("duration", "tooltip", "Changed duration guidance"),
            ("task_type", "options", ["auto", "reference"]),
        ):
            with self.subTest(input=name, field=field), core_flash_schemas() as schemas:
                schemas[core.ByteDance2ReferenceNodeV2]["required"][name][1][field] = value
                with self.assertRaises(AssertionError):
                    self.test_matches_core_nodes()

    def test_matches_core_nodes_rejects_other_generation_schema_changes(self):
        core = seedance2_core()
        cases = (
            ("Seedance 2.5", "prompt", "tooltip", "Changed prompt guidance"),
            ("Seedance 2.5", "resolution", "options", ["480p", "720p", "1080p", "8k"]),
            ("Seedance 2.5", "resolution", "tooltip", "Different enterprise restriction"),
            ("Seedance 2.5", "resolution", "default", "1080p"),
            ("Seedance 2.5 Draft", "resolution", "tooltip", "Changed draft restriction"),
            ("Seedance 2.0", "resolution", "tooltip", "Changed model restriction"),
        )
        for label, name, field, value in cases:
            with self.subTest(model=label, input=name, field=field), core_enterprise_4k_schemas() as schemas:
                options = schemas[core.ByteDance2TextToVideoNode]["input"]["required"]["model"][1]["options"]
                option = next(item for item in options if item["key"] == label)
                option["inputs"]["required"][name][1][field] = value
                with self.assertRaisesRegex(AssertionError, f"{label}\\.{name}\\.{field}"):
                    self.test_matches_core_nodes()

    def test_matches_core_nodes_rejects_other_final_schema_changes(self):
        core = seedance2_core()
        for field, value in (
            ("options", ["1080p", "4k", "8k"]),
            ("default", "4k"),
            ("tooltip", "Different enterprise restriction"),
            ("multiselect", True),
        ):
            with self.subTest(field=field), core_enterprise_4k_schemas() as schemas:
                optional = schemas[core.ByteDance2DraftToFinalVideoNode]["input"]["optional"]
                optional["resolution"][1][field] = value
                with self.assertRaises(AssertionError):
                    self.test_matches_core_nodes()
        with core_enterprise_4k_schemas() as schemas:
            optional = schemas[core.ByteDance2DraftToFinalVideoNode]["input"]["optional"]
            optional["unexpected"] = ("BOOLEAN", {"default": False})
            with self.assertRaises(AssertionError):
                self.test_matches_core_nodes()

    def test_matches_core_nodes(self):
        core = seedance2_core()
        pairs = [
            (nodes_seedance2.BytePlusSeedance2TextToVideo, core.ByteDance2TextToVideoNode),
            (nodes_seedance2.BytePlusSeedance2FirstLastFrame, core.ByteDance2FirstLastFrameNode),
            (nodes_seedance2.BytePlusSeedance2Reference, core.ByteDance2ReferenceNodeV2),
            (nodes_seedance2.BytePlusSeedanceDraftToFinal, core.ByteDance2DraftToFinalVideoNode),
        ]
        native = partner_core()
        early_nodes = set()
        if native is not core:
            # Keep all overlapping host comparisons alongside the complete Draft-era family.
            extra = [(ours, getattr(native, cls.__name__)) for ours, cls in pairs if hasattr(native, cls.__name__)]
            pairs += extra
            if not hasattr(native, "ByteDance2ReferenceNodeV2"):
                early_nodes = {cls for _, cls in extra}

        # Deliberate differences: mov output, our tooltips on inputs that accept more.
        allowed = {
            ("output_format", "options"),
            ("reference_assets", "tooltip"),
            ("reference_assets", "template"),
            ("first_frame_asset_id", "tooltip"),
            ("last_frame_asset_id", "tooltip"),
            ("draft_task_id", "tooltip"),
        }

        def compare(where, name, ours, theirs, *, reference_node=False):
            self.assertEqual(ours[0], theirs[0], where)
            a, b = (ours[1] if len(ours) > 1 else {}), (theirs[1] if len(theirs) > 1 else {})
            if where == "Seedance 2.6 Flash.resolution" and b.get("options") == ["720p", "1080p"]:
                # The direct ModelArk API also supports ordinary Flash generation at 480p.
                b = {**b, "options": ["480p", "720p", "1080p"]}
            if where == "Seedance 2.5.resolution":
                b = dict(b)
                if core_cls in early_nodes:
                    # ComfyUI 0.31 offered only the two smaller sizes before the 1080p/4k expansion.
                    self.assertEqual(b["options"], ["480p", "720p"])
                    b["options"] = ["480p", "720p", "1080p", "4k"]
                if b.get("options") == ["480p", "720p", "1080p"]:
                    b["options"] = ["480p", "720p", "1080p", "4k"]
                if b.get("tooltip") == ("Resolution of the output video. 4k is available to enterprise accounts only."):
                    b["tooltip"] = "Resolution of the output video."
            if where == "BytePlusSeedanceDraftToFinal.resolution":
                b = dict(b)
                if b.get("tooltip") == "Resolution of the final video. 4k is available to enterprise accounts only.":
                    b["tooltip"] = "Resolution of the final video."
            # Direct ModelArk auto/edit requests use adaptive ratio and duration -1.
            if reference_node and where.startswith(
                ("Seedance 2.5.", "Seedance 2.5 Draft.", "Seedance 2.5 Flash.", "Seedance 2.6.", "Seedance 2.6 Flash.")
            ):
                b = dict(b)
                if name == "ratio" and b.get("default") == "16:9":
                    b["default"] = "adaptive"
                if name == "duration" and b.get("tooltip") == "Duration of the output video in seconds (4-30).":
                    b["tooltip"] += " Ignored for auto and edit reference tasks."
            if name == "output_format":
                # Ours adds mov after core's mp4.
                self.assertEqual(a["options"][: len(b["options"])], b["options"], where)
            if where in ("Seedance 2.5 Flash.reference_assets", "Seedance 2.6 Flash.reference_assets"):
                b = copy.deepcopy(b)
                self.assertEqual(
                    b["template"]["names"],
                    [f"asset_{index}" for index in range(1, 11)],
                    where,
                )
                b["template"]["names"] = [f"asset_{index}" for index in range(1, 21)]
                self.assertEqual(a["template"], b["template"], where)
            elif name == "reference_assets":
                # Ours extends core's slots (image cap) to the BytePlus total (15 / 50).
                core_names = b["template"]["names"]
                self.assertEqual(a["template"]["names"][: len(core_names)], core_names, where)
                self.assertGreater(len(a["template"]["names"]), len(core_names), where)
            for key in set(a) | set(b):
                if reference_node and name == "task_type" and key == "tooltip":
                    continue
                if (name, key) in allowed or key == "options" and name == "model":
                    continue
                self.assertEqual(a.get(key), b.get(key), f"{where}.{key}")

        for ours_cls, core_cls in pairs:
            _i, req, opt = v1_inputs(ours_cls)
            if ours_cls.NODE_ID in ASSET_CONSUMERS:
                self.assertEqual(opt.pop("project_name")[0], "STRING")
            moved = set(REFERENCE_TAIL[:3]) if ours_cls is nodes_seedance2.BytePlusSeedance2Reference else set()
            ours = {**req, **opt}
            core_info = core_cls.GET_NODE_INFO_V1()
            theirs_req = core_info["input"]["required"]
            theirs_opt = dict(core_info["input"].get("optional") or {})
            if ours_cls is nodes_seedance2.BytePlusSeedanceDraftToFinal and "resolution" not in theirs_opt:
                theirs_opt["resolution"] = ours["resolution"]
            theirs = {**theirs_req, **theirs_opt}
            self.assertEqual([n for n in req if n not in EXTRAS], list(theirs_req))
            self.assertEqual([n for n in opt if n not in EXTRAS and n not in moved], list(theirs_opt))
            for name, spec in theirs.items():
                if name == "model":
                    ours_options = {o["key"]: o["inputs"] for o in ours[name][1]["options"]}
                    for option in spec[1]["options"]:
                        key = option["key"]
                        mine = ours_options[key]
                        if moved:
                            original = nodes_seedance2.comfy_io.DynamicCombo.Option(
                                key, nodes_seedance2._reference_option_inputs(key)
                            ).as_dict()["inputs"]
                            for section in ("required", "optional"):
                                for child, child_spec in (option["inputs"].get(section) or {}).items():
                                    if child in moved:
                                        compare(
                                            f"{key}.{child}",
                                            child,
                                            original[section][child],
                                            child_spec,
                                            reference_node=True,
                                        )
                        for section in ("required", "optional"):
                            core_children = {
                                name: value
                                for name, value in (option["inputs"].get(section) or {}).items()
                                if name not in moved
                            }
                            my_children = mine.get(section) or {}
                            if key == "Seedance 2.6 Flash":
                                # The same widget is optional here to preserve pre-0.18.2 API exports.
                                if section == "required":
                                    compare(
                                        f"{key}.output_format",
                                        "output_format",
                                        mine["optional"]["output_format"],
                                        core_children.pop("output_format"),
                                    )
                                else:
                                    my_children = {
                                        name: value for name, value in my_children.items() if name != "output_format"
                                    }
                            self.assertEqual(list(my_children), list(core_children), f"{key} {section}")
                            for child, child_spec in core_children.items():
                                compare(
                                    f"{key}.{child}",
                                    child,
                                    my_children[child],
                                    child_spec,
                                    reference_node=ours_cls is nodes_seedance2.BytePlusSeedance2Reference,
                                )
                    continue
                compare(f"{ours_cls.NODE_ID}.{name}", name, ours[name], spec)
            our_outputs = ours_cls.GET_NODE_INFO_V1()
            n = len(core_info["output"])
            self.assertEqual(our_outputs["output"][:n], core_info["output"])
            self.assertEqual(our_outputs["output_name"][:n], core_info["output_name"])
            # Not an output node, like core's: an unconnected node does not run (and is not billed).
            self.assertEqual(our_outputs["output_node"], core_info["output_node"], ours_cls.NODE_ID)

        for ours_cls, core_cls in (
            (nodes_assets.BytePlusCreateImageAsset, native.ByteDanceCreateImageAsset),
            (nodes_assets.BytePlusCreateVideoAsset, native.ByteDanceCreateVideoAsset),
        ):
            core_info = core_cls.GET_NODE_INFO_V1()
            info = ours_cls.GET_NODE_INFO_V1()
            self.assertEqual(info["output"][:2], core_info["output"])
            self.assertEqual(info["output_name"][:2], core_info["output_name"])
            self.assertEqual(info["output_node"], core_info["output_node"], ours_cls.NODE_ID)
            core_inputs = [i.id for i in core_cls.define_schema().inputs]
            our_inputs = [i.id for i in ours_cls.define_schema().inputs]
            self.assertEqual(our_inputs[: len(core_inputs)], core_inputs)
            for name, core_input in core_info["input"]["required"].items():
                # Our URL alternative makes the media socket optional, and IAM
                # replaces the proxy's browser verification and tooltip.
                section = "required" if name == "group_id" else "optional"
                our_input = info["input"][section][name]
                self.assertEqual(our_input[0], core_input[0])
                self.assertEqual(
                    {k: v for k, v in our_input[1].items() if k != "tooltip"},
                    {k: v for k, v in core_input[1].items() if k != "tooltip"},
                    name,
                )


@requires_comfyui
class TemplateSchemaTests(unittest.TestCase):
    SOCKET_TYPES = {"IMAGE", "VIDEO", "AUDIO"}

    @staticmethod
    def frontend_order(node_cls, label):
        """Input names as the workflow JSON lists them: required, then optional; DynamicCombo children after it."""
        info = node_cls.GET_NODE_INFO_V1()
        names = []
        for section in ("required", "optional"):
            for name, spec in (info["input"].get(section) or {}).items():
                if spec[0] == "COMFY_AUTOGROW_V3":
                    continue
                names.append((name, spec[0]))
                if spec[0] == "COMFY_DYNAMICCOMBO_V3":
                    option = next(o for o in spec[1]["options"] if o["key"] == label)
                    for sub in ("required", "optional"):
                        for child, child_spec in (option["inputs"].get(sub) or {}).items():
                            if child_spec[0] != "COMFY_AUTOGROW_V3":
                                names.append((f"{name}.{child}", child_spec[0]))
        return names

    def test_seedance2_template_matches_the_schema(self):
        with open(os.path.join(PLUGIN_ROOT, "example_workflows", "Seedance 2.json"), encoding="utf-8") as file:
            workflow = json.load(file)
        classes = {cls.NODE_ID: cls for cls in nodes_seedance2.NODES}
        checked = set()
        for node in workflow["nodes"]:
            node_cls = classes.get(node["type"])
            if node_cls is None:
                continue
            checked.add(node["type"])
            label = node["widgets_values"][0] if node["type"] != "BytePlusSeedanceDraftToFinal" else None
            expected = self.frontend_order(node_cls, label)
            if node["type"] in ASSET_CONSUMERS:
                # Existing templates omit only the new trailing optional widget.
                self.assertEqual(expected.pop(), ("project_name", "STRING"))
            inputs = [i for i in node["inputs"] if not i["name"].startswith("model.reference_")]
            self.assertEqual([i["name"] for i in inputs], [name for name, _type in expected], node["type"])
            for item, (_name, type_) in zip(inputs, expected, strict=True):
                self.assertEqual("widget" in item, type_ not in self.SOCKET_TYPES, item["name"])
            info = node_cls.GET_NODE_INFO_V1()
            self.assertEqual([o["name"] for o in node["outputs"]], info["output_name"])
            self.assertEqual([o["type"] for o in node["outputs"]], info["output"])
        self.assertEqual(checked, set(classes))


# --------------------------------------------------------------------------
# Requests through the real executor with a fake Ark client
# --------------------------------------------------------------------------


class _ExecutorHarness(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from byteplussdkarkruntime.resources.content_generation.tasks import Tasks as SdkTasks

        self.submitted = []
        self.task_lookups = {}
        test = self

        class Tasks:
            @staticmethod
            def create(**kwargs):
                assert_matches_sdk(SdkTasks.create, kwargs)
                test.submitted.append(kwargs)
                return SimpleNamespace(id=f"cgt-{len(test.submitted)}")

            @staticmethod
            def list(**kwargs):
                assert_matches_sdk(SdkTasks.list, kwargs)
                return SimpleNamespace(items=[])

            @staticmethod
            def get(**kwargs):
                assert_matches_sdk(SdkTasks.get, kwargs)
                task = test.task_lookups[kwargs["task_id"]]
                if isinstance(task, Exception):
                    raise task
                return task

        self.client = SimpleNamespace(
            ark=SimpleNamespace(content_generation=SimpleNamespace(tasks=Tasks())),
            region="ap-southeast-1",
            asset_credentials=None,
        )
        self._old_server = getattr(executor.PromptServer, "instance", None)
        executor.PromptServer.instance = SimpleNamespace(
            send_progress_text=lambda *_a, **_k: None, send_sync=lambda *_a, **_k: None
        )
        self._env = mock.patch.dict(os.environ, {})
        self._env.start()
        for key in ASSET_ENV_KEYS:
            os.environ.pop(key, None)
        nodes_video.NON_BLOCKING_TASK_CACHE.clear()
        nodes_video.COMFY_VIDEO_UPLOAD_CACHE.clear()
        self._hidden = {}

    def tearDown(self):
        self._env.stop()
        if self._old_server is None:
            delattr(executor.PromptServer, "instance")
        else:
            executor.PromptServer.instance = self._old_server
        for node_cls, old in self._hidden.items():
            if old is None:
                delattr(node_cls, "hidden")
            else:
                node_cls.hidden = old

    def set_hidden(self, node_cls, unique_id="5", prompt=None):
        if node_cls not in self._hidden:
            self._hidden[node_cls] = node_cls.__dict__.get("hidden")
        node_cls.hidden = SimpleNamespace(unique_id=unique_id, prompt=prompt or {})

    async def run_node(self, node_cls, *, model=None, non_blocking=True, prompt=None, **inputs):
        self.set_hidden(node_cls, prompt=prompt)
        kwargs = dict(inputs)
        if model is not None:
            kwargs["model"] = dict(model)
            if node_cls is nodes_seedance2.BytePlusSeedance2Reference:
                for name in ("reference_images", "reference_videos", "reference_audios"):
                    if name in kwargs["model"]:
                        kwargs[name] = kwargs["model"].pop(name)
        kwargs.setdefault("non_blocking", non_blocking)
        return await node_cls.execute(self.client, **kwargs)


@requires_comfyui
class TextToVideoTests(_ExecutorHarness):
    T2V = None

    def setUp(self):
        super().setUp()
        self.T2V = nodes_seedance2.BytePlusSeedance2TextToVideo

    def model(self, label="Seedance 2.5", **overrides):
        values = {
            "model": label,
            "prompt": "a fox in the snow",
            "resolution": "720p",
            "ratio": "16:9",
            "duration": 5,
            "generate_audio": True,
        }
        if "2.5" in label and label != "Seedance 2.5 Flash":
            values["output_format"] = "mp4"
        values.update(overrides)
        return values

    async def test_linked_ratio_is_checked_for_each_text_model(self):
        for label in MODEL_LABELS:
            model = self.model(label, ratio="bad-ratio", resolution="480p" if "Draft" in label else "720p")
            with self.subTest(model=label), self.assertRaisesRegex(nodes_shared.BytePlusException, "ratio"):
                await self.run_node(self.T2V, model=model)
        self.assertEqual(self.submitted, [])

    async def test_seedance25_request(self):
        result = await self.run_node(self.T2V, model=self.model(), seed=42, watermark=False)
        request = self.submitted[0]
        self.assertEqual(request["model"], "dreamina-seedance-2-5-260628")
        self.assertEqual(request["content"], [{"type": "text", "text": "a fox in the snow"}])
        self.assertEqual(
            {
                k: request[k]
                for k in ("resolution", "ratio", "duration", "seed", "watermark", "generate_audio", "output_format")
            },
            {
                "resolution": "720p",
                "ratio": "16:9",
                "duration": 5,
                "seed": 42,
                "watermark": False,
                "generate_audio": True,
                "output_format": "mp4",
            },
        )
        self.assertTrue(request["return_last_frame"])
        for absent in ("draft", "omni_reference_task_type", "service_tier", "execution_expires_after"):
            self.assertNotIn(absent, request)
        self.assertEqual(result.args[1], "cgt-1")
        self.assertIsInstance(result.args[0], ExecutionBlocker)  # pending: nodes using it are skipped
        self.assertEqual(json.loads(result.args[3])["task_ids"], ["cgt-1"])

    async def test_seed_zero_and_watermark_are_sent(self):
        await self.run_node(self.T2V, model=self.model(), seed=0, watermark=True)
        self.assertEqual((self.submitted[0]["seed"], self.submitted[0]["watermark"]), (0, True))

    async def test_default_endpoints_keep_video_policy_and_change_cache_identity(self):
        for label, variable in (
            ("Seedance 2.0", "BYTEPLUS_SEEDANCE_2_0_ENDPOINT"),
            ("Seedance 2.5", "BYTEPLUS_SEEDANCE_2_5_ENDPOINT"),
        ):
            with self.subTest(model=label), mock.patch.dict(os.environ, {variable: "ep-first"}):
                nodes_video.NON_BLOCKING_TASK_CACHE.clear()
                with mock.patch.object(
                    executor, "validate_seedance_request_size", wraps=executor.validate_seedance_request_size
                ) as validate:
                    await self.run_node(self.T2V, model=self.model(label), seed=42)
                self.assertEqual(self.submitted[-1]["model"], "ep-first")
                self.assertNotIn("service_tier", self.submitted[-1])
                self.assertNotIn("execution_expires_after", self.submitted[-1])
                validate.assert_called_once()
                count = len(self.submitted)
                os.environ[variable] = "ep-second"
                await self.run_node(self.T2V, model=self.model(label), seed=42)
                self.assertEqual(len(self.submitted), count + 1)
                self.assertEqual(self.submitted[-1]["model"], "ep-second")

    async def test_endpoints_do_not_override_variants(self):
        with mock.patch.dict(
            os.environ,
            {
                "BYTEPLUS_SEEDANCE_2_0_ENDPOINT": "ep-20",
                "BYTEPLUS_SEEDANCE_2_5_ENDPOINT": "ep-25",
            },
        ):
            for label, resolution in (
                ("Seedance 2.0 Fast", "720p"),
                ("Seedance 2.0 Mini", "720p"),
                ("Seedance 2.5 Flash", "720p"),
            ):
                await self.run_node(self.T2V, model=self.model(label, resolution=resolution), seed=42)
                self.assertFalse(self.submitted[-1]["model"].startswith("ep-"))
            await self.run_node(self.T2V, model=self.model(resolution="4k"), seed=42)
            self.assertEqual(self.submitted[-1]["model"], "ep-25")
            self.assertEqual(self.submitted[-1]["resolution"], "4k")
            await self.run_node(self.T2V, model=self.model("Seedance 2.5 Draft", resolution="480p"), seed=42)
            self.assertEqual(self.submitted[-1]["model"], "ep-25")
            self.assertTrue(self.submitted[-1]["draft"])

    async def test_draft_options(self):
        result = await self.run_node(
            self.T2V, model=self.model("Seedance 2.5 Draft", resolution="480p"), seed=1, generation_count=2
        )
        self.assertEqual(len(self.submitted), 2)
        self.assertCountEqual([r["seed"] for r in self.submitted], [1, 2])  # one seed per draft
        for request in self.submitted:
            self.assertTrue(request["draft"])
            self.assertEqual(request["resolution"], "480p")
            self.assertFalse(request["return_last_frame"])
            self.assertEqual(request["model"], "dreamina-seedance-2-5-260628")
        self.assertEqual(result.args[1], "cgt-1\ncgt-2")

    async def test_seedance25_all_resolutions_use_the_same_model(self):
        for resolution in ("480p", "720p", "1080p", "4k"):
            with self.subTest(resolution=resolution):
                await self.run_node(self.T2V, model=self.model(resolution=resolution, duration=30), seed=1)
                request = self.submitted[-1]
                self.assertEqual(request["model"], "dreamina-seedance-2-5-260628")
                self.assertEqual((request["resolution"], request["duration"]), (resolution, 30))
                self.assertNotIn("draft", request)

    async def test_seedance26_requests_use_their_own_models_and_formats(self):
        for label, model_id in SEEDANCE26_IDS.items():
            with self.subTest(model=label), mock.patch.dict(os.environ, {"BYTEPLUS_SEEDANCE_2_5_ENDPOINT": "ep-25"}):
                resolution = "4k" if label == "Seedance 2.6" else "480p"
                model = self.model(label, resolution=resolution, duration=30, output_format="mov")
                await self.run_node(self.T2V, model=model, seed=42)
                request = self.submitted[-1]
                self.assertEqual(request["model"], model_id)
                self.assertEqual((request["resolution"], request["duration"]), (model["resolution"], 30))
                self.assertEqual(request["output_format"], "mov")
                for field in ("draft", "service_tier", "execution_expires_after"):
                    self.assertNotIn(field, request)

    async def test_seedance26_rejects_unsupported_settings_before_submission(self):
        for label, fields in (
            ("Seedance 2.6", {"resolution": "480p"}),
            ("Seedance 2.6 Flash", {"output_format": "avi"}),
            ("Seedance 2.6 Flash", {"resolution": "4k"}),
            ("Seedance 2.6", {"duration": 31}),
            ("Seedance 2.6 Flash", {"duration": 3}),
            ("Seedance 2.6", {"output_format": "avi"}),
        ):
            with self.subTest(model=label, fields=fields), self.assertRaises(nodes_shared.BytePlusException):
                await self.run_node(self.T2V, model=self.model(label, **fields))
        self.assertEqual(self.submitted, [])

    async def test_flash_uses_its_dated_model_and_api_default_format(self):
        for resolution, duration in (("480p", 4), ("720p", 30)):
            with self.subTest(resolution=resolution, duration=duration):
                result = await self.run_node(
                    self.T2V, model=self.model("Seedance 2.5 Flash", resolution=resolution, duration=duration), seed=0
                )
                request = self.submitted[-1]
                self.assertEqual(request["model"], "dreamina-seedance-2-5-flash-261115")
                self.assertEqual((request["resolution"], request["duration"]), (resolution, duration))
                self.assertEqual(request["seed"], 0)
                for absent in ("output_format", "draft", "service_tier", "execution_expires_after"):
                    self.assertNotIn(absent, request)
                self.assertTrue(json.loads(result.args[3])["task_ids"])

    async def test_flash_forwards_explicit_output_formats(self):
        for output_format in ("mp4", "mov"):
            with self.subTest(output_format=output_format):
                await self.run_node(
                    self.T2V,
                    model=self.model("Seedance 2.5 Flash", output_format=output_format),
                    seed=1,
                )
                self.assertEqual(self.submitted[-1]["output_format"], output_format)

    async def test_flash_rejects_invalid_output_formats_before_submission(self):
        for output_format in ("avi", "", False, ["mov"]):
            with self.subTest(output_format=output_format):
                with self.assertRaises(nodes_shared.BytePlusException):
                    await self.run_node(
                        self.T2V,
                        model=self.model("Seedance 2.5 Flash", output_format=output_format),
                        seed=1,
                    )
        self.assertEqual(self.submitted, [])

    async def test_flash_rejects_invalid_resolutions_and_durations_before_submission(self):
        for inputs in (
            {"resolution": "1080p"},
            {"resolution": "4k"},
            {"resolution": ""},
            {"resolution": None},
            {"duration": 3},
            {"duration": 31},
            {"duration": 4.5},
            {"duration": None},
        ):
            with self.subTest(inputs=inputs):
                with self.assertRaises(nodes_shared.BytePlusException):
                    await self.run_node(self.T2V, model=self.model("Seedance 2.5 Flash", **inputs), seed=1)
        self.assertEqual(self.submitted, [])

    async def test_flash_has_no_draft_choice_or_draft_output(self):
        with self.assertRaises(nodes_shared.BytePlusException):
            await self.run_node(self.T2V, model=self.model("Seedance 2.5 Flash Draft"), seed=1)
        linked = {"9": {"class_type": "BytePlusSeedanceDraftToFinal", "inputs": {"draft_task_id": ["5", 1]}}}
        with self.assertRaises(nodes_shared.BytePlusException):
            await self.run_node(self.T2V, model=self.model("Seedance 2.5 Flash"), seed=1, prompt=linked)
        self.assertEqual(self.submitted, [])

    async def test_non_blocking_requeue_waits_for_media_delivery_before_forgetting_accepted_tasks(self):
        model = self.model("Seedance 2.5 Flash")
        for error in (comfy.model_management.InterruptProcessingException, asyncio.CancelledError, OSError):
            with self.subTest(error=error):
                nodes_video.NON_BLOCKING_TASK_CACHE.clear()
                before = len(self.submitted)
                first = await self.run_node(self.T2V, model=model, seed=1)
                (tid,) = json.loads(first.args[3])["task_ids"]
                self.task_lookups[tid] = SimpleNamespace(
                    id=tid, status="succeeded", content=SimpleNamespace(video_url="https://storage.example/paid.mp4")
                )
                with mock.patch.object(nodes_video, "download_video_to_temp", side_effect=error()):
                    if error is OSError:
                        result = await self.run_node(self.T2V, model=model, seed=2)
                        self.assertIsInstance(result.args[0], ExecutionBlocker)
                    else:
                        with self.assertRaises(error):
                            await self.run_node(self.T2V, model=model, seed=2)
                with (
                    mock.patch.object(nodes_video, "download_video_to_temp", return_value="paid.mp4"),
                    mock.patch.object(nodes_video, "extract_last_frame_tensor", return_value=image(16, 16)),
                ):
                    result = await self.run_node(self.T2V, model=model, seed=3)
                self.assertEqual(len(self.submitted), before + 1)
                self.assertEqual([t["id"] for t in json.loads(result.args[3])], [tid])
                self.assertEqual(len(result.args[0]), 1)
                self.assertFalse(nodes_video.NON_BLOCKING_TASK_CACHE)

    async def test_flash_non_blocking_rerun_collects_the_existing_task(self):
        model = self.model("Seedance 2.5 Flash")
        first = await self.run_node(self.T2V, model=model, seed=1)
        task_id = json.loads(first.args[3])["task_ids"][0]
        self.task_lookups[task_id] = SimpleNamespace(id=task_id, status="queued")
        second = await self.run_node(self.T2V, model=model, seed=1)
        self.assertEqual(len(self.submitted), 1)
        self.assertEqual(json.loads(first.args[3])["task_ids"], json.loads(second.args[3])["task_ids"])

    async def test_removed_premium_options_are_rejected_before_submission(self):
        for node_cls in (
            self.T2V,
            nodes_seedance2.BytePlusSeedance2FirstLastFrame,
            nodes_seedance2.BytePlusSeedance2Reference,
        ):
            for label in ("Seedance 2.5 Premium", "Seedance 2.5 Premium Draft"):
                with self.subTest(node=node_cls.NODE_ID, model=label):
                    with self.assertRaises(nodes_shared.BytePlusException):
                        await self.run_node(node_cls, model=self.model(label, resolution="4k"), seed=1)
        self.assertEqual(self.submitted, [])

    async def test_draft_rejects_4k_before_submission(self):
        with self.assertRaises(nodes_shared.BytePlusException):
            await self.run_node(self.T2V, model=self.model("Seedance 2.5 Draft", resolution="4k"), seed=1)
        self.assertEqual(self.submitted, [])

    async def test_seedance20_request(self):
        model = {
            "model": "Seedance 2.0",
            "prompt": "city",
            "resolution": "4k",
            "ratio": "adaptive",
            "duration": 7,
            "generate_audio": False,
        }
        await self.run_node(self.T2V, model=model, seed=3)
        request = self.submitted[0]
        self.assertEqual(request["model"], "dreamina-seedance-2-0-260128")
        self.assertEqual((request["resolution"], request["ratio"], request["duration"]), ("4k", "adaptive", 7))
        self.assertFalse(request["generate_audio"])
        self.assertNotIn("output_format", request)
        with self.assertRaises(Exception):
            await self.run_node(self.T2V, model={**model, "duration": 16}, seed=3)
        with self.assertRaises(Exception):
            await self.run_node(self.T2V, model={**model, "model": "Seedance 2.0 Fast"}, seed=3)

    async def test_empty_prompt_and_prompt_flags(self):
        with self.assertRaises(Exception) as ctx:
            await self.run_node(self.T2V, model=self.model(prompt="   "), seed=1)
        self.assertIn("Enter a prompt", str(ctx.exception))
        with self.assertRaises(Exception):
            await self.run_node(self.T2V, model=self.model(prompt="fox --ratio 1:1"), seed=1)
        self.assertEqual(self.submitted, [])

    async def test_linked_draft_task_id_needs_a_draft_model(self):
        prompt = {"9": {"class_type": "BytePlusSeedanceDraftToFinal", "inputs": {"draft_task_id": ["5", 1]}}}
        with self.assertRaises(Exception) as ctx:
            await self.run_node(self.T2V, model=self.model(), seed=1, prompt=prompt)
        self.assertIn("draft_task_id", str(ctx.exception))
        self.assertIn("BytePlusSeedanceDraftToFinal #9", str(ctx.exception))
        self.assertEqual(self.submitted, [])
        # Linked video output only: fine.
        video_only = {"9": {"class_type": "SaveVideo", "inputs": {"video": ["5", 0]}}}
        await self.run_node(self.T2V, model=self.model(), seed=1, prompt=video_only)
        nodes_video.NON_BLOCKING_TASK_CACHE.clear()
        await self.run_node(self.T2V, model=self.model("Seedance 2.5 Draft", resolution="480p"), seed=1, prompt=prompt)
        self.assertEqual(len(self.submitted), 2)

    async def test_expanded_graph_draft_link_is_checked_before_submitting(self):
        graph = DynamicPrompt({})
        graph.add_ephemeral_node(
            "7.expanded",
            {"class_type": "BytePlusSeedanceDraftToFinal", "inputs": {"draft_task_id": ["5", 1]}},
            parent_id="7",
            display_id="9",
        )
        for node_cls in (
            self.T2V,
            nodes_seedance2.BytePlusSeedance2FirstLastFrame,
            nodes_seedance2.BytePlusSeedance2Reference,
        ):
            with self.subTest(node=node_cls.NODE_ID):
                self.set_hidden(node_cls)
                self.assertIn("dynprompt", node_cls.GET_NODE_INFO_V1()["input"]["hidden"])
                node_cls.hidden.dynprompt = graph
                with self.assertRaisesRegex(nodes_shared.BytePlusException, "BytePlusSeedanceDraftToFinal #9"):
                    await node_cls.execute(self.client, model=self.model(), seed=1, non_blocking=True)
        self.assertEqual(self.submitted, [])

    def test_draft_id_output_ignores_missing_or_invalid_responses(self):
        for response in (None, "", "not JSON", "null", '{"error":"All tasks failed"}', '[null, {}, {"id":null}]'):
            with self.subTest(response=response):
                self.assertEqual(nodes_seedance2.task_ids_from_response(response), "")
        for invalid in ("a\nb", "a,b", "../a", 3, True, {"id": "a"}, ["a"]):
            for data in ({"task_ids": ["first", invalid, "last"]}, [{"id": "first"}, {"id": invalid}, {"id": "last"}]):
                with self.subTest(data=data):
                    self.assertEqual(nodes_seedance2.task_ids_from_response(json.dumps(data)), "first\nlast")
        for value in (3, True, "a", {"a": 1}):
            self.assertEqual(nodes_seedance2.task_ids_from_response(json.dumps({"task_ids": value})), "")

    async def test_blocking_run_outputs_successful_task_ids(self):
        tasks = {}

        def get(**kwargs):
            return tasks[kwargs["task_id"]]

        original_create = self.client.ark.content_generation.tasks.create

        def create(**kwargs):
            created = original_create(**kwargs)
            tasks[created.id] = SimpleNamespace(id=created.id, status="succeeded")
            return created

        self.client.ark.content_generation.tasks = SimpleNamespace(
            create=create, get=get, list=lambda **_k: SimpleNamespace(items=[])
        )

        async def fake_success(_self, successful, *_args, **_kwargs):
            return nodes_video.comfy_io.NodeOutput("video", "frame", json.dumps([{"id": t.id} for t in successful]))

        with mock.patch.object(nodes_video.BytePlusVideoBase, "_handle_batch_success_async", fake_success):
            result = await self.run_node(
                self.T2V,
                model=self.model("Seedance 2.5 Draft", resolution="480p"),
                seed=1,
                generation_count=2,
                non_blocking=False,
            )
        self.assertEqual(result.args[0], "video")
        self.assertEqual(result.args[1], "cgt-1\ncgt-2")
        self.assertEqual(result.args[2], "frame")


@requires_comfyui
class AssetProjectTests(_ExecutorHarness):
    def setUp(self):
        super().setUp()
        self.client.asset_credentials = {"access_key": "AK", "secret_key": "SK"}
        self.lookup = mock.Mock(return_value={"Status": "Active", "AssetType": "Image"})
        library = mock.patch.object(nodes_assets, "AssetLibrary", return_value=SimpleNamespace(call=self.lookup))
        library.start()
        self.addCleanup(library.stop)

    def consumers(self, include_last):
        model = {"model": "Seedance 2.5", "prompt": "walk", "resolution": "720p", "duration": 4, "generate_audio": True}
        frames = {"first_frame_asset_id": "asset-first"}
        assets = {"asset_1": "asset-first"}
        if include_last:
            frames["last_frame_asset_id"] = assets["asset_2"] = "asset://asset-last"
        yield nodes_seedance2.BytePlusSeedance2FirstLastFrame, {"model": model, **frames}
        yield nodes_seedance2.BytePlusSeedance2Reference, {"model": {**model, "reference_assets": assets}}

    async def test_project_scopes_every_lookup_without_changing_paid_request(self):
        for node, inputs in self.consumers(include_last=True):
            baseline = None
            for kwargs, expected in (
                ({}, "default"),
                ({"project_name": None}, "default"),
                ({"project_name": ""}, "default"),
                ({"project_name": " \t "}, "default"),
                ({"project_name": " team-a "}, "team-a"),
                ({"project_name": "team-b"}, "team-b"),
            ):
                with self.subTest(node=node.NODE_ID, project=kwargs):
                    nodes_video.NON_BLOCKING_TASK_CACHE.clear()
                    self.lookup.reset_mock()
                    before = len(self.submitted)
                    await self.run_node(node, **inputs, **kwargs)
                    self.assertCountEqual(
                        self.lookup.call_args_list,
                        [
                            mock.call("GetAsset", {"Id": key, "ProjectName": expected})
                            for key in ("asset-first", "asset-last")
                        ],
                    )
                    self.assertEqual(len(self.submitted), before + 1)
                    if baseline is None:
                        baseline = self.submitted[-1]
                        self.assertNotIn("project_name", baseline)
                        self.assertNotIn("ProjectName", baseline)
                    self.assertEqual(self.submitted[-1], baseline)

    async def test_denied_project_never_retries_in_default_or_submits(self):
        self.lookup.side_effect = nodes_assets.AssetApiError("AccessDenied", status=403)
        for node, inputs in self.consumers(include_last=False):
            with self.subTest(node=node.NODE_ID):
                self.lookup.reset_mock()
                with self.assertRaisesRegex(nodes_assets.AssetApiError, "AccessDenied"):
                    await self.run_node(node, **inputs, project_name=" team-a ")
                self.lookup.assert_called_once_with("GetAsset", {"Id": "asset-first", "ProjectName": "team-a"})
                self.assertEqual(self.submitted, [])


@requires_comfyui
class FirstLastFrameTests(_ExecutorHarness):
    def setUp(self):
        super().setUp()
        self.FLF = nodes_seedance2.BytePlusSeedance2FirstLastFrame

    def model(self, label="Seedance 2.0", **overrides):
        values = {"model": label, "prompt": "walk", "resolution": "1080p", "duration": 5, "generate_audio": True}
        if "2.5" in label and label != "Seedance 2.5 Flash":
            values["output_format"] = "mp4"
        else:
            values["ratio"] = "16:9"
        values.update(overrides)
        return values

    def frames(self):
        return [item for item in self.submitted[0]["content"] if item["type"] == "image_url"]

    async def test_unbatched_frames_match_the_single_image_batch(self):
        # The frame validator accepts both HWC and BHWC. Neither must turn a
        # single image into its first scanline during resize or JPEG encoding.
        for model in ("Seedance 2.0", "Seedance 2.5", "Seedance 2.6 Flash"):
            with self.subTest(model=model):
                picture = image(640, 480)
                encoded = []
                for frame in (picture, picture[0]):
                    nodes_video.NON_BLOCKING_TASK_CACHE.clear()
                    self.submitted.clear()
                    await self.run_node(self.FLF, model=self.model(model, resolution="480p"), seed=1, first_frame=frame)
                    encoded.append(self.frames()[0]["image_url"]["url"])
                self.assertEqual(data_uri_size(encoded[1]), data_uri_size(encoded[0]))
                self.assertEqual(encoded[1], encoded[0])

    async def test_seedance20_local_frames_are_presized_and_adaptive(self):
        await self.run_node(
            self.FLF, model=self.model(), seed=1, first_frame=image(1000, 800), last_frame=image(640, 640)
        )
        request = self.submitted[0]
        self.assertEqual(request["ratio"], "adaptive")
        frames = self.frames()
        self.assertEqual([f["role"] for f in frames], ["first_frame", "last_frame"])
        self.assertEqual(data_uri_size(frames[0]["image_url"]["url"]), (1920, 1080))
        self.assertEqual(data_uri_size(frames[1]["image_url"]["url"]), (1920, 1080))
        self.assertEqual(request["content"][0], {"type": "text", "text": "walk"})

    async def test_local_frame_resizing_cannot_hide_a_bad_ratio(self):
        frame = image(480, 320)
        for label in ("Seedance 2.0", "Seedance 2.0 Fast", "Seedance 2.0 Mini"):
            for ratio in ("5:4", ["16:9"]):
                with (
                    self.subTest(label=label, ratio=ratio),
                    self.assertRaisesRegex(nodes_shared.BytePlusException, "ratio"),
                ):
                    model = self.model(label, ratio=ratio, resolution="480p")
                    await self.run_node(self.FLF, model=model, seed=1, first_frame=frame)
        self.assertEqual(self.submitted, [])

    async def test_adaptive_ratio_snaps_to_frame_aspect(self):
        self.assertEqual(nodes_seedance2.seedance2_target_dims("720p", "adaptive", image(600, 1000)), (720, 1280))
        self.assertEqual(nodes_seedance2.seedance2_target_dims("4k", "21:9", image(600, 600)), (5040, 2160))
        self.assertEqual(nodes_seedance2.seedance2_target_dims("480p", "4:3", image(600, 600)), (640, 480))

    async def test_seedance25_keeps_frame_and_forces_adaptive(self):
        await self.run_node(self.FLF, model=self.model("Seedance 2.5"), seed=1, first_frame=image(1000, 800))
        request = self.submitted[0]
        self.assertEqual(request["ratio"], "adaptive")
        self.assertEqual(data_uri_size(self.frames()[0]["image_url"]["url"]), (1000, 800))
        self.submitted.clear()
        nodes_video.NON_BLOCKING_TASK_CACHE.clear()
        await self.run_node(
            self.FLF, model=self.model("Seedance 2.5", resolution="4k"), seed=1, first_frame=image(1000, 800)
        )
        self.assertEqual(self.submitted[0]["model"], "dreamina-seedance-2-5-260628")
        self.assertEqual(self.submitted[0]["ratio"], "adaptive")
        self.assertEqual(self.submitted[0]["resolution"], "4k")

    async def test_omni_first_last_frames_use_adaptive_ratio(self):
        models = {"Seedance 2.5 Flash": "dreamina-seedance-2-5-flash-261115", **SEEDANCE26_IDS}
        for label, model_id in models.items():
            with self.subTest(model=label):
                await self.run_node(
                    self.FLF,
                    model=self.model(label, resolution="720p", duration=30),
                    seed=1,
                    first_frame_asset_id="https://cdn.example/first.jpg",
                    last_frame_asset_id="https://cdn.example/last.jpg",
                )
                request = self.submitted[-1]
                self.assertEqual(request["model"], model_id)
                self.assertEqual(
                    (request["resolution"], request["ratio"], request["duration"]), ("720p", "adaptive", 30)
                )
                self.assertEqual([item["role"] for item in request["content"][1:]], ["first_frame", "last_frame"])
                self.assertNotIn("output_format", request)

    async def test_flash_first_last_frames_forward_output_formats(self):
        for output_format in ("mp4", "mov"):
            with self.subTest(output_format=output_format):
                await self.run_node(
                    self.FLF,
                    model=self.model("Seedance 2.5 Flash", resolution="720p", output_format=output_format),
                    seed=1,
                    first_frame_asset_id="https://cdn.example/first.jpg",
                )
                request = self.submitted[-1]
                self.assertEqual(
                    (request["output_format"], request["ratio"], request["duration"]), (output_format, "adaptive", 5)
                )

    async def test_asset_ids_and_links(self):
        await self.run_node(
            self.FLF,
            model=self.model(ratio="9:16"),
            seed=1,
            first_frame_asset_id=" asset-20260101-abc ",
            last_frame_asset_id="https://cdn.example/end.png",
        )
        request = self.submitted[0]
        self.assertEqual(request["ratio"], "9:16")  # core: asset frames keep the chosen ratio
        self.assertEqual(
            self.frames(),
            [
                {"type": "image_url", "image_url": {"url": "asset://asset-20260101-abc"}, "role": "first_frame"},
                {"type": "image_url", "image_url": {"url": "https://cdn.example/end.png"}, "role": "last_frame"},
            ],
        )

    async def test_asset_type_is_checked_with_credentials(self):
        self.client.asset_credentials = {"access_key": "AK", "secret_key": "SK"}

        class FakeLibrary:
            def __init__(self, client):
                pass

            def call(self, action, body):
                return {"Id": body["Id"], "Status": "Active", "AssetType": "Video"}

        with mock.patch.object(nodes_assets, "AssetLibrary", FakeLibrary):
            with self.assertRaises(Exception) as ctx:
                await self.run_node(self.FLF, model=self.model(), seed=1, first_frame_asset_id="asset-video")
        self.assertIn("needs image", str(ctx.exception))
        with self.assertRaises(Exception) as ctx:
            await self.run_node(self.FLF, model=self.model(), seed=1, first_frame_asset_id="https://cdn.example/a.mp4")
        self.assertIn("needs image", str(ctx.exception))

    async def test_frame_input_rules(self):
        cases = [
            ({"first_frame": image(640, 640), "first_frame_asset_id": "asset-1"}, "not both"),
            ({}, "is required"),
            (
                {"first_frame": image(640, 640), "last_frame": image(640, 640), "last_frame_asset_id": "asset-2"},
                "not both",
            ),
            ({"first_frame": image(200, 640)}, "ratio"),
            ({"first_frame": image(640, 200)}, "ratio"),
            ({"first_frame": image(280, 280)}, "between"),
        ]
        for inputs, message in cases:
            with self.subTest(inputs=list(inputs)):
                with self.assertRaises(Exception) as ctx:
                    await self.run_node(self.FLF, model=self.model(), seed=1, **inputs)
                self.assertIn(message, str(ctx.exception))
        self.assertEqual(self.submitted, [])

    async def test_large_frames_are_downscaled_for_seedance25(self):
        prepared = nodes_seedance2.prepare_seedance_image(image(7000, 3500))
        self.assertEqual(nodes_seedance2._image_size(prepared), (6000, 3000))


@requires_comfyui
class ReferenceTests(_ExecutorHarness):
    def setUp(self):
        super().setUp()
        self.REF = nodes_seedance2.BytePlusSeedance2Reference
        self.uploads = []
        self.asset_types = {}
        self.get_asset_calls = []
        test = self

        async def fake_upload(_cls, video, **keys):
            test.uploads.append((video, keys))
            return f"https://storage.example/ref-{len(test.uploads)}.mp4"

        class FakeLibrary:
            def __init__(self, client):
                nodes_assets.resolve_asset_credentials(client)

            def call(self, action, body):
                test.get_asset_calls.append((action, body))
                kind, status = test.asset_types[body["Id"]]
                return {"Id": body["Id"], "Status": status, "AssetType": kind}

        self._patches = [
            mock.patch.object(nodes_video, "upload_video_to_comfy_storage", fake_upload),
            mock.patch.object(nodes_assets, "AssetLibrary", FakeLibrary),
        ]
        for patcher in self._patches:
            patcher.start()

    def tearDown(self):
        for patcher in self._patches:
            patcher.stop()
        super().tearDown()

    def model(self, label="Seedance 2.5", **overrides):
        values = {
            "model": label,
            "prompt": "asset1 dances with the girl from Image 1",
            "resolution": "720p",
            "ratio": "16:9",
            "duration": 5,
            "generate_audio": True,
            "auto_downscale": True,
            "auto_upscale": False,
            "reference_images": {},
            "reference_videos": {},
            "reference_audios": {},
            "reference_assets": {},
        }
        if "2.5" in label:
            values["task_type"] = "auto"
            if label != "Seedance 2.5 Flash":
                values["output_format"] = "mp4"
        values.update(overrides)
        return values

    async def test_expiring_upload_urls_do_not_replace_a_pending_reference_task(self):
        def clip(data):
            video = nodes_video.VideoFromFile(io.BytesIO(data))
            video.get_dimensions = lambda: (1280, 720)
            video.get_duration = lambda: 4
            video.get_frame_rate = lambda: Fraction(24)
            return video

        async def queue(*contents):
            videos = {f"video_{i + 1}": clip(data) for i, data in enumerate(contents)}
            model = self.model(task_type="reference", reference_videos=videos)
            result = await self.run_node(self.REF, model=model, seed=1)
            return json.loads(result.args[3])["task_ids"][0]

        for index, pair in enumerate(((b"a", b"b"), (b"b", b"a"), (b"b", b"c")), 1):
            tid = await queue(*pair)
            self.assertEqual(len(self.submitted), index)
            self.task_lookups[tid] = SimpleNamespace(id=tid, status="queued")
            nodes_video.COMFY_VIDEO_UPLOAD_CACHE.clear()
            self.assertEqual(await queue(*pair), tid)
            self.assertEqual(len(self.submitted), index)
            self.assertEqual(len(self.uploads), 2 * index)
            wire = self.submitted[-1]["content"]
            self.assertEqual(
                [x["video_url"]["url"] for x in wire if x["type"] == "video_url"],
                [f"https://storage.example/ref-{n}.mp4" for n in (2 * index - 1, 2 * index)],
            )

        # A failed upload for a different request cannot invalidate the paid handle.
        with mock.patch.object(nodes_video, "upload_video_to_comfy_storage", side_effect=OSError()):
            with self.assertRaises(nodes_shared.BytePlusException):
                await queue(b"changed", b"clip")
        self.assertEqual(await queue(*pair), tid)
        with mock.patch.object(nodes_video.BytePlusVideoBase, "_build_comfy_video_upload_cache_key", return_value=None):
            with self.assertRaisesRegex(nodes_shared.BytePlusException, tid):
                await queue(*pair)
        self.assertEqual(await queue(*pair), tid)
        self.assertEqual(len(self.submitted), 3)

    async def test_requeue_preserves_user_supplied_video_urls_as_request_inputs(self):
        for idx, url in enumerate(("https://cdn.example/one.mp4", "https://cdn.example/two.mp4"), 1):
            model = self.model(task_type="reference", reference_assets={"asset_1": url})
            result = await self.run_node(self.REF, model=model, seed=1)
            (tid,) = json.loads(result.args[3])["task_ids"]
            self.task_lookups[tid] = SimpleNamespace(id=tid, status="queued")
            again = await self.run_node(self.REF, model=model, seed=2)
            self.assertEqual(json.loads(again.args[3])["task_ids"], [tid])
            self.assertEqual(len(self.submitted), idx)
            self.assertEqual(self.submitted[-1]["content"][-1]["video_url"]["url"], url)
        self.assertFalse(self.uploads)

    async def test_seedance25_reference_supports_4k(self):
        await self.run_node(
            self.REF,
            model=self.model(resolution="4k", task_type="reference", reference_images={"image_1": image(640, 640)}),
            seed=1,
        )
        request = self.submitted[0]
        self.assertEqual(request["model"], "dreamina-seedance-2-5-260628")
        self.assertEqual(request["resolution"], "4k")
        self.assertEqual(request["omni_reference_task_type"], "reference")
        self.assertEqual(request["content"][1]["role"], "reference_image")

    async def test_flash_matches_the_supplied_multimodal_request(self):
        root = "https://ark-doc.tos-ap-southeast-1.bytepluses.com"
        urls = [
            f"{root}/doc_image/r2v_tea_pic1.jpg",
            f"{root}/doc_image/r2v_tea_pic2.jpg",
            f"{root}/doc_video/r2v_tea_video1.mp4",
            f"{root}/doc_audio/r2v_tea_audio1.mp3",
        ]
        await self.run_node(
            self.REF,
            model=self.model(
                "Seedance 2.5 Flash",
                prompt="Use Video 1 for framing and Audio 1 for music, with Image 1 and Image 2 as references.",
                task_type="reference",
                output_format="mov",
                duration=11,
                reference_assets={f"asset_{index + 1}": url for index, url in enumerate(urls)},
            ),
            seed=1,
            watermark=False,
        )
        request = self.submitted[0]
        self.assertEqual(request["model"], "dreamina-seedance-2-5-flash-261115")
        self.assertEqual((request["ratio"], request["duration"], request["watermark"]), ("16:9", 11, False))
        self.assertTrue(request["generate_audio"])
        self.assertEqual(
            request["content"][1:],
            [
                {"type": "image_url", "image_url": {"url": urls[0]}, "role": "reference_image"},
                {"type": "image_url", "image_url": {"url": urls[1]}, "role": "reference_image"},
                {"type": "video_url", "video_url": {"url": urls[2]}, "role": "reference_video"},
                {"type": "audio_url", "audio_url": {"url": urls[3]}, "role": "reference_audio"},
            ],
        )
        self.assertEqual(request["output_format"], "mov")
        self.assertEqual(request["omni_reference_task_type"], "reference")
        self.assertNotIn("draft", request)

    async def test_automatic_omni_reference_requests_use_adaptive_parameters(self):
        for label in ("Seedance 2.5", "Seedance 2.5 Flash", "Seedance 2.5 Draft", *SEEDANCE26_IDS):
            for task_type in ("auto", None, "omitted"):
                for reference in ("picture.png", "clip.mp4", "sound.mp3"):
                    with self.subTest(model=label, task_type=task_type, reference=reference):
                        nodes_video.NON_BLOCKING_TASK_CACHE.clear()
                        model = self.model(
                            label,
                            resolution="720p" if label in SEEDANCE26_IDS else "480p",
                            task_type=task_type,
                            duration=11,
                            reference_assets={"asset_1": f"https://cdn.example/{reference}"},
                        )
                        if task_type == "omitted":
                            model.pop("task_type")
                        await self.run_node(self.REF, model=model, seed=1)
                        request = self.submitted[-1]
                        self.assertEqual((request["ratio"], request["duration"]), ("adaptive", -1))
                        self.assertNotIn("omni_reference_task_type", request)

    async def test_automatic_reference_rerun_collects_existing_task_when_ignored_widgets_change(self):
        model = self.model(
            "Seedance 2.5 Flash",
            reference_assets={"asset_1": "https://cdn.example/clip.mp4"},
        )
        first = await self.run_node(self.REF, model=model, seed=1)
        task_id = json.loads(first.args[3])["task_ids"][0]
        self.task_lookups[task_id] = SimpleNamespace(id=task_id, status="queued")
        model.update(ratio="9:16", duration=30)
        second = await self.run_node(self.REF, model=model, seed=1)
        self.assertEqual(len(self.submitted), 1)
        self.assertEqual(json.loads(second.args[3])["task_ids"], [task_id])

    async def test_flash_accepts_reference_count_boundaries(self):
        for kind, extension, maximum in (("image", "png", 10), ("video", "mp4", 5), ("audio", "mp3", 5)):
            for count in (1, maximum):
                with self.subTest(kind=kind, count=count):
                    await self.run_node(
                        self.REF,
                        model=self.model(
                            "Seedance 2.5 Flash",
                            task_type="reference",
                            reference_assets={
                                f"asset_{index + 1}": f"https://cdn.example/{kind}-{index}.{extension}"
                                for index in range(count)
                            },
                        ),
                        seed=1,
                    )
                    self.assertEqual(len(self.submitted[-1]["content"]) - 1, count)

    async def test_flash_rejects_reference_counts_above_released_limits_before_submission(self):
        for kind, extension, count in (("image", "png", 11), ("video", "mp4", 6), ("audio", "mp3", 6)):
            with self.subTest(kind=kind):
                with self.assertRaises(nodes_shared.BytePlusException):
                    await self.run_node(
                        self.REF,
                        model=self.model(
                            "Seedance 2.5 Flash",
                            reference_assets={
                                f"asset_{index + 1}": f"https://cdn.example/{kind}-{index}.{extension}"
                                for index in range(count)
                            },
                        ),
                        seed=1,
                    )
        self.assertEqual(self.submitted, [])

    async def test_flash_counts_connected_and_asset_images_together(self):
        model = self.model(
            "Seedance 2.5 Flash",
            task_type="reference",
            reference_images={"image_1": image(640, 640)},
            reference_assets={f"asset_{index + 1}": f"https://cdn.example/picture-{index}.png" for index in range(9)},
        )
        await self.run_node(self.REF, model=model, seed=1)
        self.assertEqual(len(self.submitted[-1]["content"]) - 1, 10)
        model["reference_assets"]["asset_10"] = "https://cdn.example/picture-9.png"
        with self.assertRaises(nodes_shared.BytePlusException):
            await self.run_node(self.REF, model=model, seed=1)
        self.assertEqual(len(self.submitted), 1)

    async def test_flash_supports_edit_and_extend_requests(self):
        for task_type, duration, ratio in (("edit", -1, "adaptive"), ("extend", 11, "adaptive")):
            with self.subTest(task_type=task_type):
                await self.run_node(
                    self.REF,
                    model=self.model(
                        "Seedance 2.5 Flash",
                        task_type=task_type,
                        duration=11,
                        reference_assets={"asset_1": "https://cdn.example/clip.mp4"},
                    ),
                    seed=1,
                )
                request = self.submitted[-1]
                self.assertEqual(request["model"], "dreamina-seedance-2-5-flash-261115")
                self.assertEqual(request["omni_reference_task_type"], task_type)
                self.assertEqual((request["duration"], request["ratio"]), (duration, ratio))
                self.assertNotIn("output_format", request)

    async def test_reference_values_are_one_per_slot(self):
        # The Asset Library's asset_uris output is newline-joined: one slot cannot take a list.
        for value in ("asset://a\nasset://b", "https://cdn.example/a.png https://cdn.example/b.png", "asset-1 asset-2"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(Exception, "Connect each reference to its own asset_N slot"):
                    core_style.split_reference_value(value)
        self.assertEqual(core_style.split_reference_value("  asset://asset-1  "), ("asset", "asset-1"))

    async def test_asset_lookups_share_one_client(self):
        self.client.asset_credentials = {"access_key": "AK", "secret_key": "SK"}
        self.asset_types = {f"asset-{n}": ("Image", "Active") for n in range(6)}
        created = []
        original = nodes_assets.AssetLibrary

        class CountingLibrary(original):
            def __init__(self, client):
                created.append(client)
                super().__init__(client)

        with mock.patch.object(nodes_assets, "AssetLibrary", CountingLibrary):
            resolved = await core_style.resolve_reference_values(
                self.client, [f"asset-{n}" for n in range(6)] + ["https://cdn.example/x.mp3"]
            )
        self.assertEqual(len(created), 1)
        self.assertEqual(
            [item["uri"] for item in resolved], [f"asset://asset-{n}" for n in range(6)] + ["https://cdn.example/x.mp3"]
        )
        self.assertEqual([item["kind"] for item in resolved], ["image"] * 6 + ["audio"])

    def _probe_session(self, responses):
        """A fake aiohttp session answering (method, url) from `responses`; records the calls."""
        calls = []

        class Response:
            def __init__(self, status, headers):
                self.status, self.headers = status, headers

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class Session:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def request(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                status, headers = responses[(method, url)]
                return Response(status, headers)

        return Session, calls

    async def test_reference_links_must_report_a_supported_video_container(self):
        for suffix, mime in ((".webm", "Video/WebM"), (".avi", "video/x-msvideo"), ("", "video/x-matroska")):
            url = f"https://bucket.example/clip{suffix}?signature=private"
            session, _ = self._probe_session({("HEAD", url): (200, {"Content-Type": mime})})
            with (
                self.subTest(mime=mime),
                mock.patch.object(core_style.aiohttp, "ClientSession", session),
                mock.patch.object(core_style, "_host_is_public", mock.AsyncMock(return_value=True)),
            ):
                with self.assertRaisesRegex(nodes_shared.BytePlusException, "(?i)mp4.*mov") as error:
                    await self.run_node(self.REF, model=self.model(reference_assets={"asset_1": url}), seed=1)
                self.assertNotIn("private", str(error.exception))
        self.assertEqual(self.submitted, [])

    async def test_signed_video_links_keep_the_original_url_for_supported_types(self):
        for suffix, mime in ((".webm", "Video/MP4; codecs=avc1"), ("", "video/quicktime"), (".bin", "video/x-m4v")):
            url = f"https://bucket.example/clip{suffix}?signature=private"
            session, _ = self._probe_session({("HEAD", url): (200, {"Content-Type": mime})})
            with (
                self.subTest(mime=mime),
                mock.patch.object(core_style.aiohttp, "ClientSession", session),
                mock.patch.object(core_style, "_host_is_public", mock.AsyncMock(return_value=True)),
            ):
                await self.run_node(self.REF, model=self.model(reference_assets={"asset_1": url}), seed=1)
                self.assertEqual(self.submitted[-1]["content"][1]["video_url"]["url"], url)

    async def test_link_kind_falls_back_to_ranged_get(self):
        url = "https://bucket.example/obj?X-Signature=abc"
        session, calls = self._probe_session(
            {
                ("HEAD", url): (403, {"Content-Type": "application/xml"}),  # presigned GET-only URL
                ("GET", url): (206, {"Content-Type": "video/mp4"}),
            }
        )
        with (
            mock.patch.object(core_style.aiohttp, "ClientSession", session),
            mock.patch.object(core_style, "_host_is_public", mock.AsyncMock(return_value=True)),
        ):
            kind = await core_style._probe_url_kind(url)
        self.assertEqual(kind, "video")
        self.assertEqual([method for method, _url, _kw in calls], ["HEAD", "GET"])
        self.assertEqual(calls[1][2]["headers"], {"Range": "bytes=0-0"})
        self.assertTrue(all(kw["allow_redirects"] is False for _m, _u, kw in calls))

    async def test_link_probe_follows_only_public_https_redirects(self):
        start, final = "https://short.example/a", "https://cdn.example/a.bin"
        session, calls = self._probe_session(
            {
                ("HEAD", start): (302, {"Location": final}),
                ("HEAD", final): (200, {"Content-Type": "audio/mpeg"}),
            }
        )
        with (
            mock.patch.object(core_style.aiohttp, "ClientSession", session),
            mock.patch.object(core_style, "_host_is_public", mock.AsyncMock(return_value=True)),
        ):
            self.assertEqual(await core_style._probe_url_kind(start), "audio")
        self.assertEqual([url for _m, url, _kw in calls], [start, final])

        # A redirect to a plain-http or internal address is never requested.
        for location in ("http://cdn.example/a.bin", "https://internal.example/a.bin"):
            session, calls = self._probe_session(
                {
                    ("HEAD", start): (302, {"Location": location}),
                    ("GET", start): (302, {"Location": location}),
                }
            )
            public = mock.AsyncMock(side_effect=lambda host: host != "internal.example")
            with (
                mock.patch.object(core_style.aiohttp, "ClientSession", session),
                mock.patch.object(core_style, "_host_is_public", public),
            ):
                self.assertIsNone(await core_style._probe_url_kind(start))
            self.assertEqual({url for _m, url, _kw in calls}, {start})

    async def test_link_probe_skips_non_public_hosts(self):
        session, calls = self._probe_session({})
        with mock.patch.object(core_style.aiohttp, "ClientSession", session):
            for host, addresses in (
                ("localhost", "127.0.0.1"),
                ("meta.example", "169.254.169.254"),
                ("lan.example", "10.0.0.5"),
                ("v6.example", "::1"),
            ):
                family = socket.AF_INET6 if ":" in addresses else socket.AF_INET
                infos = [(family, 1, 6, "", (addresses, 443))]
                with mock.patch.object(asyncio.get_running_loop(), "getaddrinfo", mock.AsyncMock(return_value=infos)):
                    self.assertFalse(await core_style._host_is_public(host))
                    self.assertIsNone(await core_style._probe_url_kind(f"https://{host}/x"))
            infos = [(socket.AF_INET, 1, 6, "", ("93.184.216.34", 443))]
            with mock.patch.object(asyncio.get_running_loop(), "getaddrinfo", mock.AsyncMock(return_value=infos)):
                self.assertTrue(await core_style._host_is_public("example.com"))
        self.assertEqual(calls, [])

    async def test_video_size_check_never_encodes(self):
        import tempfile

        class Video:
            def __init__(self, source, trim=(0, 0)):
                self.source, self.trim = source, trim

            def get_active_trim_window(self):
                return self.trim

            def get_stream_source(self):
                return self.source

            def save_to(self, *args, **kwargs):
                raise AssertionError("the size check must not re-encode the video")

        with tempfile.NamedTemporaryFile(suffix=".mp4") as tmp:
            tmp.write(b"x" * 1234)
            tmp.flush()
            size = nodes_shared.video_source_size_bytes
            self.assertEqual(size(Video(tmp.name)), 1234)
            self.assertEqual(size(Video(io.BytesIO(b"y" * 10))), 10)
            self.assertIsNone(size(Video(tmp.name, trim=(1.0, 2.0))))  # upload is a re-encode

    def test_draft_tooltips_name_the_draft_to_final_node(self):
        title = nodes_seedance2.BytePlusSeedanceDraftToFinal.define_schema().display_name
        self.assertEqual(title, "BytePlus Seedance 2.5 Draft to Final Video")
        self.assertIn(title, nodes_seedance2.SEEDANCE_MODEL_TOOLTIP)
        self.assertIn(title, nodes_seedance2.DRAFT_TASK_ID_OUTPUT_TOOLTIP)

    async def test_reference_totals_follow_byteplus(self):
        """Count all media types together and reject any individual cap overrun."""

        def links(images, videos, audios):
            values = (
                [f"https://cdn.example/i{n}.png" for n in range(images)]
                + [f"https://cdn.example/v{n}.mp4" for n in range(videos)]
                + [f"https://cdn.example/a{n}.mp3" for n in range(audios)]
            )
            return {f"asset_{slot}": value for slot, value in enumerate(values, 1)}

        for label, caps in (
            ("Seedance 2.5", (30, 10, 10)),
            ("Seedance 2.5 Flash", (10, 5, 5)),
            ("Seedance 2.6", (30, 10, 10)),
            ("Seedance 2.6 Flash", (10, 5, 5)),
            ("Seedance 2.0", (9, 3, 3)),
        ):
            with self.subTest(label=label):
                nodes_video.NON_BLOCKING_TASK_CACHE.clear()
                await self.run_node(self.REF, model=self.model(label, reference_assets=links(*caps)), seed=1)
                content = self.submitted[-1]["content"]
                kinds = [item["type"] for item in content if item["type"] != "text"]
                self.assertEqual((kinds.count("image_url"), kinds.count("video_url"), kinds.count("audio_url")), caps)
                self.assertEqual(len(kinds), sum(caps))
                for index in range(3):
                    over = list(caps)
                    over[index] += 1
                    with self.assertRaisesRegex(Exception, "Too many reference"):
                        await self.run_node(self.REF, model=self.model(label, reference_assets=links(*over)), seed=1)

    async def test_content_order_labels_and_asset_resolution(self):
        self.client.asset_credentials = {"access_key": "AK", "secret_key": "SK"}
        self.asset_types = {
            "asset-img": ("Image", "Active"),
            "asset-vid": ("Video", "Active"),
            "asset-aud": ("Audio", "Active"),
        }
        model = self.model(
            prompt="asset1 and ASSET 3 talk over asset2; keep asset 4 and asset9",
            reference_images={"image_2": image(640, 640, 0.2), "image_1": image(640, 640, 0.8)},
            reference_audios={"audio_1": sine_audio(3)},
            reference_assets={
                "asset_2": "asset://asset-aud",
                "asset_1": "asset-img",
                "asset_3": "asset-vid",
                "asset_4": "https://cdn.example/pose.PNG",
            },
        )
        await self.run_node(self.REF, model=model, seed=7)
        request = self.submitted[0]
        kinds = [(item["type"], item.get("role")) for item in request["content"]]
        self.assertEqual(
            kinds,
            [
                ("text", None),
                ("image_url", "reference_image"),
                ("image_url", "reference_image"),
                ("audio_url", "reference_audio"),
                ("image_url", "reference_image"),
                ("image_url", "reference_image"),
                ("video_url", "reference_video"),
                ("audio_url", "reference_audio"),
            ],
        )
        urls = [item[item["type"]]["url"] for item in request["content"][4:]]
        self.assertEqual(
            urls, ["asset://asset-img", "https://cdn.example/pose.PNG", "asset://asset-vid", "asset://asset-aud"]
        )
        self.assertEqual(
            request["content"][0]["text"],
            "Image 3 and Video 1 talk over Audio 2; keep Image 4 and asset9",
        )
        self.assertTrue(request["content"][3]["audio_url"]["url"].startswith("data:audio/wav;base64,"))
        # Slot order decides the image order: image_1 (bright) first.
        first = request["content"][1]["image_url"]["url"]
        self.assertTrue(first.startswith("data:image/jpeg;base64,"))
        # The lookups run in parallel, so only the set of ids is fixed (the content order is asserted above).
        self.assertCountEqual([c[1]["Id"] for c in self.get_asset_calls], ["asset-img", "asset-aud", "asset-vid"])
        self.assertEqual(request["seed"], 7)

    async def test_asset_ids_need_credentials_links_do_not(self):
        with self.assertRaises(Exception) as ctx:
            await self.run_node(self.REF, model=self.model(reference_assets={"asset_1": "asset-img"}), seed=1)
        self.assertIn("Settings > BytePlus", str(ctx.exception))
        await self.run_node(
            self.REF, model=self.model(reference_assets={"asset_1": "https://cdn.example/clip.mp4"}), seed=1
        )
        self.assertEqual(
            self.submitted[0]["content"][1],
            {"type": "video_url", "video_url": {"url": "https://cdn.example/clip.mp4"}, "role": "reference_video"},
        )
        self.assertEqual(self.get_asset_calls, [])

    async def test_inactive_asset_is_rejected(self):
        self.client.asset_credentials = {"access_key": "AK", "secret_key": "SK"}
        self.asset_types = {"asset-img": ("Image", "Processing")}
        with self.assertRaises(Exception) as ctx:
            await self.run_node(self.REF, model=self.model(reference_assets={"asset_1": "asset-img"}), seed=1)
        self.assertIn("not Active", str(ctx.exception))

    async def test_reference_requirements_and_counts(self):
        with self.assertRaises(Exception) as ctx:
            await self.run_node(self.REF, model=self.model(), seed=1)
        self.assertIn("At least one reference", str(ctx.exception))
        # 2.5 family: audio alone is enough; 2.0: it is not.
        await self.run_node(self.REF, model=self.model(reference_audios={"audio_1": sine_audio(3)}), seed=1)
        with self.assertRaises(Exception) as ctx:
            await self.run_node(
                self.REF, model=self.model("Seedance 2.0", reference_audios={"audio_1": sine_audio(3)}), seed=1
            )
        self.assertIn("At least one reference", str(ctx.exception))
        images = {f"image_{i}": image(320, 320) for i in range(1, 10)}
        with self.assertRaises(Exception) as ctx:
            await self.run_node(
                self.REF,
                model=self.model(
                    "Seedance 2.0 Fast",
                    reference_images=images,
                    reference_assets={"asset_1": "https://cdn.example/extra.jpg"},
                ),
                seed=1,
            )
        self.assertIn("Too many reference images: 10", str(ctx.exception))
        audios = {f"audio_{i}": sine_audio(2) for i in range(1, 4)}
        with self.assertRaises(Exception) as ctx:
            await self.run_node(
                self.REF,
                model=self.model(
                    "Seedance 2.0",
                    reference_images={"image_1": image(320, 320)},
                    reference_audios=audios,
                    reference_assets={"asset_1": "https://cdn.example/a.mp3"},
                ),
                seed=1,
            )
        self.assertIn("Too many reference audios: 4", str(ctx.exception))

    async def test_task_types(self):
        with self.assertRaises(Exception) as ctx:
            await self.run_node(
                self.REF, model=self.model(task_type="edit", reference_images={"image_1": image(320, 320)}), seed=1
            )
        self.assertIn("'edit' task needs at least one reference video", str(ctx.exception))
        await self.run_node(
            self.REF,
            model=self.model(task_type="edit", reference_assets={"asset_1": "https://cdn.example/src.mov"}),
            seed=1,
        )
        request = self.submitted[-1]
        self.assertEqual(
            (request["ratio"], request["duration"], request["omni_reference_task_type"]), ("adaptive", -1, "edit")
        )
        nodes_video.NON_BLOCKING_TASK_CACHE.clear()
        await self.run_node(
            self.REF,
            model=self.model(task_type="extend", duration=8, reference_videos={"video_1": FakeVideo()}),
            seed=1,
        )
        request = self.submitted[-1]
        self.assertEqual(
            (request["ratio"], request["duration"], request["omni_reference_task_type"]), ("adaptive", 8, "extend")
        )
        nodes_video.NON_BLOCKING_TASK_CACHE.clear()
        await self.run_node(
            self.REF,
            model=self.model(
                "Seedance 2.5 Draft",
                resolution="480p",
                task_type="reference",
                reference_videos={"video_1": FakeVideo()},
            ),
            seed=1,
        )
        request = self.submitted[-1]
        self.assertEqual(request["omni_reference_task_type"], "reference")
        self.assertTrue(request["draft"])
        nodes_video.NON_BLOCKING_TASK_CACHE.clear()
        await self.run_node(
            self.REF,
            model=self.model("Seedance 2.0", ratio="adaptive", reference_videos={"video_1": FakeVideo(854, 480)}),
            seed=1,
        )
        request = self.submitted[-1]
        self.assertNotIn("omni_reference_task_type", request)
        self.assertEqual(request["ratio"], "adaptive")

    async def test_local_videos_are_uploaded_to_comfy_storage(self):
        await self.run_node(
            self.REF,
            model=self.model(
                reference_videos={"video_2": FakeVideo(1280, 720, 3), "video_1": FakeVideo(1920, 1080, 4)}
            ),
            seed=1,
        )
        videos = [item for item in self.submitted[0]["content"] if item["type"] == "video_url"]
        self.assertEqual(
            [v["video_url"]["url"] for v in videos],
            ["https://storage.example/ref-1.mp4", "https://storage.example/ref-2.mp4"],
        )
        self.assertEqual(self.uploads[0][0].get_dimensions(), (1920, 1080))
        self.assertEqual(self.uploads[0][1]["failed_key"], "err_comfy_upload_failed_reference")

    async def test_reference_video_limits_and_scaling(self):
        scaled = []

        def fake_scale(video, width, height):
            scaled.append((video.get_dimensions(), (width, height)))
            return FakeVideo(width, height, video.duration, video.fps)

        with mock.patch.object(nodes_seedance2, "scale_video", fake_scale):
            # 2.0 at 720p allows at most 927,408 pixels: 1080p input is downscaled.
            await self.run_node(
                self.REF, model=self.model("Seedance 2.0", reference_videos={"video_1": FakeVideo(1920, 1080)}), seed=1
            )
            self.assertEqual(scaled[-1][1], (1280, 720))
            self.assertLessEqual(1280 * 720, 927_408)
            nodes_video.NON_BLOCKING_TASK_CACHE.clear()
            # Without auto_downscale only the documented range applies: 1080p passes...
            await self.run_node(
                self.REF,
                model=self.model(
                    "Seedance 2.0", auto_downscale=False, reference_videos={"video_1": FakeVideo(1920, 1080)}
                ),
                seed=1,
            )
            nodes_video.NON_BLOCKING_TASK_CACHE.clear()
            # ...and anything above 8,295,044 pixels is rejected.
            with self.assertRaises(Exception) as ctx:
                await self.run_node(
                    self.REF,
                    model=self.model(
                        "Seedance 2.0", auto_downscale=False, reference_videos={"video_1": FakeVideo(4096, 2160)}
                    ),
                    seed=1,
                )
            self.assertIn("too large", str(ctx.exception))
            with self.assertRaises(Exception) as ctx:
                await self.run_node(
                    self.REF, model=self.model(reference_videos={"video_1": FakeVideo(640, 480)}), seed=1
                )
            self.assertIn("too small", str(ctx.exception))
            await self.run_node(
                self.REF, model=self.model(auto_upscale=True, reference_videos={"video_1": FakeVideo(640, 480)}), seed=1
            )
            width, height = scaled[-1][1]
            self.assertGreaterEqual(width * height, 407_696)
            self.assertEqual((width % 2, height % 2), (0, 0))
        cases = [
            (self.model(reference_videos={"video_1": FakeVideo(duration=1.5)}), "too short"),
            (
                self.model(
                    "Seedance 2.0",
                    reference_videos={"video_1": FakeVideo(854, 480, 8), "video_2": FakeVideo(854, 480, 8)},
                ),
                "Total reference video duration",
            ),
            (self.model(reference_videos={"video_1": FakeVideo(fps=20)}), "frame rate"),
            (self.model(reference_videos={"video_1": FakeVideo(200, 2000)}), "width/height"),
            (self.model(task_type="edit", reference_videos={"video_1": FakeVideo(duration=3)}), "at least 4.0 seconds"),
            (self.model(reference_audios={"audio_1": sine_audio(1)}), "audio duration"),
            (
                self.model(
                    "Seedance 2.0",
                    reference_images={"image_1": image(320, 320)},
                    reference_audios={"audio_1": sine_audio(8), "audio_2": sine_audio(8)},
                ),
                "Total reference audio duration",
            ),
        ]
        for model, message in cases:
            with self.subTest(message=message):
                with self.assertRaises(Exception) as ctx:
                    await self.run_node(self.REF, model=model, seed=1)
                self.assertIn(message, str(ctx.exception))

    async def test_combined_duration_is_inclusive_to_one_frame_or_sample(self):
        import torch

        # The limits include a 0.2s container tolerance. Derive endpoints in
        # integer frames or samples to avoid asserting the same floating-point sum.
        for model, first, limit in (("Seedance 2.0", 60, 380), ("Seedance 2.5", 52, 755)):
            for kind, scale in (("video", 1), ("audio", 640)):
                for delta in (-1, 0, 1):
                    nodes_video.NON_BLOCKING_TASK_CACHE.clear()
                    self.submitted.clear()
                    self.uploads.clear()
                    lengths = (first * scale, (limit - first) * scale + delta)
                    with self.subTest(model=model, kind=kind, delta=delta):
                        if kind == "video":
                            inputs = {
                                "reference_videos": {
                                    f"video_{i}": FakeVideo(fps=25, duration=n / 25) for i, n in enumerate(lengths, 1)
                                }
                            }
                        else:
                            inputs = {
                                "reference_videos": {"video_1": FakeVideo()},
                                "reference_audios": {
                                    f"audio_{i}": {"waveform": torch.zeros(1, 1, n), "sample_rate": 16000}
                                    for i, n in enumerate(lengths, 1)
                                },
                            }
                        request = self.model(model, **inputs)
                        if delta > 0:
                            with self.assertRaisesRegex(
                                nodes_shared.BytePlusException, f"Total reference {kind} duration"
                            ):
                                await self.run_node(self.REF, model=request, seed=1)
                            self.assertFalse(self.uploads)
                        else:
                            await self.run_node(self.REF, model=request, seed=1)
                        self.assertEqual(len(self.submitted), int(delta <= 0))

    async def test_reference_media_minimum_is_two_seconds(self):
        """BytePlus: reference videos and audios must be at least 2 s long."""
        self.assertEqual(nodes_seedance2.REF_MEDIA_MIN_DURATION, 2.0)
        for label in ("Seedance 2.5", "Seedance 2.0"):
            with self.subTest(model=label):
                with self.assertRaises(Exception) as ctx:
                    await self.run_node(
                        self.REF, model=self.model(label, reference_videos={"video_1": FakeVideo(duration=1.9)}), seed=1
                    )
                self.assertIn(
                    "Reference video 1 is too short: 1.9s. Minimum duration is 2.0 seconds.", str(ctx.exception)
                )
                with self.assertRaises(Exception) as ctx:
                    await self.run_node(
                        self.REF,
                        model=self.model(
                            label,
                            reference_images={"image_1": image(640, 640)},
                            reference_audios={"audio_1": sine_audio(1.9)},
                        ),
                        seed=1,
                    )
                self.assertIn("audio duration must be between 2.0s", str(ctx.exception))
                self.assertEqual(self.submitted, [])
        # Exactly 2 s is accepted.
        await self.run_node(self.REF, model=self.model(reference_videos={"video_1": FakeVideo(duration=2.0)}), seed=1)
        nodes_video.NON_BLOCKING_TASK_CACHE.clear()
        await self.run_node(
            self.REF,
            model=self.model(
                reference_images={"image_1": image(640, 640)}, reference_audios={"audio_1": sine_audio(2.0)}
            ),
            seed=1,
        )
        self.assertEqual(len(self.submitted), 2)
        self.assertEqual(self.submitted[0]["model"], "dreamina-seedance-2-5-260628")

    async def test_edit_allows_short_supporting_clips_with_a_possible_target(self):
        for target in ("local", "asset", "unknown"):
            with self.subTest(target=target):
                clips = {"video_1": FakeVideo(duration=3)}
                assets = {}
                if target == "asset":
                    assets["asset_1"] = "https://cdn.example/target.mp4"
                else:
                    clips["video_2"] = FakeVideo(duration=6 if target == "local" else None)
                model = self.model(
                    "Seedance 2.6",
                    task_type="edit",
                    prompt="Change the lighting in Video 2 to match Video 1.",
                    reference_videos=clips,
                    reference_assets=assets,
                )
                await self.run_node(self.REF, model=model)
                request = self.submitted[-1]
                self.assertEqual(request["omni_reference_task_type"], "edit")
                self.assertEqual(sum(item.get("role") == "reference_video" for item in request["content"]), 2)

    async def test_edit_rejects_only_short_candidates_before_video_upload(self):
        model = self.model(
            "Seedance 2.6",
            task_type="edit",
            reference_videos={"video_1": FakeVideo(duration=2), "video_2": FakeVideo(duration=3)},
        )
        with self.assertRaisesRegex(nodes_shared.BytePlusException, "at least 4"):
            await self.run_node(self.REF, model=model)
        self.assertEqual(self.uploads, [])
        self.assertEqual(self.submitted, [])

    async def test_omni_edit_accepts_full_4k_reference_without_downscaling(self):
        for label in ("Seedance 2.5", "Seedance 2.5 Flash", *SEEDANCE26_IDS):
            with self.subTest(model=label):
                nodes_video.COMFY_VIDEO_UPLOAD_CACHE.clear()
                video = FakeVideo(4096, 2160, duration=30)
                await self.run_node(
                    self.REF, model=self.model(label, task_type="edit", reference_videos={"video_1": video})
                )
                self.assertIs(self.uploads[-1][0], video)
                request = self.submitted[-1]
                self.assertEqual(request["omni_reference_task_type"], "edit")
                self.assertEqual((request["ratio"], request["duration"]), ("adaptive", -1))
                if label in SEEDANCE26_IDS:
                    self.assertEqual(request["model"], SEEDANCE26_IDS[label])

    async def test_seedance26_validates_linked_reference_controls_before_upload(self):
        for label in ("Seedance 2.5", "Seedance 2.5 Flash", *SEEDANCE26_IDS):
            for fields in (
                {"resolution": "144p"},
                {"task_type": 0},
                {"task_type": ["edit"]},
                {"task_type": "unknown"},
                {"task_type": ""},
                {"task_type": False},
                {"task_type": "extend", "duration": 31},
                {"task_type": "edit", "output_format": "avi"},
            ):
                with self.subTest(model=label, fields=fields), self.assertRaises(nodes_shared.BytePlusException):
                    model = self.model(label, reference_videos={"video_1": FakeVideo(duration=6)}, **fields)
                    await self.run_node(self.REF, model=model)
        self.assertEqual(self.uploads, [])
        self.assertEqual(self.submitted, [])

    async def test_seedance26_flash_480p_extend_keeps_format_and_duration(self):
        model = self.model(
            "Seedance 2.6 Flash",
            task_type="extend",
            resolution="480p",
            output_format="mp4",
            duration=8,
            reference_videos={"video_1": FakeVideo(duration=6)},
        )
        await self.run_node(self.REF, model=model)
        request = self.submitted[0]
        self.assertEqual(request["model"], SEEDANCE26_IDS["Seedance 2.6 Flash"])
        self.assertEqual((request["resolution"], request["output_format"]), ("480p", "mp4"))
        self.assertEqual(
            (request["omni_reference_task_type"], request["duration"], request["ratio"]), ("extend", 8, "adaptive")
        )
        self.assertNotIn("draft", request)

    async def test_seedance26_checks_region_and_resolution_before_upload(self):
        for label in SEEDANCE26_IDS:
            unsupported = "480p" if label == "Seedance 2.6" else "4k"
            for region, resolution, error in (
                ("eu-west-1", "720p", "eu-west-1"),
                ("ap-southeast-1", unsupported, unsupported),
            ):
                self.client.region = region
                model = self.model(label, resolution=resolution, reference_videos={"video_1": FakeVideo()})
                with (
                    self.subTest(model=label, region=region),
                    self.assertRaisesRegex(nodes_shared.BytePlusException, error),
                ):
                    await self.run_node(self.REF, model=model)
        self.assertEqual(self.uploads, [])
        self.assertEqual(self.submitted, [])

    def test_pixel_limit_table(self):
        limits = nodes_seedance2.ref_video_pixel_limits
        # Core's lower per-resolution budgets are only auto_downscale targets.
        documented = {"min": 407_696, "max": 8_295_044}
        self.assertEqual(limits("dreamina-seedance-2-0", "720p"), {**documented, "max_target": 927_408})
        self.assertEqual(limits("dreamina-seedance-2-0", "1080p")["max_target"], 2_073_600)
        self.assertEqual(limits("dreamina-seedance-2-0", "4k"), {**documented, "max_target": 8_295_044})
        for model in ("dreamina-seedance-2-5", "dreamina-seedance-2-6"):
            self.assertEqual(limits(model, "4k"), {"min": 407_696, "max": 8_847_360, "max_target": 8_847_360})

    def test_label_and_rewrite_helpers(self):
        labels = nodes_seedance2.build_asset_labels(
            [(1, "image", "asset://a"), (2, "video", "asset://v"), (3, "image", "asset://a")], 2, 0, 0
        )
        self.assertEqual(labels, {1: "Image 3", 2: "Video 1", 3: "Image 3"})
        self.assertEqual(
            nodes_seedance2.rewrite_asset_refs("asset1, Asset 2, assets3, asset_1", labels),
            "Image 3, Video 1, assets3, asset_1",
        )

    def test_scale_video_with_pyav(self):
        import av
        import numpy
        from comfy_api.latest import InputImpl

        buffer = io.BytesIO()
        with av.open(buffer, mode="w", format="mp4") as container:
            stream = container.add_stream("h264", rate=24)
            stream.width, stream.height, stream.pix_fmt = 320, 240, "yuv420p"
            audio = container.add_stream("aac", rate=16000)
            audio.layout = "mono"
            for i in range(24):
                frame = av.VideoFrame.from_ndarray(numpy.full((240, 320, 3), i * 8, dtype=numpy.uint8), format="rgb24")
                for packet in stream.encode(frame):
                    container.mux(packet)
            for packet in stream.encode():
                container.mux(packet)
            samples = numpy.zeros((1, 16000), dtype=numpy.float32)
            audio_frame = av.AudioFrame.from_ndarray(samples, format="fltp", layout="mono")
            audio_frame.sample_rate = 16000
            for packet in audio.encode(audio_frame):
                container.mux(packet)
            for packet in audio.encode():
                container.mux(packet)
        buffer.seek(0)
        video = InputImpl.VideoFromFile(buffer)
        scaled = nodes_seedance2.scale_video(video, 160, 120)
        self.assertEqual(scaled.get_dimensions(), (160, 120))
        self.assertAlmostEqual(float(scaled.get_frame_rate()), 24.0, places=3)
        self.assertAlmostEqual(scaled.get_duration(), 1.0, delta=0.2)
        self.assertEqual(video.get_dimensions(), (320, 240))  # the source is still readable


@requires_comfyui
class DraftToFinalTests(_ExecutorHarness):
    def setUp(self):
        super().setUp()
        self.D2F = nodes_seedance2.BytePlusSeedanceDraftToFinal

    def draft(self, model_id, task_id="cgt-draft-1", **overrides):
        values = dict(id=task_id, model=model_id, status="succeeded", draft=True, duration=6, output_format="mp4")
        values.update(overrides)
        self.task_lookups[task_id] = SimpleNamespace(**values)
        return self.task_lookups[task_id]

    def test_model_key_mapping(self):
        mapping = nodes_seedance2.video_model_key_for_id
        self.assertEqual(mapping("dreamina-seedance-2-5-260628"), "dreamina-seedance-2-5")
        self.assertEqual(mapping("dreamina-seedance-2-5-261201"), "dreamina-seedance-2-5")
        self.assertEqual(mapping("dreamina-seedance-2-5-flash-261115"), "dreamina-seedance-2-5-flash")
        self.assertIsNone(nodes_seedance2.draft_final_resolution("dreamina-seedance-2-5-flash"))
        for model_id in (
            "dreamina-seedance-2-5-premium",
            "dreamina-seedance-2-5-premium-260915",
            "dreamina-seedance-2-5-premium-261201",
            "dreamina-seedance-2-5-other-261201",
            "dreamina-seedance-2-5-",
            "",
            None,
        ):
            with self.subTest(model=model_id):
                self.assertIsNone(mapping(model_id))
        # Seedance 1.5 Pro is deprecated by BytePlus: no longer a known model.
        self.assertIsNone(mapping("seedance-1-5-pro-251215"))
        self.assertIsNone(nodes_seedance2.draft_final_resolution("seedance-1-5-pro"))
        self.assertEqual(mapping("seedance-1-0-pro-fast-251015"), "seedance-1-0-pro-fast")
        self.assertIsNone(mapping("ep-20260101-xyz"))

    async def test_flash_drafts_are_not_supported(self):
        self.draft("dreamina-seedance-2-5-flash-261115")
        with self.assertRaisesRegex(nodes_shared.BytePlusException, "Supported: Seedance 2.5 drafts"):
            await self.run_node(self.D2F, draft_task_id="cgt-draft-1")
        self.assertEqual(self.submitted, [])

    async def test_seedance25_draft_renders_1080p(self):
        self.draft("dreamina-seedance-2-5-260628")
        result = await self.run_node(self.D2F, draft_task_id=" cgt-draft-1 \n", watermark=True)
        request = self.submitted[0]
        self.assertEqual(request["model"], "dreamina-seedance-2-5-260628")
        self.assertEqual(request["content"], [{"type": "draft_task", "draft_task": {"id": "cgt-draft-1"}}])
        self.assertEqual((request["resolution"], request["watermark"]), ("1080p", True))
        for reused in ("ratio", "duration", "seed", "generate_audio", "draft", "service_tier", "output_format"):
            self.assertNotIn(reused, request)
        self.assertEqual(len(result.args), 3)

    def test_final_resolution_schema(self):
        _info, required, optional = v1_inputs(self.D2F)
        self.assertNotIn("resolution", required)
        self.assertEqual(optional["resolution"][0], "COMBO")
        self.assertEqual(optional["resolution"][1]["options"], ["1080p", "4k"])
        self.assertEqual(optional["resolution"][1]["default"], "1080p")

    async def test_seedance25_draft_renders_selected_final_resolution(self):
        for resolution in ("1080p", "4k", None):
            with self.subTest(resolution=resolution):
                nodes_video.NON_BLOCKING_TASK_CACHE.clear()
                self.draft(
                    "dreamina-seedance-2-5-260628",
                    resolution="480p",
                    frames=144,
                    omni_reference_task_type="reference",
                    execution_expires_after=172800,
                )
                result = await self.run_node(
                    self.D2F, draft_task_id="cgt-draft-1", resolution=resolution, watermark=True
                )
                request = self.submitted[-1]
                self.assertEqual(request["resolution"], resolution or "1080p")
                self.assertEqual(request["model"], "dreamina-seedance-2-5-260628")
                self.assertEqual(request["content"], [{"type": "draft_task", "draft_task": {"id": "cgt-draft-1"}}])
                self.assertTrue(request["watermark"])
                for inherited in (
                    "ratio",
                    "duration",
                    "frames",
                    "seed",
                    "generate_audio",
                    "omni_reference_task_type",
                    "draft",
                    "service_tier",
                    "execution_expires_after",
                ):
                    self.assertNotIn(inherited, request)
                self.assertEqual(len(result.args), 3)

    async def test_invalid_final_resolution_never_submits(self):
        self.draft("dreamina-seedance-2-5-260628")
        for resolution in ("", "480p", "720p", "4K", "2160p", "8k", 2160, [], {}):
            with self.subTest(resolution=resolution):
                with self.assertRaisesRegex(nodes_shared.BytePlusException, "1080p, 4k"):
                    await self.run_node(self.D2F, draft_task_id="cgt-draft-1", resolution=resolution)
        self.assertEqual(self.submitted, [])

    async def test_4k_final_preserves_dated_model_and_mov(self):
        self.draft("dreamina-seedance-2-5-260627", resolution="480p", output_format="mov")
        await self.run_node(self.D2F, draft_task_id="cgt-draft-1", resolution="4k")
        self.assertEqual(self.submitted[0]["model"], "dreamina-seedance-2-5-260627")
        self.assertEqual(self.submitted[0]["output_format"], "mov")
        self.assertEqual(self.submitted[0]["resolution"], "4k")

    async def test_4k_final_preserves_draft_endpoint(self):
        with mock.patch.dict(os.environ, {"BYTEPLUS_SEEDANCE_2_5_ENDPOINT": "ep-draft"}):
            self.draft("ep-draft", resolution="480p")
            await self.run_node(self.D2F, draft_task_id="cgt-draft-1", resolution="4k")
        self.assertEqual(self.submitted[0]["model"], "ep-draft")
        self.assertEqual(self.submitted[0]["resolution"], "4k")

    async def test_4k_final_batch_uses_selected_resolution_for_every_draft(self):
        self.draft("dreamina-seedance-2-5-260628", "cgt-a", resolution="480p")
        self.draft("dreamina-seedance-2-5-260628", "cgt-b", resolution="480p")
        await self.run_node(self.D2F, draft_task_id="cgt-a,cgt-b", resolution="4k", generation_count=5)
        self.assertEqual(len(self.submitted), 2)
        self.assertTrue(all(request["resolution"] == "4k" for request in self.submitted))
        self.assertCountEqual(
            [request["content"][0]["draft_task"]["id"] for request in self.submitted], ["cgt-a", "cgt-b"]
        )

    async def test_draft_expiry_depends_on_creation_time_not_the_lookup_date(self):
        change = datetime(2026, 10, 28, 2, tzinfo=timezone.utc).timestamp()
        for offset, days in ((-1, 7), (0, 14), (1, 14)):
            created = int(change + offset)
            self.draft("dreamina-seedance-2-5-260628", "cgt-window", created_at=created)
            expires = created + days * 86400
            for delta in (-1, 0, 1):
                with (
                    self.subTest(created=created, delta=delta),
                    mock.patch.object(nodes_seedance2.time, "time", return_value=expires + delta),
                ):
                    if delta < 0:
                        _, _, task = await nodes_seedance2.describe_drafts(self.client, ["cgt-window"])
                        self.assertEqual(task.id, "cgt-window")
                    else:
                        with self.assertRaisesRegex(nodes_shared.BytePlusException, f"{days} days"):
                            await nodes_seedance2.describe_drafts(self.client, ["cgt-window"])

    async def test_invalid_draft_ids_stop_the_entire_batch_before_lookup(self):
        tasks = self.client.ark.content_generation.tasks
        with mock.patch.object(tasks, "get", wraps=tasks.get) as lookup:
            for invalid in (
                "..",
                ".",
                "/bad",
                "draft#fragment",
                "https://example.org/?signature=private",
                "a b",
                "x%2Fy",
            ):
                with self.subTest(invalid=invalid):
                    with self.assertRaises(nodes_shared.BytePlusException) as caught:
                        await self.run_node(self.D2F, draft_task_id=f"cgt-first,{invalid}")
                    self.assertNotIn("signature=private", str(caught.exception))
            lookup.assert_not_called()
        self.assertFalse(self.submitted)

    async def test_malformed_draft_metadata_cannot_authorize_a_paid_final(self):
        secret = "https://example.org/?signature=private"
        self.client.api_key = "draft-credential"
        echo = f"echo-{self.client.api_key}"
        cases = {
            "status": (None, "", 5, secret),
            "draft": (0, "false"),
            "created_at": (True, float("nan"), float("inf"), 10**400, "invalid"),
            "output_format": (secret, ["mov"]),
            "model": (secret, echo),
            "draft_task_id": (secret, echo),
        }
        for field, values in cases.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    task = self.draft("dreamina-seedance-2-5-260628", "cgt-test")
                    setattr(task, field, value)
                    with self.assertRaises(nodes_shared.BytePlusException) as caught:
                        await self.run_node(self.D2F, draft_task_id="cgt-test")
                    self.assertNotIn("signature=private", str(caught.exception))
                    self.assertNotIn(self.client.api_key, str(caught.exception))
                    self.assertFalse(self.submitted)

    async def test_pending_4k_final_is_collected_without_resubmission(self):
        self.draft("dreamina-seedance-2-5-260628", resolution="480p")
        await self.run_node(self.D2F, draft_task_id="cgt-draft-1", resolution="4k")
        self.task_lookups["cgt-1"] = SimpleNamespace(id="cgt-1", status="running")
        await self.run_node(self.D2F, draft_task_id="cgt-draft-1", resolution="4k")
        self.assertEqual(len(self.submitted), 1)

    async def test_seedance25_draft_keeps_mov(self):
        self.draft("dreamina-seedance-2-5-260628", output_format="mov")
        await self.run_node(self.D2F, draft_task_id="cgt-draft-1", watermark=False)
        request = self.submitted[0]
        self.assertEqual(request["model"], "dreamina-seedance-2-5-260628")
        self.assertEqual((request["resolution"], request["output_format"]), ("1080p", "mov"))

    async def test_draft_endpoint_is_recognized_and_preserved(self):
        with mock.patch.dict(os.environ, {"BYTEPLUS_SEEDANCE_2_5_ENDPOINT": "ep-draft"}):
            self.draft("ep-draft")
            await self.run_node(self.D2F, draft_task_id="cgt-draft-1")
            self.assertEqual(self.submitted[-1]["model"], "ep-draft")
            self.assertEqual(self.submitted[-1]["resolution"], "1080p")
            self.assertNotIn("service_tier", self.submitted[-1])
            nodes_video.NON_BLOCKING_TASK_CACHE.clear()
            self.draft("dreamina-seedance-2-5-260628")
            await self.run_node(self.D2F, draft_task_id="cgt-draft-1")
            self.assertEqual(self.submitted[-1]["model"], "ep-draft")

    async def test_canonical_draft_uses_configured_endpoint_for_4k_final(self):
        with mock.patch.dict(os.environ, {"BYTEPLUS_SEEDANCE_2_5_ENDPOINT": "ep-draft"}):
            self.draft("dreamina-seedance-2-5-260628", resolution="480p")
            await self.run_node(self.D2F, draft_task_id="cgt-draft-1", resolution="4k")
        self.assertEqual(self.submitted[0]["model"], "ep-draft")
        self.assertEqual(self.submitted[0]["resolution"], "4k")

    async def test_older_draft_model_is_not_replaced_by_current_endpoint(self):
        with mock.patch.dict(os.environ, {"BYTEPLUS_SEEDANCE_2_5_ENDPOINT": "ep-current"}):
            self.draft("dreamina-seedance-2-5-260627", resolution="480p")
            await self.run_node(self.D2F, draft_task_id="cgt-draft-1", resolution="4k")
        self.assertEqual(self.submitted[0]["model"], "dreamina-seedance-2-5-260627")

    async def test_single_draft_rejects_an_out_of_range_billed_count_before_lookup(self):
        with mock.patch.object(nodes_seedance2, "describe_drafts") as lookup:
            for count in (-1, 0, 1.5, 17, True, "many"):
                with (
                    self.subTest(count=count),
                    self.assertRaisesRegex(nodes_seedance2.BytePlusException, "generation_count"),
                ):
                    await self.run_node(self.D2F, draft_task_id="cgt-draft", generation_count=count)
        lookup.assert_not_awaited()
        self.assertFalse(self.submitted)

    async def test_several_drafts_render_one_final_each(self):
        self.draft("dreamina-seedance-2-5-260628", "cgt-a")
        self.draft("dreamina-seedance-2-5-260628", "cgt-b")
        await self.run_node(self.D2F, draft_task_id="cgt-a\ncgt-b", watermark=False, generation_count=5)
        # Tasks are submitted in parallel threads, so their order is not fixed.
        self.assertCountEqual(
            [r["content"] for r in self.submitted],
            [
                [{"type": "draft_task", "draft_task": {"id": "cgt-a"}}],
                [{"type": "draft_task", "draft_task": {"id": "cgt-b"}}],
            ],
        )

    async def test_draft_batch_never_substitutes_another_version_or_task(self):
        current = "dreamina-seedance-2-5-260628"
        for models in permutations((current, "dreamina-seedance-2-5-260627")):
            self.draft(models[0], "cgt-a")
            self.draft(models[1], "cgt-b")
            with self.assertRaises(nodes_shared.BytePlusException):
                await self.run_node(self.D2F, draft_task_id="cgt-a\ncgt-b")
        for task_id in ("cgt-a", "cgt-b"):
            self.draft(current, "cgt-a")
            self.draft(current, "cgt-b")
            self.task_lookups[task_id].id = "other"
            with self.assertRaises(nodes_shared.BytePlusException):
                await self.run_node(self.D2F, draft_task_id="cgt-a\ncgt-b")
        self.assertEqual(self.submitted, [])

    async def test_mixed_endpoint_and_catalog_drafts_are_rejected_before_submission(self):
        with mock.patch.dict(os.environ, {"BYTEPLUS_SEEDANCE_2_5_ENDPOINT": "ep-draft"}):
            self.draft("ep-draft", "cgt-a")
            self.draft("dreamina-seedance-2-5-260628", "cgt-b")
            with self.assertRaises(nodes_shared.BytePlusException):
                await self.run_node(self.D2F, draft_task_id="cgt-a\ncgt-b")
        self.assertEqual(self.submitted, [])

    async def test_errors(self):
        self.draft("dreamina-seedance-2-5-260628", "cgt-ok")
        self.draft("dreamina-seedance-2-5-260628", "cgt-normal", draft=False)
        self.draft("dreamina-seedance-2-5-260628", "cgt-running", status="running")
        self.draft("dreamina-seedance-2-5-260628", "cgt-failed", status="failed")
        self.draft("dreamina-seedance-2-0-260128", "cgt-20")
        self.draft("seedance-1-5-pro-251215", "cgt-15")
        self.draft("dreamina-seedance-2-5-premium-260915", "cgt-premium")
        self.task_lookups["cgt-missing"] = RuntimeError("ResourceNotFound: task not found")
        # Older responses can omit the draft flag. Check final IDs and resolution too.
        final = self.draft("dreamina-seedance-2-5-260628", "cgt-final")
        del final.draft
        final.draft_task_id = "cgt-ok"
        final.resolution = "1080p"
        not_480p = self.draft("dreamina-seedance-2-5-260628", "cgt-720p")
        del not_480p.draft
        not_480p.resolution = "720p"
        old = self.draft("dreamina-seedance-2-5-260628", "cgt-old")
        old.created_at = datetime(2026, 10, 20, tzinfo=timezone.utc).timestamp()
        clock = mock.patch.object(nodes_seedance2.time, "time", return_value=old.created_at + 8 * 86400)
        clock.start()
        self.addCleanup(clock.stop)
        cases = [
            ("cgt-final", "is a final video rendered from draft cgt-ok"),
            ("cgt-720p", "is not a draft"),
            ("cgt-old", "more than 7 days old"),
            ("", "Enter a draft task ID"),
            ("cgt-normal", "is not a draft"),
            ("cgt-running", "is running"),
            ("cgt-failed", "cannot be rendered"),
            ("cgt-20", "dreamina-seedance-2-0-260128"),
            ("cgt-premium", "dreamina-seedance-2-5-premium-260915"),
            ("cgt-ok, cgt-premium", "dreamina-seedance-2-5-premium-260915"),
            # Seedance 1.5 Pro drafts are no longer rendered (model deprecated by BytePlus).
            (
                "cgt-15",
                "made with seedance-1-5-pro-251215, which cannot render a final from a draft. "
                "Supported: Seedance 2.5 drafts.",
            ),
            ("cgt-ok, cgt-15", "seedance-1-5-pro-251215"),
            ("cgt-missing", "Could not look up draft task cgt-missing"),
        ]
        for draft_task_id, message in cases:
            with self.subTest(draft_task_id=draft_task_id):
                with self.assertRaises(Exception) as ctx:
                    await self.run_node(self.D2F, draft_task_id=draft_task_id, watermark=False)
                self.assertIn(message, str(ctx.exception))
        self.assertEqual(self.submitted, [])


# --------------------------------------------------------------------------
# Create Image / Video / Audio Asset
# --------------------------------------------------------------------------


@requires_comfyui
class CreateAssetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = []
        self.uploads = []
        self.groups = []
        self.statuses = ["Processing", "Active"]
        test = self

        class FakeLibrary:
            def __init__(self, client):
                nodes_assets.resolve_asset_credentials(client)
                self.region = getattr(client, "region", "ap-southeast-1")
                self.account_fingerprint = "acct-1"

            def call(self, action, body):
                test.calls.append((action, body))
                if action == "ListAssetGroups":
                    return {"Items": list(test.groups)}
                if action == "CreateAssetGroup":
                    return {"Id": "group-new"}
                if action == "CreateAsset":
                    return {"Id": f"asset-{[a for a, _ in test.calls].count('CreateAsset')}"}
                if action == "GetAsset":
                    status = test.statuses.pop(0) if len(test.statuses) > 1 else test.statuses[0]
                    return {"Id": body["Id"], "Status": status, "GroupId": body.get("GroupId"), "AssetType": "Image"}
                raise AssertionError(action)

        async def fake_image_upload(_cls, _image):
            test.uploads.append("image")
            return "https://storage.example/portrait.png"

        async def fake_video_upload(_cls, _video):
            test.uploads.append("video")
            return "https://storage.example/clip.mp4"

        async def fake_audio_upload(_cls, wav):
            test.uploads.append(("audio", wav[:4]))
            return "https://storage.example/voice.wav"

        self._patches = [
            mock.patch.object(nodes_assets, "AssetLibrary", FakeLibrary),
            mock.patch.object(nodes_assets, "upload_image_to_comfy_storage", fake_image_upload),
            mock.patch.object(nodes_assets, "upload_asset_video", fake_video_upload),
            mock.patch.object(nodes_assets, "upload_asset_audio", fake_audio_upload),
            mock.patch.object(nodes_assets, "ASSET_POLL_SECONDS", 0),
            mock.patch.dict(os.environ, {}),
        ]
        for patcher in self._patches:
            patcher.start()
        for key in ASSET_ENV_KEYS:
            os.environ.pop(key, None)
        nodes_assets.ASSET_UPLOAD_CACHE.clear()
        self.client = SimpleNamespace(
            region="ap-southeast-1", asset_credentials={"access_key": "AK", "secret_key": "SK", "session_token": ""}
        )
        self._hidden = {}

    def tearDown(self):
        for patcher in reversed(self._patches):
            patcher.stop()
        nodes_assets.ASSET_UPLOAD_CACHE.clear()
        for node_cls, old in self._hidden.items():
            if old is None:
                delattr(node_cls, "hidden")
            else:
                node_cls.hidden = old

    async def create(self, node_cls, **inputs):
        if node_cls not in self._hidden:
            self._hidden[node_cls] = node_cls.__dict__.get("hidden")
        node_cls.hidden = SimpleNamespace(unique_id="7")
        return await node_cls.execute(self.client, **inputs)

    def actions(self):
        return [action for action, _ in self.calls]

    def created(self):
        return next(body for action, body in self.calls if action == "CreateAsset")

    async def test_empty_group_id_finds_or_creates_aigc_group(self):
        result = await self.create(
            nodes_assets.BytePlusCreateImageAsset, image=image(640, 640), group_name="Neon Demo", asset_name="Neon"
        )
        self.assertEqual(self.actions(), ["ListAssetGroups", "CreateAssetGroup", "CreateAsset", "GetAsset", "GetAsset"])
        self.assertEqual(self.calls[0][1]["Filter"], {"Name": "Neon Demo", "GroupType": "AIGC"})
        self.assertEqual(self.calls[1][1]["GroupType"], "AIGC")
        self.assertEqual(
            {k: self.created()[k] for k in ("GroupId", "URL", "AssetType", "Name", "ProjectName")},
            {
                "GroupId": "group-new",
                "URL": "https://storage.example/portrait.png",
                "AssetType": "Image",
                "Name": "Neon",
                "ProjectName": "default",
            },
        )
        asset_id, group_id, asset_uri, info = result.args
        self.assertEqual((asset_id, group_id, asset_uri), ("asset-1", "group-new", "asset://asset-1"))
        self.assertEqual(json.loads(info)["status"], "Active")
        # An existing group with that name is reused.
        self.calls.clear()
        self.groups = [{"Id": "group-7", "Name": "Neon Demo"}]
        await self.create(nodes_assets.BytePlusCreateImageAsset, image=image(640, 640, 0.1), group_name="Neon Demo")
        self.assertNotIn("CreateAssetGroup", self.actions())
        self.assertEqual(self.created()["GroupId"], "group-7")

    async def test_existing_group_id_skips_group_lookup(self):
        result = await self.create(
            nodes_assets.BytePlusCreateImageAsset,
            image=image(640, 640),
            group_id=" group-liveness-1 ",
            project_name="team-a",
        )
        self.assertEqual(self.actions()[0], "CreateAsset")
        self.assertEqual(self.created()["GroupId"], "group-liveness-1")
        self.assertEqual(self.created()["ProjectName"], "team-a")
        self.assertEqual(result.args[1], "group-liveness-1")

    async def test_url_goes_straight_to_create_asset(self):
        await self.create(
            nodes_assets.BytePlusCreateImageAsset,
            image_url=" https://cdn.example/portrait.jpg?signature=example%2Bvalue ",
            group_id="g1",
            wait_until_active=False,
        )
        self.assertEqual(self.uploads, [])
        self.assertEqual(self.created()["URL"], "https://cdn.example/portrait.jpg?signature=example%2Bvalue")
        self.assertNotIn("GetAsset", self.actions())

    async def test_source_rules(self):
        cases = [
            (nodes_assets.BytePlusCreateImageAsset, {}, "Connect the image input or set image_url"),
            (
                nodes_assets.BytePlusCreateImageAsset,
                {"image": image(640, 640), "image_url": "https://x/a.png"},
                "not both",
            ),
            (nodes_assets.BytePlusCreateImageAsset, {"image_url": "http://x/a.png?signature=private-example"}, "HTTPS"),
            (nodes_assets.BytePlusCreateImageAsset, {"image_url": "https://"}, "image_url"),
            (
                nodes_assets.BytePlusCreateImageAsset,
                {"image_url": "https://user:private-example@cdn.example/a.jpg"},
                "image_url",
            ),
            (nodes_assets.BytePlusCreateVideoAsset, {"video_url": "https://127.0.0.1/a.mp4"}, "video_url"),
            (
                nodes_assets.BytePlusCreateVideoAsset,
                {"video_url": "https://x:wrong/a.mp4?token=private-example"},
                "HTTPS",
            ),
            (nodes_assets.BytePlusCreateImageAsset, {"image_url": "https://x/a.mp4"}, "needs image"),
            (nodes_assets.BytePlusCreateVideoAsset, {}, "Connect the video input or set video_url"),
            (nodes_assets.BytePlusCreateVideoAsset, {"video": FakeVideo(), "video_url": "https://x/a.mp4"}, "not both"),
            (nodes_assets.BytePlusCreateVideoAsset, {"video_url": "https://x/a.png"}, "needs video"),
            (nodes_assets.BytePlusCreateAudioAsset, {}, "Connect the audio input or set audio_url"),
            (
                nodes_assets.BytePlusCreateAudioAsset,
                {"audio": sine_audio(3), "audio_url": "https://x/a.mp3"},
                "not both",
            ),
            (
                nodes_assets.BytePlusCreateAudioAsset,
                {"audio_url": "https://x/a.ogg?signature=private-example"},
                ".wav or .mp3",
            ),
            (nodes_assets.BytePlusCreateAudioAsset, {"audio_url": "https://x/a.mp4"}, "needs audio"),
        ]
        for node_cls, inputs, message in cases:
            with self.subTest(node=node_cls.NODE_ID, inputs=list(inputs)):
                with self.assertRaises(Exception) as ctx:
                    await self.create(node_cls, group_id="g1", **inputs)
                self.assertIn(message, str(ctx.exception))
                self.assertNotIn("private-example", str(ctx.exception))
        self.assertEqual(self.calls, [])

    async def test_image_validations(self):
        for img, message in (
            (image(299, 600), "between 300 and 6000"),
            (image(600, 6001), "between 300 and 6000"),
            (image(1000, 400), "aspect ratio"),  # 2.5 is excluded, as in core
            (image(400, 1000), "aspect ratio"),
        ):
            with self.subTest(size=tuple(img.shape)):
                with self.assertRaises(Exception) as ctx:
                    await self.create(nodes_assets.BytePlusCreateImageAsset, image=img, group_id="g1")
                self.assertIn(message, str(ctx.exception))
        self.assertEqual(self.calls, [])

    async def test_dedupe_cache_reuses_asset(self):
        first = await self.create(nodes_assets.BytePlusCreateImageAsset, image=image(640, 640), group_id="g1")
        second = await self.create(nodes_assets.BytePlusCreateImageAsset, image=image(640, 640), group_id="g1")
        self.assertEqual(first.args[0], second.args[0])
        self.assertEqual(self.actions().count("CreateAsset"), 1)
        self.assertEqual(self.uploads, ["image"])
        await self.create(
            nodes_assets.BytePlusCreateImageAsset, image=image(640, 640), group_id="g1", asset_name="other"
        )
        self.assertEqual(self.actions().count("CreateAsset"), 2)

    async def test_video_asset(self):
        for video, message in (
            (FakeVideo(duration=1.5), "2 to 30 seconds"),
            (FakeVideo(duration=31), "2 to 30 seconds"),
            (FakeVideo(4096, 2160), "total pixels"),
            (FakeVideo(640, 480), "total pixels"),
            (FakeVideo(1300, 500), "aspect ratio"),
            (FakeVideo(fps=15), "frame rate"),
        ):
            with self.subTest(video=vars(video)):
                with self.assertRaises(Exception) as ctx:
                    await self.create(nodes_assets.BytePlusCreateVideoAsset, video=video, group_id="g1")
                self.assertIn(message, str(ctx.exception))
        self.assertEqual(self.calls, [])
        result = await self.create(
            nodes_assets.BytePlusCreateVideoAsset, video=FakeVideo(1280, 720, 5, 30), group_id="g1"
        )
        self.assertEqual(self.uploads, ["video"])
        self.assertEqual(
            (self.created()["AssetType"], self.created()["URL"]), ("Video", "https://storage.example/clip.mp4")
        )
        self.assertEqual(result.args[2], "asset://asset-1")
        self.calls.clear()
        await self.create(
            nodes_assets.BytePlusCreateVideoAsset, video_url="https://cdn.example/clip.mov", group_id="g1"
        )
        self.assertEqual(
            (self.created()["AssetType"], self.created()["URL"]), ("Video", "https://cdn.example/clip.mov")
        )
        self.assertEqual(self.uploads, ["video"])

    async def test_audio_asset(self):
        for audio, message in (
            (sine_audio(1.5), "2 to 30 seconds"),
            (sine_audio(31), "2 to 30 seconds"),
            (sine_audio(29, sample_rate=48000, channels=6), "at most 15 MB"),
        ):
            with self.subTest(seconds=audio["waveform"].shape[-1] / audio["sample_rate"]):
                with self.assertRaises(Exception) as ctx:
                    await self.create(nodes_assets.BytePlusCreateAudioAsset, audio=audio, group_id="g1")
                self.assertIn(message, str(ctx.exception))
        self.assertEqual(self.calls, [])
        result = await self.create(nodes_assets.BytePlusCreateAudioAsset, audio=sine_audio(5), group_id="g1")
        self.assertEqual(self.uploads, [("audio", b"RIFF")])
        self.assertEqual(
            (self.created()["AssetType"], self.created()["URL"]), ("Audio", "https://storage.example/voice.wav")
        )
        self.assertEqual(result.args[:3], ("asset-1", "g1", "asset://asset-1"))
        await self.create(nodes_assets.BytePlusCreateAudioAsset, audio=sine_audio(5), group_id="g1")
        self.assertEqual(self.actions().count("CreateAsset"), 1)  # deduped
        self.calls.clear()
        await self.create(nodes_assets.BytePlusCreateAudioAsset, audio_url="https://cdn.example/voice.MP3", group_id="")
        self.assertEqual(self.actions()[:2], ["ListAssetGroups", "CreateAssetGroup"])
        self.assertEqual(
            (self.created()["AssetType"], self.created()["URL"]), ("Audio", "https://cdn.example/voice.MP3")
        )

    async def test_missing_credentials_point_to_settings(self):
        self.client.asset_credentials = None
        with self.assertRaises(Exception) as ctx:
            await self.create(
                nodes_assets.BytePlusCreateImageAsset, image_url="https://cdn.example/a.png", group_id="g1"
            )
        self.assertIn("Settings > BytePlus", str(ctx.exception))
        self.assertIn("BYTEPLUS_ACCESS_KEY", str(ctx.exception))

    async def test_upload_helpers_map_errors(self):
        import comfy.model_management as mm

        self._patches[2].stop()
        self._patches[3].stop()
        try:

            async def failing_file_upload(*_args, **_kwargs):
                raise RuntimeError("401 Unauthorized")

            async def failing_video_upload(*_args, **_kwargs):
                raise RuntimeError("401 Unauthorized")

            fake_util = types.ModuleType("comfy_api_nodes.util")
            fake_util.upload_file_to_comfyapi = failing_file_upload
            fake_util.upload_video_to_comfyapi = failing_video_upload
            with mock.patch.dict(sys.modules, {"comfy_api_nodes.util": fake_util}):
                with self.assertRaises(Exception) as ctx:
                    await nodes_assets.upload_asset_audio(object, b"RIFF")
                self.assertIn("audio_url", str(ctx.exception))
                with self.assertRaises(Exception) as ctx:
                    await nodes_assets.upload_asset_video(object, FakeVideo())
                self.assertIn("video_url", str(ctx.exception))

                async def interrupted(*_args, **_kwargs):
                    raise mm.InterruptProcessingException()

                fake_util.upload_file_to_comfyapi = interrupted
                with self.assertRaises(mm.InterruptProcessingException):
                    await nodes_assets.upload_asset_audio(object, b"RIFF")
            with mock.patch.dict(sys.modules, {"comfy_api_nodes.util": None}):
                with self.assertRaises(Exception) as ctx:
                    await nodes_assets.upload_asset_audio(object, b"RIFF")
                self.assertIn("audio_url", str(ctx.exception))
        finally:
            self._patches[2].start()
            self._patches[3].start()

    def test_comfy_file_upload_signature_matches_comfyui(self):
        import inspect

        try:
            from comfy_api_nodes.util import upload_file_to_comfyapi
        except Exception as e:  # pragma: no cover - depends on the ComfyUI checkout
            self.skipTest(f"comfy_api_nodes unavailable: {e}")
        inspect.signature(upload_file_to_comfyapi).bind(object, io.BytesIO(b""), "a.wav", "audio/wav", wait_label=None)


if __name__ == "__main__":
    unittest.main()
