"""Generated regressions for audio, subtitle, preset and exported-layer contracts."""

import asyncio
import base64
import itertools
import io
import json
import sys
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.support import COMFY_ROOT, requires_comfyui

if COMFY_ROOT:
    import aiohttp
    import av
    import comfy.model_management as mm
    import numpy
    import torch
    from PIL import Image

    from byteplus_plugin_test.nodes import (
        audio_utils,
        nodes_seedream,
        nodes_shared,
        nodes_speech,
        omnihuman_media,
        seed_audio15_media,
        seedream_utils,
    )
    from byteplus_plugin_test.nodes.nodes_shared import BytePlusException


def setUpModule():
    if COMFY_ROOT:
        from tests.support import isolate_credentials

        unittest.addModuleCleanup(isolate_credentials())


@requires_comfyui
class AudioProperties(unittest.TestCase):
    def test_wav_matches_clipped_pcm_in_frame_order_without_mutating_strided_input(self):
        for dtype, channels in itertools.product((torch.float16, torch.float32, torch.float64), (1, 2)):
            with self.subTest(dtype=dtype, channels=channels):
                source = torch.linspace(-1.25, 1.25, 1032, dtype=dtype).reshape(-1, 2, 2).movedim(0, -1)
                clip = source[:, :channels, ::2]
                original = source.clone()
                payload = audio_utils.audio_to_wav_bytes({"waveform": clip, "sample_rate": 16000})
                with wave.open(io.BytesIO(payload)) as wav:
                    self.assertEqual((wav.getnchannels(), wav.getnframes(), wav.getsampwidth()), (channels, 129, 2))
                    frames = wav.readframes(129)
                expected = numpy.clip(clip[0].float().numpy(), -1, 1) * 32767
                self.assertEqual(frames, expected.T.astype("<i2").tobytes())
                self.assertTrue(torch.equal(source, original))

    def test_asr_resampling_preserves_timing_and_filters_out_of_band_tones(self):
        for rate in (8000, 24000, 32010, 44100, 48000):
            with self.subTest(rate=rate):
                # A 12 kHz tone must not turn into an audible 4 kHz tone at 16 kHz.
                time = numpy.arange(rate // 10) / rate
                tones = numpy.array([2000, 12000 if rate > 24000 else 1000])
                channels = 0.5 * numpy.sin(2 * numpy.pi * tones[:, None] * time)
                audio = {"waveform": torch.from_numpy(channels), "sample_rate": rate}
                _, _, body = nodes_speech.build_asr_request("seed-asr-2.5-fast", audio=audio, enable_channel_split=True)
                with wave.open(io.BytesIO(base64.b64decode(body["audio"]["data"]))) as wav:
                    self.assertEqual((wav.getframerate(), wav.getnchannels(), wav.getnframes()), (16000, 2, 1600))
                    pcm = numpy.frombuffer(wav.readframes(1600), dtype="<i2").reshape(-1, 2).T / 32768
                expected = 0.5 * numpy.sin(2 * numpy.pi * tones[:, None] * numpy.arange(1600) / 16000)
                expected[tones > 8000] = 0
                # Ignore the finite filter's boundary transient.
                numpy.testing.assert_allclose(pcm[:, 32:-32], expected[:, 32:-32], atol=0.01)

    def test_malformed_sample_rate_cannot_allocate_a_giant_filter(self):
        clip = {"waveform": torch.zeros(1, 1), "sample_rate": 1_000_000_007}
        with (
            mock.patch("scipy.signal.resample_poly", side_effect=AssertionError("unsafe filter")),
            self.assertRaises(BytePlusException),
        ):
            audio_utils.audio_to_wav_bytes(clip, sample_rate=16000)

    def test_voice_clone_uses_one_encoding_and_preserves_sources_that_fit(self):
        audio = {"waveform": torch.zeros(2, 480), "sample_rate": 48000}
        source = audio_utils.audio_to_wav_bytes(audio)
        reduced = audio_utils.audio_to_wav_bytes(audio, 24000, mono=True)
        for limit, expected in ((len(source), source), (len(source) - 1, reduced), (len(reduced), reduced)):
            with (
                self.subTest(limit=limit),
                mock.patch.object(nodes_speech, "SEED_VOICE_CLONE_MAX_BYTES", limit),
                mock.patch.object(nodes_speech, "audio_to_wav_bytes", wraps=audio_utils.audio_to_wav_bytes) as encode,
            ):
                _, body, _ = nodes_speech.build_voice_clone_request("S_training", audio)
                self.assertEqual(base64.b64decode(body["audio"]["data"]), expected)
                self.assertEqual(encode.call_count, 1)
        with mock.patch.object(nodes_speech, "SEED_VOICE_CLONE_MAX_BYTES", len(reduced) - 1):
            with self.assertRaises(BytePlusException):
                nodes_speech.build_voice_clone_request("S_training", audio)

    def test_asr_word_lists_preserve_first_occurrence_per_field(self):
        for order in itertools.permutations(("café", "City", "city")):
            words = list(order)
            text = " , ".join(words) + "\r\n\n" + "\n".join(reversed(words))
            _, _, body = nodes_speech.build_asr_request(
                "seed-asr-2.5",
                audio_url="https://media.example/audio.wav",
                hotwords=text,
                remove_words=text,
                mask_words=", ".join(reversed(words)),
            )
            request = body["request"]
            context = json.loads(request["corpus"]["context"])
            self.assertEqual([item["word"] for item in context["hotwords"]], words)
            filters = json.loads(request["sensitive_words_filter"])
            self.assertEqual(filters, {"filter_with_empty": words, "filter_with_signed": words[::-1]})

    def test_asr_split_checks_only_channel_metadata(self):
        # Meta tensors have shapes but cannot copy sample data to the CPU.
        for channels, batch in itertools.product((1, 2, 3), ((), (2,))):
            clip = {"waveform": torch.empty((*batch, channels, 80), device="meta"), "sample_rate": 16000}
            self.assertEqual(nodes_speech.asr_channel_count(clip, False), 1)
            if channels == 2:
                self.assertEqual(nodes_speech.asr_channel_count(clip, True), 2)
            else:
                with self.assertRaises(BytePlusException):
                    nodes_speech.asr_channel_count(clip, True)

    def test_pcm_preserves_every_signed_value_and_ignores_only_incomplete_frames(self):
        values = numpy.arange(-32768, 32768, dtype="<i2")
        for channels in (1, 2):
            expected = values.reshape(-1, channels).T / 32768.0
            for tail in range(2 * channels):
                with self.subTest(channels=channels, trailing_bytes=tail):
                    data = values.tobytes() + bytes(tail)
                    clip = audio_utils.pcm16_to_audio(data, 48000, channels)
                    waveform, rate = audio_utils.audio_waveform(clip)
                    self.assertEqual(rate, 48000)
                    self.assertTrue(waveform.is_contiguous())
                    numpy.testing.assert_array_equal(waveform.numpy(), expected)
                    self.assertEqual(audio_utils.audio_duration(clip), expected.shape[1] / rate)

    def test_duration_matches_first_clip_and_rejects_invalid_inputs_before_conversion(self):
        for shape, dtype in itertools.product(((1, 40), (2, 80), (2, 2, 80)), (torch.float32, torch.float64)):
            clip = {"waveform": torch.zeros(shape, dtype=dtype), "sampler_rate": 8000}
            waveform, rate = audio_utils.audio_waveform(clip)
            self.assertEqual(audio_utils.audio_duration(clip), waveform.shape[1] / rate)
            self.assertEqual(tuple(waveform.shape), shape[-2:])
        for rate in (None, True, "bad", 0, -1, 0.5, float("inf"), float("nan")):
            with self.subTest(rate=rate), self.assertRaises(BytePlusException):
                audio_utils.audio_duration({"waveform": torch.zeros(1, 1, 80), "sample_rate": rate})
        for shape in ((0, 2, 80), (1, 0, 80), (1, 2, 0)):
            with self.subTest(shape=shape), self.assertRaises(BytePlusException):
                audio_utils.audio_duration({"waveform": torch.zeros(shape), "sample_rate": 8000})

    def test_sentence_timing_precedes_words_and_preserves_zero_labels(self):
        words = [
            None,
            {"start_time": 1},
            {"startTime": 0.25, "endTime": 0.75, "word": "one "},
            {"start_time": 800, "end_time": 1500, "text": "two"},
            {"end_time": 1900},
            "missing",
        ]
        for start, end in itertools.product((None, 0, 2000, float("inf")), (None, 1000, float("nan"))):
            item = {
                "words": words,
                "start_time": start,
                "end_time": end,
                "additions": {"channel_id": 0, "speaker": 0},
            }
            with self.subTest(start=start, end=end):
                (segment,) = audio_utils.subtitle_segments([item])
                first = start if start in (0, 2000) else 250
                self.assertEqual(segment["start_ms"], first)
                self.assertEqual(segment["end_ms"], max(first, end if end == 1000 else 1500))
                self.assertIn("Channel 0 / Speaker 0: one two", audio_utils.build_srt([segment], with_speaker=True))


@requires_comfyui
class MediaTransferProperties(unittest.IsolatedAsyncioTestCase):
    async def test_old_asr_model_from_link_fails_before_upload_or_submission(self):
        audio = {"waveform": torch.zeros(1, 1, 32), "sample_rate": 16000}
        for model in ("seed-asr-1.0", "seed-asr-2.0", "seed-asr-fast"):
            with (
                self.subTest(model=model),
                mock.patch.object(nodes_speech, "upload_to_comfy_storage", side_effect=AssertionError("upload")),
                mock.patch.object(nodes_speech, "speech_post", side_effect=AssertionError("submission")),
                self.assertRaisesRegex(BytePlusException, "seed-asr-2.5"),
            ):
                await nodes_speech.BytePlusSeedASR.execute(SimpleNamespace(), model, audio=audio)

    async def test_asr_rejects_invalid_requests_before_sharing_media(self):
        audio = {"waveform": torch.zeros(1, 1, 32), "sample_rate": 16000}
        image = torch.zeros(1, 16, 16, 3)
        excess = ",".join(f"term{i}" for i in range(5001))
        invalid = [
            {"audio": audio, "hotwords": excess},
            {"context_image": image},
            {"audio": audio, "context_image": image, "audio_url": "https://cdn.example/file.wav"},
            {"audio": audio, "context_image": image, "context_image_url": "https://cdn.example/context.jpg"},
            {"audio": audio, "context_image": image, "language": "en"},
            {"audio": audio, "context_image": image, "enable_channel_split": True},
            {"audio": audio, "context_image": image, "end_window_size": 200},
            {"audio": audio, "context_image": image, "end_window_size": 300.5},
            {"audio": audio, "context_image": image[:0]},
            {"audio": audio, "context_image": image[:, :0]},
            {"audio": {"waveform": torch.zeros(1, 18000), "sample_rate": 1}, "context_image": image},
        ]
        for model, options in itertools.product(nodes_speech.SEED_ASR_MODELS, invalid):
            with (
                self.subTest(model=model, fields=list(options)),
                mock.patch.object(nodes_speech, "upload_to_comfy_storage", side_effect=AssertionError("upload")),
                mock.patch.object(nodes_speech, "speech_post", side_effect=AssertionError("submission")),
                self.assertRaises(BytePlusException),
            ):
                await nodes_speech.BytePlusSeedASR.execute(SimpleNamespace(), model, **options)
        with self.assertRaises(BytePlusException):
            nodes_speech.context_image_jpeg(image, max_bytes=64)

    def test_asr_hotword_limit_counts_distinct_terms_in_input_order(self):
        words = [f"term{i}" for i in range(5000)]
        hotwords = ", ".join(words) + "\n term0, ,term4999"
        for model in nodes_speech.SEED_ASR_MODELS:
            options = {"audio_url": "https://cdn.example/file.wav", "language": "zh"}
            with self.subTest(model=model):
                _, _, body = nodes_speech.build_asr_request(model, hotwords=hotwords, **options)
                context = json.loads(body["request"]["corpus"]["context"])
                self.assertEqual([entry["word"] for entry in context["hotwords"]], words)
                self.assertEqual(body["audio"]["language"], "zh")
                with self.assertRaises(BytePlusException):
                    nodes_speech.build_asr_request(model, hotwords=hotwords + ",extra", **options)

    async def test_asr_uploads_preserve_the_same_context_as_direct_links(self):
        audio = {"waveform": torch.zeros(1, 1, 32), "sample_rate": 16000}
        image = torch.zeros(1, 16, 16, 3)
        options = {"language": "zh", "hotwords": "City, Town, City", "context_text": "user: here\nbot: where"}
        audio_url, image_url = "https://cdn.example/asr.wav", "https://cdn.example/context.jpg"

        async def upload(_cls, kind, *_args):
            return {"audio": audio_url, "image": image_url}[kind]

        for model in ("seed-asr-2.5", "seed-asr-2.5-fast"):
            _, _, direct = nodes_speech.build_asr_request(
                model, audio_url=audio_url, context_image_url=image_url, **options
            )
            for source in ({"context_image": image}, {"context_image_url": image_url}):
                with (
                    self.subTest(model=model, input=next(iter(source))),
                    mock.patch.object(nodes_speech, "upload_to_comfy_storage", upload),
                    mock.patch.object(nodes_speech, "speech_post", side_effect=mm.InterruptProcessingException) as send,
                    self.assertRaises(mm.InterruptProcessingException),
                ):
                    await nodes_speech.BytePlusSeedASR.execute(
                        SimpleNamespace(), model, audio=audio, **source, **options
                    )
                self.assertEqual(send.await_args.args[2]["request"], direct["request"])

    async def test_asr_upload_interrupt_stops_remaining_transfers_and_submission(self):
        audio = {"waveform": torch.zeros(1, 1, 32), "sampler_rate": 16000}
        for model in ("seed-asr-2.5-fast", "seed-asr-2.5"):
            with (
                self.subTest(model=model),
                mock.patch.object(
                    nodes_speech, "upload_to_comfy_storage", side_effect=mm.InterruptProcessingException
                ) as upload,
                mock.patch.object(nodes_speech, "speech_post", side_effect=AssertionError("submission")),
                self.assertRaises(mm.InterruptProcessingException),
            ):
                await nodes_speech.BytePlusSeedASR.execute(
                    SimpleNamespace(), model, audio=audio, context_image=torch.zeros(1, 16, 16, 3)
                )
            upload.assert_awaited_once()

    async def test_asr_size_limit_precedes_encoding_and_upload(self):
        for model, seconds in (("seed-asr-2.5-fast", 1800), ("seed-asr-2.5", 9000)):
            clip = {"waveform": torch.zeros(2, seconds), "sample_rate": 1}
            with (
                self.subTest(model=model),
                mock.patch.object(nodes_speech, "audio_to_wav_bytes", side_effect=AssertionError("oversized WAV")),
                mock.patch.object(nodes_speech, "upload_to_comfy_storage", side_effect=AssertionError("upload")),
                mock.patch.object(nodes_speech, "speech_post", side_effect=AssertionError("submission")),
                self.assertRaises(BytePlusException),
            ):
                await nodes_speech.BytePlusSeedASR.execute(
                    SimpleNamespace(), model, audio=clip, enable_channel_split=True
                )

    def test_asr_context_encodes_only_the_first_frame_as_rgb(self):
        batch = torch.rand(8, 32, 48, 4, generator=torch.Generator().manual_seed(32))
        expected = io.BytesIO()
        Image.fromarray((batch[0, ..., :3].numpy() * 255).astype(numpy.uint8)).save(expected, "JPEG", quality=90)
        for channels, frames in itertools.product((3, 4), (1, 8)):
            with (
                self.subTest(channels=channels, frames=frames),
                mock.patch.object(Image, "fromarray", wraps=Image.fromarray) as converted,
            ):
                actual = nodes_speech.context_image_jpeg(batch[:frames, ..., :channels])
                self.assertEqual(actual, expected.getvalue())
                self.assertLessEqual(converted.call_count, 1, "the unused frames must not become PIL images")

    async def test_trimmed_mp4_length_upload_cache_and_recovery_download_agree(self):
        # Use one real MP4 across both sides of the mock transport.
        buffer = io.BytesIO()
        with av.open(buffer, "w", format="mp4") as container:
            stream = container.add_stream("libx264", rate=12)
            stream.width, stream.height, stream.pix_fmt = 640, 640, "yuv420p"
            pixels = numpy.zeros((640, 640, 3), dtype=numpy.uint8)
            for _ in range(72):
                for packet in stream.encode(av.VideoFrame.from_ndarray(pixels, format="rgb24")):
                    container.mux(packet)
            for packet in stream.encode():
                container.mux(packet)
        clip = seed_audio15_media.VideoFromFile(buffer).as_trimmed(start_time=1, duration=4)
        self.assertIsNone(seed_audio15_media.video_source_size_bytes(clip))
        encoded = seed_audio15_media.video_data(clip)
        url = "https://media.example.com/clip.mp4"
        upload = mock.AsyncMock(return_value=url)
        node = SimpleNamespace(hidden=SimpleNamespace(api_key_comfy_org="dummy-storage-key"))
        with (
            mock.patch.dict(sys.modules, {"comfy_api_nodes.util": SimpleNamespace(upload_file_to_comfyapi=upload)}),
            mock.patch.dict(nodes_shared.COMFY_UPLOAD_CACHE, {}, clear=True),
        ):
            for delta in (-1, 0, 1):
                with mock.patch.object(seed_audio15_media, "MAX_PUBLIC_VIDEO_BYTES", len(encoded) + delta):
                    if delta < 0:
                        with self.assertRaisesRegex(BytePlusException, "Encoded video"):
                            await seed_audio15_media.upload_video(node, clip)
                        upload.assert_not_called()
                    else:
                        self.assertEqual(await seed_audio15_media.upload_video(node, clip), url)
        upload.assert_awaited_once()
        uploaded = upload.call_args.args[1].getvalue()
        self.assertEqual(uploaded, encoded)
        content = SimpleNamespace(read=mock.AsyncMock(side_effect=[uploaded, b""]))
        response = SimpleNamespace(status=200, content=content, raise_for_status=mock.Mock())
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch("folder_paths.get_temp_directory", return_value=directory),
            mock.patch.object(aiohttp.ClientSession, "get") as get,
        ):
            get.return_value.__aenter__.return_value = response
            video, complete = await omnihuman_media.collect_video(
                {"data": {"status": "done", "video_url": url}}, "task"
            )
            self.assertTrue(complete)
            self.assertAlmostEqual(video.get_duration(), 4, places=2)
            self.assertEqual(video.get_dimensions(), (640, 640))
            self.assertFalse(get.call_args.kwargs["allow_redirects"])


@requires_comfyui
class SeedreamProperties(unittest.TestCase):
    def test_rgba_references_keep_rgb_bytes_and_take_alpha_only_from_the_mask(self):
        pixels = torch.arange(32 * 48 * 4).reshape(1, 32, 48, 4).byte()
        rgb = pixels[0, ..., :3].numpy()
        reference = {"model": nodes_seedream.SEEDREAM_PRO, "images": {"image_1": pixels.float() / 255}}
        jpeg = io.BytesIO()
        Image.fromarray(rgb).save(jpeg, "JPEG")
        with self.subTest(background="opaque"):
            uri = nodes_seedream.build_seedream_plan(reference, "test")["image_param"]
            self.assertEqual(base64.b64decode(uri.split(",")[1]), jpeg.getvalue())
        for mask in (None, torch.linspace(0, 1, 48).expand(1, 32, 48)):
            with self.subTest(background="transparent", mask=mask is not None):
                options = dict(reference, background="transparent", output_format="png", reference_mask=mask)
                uri = nodes_seedream.build_seedream_plan(options, "test")["image_param"]
                with Image.open(io.BytesIO(base64.b64decode(uri.split(",")[1]))) as png:
                    self.assertEqual(png.mode, "RGBA")
                    self.assertEqual(png.convert("RGB").tobytes(), rgb.tobytes())
                    alpha = bytes([255]) * (32 * 48) if mask is None else ((1 - mask) * 255).byte().numpy().tobytes()
                    self.assertEqual(png.getchannel("A").tobytes(), alpha)

    def test_every_saved_preset_resolves_to_its_advertised_size(self):
        for model in seedream_utils.SEEDREAM_PRESETS:
            options = seedream_utils.seedream_size_options(model)
            self.assertEqual(len(options), len(set(options)))
            for choice in options:
                if choice == seedream_utils.SEEDREAM_CUSTOM_SIZE:
                    continue
                with self.subTest(model=model, choice=choice):
                    expected = choice.split()[0 if choice.endswith("(adaptive)") else 1]
                    self.assertEqual(nodes_seedream.resolve_seedream_size(model, choice, 0, 0), expected)

    def test_mixed_formats_and_incomplete_layer_sets_never_share_an_export_stem(self):
        image = Image.new("RGB", (2, 2), "red")
        with (
            tempfile.TemporaryDirectory() as folder,
            mock.patch.object(seedream_utils.folder_paths, "get_output_directory", return_value=folder),
            mock.patch.object(
                seedream_utils.folder_paths, "get_save_image_path", return_value=(folder, "a", 1, "", "")
            ),
        ):
            orphan = Path(folder, "a_00001_layer02.png")
            orphan.write_bytes(b"existing")
            stems = {"a_00001"}
            for fmt, count in itertools.product(("png", "jpeg"), (1, 2, 10)):
                paths = seedream_utils._save_layer_pngs("a", image, [image] * count, fmt)
                self.assertEqual(len(set(paths)), count + 1)
                (stem,) = {name.rsplit("_", 1)[0] for name in paths}
                self.assertNotIn(stem, stems)
                stems.add(stem)
                self.assertTrue(all(Path(folder, name).is_file() for name in paths))
            self.assertEqual(orphan.read_bytes(), b"existing")

    def test_connected_generation_limits_fail_before_encoding_or_billing(self):
        config = {"model": seedream_utils.SEEDREAM_LITE, "images": {"image_1": torch.ones(1, 128, 128, 3)}}
        for option in ("generation_count", "max_images"):
            for value in (True, False, 0, -1, 1.5, 999):
                with (
                    self.subTest(option=option, value=value),
                    mock.patch.object(
                        seedream_utils, "_image_to_base64", side_effect=AssertionError("encoded invalid request")
                    ),
                    self.assertRaises(BytePlusException),
                ):
                    nodes_seedream.build_seedream_plan({**config, option: value}, "test")
        plan = nodes_seedream.build_seedream_plan({**config, "generation_count": None, "max_images": None}, "test")
        self.assertEqual((plan["generation_count"], plan["max_images"]), (1, 1))

    def test_slot_permutations_preserve_numeric_then_batch_order(self):
        images = {
            f"image_{n}": torch.stack([torch.full((128, 128, 3), (n + i) / 12) for i in (0, 1)]) for n in (1, 2, 10)
        }

        def plan(refs):
            return nodes_seedream.build_seedream_plan({"model": nodes_seedream.SEEDREAM_PRO, "images": refs}, "test")

        expected = [plan({"image_1": frame[None]})["image_param"] for batch in images.values() for frame in batch]
        self.assertEqual(plan(torch.cat(list(images.values())))["image_param"], expected)
        for keys in itertools.permutations(images):
            request = plan({k: images[k] for k in keys})
            self.assertEqual(request["n_refs"], 6)
            self.assertEqual(request["image_param"], expected)

    def test_incompatible_model_switch_never_silently_ignores_a_mask(self):
        mask = torch.zeros(1, 128, 128)
        for model in nodes_seedream.SEEDREAM_MODELS:
            if model in (nodes_seedream.SEEDREAM_PRO, nodes_seedream.SEEDREAM_FLASH):
                continue
            with self.subTest(model=model), self.assertRaisesRegex(BytePlusException, "reference_mask"):
                nodes_seedream.build_seedream_plan({"model": model, "reference_mask": mask}, "test")


@requires_comfyui
class SeedreamCancellation(unittest.IsolatedAsyncioTestCase):
    async def test_interrupted_download_cancels_outstanding_siblings_before_return(self):
        for order in (("interrupt", "other"), ("other", "interrupt")):
            started = asyncio.Event()
            finished = asyncio.Event()

            async def download(_session, url, started=started, finished=finished):
                if url == "interrupt":
                    await started.wait()
                    raise mm.InterruptProcessingException()
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    finished.set()

            response = SimpleNamespace(data=[SimpleNamespace(url=u) for u in order])
            client = SimpleNamespace(images=SimpleNamespace(generate=mock.Mock(return_value=response)))
            with (
                self.subTest(order=order),
                mock.patch.object(seedream_utils, "download_url_to_image_tensor_async", download),
                self.assertRaises(mm.InterruptProcessingException),
            ):
                await asyncio.wait_for(seedream_utils.request_url_images(None, client, {}, 0, "model"), timeout=5)
            self.assertTrue(finished.is_set())
            client.images.generate.assert_called_once()

    async def test_stop_during_slow_or_immediate_image_download_reaches_the_batch(self):
        self.addCleanup(mm.interrupt_current_processing, False)
        for stalled in (False, True):
            stop = threading.Event()
            finished = asyncio.Event()

            async def download(_session, _url, stalled=stalled, finished=finished):
                try:
                    mm.interrupt_current_processing()
                    if stalled:
                        await asyncio.Future()
                    return torch.ones(1, 4, 4, 3)
                finally:
                    finished.set()

            response = SimpleNamespace(data=[SimpleNamespace(url="image")])
            client = SimpleNamespace(images=SimpleNamespace(generate=mock.Mock(return_value=response)))
            with self.subTest(stalled=stalled):
                mm.interrupt_current_processing(False)
                with (
                    mock.patch.object(seedream_utils, "download_url_to_image_tensor_async", download),
                    self.assertRaises(mm.InterruptProcessingException),
                ):
                    await asyncio.wait_for(
                        seedream_utils.request_url_images(None, client, {}, 0, "model", stop=stop), 3
                    )
                self.assertTrue(stop.is_set())
                self.assertTrue(finished.is_set())
                client.images.generate.assert_called_once()

    async def test_shared_stop_before_or_during_rate_limit_wait_never_starts_another_request(self):
        class Throttled(Exception):
            pass

        for stopped in (True, False):
            stop = threading.Event()
            if stopped:
                stop.set()
            generate = mock.Mock(side_effect=Throttled)
            client = SimpleNamespace(images=SimpleNamespace(generate=generate))
            with (
                self.subTest(stopped=stopped),
                mock.patch.object(nodes_shared, "ArkRateLimitError", Throttled),
                mock.patch.object(nodes_shared.time, "sleep", lambda _, stop=stop: stop.set()),
                self.assertRaises(mm.InterruptProcessingException),
            ):
                await seedream_utils.request_url_images(None, client, {}, 0, "model", stop=stop)
            self.assertEqual(generate.call_count, 0 if stopped else 1)
