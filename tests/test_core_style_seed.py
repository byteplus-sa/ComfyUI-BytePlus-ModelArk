"""
Seed LLM (BytePlusSeed) and Seed Audio (BytePlusSeedAudio): the UI shape of
ComfyUI core's ByteDanceSeedNode / ByteDanceSeedAudioNode, this pack's
requests, core's validations, and the example workflows.

Needs a ComfyUI checkout and a Python env with torch and the BytePlus SDK:
  COMFYUI_ROOT=/path/to/ComfyUI python -m unittest tests.test_core_style_seed
"""

import asyncio
import base64
import importlib
import io
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.support import (
    COMFY_ROOT,
    PACKAGE_NAME,
    PLUGIN_ROOT,
    assert_matches_sdk as sdk_accepts,
    isolate_credentials,
    requires_comfyui,
)

WORKFLOW_DIR = os.path.join(PLUGIN_ROOT, "example_workflows")
SEED_MAX = 2147483647
SEED_TOOLTIP = "Seed controls whether the node should re-run; results are non-deterministic regardless of seed."

if COMFY_ROOT:
    from comfy_api.latest import io as comfy_io

    constants = importlib.import_module(f"{PACKAGE_NAME}.nodes.constants")
    models_config = importlib.import_module(f"{PACKAGE_NAME}.nodes.models_config")
    nodes_shared = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_shared")
    nodes_seed = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_seed")
    nodes_speech = importlib.import_module(f"{PACKAGE_NAME}.nodes.nodes_speech")
    speech_api = importlib.import_module(f"{PACKAGE_NAME}.nodes.speech_api")
    audio_utils = importlib.import_module(f"{PACKAGE_NAME}.nodes.audio_utils")
    voices = importlib.import_module(f"{PACKAGE_NAME}.nodes.seed_speech_voices")
    BytePlusException = nodes_shared.BytePlusException


# --- schema helpers ---------------------------------------------------------


def setUpModule():
    if COMFY_ROOT:
        unittest.addModuleCleanup(isolate_credentials())


def ordered(inputs):
    """Frontend order: required inputs first, then optional ones, each in schema order."""
    return [i for i in inputs if not i.optional] + [i for i in inputs if i.optional]


def workflow_input_names(inputs, selections, prefix=""):
    """
    Input names as saved in workflow JSON: DynamicCombo children follow their
    combo as '<combo>.<child>', Autogrow shows its first slot '<id>.<name>'.
    """
    names = []
    for item in ordered(inputs):
        name = prefix + item.id
        if isinstance(item, comfy_io.DynamicCombo.Input):
            names.append(name)
            option = next(o for o in item.options if o.key == selections[item.id])
            names += workflow_input_names(option.inputs, selections, prefix=name + ".")
        elif isinstance(item, comfy_io.Autogrow.Input):
            names.append(f"{name}.{item.template.names[0]}")
        else:
            names.append(name)
    return names


def flat_inputs(inputs, selections, prefix=""):
    """{workflow name: Input} for the selected DynamicCombo options."""
    found = {}
    for item in inputs:
        name = prefix + item.id
        found[name] = item
        if isinstance(item, comfy_io.DynamicCombo.Input):
            option = next(o for o in item.options if o.key == selections[item.id])
            found.update(flat_inputs(option.inputs, selections, prefix=name + "."))
    return found


def by_id(inputs):
    return {item.id: item for item in inputs}


def option_children(schema_input, key):
    option = next(o for o in schema_input.options if o.key == key)
    return [i.id for i in ordered(option.inputs)]


def load_workflow(name):
    with open(os.path.join(WORKFLOW_DIR, name), encoding="utf-8") as f:
        return json.load(f)


def sine_audio(seconds=1.0, sample_rate=24000, channels=1):
    import math

    import torch

    t = torch.arange(int(seconds * sample_rate)) / sample_rate
    wave = 0.5 * torch.sin(2 * math.pi * 440 * t)
    return {"waveform": wave.repeat(channels, 1)[None], "sample_rate": sample_rate}


# --- Seed LLM -----------------------------------------------------------------


@requires_comfyui
class SeedSchemaTests(unittest.TestCase):
    def setUp(self):
        self.schema = nodes_seed.BytePlusSeed.define_schema()
        self.inputs = by_id(self.schema.inputs)

    def test_matches_core_llm_node_live(self):
        """Core's inputs, compared with core's live ByteDanceSeedNode (so a core change fails here)."""
        try:
            core = importlib.import_module("comfy_api_nodes.nodes_bytedance_llm")
        except Exception as e:  # pragma: no cover - depends on the ComfyUI checkout
            self.skipTest(f"core ByteDance LLM node unavailable: {e}")
        theirs = core.ByteDanceSeedNode.GET_NODE_INFO_V1()
        ours = nodes_seed.BytePlusSeed.GET_NODE_INFO_V1()
        # Core's inputs in core's order; this pack's extras after them.
        self.assertEqual(ours["input_order"]["required"], theirs["input_order"]["required"])
        core_optional = theirs["input_order"].get("optional", [])
        ours_optional = ours["input_order"].get("optional", [])
        self.assertEqual(ours_optional[:3], ["images", "videos", "audios"])
        positions = [ours_optional.index(name) for name in core_optional]
        self.assertEqual(positions, sorted(positions))
        our_inputs = {**ours["input"]["required"], **ours["input"].get("optional", {})}
        for section in ("required", "optional"):
            for name, spec in (theirs["input"].get(section) or {}).items():
                with self.subTest(input=name):
                    mine = our_inputs[name]
                    self.assertEqual(mine[0], spec[0])
                    if name == "model":
                        continue  # compared option by option below
                    # Ours may spell out defaults (step 1, display "number"); core's keys must match.
                    for key, value in (spec[1] if len(spec) > 1 else {}).items():
                        self.assertEqual(mine[1].get(key), value, f"{name}.{key}")
        core_options = theirs["input"]["required"]["model"][1]["options"]
        our_options = {o["key"]: o["inputs"] for o in our_inputs["model"][1]["options"]}
        # Core's labels first (core's first is the default), then this pack's models.
        self.assertEqual(list(our_options)[: len(core_options)], [o["key"] for o in core_options])
        for option in core_options:
            for section in ("required", "optional"):
                core_children = {
                    name: spec
                    for name, spec in (option["inputs"].get(section) or {}).items()
                    if name not in {"images", "videos"}
                }
                mine = our_options[option["key"]].get(section) or {}
                with self.subTest(model=option["key"], section=section):
                    # Core's children in core's order (this pack may add inputs after them).
                    self.assertEqual(list(mine)[: len(core_children)], list(core_children))
                    for child, child_spec in core_children.items():
                        self.assertEqual(mine[child], child_spec, f"{option['key']}.{child}")
        self.assertEqual(ours["output"][:1], theirs["output"])
        self.assertEqual(ours["output_node"], theirs["output_node"])
        self.assertEqual(
            nodes_seed.BytePlusSeed.define_schema().essentials_category,
            core.ByteDanceSeedNode.define_schema().essentials_category,
        )

    def test_registered_and_named_like_core(self):
        self.assertIn(nodes_seed.BytePlusSeed, nodes_seed.NODES)
        self.assertEqual(self.schema.node_id, "BytePlusSeed")
        # Renamed from "BytePlus Seed" now that DeepSeek and GLM are listed; the node ID is unchanged
        # so saved workflows load, and the old names stay searchable.
        self.assertEqual(self.schema.display_name, "BytePlus LLM")
        self.assertIn("BytePlus Seed", self.schema.search_aliases)
        self.assertFalse(self.schema.is_api_node)

    def test_input_order_core_then_extras(self):
        self.assertEqual(
            [i.id for i in ordered(self.schema.inputs)],
            [
                "prompt",
                "model",
                "seed",
                "images",
                "videos",
                "audios",
                "system_prompt",
                "detail",
                "fps",
                "reasoning_mode",
                "reasoning_effort",
                "turns",
                "stream",
                "file_expire_seconds",
            ],
        )
        for name in ("detail", "fps", "reasoning_mode", "reasoning_effort", "turns", "stream", "file_expire_seconds"):
            with self.subTest(extra=name):
                self.assertTrue(self.inputs[name].optional)
                self.assertTrue(self.inputs[name].advanced)

    def test_input_modalities_per_model(self):
        # Checked live: all six take text, images and videos; only Seed 2.0 Lite and Mini hear audio.
        # Media sockets stay stable across models; execute rejects unsupported audio.
        self.assertEqual(models_config.SEED_LLM_AUDIO_MODELS, ("Seed 2.0 Lite", "Seed 2.0 Mini"))
        for option in self.inputs["model"].options:
            with self.subTest(model=option.key):
                children = by_id(option.inputs)
                self.assertFalse({"images", "videos", "audios"} & children.keys())
        audios = self.inputs["audios"]
        self.assertEqual(audios.template.names, [f"audio_{i}" for i in range(1, 5)])
        self.assertEqual(audios.template.min, 0)
        self.assertIsInstance(audios.template.input, comfy_io.Audio.Input)

    def test_reasoning_effort_options_include_max(self):
        effort = self.inputs["reasoning_effort"]
        self.assertEqual(effort.options, ["minimal", "low", "medium", "high", "max"])
        self.assertEqual(effort.default, "medium")

    def test_core_inputs(self):
        prompt = self.inputs["prompt"]
        self.assertEqual((prompt.default, prompt.multiline, prompt.optional), ("", True, False))
        self.assertEqual(prompt.tooltip, "Text input to the model.")
        images = self.inputs["images"]
        self.assertTrue(images.optional)
        self.assertEqual(images.template.names, [f"image_{i}" for i in range(1, 21)])
        videos = self.inputs["videos"]
        self.assertTrue(videos.optional)
        self.assertEqual(videos.template.names, [f"video_{i}" for i in range(1, 5)])
        seed = self.inputs["seed"]
        self.assertEqual((seed.default, seed.min, seed.max), (0, 0, SEED_MAX))
        self.assertTrue(seed.control_after_generate)
        self.assertEqual(seed.tooltip, SEED_TOOLTIP)
        system = self.inputs["system_prompt"]
        self.assertEqual((system.default, system.multiline, system.optional, system.advanced), ("", True, True, True))
        self.assertEqual(system.tooltip, "Foundational instructions that dictate the model's behavior.")

    def test_model_options_and_children(self):
        model = self.inputs["model"]
        self.assertIsInstance(model, comfy_io.DynamicCombo.Input)
        keys = [o.key for o in model.options]
        self.assertEqual(keys[:3], ["Seed 2.0 Pro", "Seed 2.0 Lite", "Seed 2.0 Mini"])
        # Seed 1.8 / 1.6 / 1.6 Flash are deprecated by BytePlus (shut down on 2026-11-11).
        self.assertEqual(
            keys,
            [
                "Seed 2.0 Pro",
                "Seed 2.0 Lite",
                "Seed 2.0 Mini",
                "Seed 2.1 Turbo",
                "DeepSeek V4.1 Flash",
                "GLM 5.3 Flash",
            ],
        )
        for key in keys:
            with self.subTest(model=key):
                option = next(o for o in model.options if o.key == key)
                self.assertEqual([i.id for i in option.inputs], ["temperature"])
                images, videos = self.inputs["images"], self.inputs["videos"]
                temperature = option.inputs[0]
                self.assertEqual(images.template.names, [f"image_{i}" for i in range(1, 21)])
                self.assertEqual(images.template.min, 0)
                self.assertEqual(videos.template.names, [f"video_{i}" for i in range(1, 5)])
                self.assertEqual(
                    (temperature.default, temperature.min, temperature.max, temperature.step, temperature.advanced),
                    (1.0, 0.0, 2.0, 0.01, True),
                )

    def test_byteplus_model_ids(self):
        self.assertEqual(
            models_config.SEED_LLM_MODEL_MAP,
            {
                "Seed 2.0 Pro": "seed-2-0-pro-260328",
                "Seed 2.0 Lite": "seed-2-0-lite-260428",
                "Seed 2.0 Mini": "seed-2-0-mini-260428",
                "Seed 2.1 Turbo": "dola-seed-2-1-turbo-260628",
                "DeepSeek V4.1 Flash": "deepseek-v4-1-flash-260910",
                "GLM 5.3 Flash": "glm-5-3-flash-260828",
            },
        )
        # Every current model accepts reasoning.effort (Seed 1.6 Flash was the last that did not).
        self.assertEqual(models_config.SEED_LLM_NO_REASONING_EFFORT, ())

    def test_outputs(self):
        outputs = self.schema.outputs
        self.assertEqual([o.io_type for o in outputs], ["STRING", "STRING"])
        self.assertIsNone(outputs[0].display_name)  # core's unnamed STRING output
        self.assertEqual(outputs[1].display_name, "raw_json")


class FakeResponses:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def create(self, **kwargs):
        from byteplussdkarkruntime.resources.responses.responses import Responses

        sdk_accepts(Responses.create, kwargs)
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        return SimpleNamespace(id=reply.get("id"), model_dump=lambda reply=reply: reply)


class FakeVideo:
    def __init__(self, data=b"fake mp4 bytes"):
        self.data = data
        self.formats = []

    def save_to(self, path, format=None, **_kwargs):
        self.formats.append(format)
        with open(path, "wb") as f:
            f.write(self.data)


def reply(text="An answer.", response_id="resp-1", **extra):
    return {
        "id": response_id,
        "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]},
        ],
        **extra,
    }


@requires_comfyui
class SeedRequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.uploads = []

        async def fake_upload(client, path, fps=None, expire_seconds=604800, model=None):
            with open(path, "rb") as f:
                head = f.read(3)
            self.uploads.append({"path": path, "fps": fps, "expire": expire_seconds, "head": head, "model": model})
            return f"file-{len(self.uploads)}"

        self._old = (nodes_seed.upload_file_to_ark, nodes_seed._media_staging_parent, nodes_seed.workflow_client_id)
        nodes_seed.upload_file_to_ark = fake_upload
        nodes_seed._media_staging_parent = lambda: self.tmp.name
        self.session = "seed-session"
        nodes_seed.workflow_client_id = lambda: self.session
        nodes_seed.SEED_LAST_RESPONSES.clear()
        nodes_seed.BytePlusSeed.hidden = SimpleNamespace(unique_id="7", prompt={})

    def tearDown(self):
        nodes_seed.upload_file_to_ark, nodes_seed._media_staging_parent, nodes_seed.workflow_client_id = self._old
        nodes_seed.SEED_LAST_RESPONSES.clear()
        delattr(nodes_seed.BytePlusSeed, "hidden")
        self.tmp.cleanup()

    def client(self, *replies, api_key="ark-key", region="ap-southeast-1"):
        responses = FakeResponses(replies)
        return SimpleNamespace(api_key=api_key, region=region, ark=SimpleNamespace(responses=responses)), responses

    async def run_node(self, client, prompt="Describe it.", model=None, **kwargs):
        model = dict(model or {"model": "Seed 2.0 Pro", "temperature": 1.0})
        media = {key: model.pop(key) for key in ("images", "videos", "audios") if key in model}
        return (await nodes_seed.BytePlusSeed.execute(client, prompt, model, 0, **media, **kwargs)).result

    async def test_unsupported_audio_fails_before_upload_or_billing(self):
        client, responses = self.client(reply())
        for label in models_config.SEED_LLM_MODEL_MAP:
            if label in models_config.SEED_LLM_AUDIO_MODELS:
                continue
            with self.subTest(model=label), self.assertRaisesRegex(BytePlusException, "not supported"):
                await self.run_node(client, model={"model": label}, audios={"audio_1": sine_audio()})
        self.assertEqual(self.uploads, [])
        self.assertEqual(responses.calls, [])

    async def test_request_matches_core_payload_with_media(self):
        import torch

        client, responses = self.client(reply("A red square."))
        video = FakeVideo()
        text, raw = await self.run_node(
            client,
            "What is shown?",
            {
                "model": "Seed 2.0 Lite",
                "temperature": 0.3,
                "images": {"image_1": torch.zeros((2, 16, 16, 3)), "image_2": torch.ones((1, 8, 8, 3))},
                "videos": {"video_1": video},
            },
            system_prompt="Answer in one sentence.",
            detail="low",
            fps=2.0,
            file_expire_seconds=86400,
        )
        self.assertEqual(text, "A red square.")
        self.assertEqual(json.loads(raw)["id"], "resp-1")
        (call,) = responses.calls
        self.assertEqual(call["model"], "seed-2-0-lite-260428")
        self.assertEqual(call["instructions"], "Answer in one sentence.")
        self.assertEqual(call["temperature"], 0.3)
        self.assertIs(call["store"], False)  # like core: single-turn responses are not stored
        self.assertIs(call["stream"], False)
        self.assertNotIn("previous_response_id", call)
        self.assertNotIn("thinking", call)  # reasoning_mode auto: model default
        self.assertEqual(call["reasoning"], {"effort": "medium"})
        self.assertEqual(
            call["input"],
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_image", "file_id": "file-1", "detail": "low"},
                        {"type": "input_image", "file_id": "file-2", "detail": "low"},
                        {"type": "input_image", "file_id": "file-3", "detail": "low"},
                        {"type": "input_video", "file_id": "file-4"},
                        {"type": "input_text", "text": "What is shown?"},
                    ],
                }
            ],
        )
        # Every image of each batch is uploaded as JPEG; videos as MP4 with the fps.
        self.assertEqual([u["head"] for u in self.uploads[:3]], [b"\xff\xd8\xff"] * 3)
        self.assertEqual([u["fps"] for u in self.uploads], [None, None, None, 2.0])
        # Videos are preprocessed with the frame-sampling strategy of the model used.
        self.assertEqual(self.uploads[-1]["model"], "seed-2-0-lite-260428")
        self.assertEqual({u["expire"] for u in self.uploads}, {86400})
        self.assertTrue(self.uploads[3]["path"].endswith(".mp4"))
        self.assertTrue(all(not os.path.exists(entry["path"]) for entry in self.uploads))
        from comfy_api.latest import Types

        self.assertEqual(video.formats, [Types.VideoContainer.MP4])

    async def test_text_only_request_omits_instructions_and_media(self):
        client, responses = self.client(reply())
        await self.run_node(client, model={"model": "Seed 2.0 Pro", "temperature": 1.0, "images": {}, "videos": {}})
        call = responses.calls[0]
        self.assertNotIn("instructions", call)
        self.assertEqual(call["model"], "seed-2-0-pro-260328")
        self.assertEqual(call["input"][0]["content"], [{"type": "input_text", "text": "Describe it."}])
        self.assertEqual(self.uploads, [])

    async def test_deepseek_and_glm_take_images_and_video_like_seed(self):
        import torch

        for label, model_id in (
            ("DeepSeek V4.1 Flash", "deepseek-v4-1-flash-260910"),
            ("GLM 5.3 Flash", "glm-5-3-flash-260828"),
        ):
            with self.subTest(model=label):
                self.uploads.clear()
                client, responses = self.client(reply("A red square."))
                await self.run_node(
                    client,
                    "What is shown?",
                    {
                        "model": label,
                        "temperature": 1.0,
                        "images": {"image_1": torch.zeros((1, 16, 16, 3))},
                        "videos": {"video_1": FakeVideo()},
                    },
                    fps=2.0,
                )
                (call,) = responses.calls
                self.assertEqual(call["model"], model_id)
                self.assertEqual(
                    call["input"],
                    [
                        {
                            "role": "user",
                            "content": [
                                {"type": "input_image", "file_id": "file-1", "detail": "high"},
                                {"type": "input_video", "file_id": "file-2"},
                                {"type": "input_text", "text": "What is shown?"},
                            ],
                        }
                    ],
                )
                self.assertEqual(call["reasoning"], {"effort": "medium"})
                # The video is preprocessed with this model's frame-sampling strategy.
                self.assertEqual(self.uploads[-1]["model"], model_id)

    async def test_audio_clips_are_sent_as_wav_input_audio_after_images_and_videos(self):
        import torch

        for label in ("Seed 2.0 Lite", "Seed 2.0 Mini"):
            with self.subTest(model=label):
                self.uploads.clear()
                client, responses = self.client(reply("pineapple, avocado"))
                await self.run_node(
                    client,
                    "List the words.",
                    {
                        "model": label,
                        "temperature": 1.0,
                        "images": {"image_1": torch.zeros((1, 8, 8, 3))},
                        "videos": {"video_1": FakeVideo()},
                        # A speech-style clip and a stereo 44.1 kHz one, as Load Audio gives them.
                        "audios": {"audio_1": sine_audio(1.0, 16000, 1), "audio_2": sine_audio(0.5, 44100, 2)},
                    },
                )
                (call,) = responses.calls
                self.assertEqual(
                    call["input"],
                    [
                        {
                            "role": "user",
                            "content": [
                                {"type": "input_image", "file_id": "file-1", "detail": "high"},
                                {"type": "input_video", "file_id": "file-2"},
                                {"type": "input_audio", "file_id": "file-3"},
                                {"type": "input_audio", "file_id": "file-4"},
                                {"type": "input_text", "text": "List the words."},
                            ],
                        }
                    ],
                )
                audio_uploads = self.uploads[2:]
                # 16-bit PCM WAV through the Files API, no video preprocessing.
                self.assertEqual([u["head"] for u in audio_uploads], [b"RIF"] * 2)
                self.assertTrue(all(u["path"].endswith(".wav") for u in audio_uploads))
                self.assertEqual([u["fps"] for u in audio_uploads], [None, None])

    async def test_no_audio_input_means_no_input_audio_item(self):
        client, responses = self.client(reply())
        await self.run_node(client, model={"model": "Seed 2.0 Lite", "temperature": 1.0, "audios": {}})
        self.assertEqual(responses.calls[0]["input"][0]["content"], [{"type": "input_text", "text": "Describe it."}])
        self.assertEqual(self.uploads, [])

    async def test_numbered_media_order_is_independent_of_serialization(self):
        import itertools
        import wave

        import torch
        from PIL import Image

        async def identify_file(client, path, **kwargs):
            if path.endswith(".jpg"):
                with Image.open(path) as image:
                    return f"image-{image.width}"
            if path.endswith(".wav"):
                with wave.open(path, "rb") as audio:
                    return f"audio-{audio.getnframes()}"
            with open(path, "rb") as file:
                return file.read().decode()

        nodes_seed.upload_file_to_ark = identify_file
        for order in itertools.permutations((1, 2, 3)):
            with self.subTest(order=order):
                client, responses = self.client(reply())
                await self.run_node(
                    client,
                    model={"model": "Seed 2.0 Mini"},
                    images={f"image_{i if i < 3 else 10}": torch.zeros((1, 8, i, 3)) for i in order},
                    videos={f"video_{i}": FakeVideo(f"video-{i}".encode()) for i in order},
                    audios={f"audio_{i}": sine_audio(0.01 * i, 8000) for i in order},
                )
                content = responses.calls[0]["input"][0]["content"]
                self.assertEqual(
                    [item["file_id"] for item in content if "file_id" in item],
                    [
                        "image-1",
                        "image-2",
                        "image-3",
                        "video-1",
                        "video-2",
                        "video-3",
                        "audio-80",
                        "audio-160",
                        "audio-240",
                    ],
                )

    async def test_malformed_media_group_fails_before_billing(self):
        client, responses = self.client(reply())
        for group in ("images", "videos", "audios"):
            with self.subTest(group=group), self.assertRaisesRegex(BytePlusException, group):
                await self.run_node(client, model={"model": "Seed 2.0 Mini"}, **{group: ["invalid"]})
        self.assertEqual((self.uploads, responses.calls), ([], []))

    async def test_audio_limits(self):
        client, _responses = self.client(reply())
        too_many = {f"audio_{i}": sine_audio(0.1) for i in range(1, 6)}
        with self.assertRaisesRegex(BytePlusException, "Up to 4 audio clips"):
            await self.run_node(client, model={"model": "Seed 2.0 Mini", "temperature": 1.0, "audios": too_many})
        old = nodes_seed.SEED_LLM_MAX_AUDIO_SECONDS
        nodes_seed.SEED_LLM_MAX_AUDIO_SECONDS = 60  # one minute for the test: two 40 s clips are too long
        try:
            long_clips = {"audio_1": sine_audio(40.0, 8000), "audio_2": sine_audio(40.0, 8000)}
            with self.assertRaisesRegex(BytePlusException, r"total 1\.3 minutes.*at most 1 minutes"):
                await self.run_node(client, model={"model": "Seed 2.0 Lite", "temperature": 1.0, "audios": long_clips})
        finally:
            nodes_seed.SEED_LLM_MAX_AUDIO_SECONDS = old
        self.assertEqual(self.uploads, [])

    async def test_max_effort_is_sent_for_every_model(self):
        # The API accepts reasoning.effort "max" on every listed model, so it is not gated per model.
        for label in models_config.SEED_LLM_UI_OPTIONS:
            with self.subTest(model=label):
                client, responses = self.client(reply())
                await self.run_node(
                    client, model={"model": label, "temperature": 1.0}, reasoning_mode="enabled", reasoning_effort="max"
                )
                (call,) = responses.calls
                self.assertEqual(call["thinking"], {"type": "enabled"})
                self.assertEqual(call["reasoning"], {"effort": "max"})
                # Thinking off sends no effort at all, whatever the effort widget says.
                client, responses = self.client(reply())
                await self.run_node(
                    client,
                    model={"model": label, "temperature": 1.0},
                    reasoning_mode="disabled",
                    reasoning_effort="max",
                )
                self.assertNotIn("reasoning", responses.calls[0])

    async def test_reasoning_options(self):
        cases = [
            ("Seed 2.1 Turbo", "enabled", "high", {"type": "enabled"}, {"effort": "high"}),
            ("Seed 2.0 Mini", "disabled", "high", {"type": "disabled"}, None),
            ("Seed 2.0 Pro", "enabled", "low", {"type": "enabled"}, {"effort": "low"}),
            ("Seed 2.0 Lite", "auto", "minimal", None, {"effort": "minimal"}),
            ("DeepSeek V4.1 Flash", "enabled", "medium", {"type": "enabled"}, {"effort": "medium"}),
            ("GLM 5.3 Flash", "disabled", "high", {"type": "disabled"}, None),
        ]
        for label, mode, effort, thinking, reasoning in cases:
            with self.subTest(model=label, mode=mode):
                client, responses = self.client(reply())
                await self.run_node(
                    client, model={"model": label, "temperature": 1.0}, reasoning_mode=mode, reasoning_effort=effort
                )
                call = responses.calls[0]
                self.assertEqual(call["model"], models_config.SEED_LLM_MODEL_MAP[label])
                self.assertEqual(call.get("thinking"), thinking)
                self.assertEqual(call.get("reasoning"), reasoning)

    async def test_multi_turn_continues_with_prompt_only(self):
        import torch

        client, responses = self.client(reply("First.", "resp-a"), reply("Second.", "resp-b"), reply("New.", "resp-c"))
        model = {"model": "Seed 2.0 Pro", "temperature": 1.0, "images": {"image_1": torch.zeros((1, 8, 8, 3))}}
        await self.run_node(client, "Look.", model, turns=2, system_prompt="Be brief.")
        await self.run_node(client, "And now?", model, turns=2, system_prompt="Be brief.")
        first, second = responses.calls
        self.assertNotIn("store", first)  # stored so the next turn can continue it
        self.assertNotIn("previous_response_id", first)
        self.assertEqual(second["previous_response_id"], "resp-a")
        self.assertEqual(second["instructions"], "Be brief.")  # instructions are not carried over
        self.assertEqual(second["input"][0]["content"], [{"type": "input_text", "text": "And now?"}])
        self.assertEqual(len(self.uploads), 1)
        # turns=1 starts over and forgets the conversation
        await self.run_node(client, "Fresh.", model, turns=1)
        self.assertNotIn("previous_response_id", responses.calls[2])
        self.assertNotIn((self.session, "7"), nodes_seed.SEED_LAST_RESPONSES)

    async def test_invalid_linked_controls_stop_before_upload_or_billing(self):
        for name, invalid in {
            "turns": (0, 11, True, 1.5),
            "fps": (0.19, 5.01, False),
            "temperature": (-0.01, 2.01, True),
        }.items():
            for value in (*invalid, float("inf"), float("nan"), "invalid"):
                with self.subTest(name=name, value=value):
                    client, responses = self.client(reply())
                    params = {"model": "Seed 2.0 Mini", "videos": {"video_1": FakeVideo()}}
                    controls = {name: value}
                    if name == "temperature":
                        params.update(controls)
                        controls = {}
                    with self.assertRaisesRegex(BytePlusException, name):
                        await self.run_node(client, model=params, **controls)
                    self.assertEqual(self.uploads, [])
                    self.assertEqual(responses.calls, [])

    async def test_linked_turn_limits_and_media_bounds(self):
        for turns, fps, temp in ((None, 0.2, 0.0), ("1", 5.0, 2.0), (10, 1.0, 1.5)):
            client, responses = self.client(reply())
            model = {"model": "Seed 2.0 Mini", "temperature": temp, "videos": {"video_1": FakeVideo()}}
            await self.run_node(client, model=model, turns=turns, fps=fps)
            self.assertEqual(self.uploads[-1]["fps"], fps)
            self.assertEqual(responses.calls[0]["temperature"], temp)

    async def test_turns_limits_the_conversation_length(self):
        client, responses = self.client(*[reply(f"R{i}", f"resp-{i}") for i in range(1, 8)])
        for _ in range(7):
            await self.run_node(client, turns=3)
        previous = [call.get("previous_response_id") for call in responses.calls]
        # Three turns per conversation, then a new one: 3 behaves differently from 2 or 10.
        self.assertEqual(previous, [None, "resp-1", "resp-2", None, "resp-4", "resp-5", None])
        self.assertEqual(nodes_seed.SEED_LAST_RESPONSES[(self.session, "7")]["turn"], 1)

    async def test_raising_turns_continues_the_current_conversation(self):
        client, responses = self.client(*[reply(f"R{i}", f"resp-{i}") for i in range(1, 5)])
        await self.run_node(client, turns=2)
        await self.run_node(client, turns=2)
        await self.run_node(client, turns=4)  # third turn of the same conversation
        await self.run_node(client, turns=2)  # already past 2 turns: a new conversation
        previous = [call.get("previous_response_id") for call in responses.calls]
        self.assertEqual(previous, [None, "resp-1", "resp-2", None])

    async def test_conversation_is_scoped_to_key(self):
        client_a, responses_a = self.client(reply("A", "resp-a"))
        client_b, responses_b = self.client(reply("B", "resp-b"), api_key="other-key")
        await self.run_node(client_a, turns=2)
        await self.run_node(client_b, turns=2)
        self.assertNotIn("previous_response_id", responses_b.calls[0])

    async def test_conversation_is_scoped_to_workflow_session(self):
        client, responses = self.client(reply("A", "resp-a"), reply("B", "resp-b"), reply("A again", "resp-c"))
        await self.run_node(client, turns=2)
        self.session = "other-session"
        await self.run_node(client, turns=2)
        self.session = "seed-session"
        await self.run_node(client, turns=2)
        self.assertEqual([call.get("previous_response_id") for call in responses.calls], [None, None, "resp-a"])

    async def test_single_user_loopback_supports_sessionless_conversations(self):
        client, responses = self.client(reply("A", "resp-a"), reply("B", "resp-b"))
        self.session = None
        with mock.patch.object(nodes_seed, "is_local_single_user", return_value=True):
            await self.run_node(client, turns=2)
            await self.run_node(client, turns=2)
        self.assertEqual(responses.calls[1]["previous_response_id"], "resp-a")

    async def test_shared_conversations_are_rejected_before_submission_even_with_client_id(self):
        client, responses = self.client(reply("A", "resp-a"))
        with mock.patch.object(nodes_seed, "is_local_single_user", return_value=False):
            with self.assertRaisesRegex(BytePlusException, "require a single-user ComfyUI server"):
                await self.run_node(client, turns=2)
        self.assertEqual(responses.calls, [])

    async def test_conversation_is_scoped_to_model(self):
        # DeepSeek and GLM share the combo with Seed: switching models starts a new conversation.
        client, responses = self.client(reply("A", "resp-a"), reply("B", "resp-b"))
        await self.run_node(client, model={"model": "Seed 2.0 Pro", "temperature": 1.0}, turns=2)
        await self.run_node(client, model={"model": "GLM 5.3 Flash", "temperature": 1.0}, turns=2)
        self.assertNotIn("previous_response_id", responses.calls[1])

    async def test_output_text_joins_blocks_and_errors_raise(self):
        joined = {
            "id": "r",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Line 1"}, {"type": "output_text", "text": "Line 2"}],
                }
            ],
        }
        client, _ = self.client(joined)
        text, _ = await self.run_node(client)
        self.assertEqual(text, "Line 1\nLine 2")

        bad_replies = [
            {"id": "r", "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "No."}]}]},
            {"id": "r", "error": {"code": "InvalidParameter", "message": "bad"}, "output": []},
            {"id": "r", "output": []},
        ]
        for bad in bad_replies:
            with self.subTest(reply=bad):
                client, _ = self.client(bad)
                with self.assertRaisesRegex(BytePlusException, r"^\[BytePlus\] "):
                    await self.run_node(client)

    async def test_only_complete_answers_can_continue_a_conversation(self):
        for details in ({"reason": "max_output_tokens"}, {"content_filter": {"type": "filtered"}}):
            client, responses = self.client(reply("Partial.", status=None, incomplete_details=details))
            with self.subTest(details=details), self.assertRaises(BytePlusException):
                await self.run_node(client, turns=2)
            self.assertFalse(nodes_seed.SEED_LAST_RESPONSES)
        for status in ("failed", "incomplete", "in_progress"):
            for item in (False, True):
                data = reply("Partial text.", "resp-partial", status="completed")
                (data["output"][-1] if item else data)["status"] = status
                client, responses = self.client(data)
                with self.subTest(status=status, item=item):
                    with self.assertRaises(BytePlusException):
                        await self.run_node(client, turns=2)
                    self.assertEqual(len(responses.calls), 1)
                    self.assertFalse(nodes_seed.SEED_LAST_RESPONSES)

    async def test_completed_stream_preserves_full_text_despite_missing_deltas_or_a_late_reset(self):
        class Completed:
            response = SimpleNamespace(model_dump=lambda: reply("Finished.", status="completed"))

        def stream():
            yield Completed()
            raise ConnectionResetError("after completion")

        client, responses = self.client()
        responses.create = mock.Mock(return_value=stream())
        with mock.patch(f"{PACKAGE_NAME}.nodes.executor.ResponseCompletedEvent", Completed):
            text, raw = await self.run_node(client, stream=True)
        self.assertEqual(text, "Finished.")
        self.assertEqual(nodes_seed.response_text(json.loads(raw)), text)
        responses.create.assert_called_once()

    async def test_missing_response_id_cannot_replay_an_older_answer(self):
        client, responses = self.client(reply("First."), reply("Second.", None), reply("Third."))
        for expected in ("First.", "Second.", "Third."):
            text, _ = await self.run_node(client, turns=3)
            self.assertEqual(text, expected)
        self.assertEqual([q.get("previous_response_id") for q in responses.calls], [None, "resp-1", None])

    async def test_bad_response_ids_cannot_be_logged_or_reused(self):
        for value in ("ark-key", "bad\nid", "https://example.invalid/result", ["nested"]):
            client, responses = self.client(reply("Text.", value))
            with self.subTest(value=value), mock.patch(f"{PACKAGE_NAME}.nodes.executor.log_msg") as messages:
                with self.assertRaises(BytePlusException) as caught:
                    await self.run_node(client, turns=2)
                self.assertEqual(len(responses.calls), 1)
                self.assertNotIn(str(value), str(caught.exception))
                self.assertNotIn(str(value), str(messages.call_args_list))
                self.assertFalse(nodes_seed.SEED_LAST_RESPONSES)

    async def test_stream_uses_executor_stream(self):
        payloads = []

        class FakeExecutor:
            def __init__(self, client):
                pass

            async def stream_response_task(self, payload, is_single_node=True):
                payloads.append((payload, is_single_node))
                return "Streamed.", json.dumps(reply("Streamed.", "resp-s"))

        old = nodes_seed.BytePlusVisualExecutor
        nodes_seed.BytePlusVisualExecutor = FakeExecutor
        try:
            client, _ = self.client()
            text, raw = await self.run_node(client, stream=True)
        finally:
            nodes_seed.BytePlusVisualExecutor = old
        self.assertEqual(text, "Streamed.")
        self.assertEqual(json.loads(raw)["id"], "resp-s")
        self.assertTrue(payloads[0][1])

    async def test_validation(self):
        import torch

        cases = [
            {"prompt": "   "},
            {"model": {"model": "Seed 9", "temperature": 1.0}},
            {"model": {"model": "Seed 2.0 Pro", "temperature": 1.0, "images": {"image_1": torch.zeros((21, 4, 4, 3))}}},
            {
                "model": {
                    "model": "Seed 2.0 Pro",
                    "temperature": 1.0,
                    "videos": {f"video_{i}": FakeVideo() for i in range(1, 6)},
                }
            },
        ]
        for kwargs in cases:
            with self.subTest(kwargs=list(kwargs)):
                client, responses = self.client(reply())
                with self.assertRaises(BytePlusException):
                    await self.run_node(client, **kwargs)
                self.assertEqual(responses.calls, [])

    async def test_video_conversion_error_is_readable(self):
        class BrokenVideo:
            def save_to(self, *_args, **_kwargs):
                raise ValueError("codec")

        client, _ = self.client(reply())
        with self.assertRaisesRegex(BytePlusException, "video_1"):
            await self.run_node(
                client, model={"model": "Seed 2.0 Pro", "temperature": 1.0, "videos": {"video_1": BrokenVideo()}}
            )
        self.assertEqual(os.listdir(self.tmp.name), [])  # no partial file left behind


# --- Seed Audio -----------------------------------------------------------------


@requires_comfyui
class SeedAudioSchemaTests(unittest.TestCase):
    def setUp(self):
        self.schema = nodes_speech.BytePlusSeedAudio.define_schema()
        self.inputs = by_id(self.schema.inputs)

    def test_same_node_id_and_core_display_name(self):
        self.assertEqual(self.schema.node_id, "BytePlusSeedAudio")
        self.assertEqual(self.schema.display_name, "BytePlus Seed Audio 1.0")

    def test_model_options_leave_out_core_multilingual_alias(self):
        # Checked live 2026-10-18: the API ignores the model name, so core's
        # "seed-audio-1.0-multilingual" would be a second name for the same model.
        self.assertEqual(list(self.inputs["model"].options), ["seed-audio-1.0"])

    def test_input_order_core_then_extras(self):
        self.assertEqual(
            [i.id for i in ordered(self.schema.inputs)],
            [
                "text_prompt",
                "reference_mode",
                "sample_rate",
                "speech_rate",
                "loudness_rate",
                "pitch_rate",
                "seed",
                "reference_audio_1",
                "reference_audio_2",
                "reference_audio_3",
                "reference_image",
                "model",
                "audio_format",
                "enable_subtitle",
                "aigc_watermark",
                "aigc_metadata",
                "content_producer",
                "produce_id",
                "content_propagator",
                "propagate_id",
                "generation_count",
            ],
        )
        for name in (
            "reference_audio_1",
            "reference_audio_2",
            "reference_audio_3",
            "reference_image",
            "generation_count",
            "audio_format",
            "enable_subtitle",
            "aigc_watermark",
            "aigc_metadata",
            "content_producer",
            "produce_id",
            "content_propagator",
            "propagate_id",
        ):
            with self.subTest(extra=name):
                self.assertTrue(self.inputs[name].optional)
                if name.startswith("ref_") or name in {
                    "audio_format",
                    "enable_subtitle",
                    "aigc_watermark",
                    "aigc_metadata",
                    "content_producer",
                    "produce_id",
                    "content_propagator",
                    "propagate_id",
                    "generation_count",
                }:
                    self.assertTrue(self.inputs[name].advanced)

    def test_reference_mode_options(self):
        mode = self.inputs["reference_mode"]
        self.assertIsInstance(mode, comfy_io.DynamicCombo.Input)
        self.assertEqual(
            [o.key for o in mode.options], ["text only", "audio reference", "image reference", "preset voice"]
        )
        self.assertEqual(option_children(mode, "text only"), [])
        self.assertEqual(
            option_children(mode, "audio reference"),
            [
                "ref_audio_1_source",
                "ref_audio_2_source",
                "ref_audio_3_source",
            ],
        )
        self.assertEqual(option_children(mode, "image reference"), ["ref_image_url"])
        self.assertEqual(option_children(mode, "preset voice"), ["preset_voice"])
        audio_option = by_id(next(o for o in mode.options if o.key == "audio reference").inputs)
        for n in (1, 2, 3):
            self.assertEqual(self.inputs[f"reference_audio_{n}"].io_type, "AUDIO")
            self.assertTrue(self.inputs[f"reference_audio_{n}"].optional)
            self.assertTrue(audio_option[f"ref_audio_{n}_source"].advanced)
        image_option = by_id(next(o for o in mode.options if o.key == "image reference").inputs)
        self.assertTrue(self.inputs["reference_image"].optional)
        self.assertTrue(image_option["ref_image_url"].advanced)

    def test_preset_voices_use_byteplus_list(self):
        mode = self.inputs["reference_mode"]
        preset = by_id(next(o for o in mode.options if o.key == "preset voice").inputs)["preset_voice"]
        labels = preset.options
        self.assertEqual(len(labels), len(voices.TTS_2_VOICES))
        self.assertEqual(len(set(labels)), len(labels))
        self.assertEqual(preset.default, labels[0])
        self.assertEqual(labels[0], "Stokie (Female, American English)")
        voice_map = nodes_speech.SEED_AUDIO_VOICE_MAP
        self.assertEqual(voice_map["Stokie (Female, American English)"], "en_female_stokie_uranus_bigtts")
        self.assertEqual(set(voice_map.values()), set(voices.TTS_2_VOICE_IDS))
        for label in labels:
            self.assertRegex(label, r"^[A-Za-z][^()]* \((Female|Male), [A-Za-z ]+\)$")
        # The official list has no name for this voice; the label falls back to the ID.
        self.assertEqual(voice_map["Shane (Male, Korean)"], "ko_male_shane_uranus_bigtts")

    def test_shared_seed_audio_controls_match_official_partner_node(self):
        core = importlib.import_module("comfy_api_nodes.nodes_bytedance")
        theirs = core.ByteDanceSeedAudioNode.GET_NODE_INFO_V1()
        ours = nodes_speech.BytePlusSeedAudio.GET_NODE_INFO_V1()
        self.assertEqual(ours["input_order"]["required"], theirs["input_order"]["required"])
        # The pack keeps the reference sockets visible across mode changes.
        for schema in (ours, theirs):
            self.assertEqual(schema["input"]["required"]["text_prompt"][0], "STRING")
        modes = [schema["input"]["required"]["reference_mode"][1]["options"] for schema in (ours, theirs)]
        self.assertEqual([o["key"] for o in modes[0]], [o["key"] for o in modes[1]])
        for name in ("sample_rate", "speech_rate", "loudness_rate", "pitch_rate", "seed"):
            self.assertEqual(ours["input"]["required"][name], theirs["input"]["required"][name], name)
        self.assertEqual(ours["output"][:1], theirs["output"])
        self.assertEqual(ours["output_node"], theirs["output_node"])

    def test_core_widgets(self):
        sample_rate = self.inputs["sample_rate"]
        self.assertEqual(sample_rate.options, ["8000", "16000", "24000", "32000", "44100", "48000"])
        self.assertEqual(sample_rate.default, "24000")
        for name, low, high in (("speech_rate", -50, 100), ("loudness_rate", -50, 100), ("pitch_rate", -12, 12)):
            item = self.inputs[name]
            self.assertEqual((item.default, item.min, item.max), (0, low, high), name)
        seed = self.inputs["seed"]
        self.assertEqual((seed.default, seed.min, seed.max), (42, 0, SEED_MAX))
        self.assertTrue(seed.control_after_generate)
        self.assertEqual(seed.tooltip, SEED_TOOLTIP)
        model = self.inputs["model"]
        self.assertTrue(model.optional)
        self.assertEqual(model.options, ["seed-audio-1.0"])
        self.assertEqual(model.default, "seed-audio-1.0")

    def test_outputs(self):
        outputs = self.schema.outputs
        self.assertEqual([o.io_type for o in outputs], ["AUDIO", "STRING", "STRING", "FLOAT", "STRING"])
        self.assertEqual([o.display_name for o in outputs], [None, "subtitles_json", "srt", "duration", "url"])
        self.assertTrue(all(o.is_output_list for o in outputs))


class FakeSpeechHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def __call__(self, method, url, headers, body, timeout):
        self.calls.append(SimpleNamespace(method=method, url=url, headers=dict(headers), body=body))
        status, headers_out, payload = self.responses.pop(0)
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload).encode()
        return speech_api.SpeechResponse(status, headers_out, payload)


@requires_comfyui
class SeedAudioRequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._old_send = speech_api._send
        self.client = speech_api.SeedSpeechClient("speech-key-1")

    def tearDown(self):
        speech_api._send = self._old_send

    def serve(self, count=1):
        wav = audio_utils.audio_to_wav_bytes(sine_audio(0.25, 24000))
        payload = {"code": 0, "audio": base64.b64encode(wav).decode(), "duration": 0.25}
        fake = FakeSpeechHTTP([(200, {}, payload)] * count)
        speech_api._send = fake
        return fake

    async def run_node(self, reference_mode, text_prompt="Hello there", **kwargs):
        reference_mode = dict(reference_mode)
        media = {
            key: reference_mode.pop(key)
            for key in ("reference_image", "reference_audio_1", "reference_audio_2", "reference_audio_3")
            if key in reference_mode
        }
        return await nodes_speech.BytePlusSeedAudio.execute(self.client, text_prompt, reference_mode, **media, **kwargs)

    async def test_inactive_media_is_not_silently_ignored(self):
        fake = self.serve()
        with self.assertRaisesRegex(BytePlusException, "not supported"):
            await self.run_node({"reference_mode": "text only"}, reference_audio_1=sine_audio())
        self.assertEqual(fake.calls, [])

    async def test_interrupt_cancels_every_parallel_request(self):
        import comfy.model_management as mm

        started, cancelled = [], []

        async def send(method, url, headers, body, timeout):
            started.append(1)
            number = len(started)
            if number == 1:
                await asyncio.sleep(0.1)
                raise mm.InterruptProcessingException()  # ComfyUI clears the flag: others never see it
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(number)
                raise

        speech_api._send = send
        with self.assertRaises(mm.InterruptProcessingException):
            await asyncio.wait_for(self.run_node({"reference_mode": "text only"}, generation_count=3), 5)
        self.assertEqual(sorted(cancelled), [2, 3])

    async def test_preset_voice_request(self):
        fake = self.serve()
        await self.run_node(
            {"reference_mode": "preset voice", "preset_voice": "Tim (Male, American English)"},
            "@Audio1 says hello.",
            sample_rate="48000",
            speech_rate=20,
            loudness_rate=-10,
            pitch_rate=3,
            seed=7,
        )
        body = fake.calls[0].body
        self.assertEqual(
            body,
            {
                "model": "seed-audio-1.0",
                "text_prompt": "@Audio1 says hello.",
                "references": [{"speaker": "en_male_tim_uranus_bigtts"}],
                "audio_config": {
                    "format": "wav",
                    "sample_rate": 48000,
                    "speech_rate": 20,
                    "loudness_rate": -10,
                    "pitch_rate": 3,
                },
            },
        )
        self.assertNotIn("seed", body)  # like core, seed only re-runs the node
        self.assertNotIn("seed", body["audio_config"])

    async def test_text_only_defaults(self):
        fake = self.serve()
        await self.run_node({"reference_mode": "text only"})
        body = fake.calls[0].body
        self.assertNotIn("references", body)
        self.assertEqual(body["audio_config"]["sample_rate"], 24000)

    async def test_audio_reference_sockets_and_sources(self):
        fake = self.serve()
        await self.run_node(
            {
                "reference_mode": "audio reference",
                "reference_audio_1": sine_audio(1.0, 16000),
                "ref_audio_2_source": "S_custom_voice",
                "ref_audio_3_source": "https://cdn.example/clip.mp3",
            },
            "@Audio1 asks, @Audio2 answers, @Audio3 laughs.",
        )
        refs = fake.calls[0].body["references"]
        self.assertEqual(list(refs[0]), ["audio_data"])
        self.assertEqual(base64.b64decode(refs[0]["audio_data"])[:4], b"RIFF")
        self.assertEqual(refs[1:], [{"speaker": "S_custom_voice"}, {"audio_url": "https://cdn.example/clip.mp3"}])

    async def test_image_reference_is_upscaled_to_core_minimum(self):
        import torch
        from PIL import Image

        fake = self.serve(2)
        await self.run_node(
            {"reference_mode": "image reference", "reference_image": torch.rand((1, 100, 200, 3))},
            "Hello from the picture.",
        )
        data = base64.b64decode(fake.calls[0].body["references"][0]["image_data"])
        width, height = Image.open(io.BytesIO(data)).size
        self.assertGreaterEqual(width * height, 160_000)
        self.assertAlmostEqual(width / height, 2.0, places=2)
        await self.run_node({"reference_mode": "image reference", "ref_image_url": "https://cdn.example/face.png"})
        self.assertEqual(fake.calls[1].body["references"], [{"image_url": "https://cdn.example/face.png"}])

    def test_image_pixel_bounds(self):
        import torch

        small = nodes_speech.fit_image_pixels(torch.rand((2, 10, 30, 3)))
        self.assertEqual(small.shape[0], 1)
        self.assertGreaterEqual(small.shape[1] * small.shape[2], 160_000)
        big = nodes_speech.fit_image_pixels(torch.rand((1, 3000, 2000, 3)))
        self.assertLessEqual(big.shape[1] * big.shape[2], 2048 * 2048)
        same = torch.rand((1, 400, 400, 3))
        self.assertTrue(torch.equal(nodes_speech.fit_image_pixels(same), same))

    async def test_core_validations(self):
        import torch

        audio_mode = {"reference_mode": "audio reference"}
        cases = [
            ({"reference_mode": "text only"}, "Hi @Audio1", "text only"),
            (audio_mode, "Hi", "requires at least one"),
            ({**audio_mode, "ref_audio_1_source": "https://user:private@example.com/a.wav"}, "Hi", "public HTTP"),
            ({"reference_mode": "image reference", "ref_image_url": "http://localhost/image"}, "Hi", "public HTTP"),
            ({**audio_mode, "reference_audio_2": sine_audio()}, "Hi", "without gaps"),
            ({**audio_mode, "ref_audio_1_source": "voice", "ref_audio_3_source": "voice"}, "Hi", "without gaps"),
            ({**audio_mode, "ref_audio_1_source": "voice"}, "@Audio1 and @Audio2", "only 1 reference"),
            ({**audio_mode, "reference_audio_1": sine_audio(), "ref_audio_1_source": "voice"}, "Hi", "not both"),
            ({**audio_mode, "reference_audio_1": sine_audio(31.0, 8000)}, "Hi", "maximum is 30"),
            ({"reference_mode": "image reference"}, "Hi", "requires a reference_image"),
            (
                {"reference_mode": "image reference", "reference_image": torch.ones((1, 8, 8, 3))},
                "@Audio1 hi",
                "not used in 'image reference'",
            ),
            (
                {
                    "reference_mode": "image reference",
                    "reference_image": torch.ones((1, 8, 8, 3)),
                    "ref_image_url": "https://x/i.png",
                },
                "Hi",
                "not both",
            ),
            ({"reference_mode": "preset voice"}, "Hi", "requires selecting a preset voice"),
            (
                {"reference_mode": "preset voice", "preset_voice": "Nobody (Male, Klingon)"},
                "Hi",
                "requires selecting a preset voice",
            ),
            (
                {"reference_mode": "preset voice", "preset_voice": "Tim (Male, American English)"},
                "@Audio2 speaks",
                "single voice",
            ),
            ({"reference_mode": "something else"}, "Hi", "Unknown reference mode"),
            ({"reference_mode": "text only"}, "x" * 3001, "maximum is 3000"),
            ({"reference_mode": "text only"}, "  ", "empty"),
        ]
        for reference_mode, prompt, message in cases:
            with self.subTest(mode=reference_mode.get("reference_mode"), prompt=prompt[:20], message=message):
                fake = self.serve()
                with self.assertRaisesRegex(BytePlusException, message):
                    await self.run_node(reference_mode, prompt)
                self.assertEqual(fake.calls, [])

    async def test_limits_that_pass(self):
        fake = self.serve(3)
        await self.run_node({"reference_mode": "text only"}, "x" * 3000)
        await self.run_node(
            {"reference_mode": "preset voice", "preset_voice": "Tim (Male, American English)"}, "@audio1 speaks"
        )  # one tag is fine, case-insensitive like core
        await self.run_node({"reference_mode": "audio reference", "ref_audio_1_source": "voice"}, "No tags at all.")
        self.assertEqual(len(fake.calls), 3)

    async def test_pcm_uses_selected_sample_rate(self):
        import struct

        pcm = struct.pack("<4h", 0, 1000, -1000, 0)
        speech_api._send = FakeSpeechHTTP([(200, {}, {"code": 0, "audio": base64.b64encode(pcm).decode()})])
        audio = (await self.run_node({"reference_mode": "text only"}, audio_format="pcm", sample_rate="8000")).result[
            0
        ][0]
        self.assertEqual(audio["sample_rate"], 8000)
        self.assertEqual(tuple(audio["waveform"].shape), (1, 1, 4))


# --- templates and messages -----------------------------------------------------


@requires_comfyui
class TemplateTests(unittest.TestCase):
    CASES = {
        "Seed.json": ("BytePlusSeed", lambda: nodes_seed.BytePlusSeed, "model"),
        "Seed Audio.json": ("BytePlusSeedAudio", lambda: nodes_speech.BytePlusSeedAudio, "reference_mode"),
    }

    def test_templates_match_schema(self):
        sys.path.insert(0, PLUGIN_ROOT)
        from tests.test_workflow_templates import WorkflowTemplateTests

        for file_name, (node_type, node_cls, combo) in self.CASES.items():
            with self.subTest(template=file_name):
                node = next(n for n in load_workflow(file_name)["nodes"] if n["type"] == node_type)
                schema = node_cls().define_schema()
                values = list(node["widgets_values"])
                selections = {combo: values[1]}
                names = [item["name"] for item in node["inputs"]]
                shared = (
                    {"images", "videos", "audios"}
                    if node_type == "BytePlusSeed"
                    else {
                        "reference_image",
                        "reference_audio_1",
                        "reference_audio_2",
                        "reference_audio_3",
                    }
                )
                migrated = [
                    name.removeprefix(combo + ".")
                    if name.startswith(combo + ".") and name.split(".")[1] in shared
                    else name
                    for name in names
                ]
                current = workflow_input_names(schema.inputs, selections)
                # Old templates may omit newly available, unconnected media ports.
                self.assertTrue(set(migrated) <= set(current), set(migrated) - set(current))
                old_widgets = [item["name"] for item in node["inputs"] if "widget" in item]
                current_widgets = list(flat_inputs(schema.inputs, selections))
                current_widgets = [name for name in current_widgets if name.split(".")[0] not in shared]
                self.assertEqual(old_widgets, current_widgets)
                self.assertEqual(names, WorkflowTemplateTests.CURRENT_INPUT_ORDERS[node_type])
                combo_input = next(item for item in node["inputs"] if item["name"] == combo)
                self.assertEqual(combo_input["type"], "COMFY_DYNAMICCOMBO_V3")

                # widgets_values are positional; seed is followed by its control value.
                spec = flat_inputs(schema.inputs, selections)
                widget_names = [item["name"] for item in node["inputs"] if "widget" in item]
                assigned = {}
                for name in widget_names:
                    assigned[name] = values.pop(0)
                    if name == "seed":
                        self.assertIn(values.pop(0), ["fixed", "increment", "decrement", "randomize"])
                self.assertEqual(values, [])
                for name, value in assigned.items():
                    item = spec[name]
                    if isinstance(item, comfy_io.DynamicCombo.Input):
                        self.assertIn(value, [o.key for o in item.options], name)
                    elif isinstance(item, comfy_io.Combo.Input):
                        self.assertIn(value, item.options, name)
                    elif isinstance(item, (comfy_io.Int.Input, comfy_io.Float.Input)):
                        self.assertGreaterEqual(value, item.min, name)
                        self.assertLessEqual(value, item.max, name)
                    elif isinstance(item, comfy_io.Boolean.Input):
                        self.assertIsInstance(value, bool, name)
                    else:
                        self.assertIsInstance(value, str, name)

                output_names = [o["name"] for o in node["outputs"]]
                expected = [o.display_name or o.io_type for o in schema.outputs]
                self.assertEqual(output_names, expected)

    def test_visual_template_was_replaced(self):
        self.assertFalse(os.path.exists(os.path.join(WORKFLOW_DIR, "VisualUnderstanding.json")))

    def test_messages_exist_and_are_english(self):
        import re

        # Every message a module asks for exists (a missing key would show the key itself).
        for name in sorted(os.listdir(os.path.join(PLUGIN_ROOT, "nodes"))):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(PLUGIN_ROOT, "nodes", name), encoding="utf-8") as f:
                source = f.read()
            self.assertFalse(any("\u4e00" <= char <= "\u9fff" for char in source), name)  # English only
            for key in set(re.findall(r'(?:get_text|log_msg|plain_text)\(\s*"([a-z0-9_]+)"', source)):
                self.assertIn(key, constants.MESSAGES, f"{name}: missing message {key}")


if __name__ == "__main__":
    unittest.main()
