"""Old-host support for the core video join used in the two multi-shot templates."""

import io
import unittest
from fractions import Fraction
from types import SimpleNamespace
from unittest import mock

from tests.support import COMFY_ROOT, crop_video_file, isolate_credentials, requires_comfyui

if COMFY_ROOT:
    import av
    import comfy.model_management as mm
    import numpy as np
    import torch
    from comfy_api.latest import InputImpl, Types, _io

    from byteplus_plugin_test.nodes import nodes_seedance2, video_compat
    from byteplus_plugin_test.nodes.nodes_shared import BytePlusException


def setUpModule():
    if COMFY_ROOT:
        unittest.addModuleCleanup(isolate_credentials())


def sound(rate, channels=1):
    samples = 0.3 * torch.sin(torch.arange(rate * 2) * 0.1)
    return {"sample_rate": rate, "waveform": samples.repeat(1, channels, 1)}


def clip(brightness, audio=None, width=96):
    components = Types.VideoComponents(
        images=torch.full((5, 64, width, 3), brightness),
        frame_rate=Fraction(10),
        audio=audio,
    )
    data = io.BytesIO()
    InputImpl.VideoFromComponents(components).save_to(data, format=Types.VideoContainer.MP4)
    return InputImpl.VideoFromFile(data)


def encoded_frames(video):
    with av.open(video.get_stream_source()) as source:
        return [bytes(packet) for packet in source.demux(video=0) if packet.size]


def matroska_clip(rate=24, gap=0):
    # Matroska omits the first decode timestamps when frames are reordered.
    data = io.BytesIO()
    with av.open(data, "w", format="matroska") as output:
        video = output.add_stream("h264", rate=rate)
        encoder = video.codec_context
        encoder.width, encoder.height, encoder.pix_fmt = 96, 64, "yuv420p"
        encoder.options = {"x264-params": "bframes=2:b-adapt=0"}
        for i in range(48):
            frame = av.VideoFrame.from_ndarray(np.full((64, 96, 3), 4 * i, np.uint8), format="rgb24")
            frame.pts, frame.time_base = i + (gap if i >= 24 else 0), 1 / Fraction(rate)
            output.mux(video.encode(frame))
        output.mux(video.encode(None))
    return InputImpl.VideoFromFile(data)


def short_tone_clip(delay):
    """A 15 ms tone exposes lost AAC priming, especially without B-frames."""
    data = io.BytesIO()
    with av.open(data, "w", format="mp4") as output:
        video = output.add_stream("h264", rate=24)
        encoder = video.codec_context
        encoder.width, encoder.height, encoder.pix_fmt = 96, 64, "yuv420p"
        encoder.options = {"bf": "0"}
        audio = output.add_stream("aac", rate=16000, layout="mono")
        for i in range(48):
            output.mux(video.encode(av.VideoFrame.from_ndarray(np.full((64, 96, 3), i, np.uint8), format="rgb24")))
        output.mux(video.encode(None))
        samples = np.zeros((1, 32000 - delay), np.float32)
        samples[0, :240] = 0.35 * np.sin(np.arange(240) * 0.12)
        frame = av.AudioFrame.from_ndarray(samples, format="fltp", layout="mono")
        frame.sample_rate, frame.time_base, frame.pts = 16000, Fraction(1, 16000), delay
        output.mux(audio.encode(frame))
        output.mux(audio.encode(None))
    return InputImpl.VideoFromFile(data)


@requires_comfyui
class VideoCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.join = video_compat._BytePlusConcatenateVideo

    def test_only_backfills_an_absent_core_node(self):
        registry = {}
        with mock.patch.dict("sys.modules", {"nodes": SimpleNamespace(NODE_CLASS_MAPPINGS=registry)}):
            expected = [] if hasattr(InputImpl, "VideoFromList") else [self.join]
            self.assertEqual(video_compat.missing_video_nodes(), expected)
            with mock.patch.object(video_compat, "InputImpl", SimpleNamespace()):
                self.assertEqual(video_compat.missing_video_nodes(), [self.join])
                registry["ConcatenateVideo"] = object()
                self.assertEqual(video_compat.missing_video_nodes(), [])

    def test_active_crop_is_applied(self):
        cropped = crop_video_file(clip(0.3).get_stream_source()).as_cropped(0, 0, 48, 64)
        (video,) = self.join.execute({"video0": [cropped]}).args
        self.assertEqual(video.get_dimensions(), (48, 64))

    def test_matroska_b_frames_keep_presentation_order_across_join(self):
        source = matroska_clip()
        (joined,) = self.join.execute({"video0": [source, source]}).args
        self.assertEqual(encoded_frames(joined), encoded_frames(source) * 2)
        with av.open(joined.get_stream_source()) as container:
            times = [frame.time for frame in container.decode(video=0)]
        np.testing.assert_allclose(times, np.arange(96) / 24, atol=0.002)

    def test_matroska_joins_do_not_accumulate_timebase_rounding(self):
        for rate in (Fraction(24), Fraction(30000, 1001)):
            with self.subTest(rate=rate):
                source = matroska_clip(rate)
                (joined,) = self.join.execute({"video0": [source] * 10}).args
                with av.open(joined.get_stream_source()) as container:
                    times = sorted(p.pts * p.time_base for p in container.demux(video=0) if p.size)
                self.assertEqual(len(times), 480)
                for i, start in enumerate(times[::48]):
                    self.assertLessEqual(abs(start - i * 48 / rate), Fraction(1, 2000))

    def test_matroska_variable_frame_spacing_preserves_the_video_gap(self):
        source = matroska_clip(gap=2)
        with av.open(source.get_stream_source()) as container:
            end = max((p.pts + p.duration) * p.time_base for p in container.demux(video=0) if p.size)
        (joined,) = self.join.execute({"video0": [source, source]}).args
        with av.open(joined.get_stream_source()) as container:
            times = sorted(p.pts * p.time_base for p in container.demux(video=0) if p.size)
        self.assertEqual(times[48], end)

    def test_rejects_ambiguous_or_invalid_packet_timing(self):
        for timing in (
            [(0, None)],  # No decode timestamp to anchor the leading packet.
            [(0, 0), (1, None), (2, 2)],  # Midstream gap.
            [(None, 0)],  # Missing presentation timestamp.
            [(0, None), (2, 2)],  # Backfill would decode after presentation.
            [(0, 0), (1, 0)],  # Duplicate decode timestamp.
        ):
            packets = [SimpleNamespace(size=1, pts=pts, dts=dts, duration=1) for pts, dts in timing]
            with self.subTest(timing=timing), self.assertRaises(BytePlusException):
                list(video_compat._video_packets(packets))

    def test_audio_offset_is_relative_to_each_clip(self):
        # Shift the encoded tone forward by a quarter-second without adding silence to the data.
        data = io.BytesIO()
        source = clip(0.2, sound(16000))
        with av.open(source.get_stream_source()) as src, av.open(data, "w", format="mp4") as dst:
            streams = [dst.add_stream_from_template(s) for s in src.streams]
            for packet in src.demux():
                if packet.size:
                    if packet.stream.type == "audio":
                        delay = round(Fraction(1, 4) / packet.time_base)
                        packet.pts += delay
                        packet.dts += delay
                    packet.stream = streams[packet.stream.index]
                    dst.mux(packet)
        delayed = InputImpl.VideoFromFile(data)
        (video,) = self.join.execute({"video0": [delayed, delayed]}).args
        samples = video.get_components().audio["waveform"][0, 0]
        for start in (0, 8000):
            self.assertLess(samples[start : start + 3200].abs().mean(), 0.01)
            self.assertGreater(samples[start + 4800 : start + 7200].abs().mean(), 0.1)

    def test_opening_sound_stays_at_its_video_offset_after_join_or_resize(self):
        for delay in (0, 4000):
            source = short_tone_clip(delay)
            for operation in ("join", "resize"):
                with self.subTest(delay=delay, operation=operation):
                    if operation == "join":
                        (result,) = self.join.execute({"video0": [source, source]}).args
                        starts = (0, 32000)
                    else:
                        result = nodes_seedance2.scale_video(source, 128, 96)
                        starts = (0,)
                    with av.open(result.get_stream_source()) as container:
                        samples = np.concatenate([f.to_ndarray()[0] for f in container.decode(audio=0)])
                    self.assertEqual(result.get_frame_count(), 48 * len(starts))
                    for start in starts:
                        onset = start + delay
                        self.assertGreater(np.abs(samples[onset : onset + 240]).mean(), 0.1)
                        if delay:
                            self.assertLess(np.abs(samples[start : onset - 240]).mean(), 0.01)

    def test_template_binding_preserves_packet_order_and_silent_gaps(self):
        schema = self.join.define_schema()
        self.assertEqual(schema.node_id, "ConcatenateVideo")
        self.assertTrue(schema.is_input_list)
        self.assertEqual(schema.inputs[1].default, "auto")
        self.assertTrue(schema.inputs[2].optional)
        clips = [clip(0.1, sound(16000)), clip(0.4), clip(0.8, sound(24000, 2))]
        values = {f"videos.video{i}": [clips[i]] for i in (2, 0, 1)}
        values["codec"] = ["auto"]
        _, _, data = _io.get_finalized_class_inputs(self.join.INPUT_TYPES(), values)
        inputs = _io.build_nested_inputs(values, data)
        with mock.patch.object(InputImpl.VideoFromFile, "get_components", side_effect=AssertionError("decoded video")):
            (video,) = self.join.execute(**inputs).args
        self.assertEqual(encoded_frames(video), [frame for item in clips for frame in encoded_frames(item)])
        self.assertEqual(video.get_frame_count(), 15)
        self.assertAlmostEqual(video.get_duration(), 1.5, places=2)
        result = video.get_components()
        samples = result.audio["waveform"][0, 0]
        rate = result.audio["sample_rate"]
        energy = [samples[i * rate // 2 + 512 : (i + 1) * rate // 2 - 512].abs().mean() for i in range(3)]
        self.assertGreater(energy[0], 0.1)
        self.assertLess(energy[1], 0.01)
        self.assertGreater(energy[2], 0.1)

    def test_list_outputs_repeated_clip_and_complete_audio(self):
        silent = clip(0.5)
        inputs = {"video10": [silent], "video2": [silent, clip(0.9)]}
        (video,) = self.join.execute(inputs, ["auto"]).args
        self.assertIsNone(video.get_components().audio)
        expected = [frame for item in [*inputs["video2"], silent] for frame in encoded_frames(item)]
        self.assertEqual(encoded_frames(video), expected)
        replacement = sound(16000, 2)
        (video,) = self.join.execute({"video0": [silent, clip(0.3, sound(24000))]}, ["auto"], [replacement]).args
        audio = video.get_components().audio
        self.assertEqual(audio["sample_rate"], 16000)
        self.assertEqual(audio["waveform"].shape[1], 2)
        self.assertGreater(audio["waveform"][..., :8000].abs().mean(), 0.1)
        self.assertAlmostEqual(video.get_duration(), 1.0, places=2)

    def test_component_inputs_and_active_trim(self):
        component = InputImpl.VideoFromComponents(clip(0.1).get_components())
        (video,) = self.join.execute({"video0": [component, component]}, ["h264"]).args
        self.assertEqual(video.get_frame_count(), 10)
        trimmed = clip(0.3).as_trimmed(start_time=0.2, duration=0.2)
        (video,) = self.join.execute({"video0": [trimmed]}).args
        self.assertEqual(video.get_frame_count(), 2)

    def test_rejects_incompatible_clips_and_honours_stop(self):
        with self.assertRaises(BytePlusException):
            self.join.execute({})
        source = clip(0.3)
        with self.assertRaises(BytePlusException):
            self.join.execute({"video0": [source, clip(0.4, width=128)]})
        with mock.patch.object(
            mm, "throw_exception_if_processing_interrupted", side_effect=mm.InterruptProcessingException
        ):
            with self.assertRaises(mm.InterruptProcessingException):
                self.join.execute({"video0": [source]})
            with self.assertRaises(mm.InterruptProcessingException):
                nodes_seedance2._fit_reference_video(source, 1, "Seedance 2.5", "720p", False, True)
        self.assertEqual(source.get_frame_count(), 5)
