"""Deterministically generated cases for historical provider and storage contracts."""

import io
import itertools
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.support import COMFY_ROOT, requires_comfyui

if COMFY_ROOT:
    import torch
    from PIL import Image
    from byteplus_plugin_test.nodes import (
        constants,
        core_style,
        credentials,
        model_endpoints,
        models_config as catalog,
        nodes_3d,
        nodes_assets,
        nodes_seed,
        nodes_seedance1,
        nodes_seedance2 as video,
        nodes_seedream as images,
        nodes_shared as shared,
        nodes_speech,
        nodes_video,
        omnihuman_api,
        utils_download,
    )


def setUpModule():
    if COMFY_ROOT:
        from tests.support import isolate_credentials

        unittest.addModuleCleanup(isolate_credentials())


@requires_comfyui
class RequestProperties(unittest.IsolatedAsyncioTestCase):
    def test_asr_container_sniffing_is_independent_of_audio_payload(self):
        # fc1593c. Seed Audio URLs often carry no file extension.
        signatures = {
            b"RIFF1234WAVE": "wav",
            b"ID3": "mp3",
            b"\xff\xfb": "mp3",
            b"OggS": "ogg",
            b"1234ftyp": "m4a",
            b"#!AMR\n": "amr",
        }
        for signature, kind in signatures.items():
            for byte in range(256):
                self.assertEqual(core_style.audio_format_from_bytes(signature + bytes([byte]) * 16), kind)
            for n in range(len(signature)):
                self.assertIsNone(core_style.audio_format_from_bytes(signature[:n]))

    async def test_linked_counts_cannot_bypass_the_widget_limit(self):
        # ac239ee, c445f8b, 687c00d. Reject before resolving references or starting work.
        first = dict(model="", prompt="p", resolution="720p", aspect_ratio="16:9", duration=5)
        cases = [
            (nodes_seedance1.BytePlusSeedanceTextToVideo, first),
            (nodes_seedance1.BytePlusSeedanceImageToVideo, dict(first, image=None)),
            (nodes_seedance1.BytePlusSeedanceFirstLastFrame, dict(first, first_frame=None, last_frame=None)),
            (video.BytePlusSeedance2TextToVideo, {"model": {}}),
            (video.BytePlusSeedance2FirstLastFrame, {"model": {}}),
            (video.BytePlusSeedance2Reference, {"model": {}}),
            (video.BytePlusSeedanceDraftToFinal, {"draft_task_id": "draft"}),
            (nodes_speech.BytePlusSeedAudio, {"text_prompt": "hello", "reference_mode": {}}),
        ]
        for count in (-1, 0, 17, 100_000, True, False, 1.5, "2", [], {}):
            for node, options in cases:
                with (
                    self.subTest(node=node.__name__, count=count),
                    self.assertRaisesRegex(shared.BytePlusException, "generation_count"),
                ):
                    await node.execute(object(), generation_count=count, **options)
            for name in catalog.SEEDREAM_MODELS:
                with self.assertRaisesRegex(shared.BytePlusException, "generation_count"):
                    images.build_seedream_plan({"model": name, "generation_count": count}, "test")
        self.assertEqual(core_style.checked_generation_count(None), 1)
        for count in range(1, 17):
            self.assertEqual(core_style.checked_generation_count(count), count)

    def test_seedream_batching_and_seed_wrap_for_every_model(self):
        # b9ca621, 35d587c. Compare against each model's policy at the seed boundary.
        for name, caps in catalog.SEEDREAM_MODEL_CAPS.items():
            for count in (None, 1, 2, 15):
                options = dict(model=name, seed=core_style.SEED_MAX - 1, max_images=count)
                plan = images.build_seedream_plan(options, "test")
                for i in range(constants.MAX_GENERATION_COUNT):
                    request = images.build_seedream_request(plan, i)
                    if caps.get("send_seed", True):
                        self.assertEqual(request["seed"], (options["seed"] + i) % (2**31))
                    else:
                        self.assertNotIn("seed", request)
                    grouped = caps["batch"] and (count or 1) > 1
                    self.assertEqual("sequential_image_generation_options" in request, grouped)
            if caps["batch"]:
                for invalid in (-1, 0, 16, True, 1.1):
                    with self.assertRaisesRegex(shared.BytePlusException, "max_images"):
                        images.build_seedream_plan(dict(model=name, max_images=invalid), "test")

    def test_resolution_duration_and_reference_task_policy(self):
        # 1d5305f, ac966ae, c34f223, e45b57c. Keep capabilities variant-specific.
        for key in catalog.VIDEO_2_UI_OPTIONS:
            for resolution in ("480p", "720p", "1080p", "4k", "8k"):
                if resolution in catalog.VIDEO_2_MODEL_RESOLUTIONS[key]:
                    self.assertEqual(nodes_video.validate_seedance2_resolution(key, resolution), resolution)
                else:
                    with self.assertRaises(shared.BytePlusException):
                        nodes_video.validate_seedance2_resolution(key, resolution)
            for duration in range(-1, 33):
                if 4 <= duration <= catalog.VIDEO_2_MODEL_MAX_DURATIONS[key]:
                    self.assertEqual(nodes_video.validate_seedance2_duration(key, duration), duration)
                else:
                    with self.assertRaises(shared.BytePlusException):
                        nodes_video.validate_seedance2_duration(key, duration)
        for label, key in catalog.SEEDANCE2_CORE_MODEL_OPTIONS.items():
            if key not in catalog.SEEDANCE_OMNI_MODELS:
                continue
            for task, fmt in itertools.product(("auto", "reference", "edit", "extend"), ("mp4", "mov")):
                model = dict(task_type=task, output_format=fmt, duration=6)
                duration, auto, ratio, params = video.build_seedance2_request_params(
                    model, label, "16:9", False, reference_mode=True
                )
                self.assertEqual(auto, task in ("auto", "edit"))
                self.assertEqual(ratio, "16:9" if task == "reference" else "adaptive")
                self.assertEqual(params.get("omni_reference_task_type", "auto"), task)
                self.assertEqual(params["output_format"], fmt)
                self.assertEqual(nodes_video.validate_seedance2_duration(key, duration, auto), -1 if auto else 6)

    def test_draft_ids_never_multiply_and_keep_input_order(self):
        for length in (1, 2, 4, 17):
            ids = [f"draft-{i}" for i in reversed(range(length))]
            for separator in ("\n", ",", ", \r\n"):
                parsed = nodes_video._parse_task_ids(separator.join(ids))
                for count in (1, 3, 16):
                    content, jobs = nodes_video.build_draft_final_content(parsed, count)
                    self.assertEqual(jobs, count if length == 1 else length)
                    rows = [content] if length == 1 else content
                    self.assertEqual([row[0]["draft_task"]["id"] for row in rows], ids)

    def test_reference_forms_reject_combined_slots_and_preserve_aliases(self):
        # 8dfb949, 1e7e179. The same URI in two slots consumes one label.
        forms = ("asset-a", "ASSET://asset-a", "https://public.example/sample.wav")
        for left, right, sep in itertools.product(forms, forms, (" ", "\t", "\r", "\n")):
            with self.assertRaises(shared.BytePlusException):
                core_style.split_reference_value(left + sep + right)
        for order in itertools.permutations(("image", "video", "audio")):
            entries = [(i, kind, f"asset://{kind}") for i, kind in enumerate(order, 1)]
            labels = video.build_asset_labels([*entries, (10, order[0], entries[0][2])], 0, 1, 2)
            self.assertEqual(labels[1], labels[10])
            self.assertEqual(set(labels.values()), {"Image 1", "Video 2", "Audio 3"})
            self.assertEqual(
                video.rewrite_asset_refs("Asset 1 asset10 asset100", labels), f"{labels[1]} {labels[1]} asset100"
            )

    def test_all_view_bitmaps_match_image_count(self):
        for bits in itertools.product("01", repeat=4):
            views = "".join(bits)
            for count in range(1, 5):
                if views.count("1") == count:
                    self.assertEqual(nodes_3d.hitem3d_views(views, count), views)
                else:
                    with self.assertRaises(shared.BytePlusException):
                        nodes_3d.hitem3d_views(views, count)

    def test_llm_turn_fields_and_thinking_are_independent(self):
        for model, mode, previous in itertools.product(
            catalog.SEED_LLM_MODEL_MAP.values(), ("auto", "enabled", "disabled"), (None, "prior")
        ):
            payload = nodes_seed.build_seed_payload(model, [], 0.5, "system", mode, previous_response_id=previous)
            self.assertEqual(payload.get("previous_response_id"), previous)
            self.assertEqual(payload["instructions"], "system")
            self.assertEqual("reasoning" in payload, mode != "disabled")
            self.assertEqual("thinking" in payload, mode != "auto")

    async def test_only_the_documented_cancel_refusal_is_accepted(self):
        client = SimpleNamespace(api_key="fixture")
        for http, code in itertools.product((200, 299, 400, 401, 403, 429, 500), (10000, 50200, 50217, "50217", True)):
            with mock.patch.object(omnihuman_api, "_send", return_value=(http, {"code": code})) as send:
                if http < 300 and code == 10000:
                    self.assertTrue((await omnihuman_api.cancel_task(client, "task"))[0])
                elif http <= 400 and code == 50217:
                    self.assertFalse((await omnihuman_api.cancel_task(client, "task"))[0])
                else:
                    with self.assertRaises(shared.BytePlusException):
                        await omnihuman_api.cancel_task(client, "task")
                send.assert_awaited_once()


@requires_comfyui
class StorageProperties(unittest.IsolatedAsyncioTestCase):
    def test_diagnostics_redact_credentials_across_header_encodings(self):
        for field in ("Authorization", "X-Api-Key", "X-Security-Token"):
            for name, prefix in itertools.product((field, field.lower(), field.upper()), ("", "Bearer ")):
                value = prefix + "private-marker"
                headers = {name: value}
                for text in (json.dumps(headers), repr(headers), f"{name}: {value}", f"{name}={value}"):
                    self.assertNotIn("private-marker", shared.safe_diagnostic(text))
        for scheme in ("https", "http", "asset", "tos", "data"):
            self.assertNotIn(
                "private-marker", shared.safe_diagnostic(f"failed {scheme}://example/x?sig=private-marker")
            )

    def test_iam_sources_never_assemble_an_unrelated_identity(self):
        fields = ("BYTEPLUS_ACCESS_KEY", "BYTEPLUS_SECRET_KEY", "BYTEPLUS_SESSION_TOKEN")
        # The first nonempty source owns the entire identity, even when
        # its one setting happens to repeat a value from the other source.
        for values in itertools.product(("", "one", "two"), repeat=6):
            file, env = values[:3], values[3:]
            selected = env if any(env) else file
            expected = selected if all(selected[:2]) else None
            with mock.patch.dict(os.environ, dict(zip(fields, env, strict=True))):
                result = credentials.get_asset_credentials(dict(zip(fields, file, strict=True)))
            if result:
                result = (result["access_key"], result["secret_key"], result["session_token"])
            self.assertEqual(result, expected, values)

    def test_key_round_trip_aliases_and_clear(self):
        # 209cb15, a17c38c. Exhaust every printable ASCII suffix, including quoting.
        for code in range(33, 127):
            value = 'a"b\\c#' + chr(code)
            self.assertEqual(credentials.parse_env_text("K=" + credentials._format_value(value)), {"K": value})
        for key, aliases in credentials.ALIASES.items():
            path = Path(credentials.env_file_path())
            path.write_text("KEEP=1\n" + "".join(f"export\t{name}=old\n" for name in (key, *aliases, key)))
            credentials.update_env_file({key: "new"})
            self.assertEqual(credentials.read_env_file(), {"KEEP": "1", key: "new"})
            credentials.update_env_file({key: ""})
            self.assertEqual(credentials.read_env_file(), {"KEEP": "1"})

    def test_endpoint_roundtrip_is_scoped_and_uses_one_file_snapshot(self):
        for route, canonical in model_endpoints.ENDPOINT_MODELS.items():
            var = credentials.ENDPOINT_VARS[route]
            with mock.patch.object(credentials, "read_env_file", side_effect=[{var: "ep-first"}, {var: "ep-other"}]):
                self.assertEqual(model_endpoints.canonical_model_id("ep-first"), canonical)
            with mock.patch.dict(os.environ, {var: "ep-test"}):
                for model in (*catalog.VIDEO_MODEL_MAP.values(), *catalog.SEEDREAM_MODELS.values()):
                    routed = model_endpoints.request_model_id(model)
                    self.assertEqual(routed, "ep-test" if model == canonical else model)
                    self.assertEqual(model_endpoints.canonical_model_id(routed), model)

    def test_cache_fingerprint_never_combines_routes_from_two_settings_revisions(self):
        for route, model in model_endpoints.ENDPOINT_MODELS.items():
            endpoint = credentials.ENDPOINT_VARS[route]
            current = {credentials.REGION_ENV: "ap-southeast-1", endpoint: "ep-current"}
            replacement = {credentials.REGION_ENV: "eu-west-1", endpoint: "ep-next"}
            cases = [{"model": {"model": model}}]
            if route == "seedance_2_5":
                cases.append({"draft_task_id": "draft"})
            for inputs in cases:
                with (
                    self.subTest(route=route, inputs=inputs),
                    mock.patch.object(credentials, "read_env_file", side_effect=[current, replacement]),
                ):
                    result = model_endpoints.EndpointDefaultsRerun.fingerprint_inputs(**inputs)
                    self.assertIn(result, (("ap-southeast-1", "ep-current"), ("eu-west-1", "ep-next")))

    def test_corrupt_cache_entries_do_not_discard_later_uploads(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "cache"
            store = shared.UploadCacheStore(path)
            key = ("a", "good", None, 86400)
            active = {"file_id": "file", "expire_at": int(time.time()) + 3600}
            for bad in (None, [], "corrupt", {}, float("inf")):
                data = {json.dumps(("a", "bad", None, 86400)): dict(active, expire_at=bad), json.dumps(key): active}
                path.write_text(json.dumps(data))
                path.chmod(0o600)
                store.load()
                self.assertEqual(store.keys(), [key])
                self.assertEqual(store.get(key), active)

    async def test_file_reuse_rechecks_remote_expiry_and_persists_only_changes(self):
        key = ("account", "content", None, 86400)
        expiry = int(time.time()) + 3600
        with tempfile.TemporaryDirectory() as root:
            store = shared.UploadCacheStore(Path(root) / "cache")
            store.set(key, {"file_id": "file", "expire_at": expiry})
            store.save()
            for delta in (0, 60, 0, -10):
                expiry += delta
                retrieve = mock.Mock(return_value=SimpleNamespace(status="active", expire_at=expiry))
                client = SimpleNamespace(ark=SimpleNamespace(files=SimpleNamespace(retrieve=retrieve)))
                with (
                    mock.patch.object(shared, "UPLOAD_CACHE_STORE", store),
                    mock.patch.object(store, "save", wraps=store.save) as save,
                ):
                    self.assertEqual(await shared._cached_file_id(client, key, time.time()), "file")
                    retrieve.assert_called_once_with(file_id="file")
                    self.assertEqual(save.call_count, int(delta != 0))
                store.load()
                self.assertEqual(store.get(key)["expire_at"], expiry)

    def test_malformed_asset_metadata_cannot_mask_an_api_error(self):
        for metadata in ([], "bad", 1, None, True, {"Error": "bad"}):
            error = SimpleNamespace(body=json.dumps({"ResponseMetadata": metadata}), status=503)
            self.assertTrue(nodes_assets._retryable_asset_error(error))

    def test_decoding_and_alpha_match_pixel_values(self):
        self.assertIsNone(shared._image_to_base64(None))
        for mode, channels in (("RGB", 3), ("RGBA", 4)):
            data = bytes(range(256)) * channels
            picture = Image.frombytes(mode, (16, 16), data)
            stream = io.BytesIO()
            picture.save(stream, format="PNG")
            decoded = utils_download._image_bytes_to_tensor(stream.getvalue(), mode)
            expected = torch.tensor(list(data), dtype=torch.float32).reshape(1, 16, 16, channels) / 255
            self.assertTrue(torch.equal(decoded, expected))
            rgb = decoded[:, :, :, :3]
            self.assertEqual(shared._image_to_base64(torch.cat([rgb, 1 - rgb])), shared._image_to_base64(rgb))
