"""Support the two multi-clip templates on hosts predating core's ConcatenateVideo."""

import io
from contextlib import ExitStack
from fractions import Fraction
from itertools import chain

import av
import comfy.model_management
import numpy as np
from comfy_api.latest import InputImpl, Types, io as comfy_io

from .nodes_shared import BytePlusException, get_text, ordered_slot_values, video_variant


def missing_video_nodes():
    # Core extras load before custom nodes. Never replace core or another pack's implementation.
    if hasattr(InputImpl, "VideoFromList"):
        return []
    from nodes import NODE_CLASS_MAPPINGS

    return [] if "ConcatenateVideo" in NODE_CLASS_MAPPINGS else [_BytePlusConcatenateVideo]


def _open_clip(video, codec):
    comfy.model_management.throw_exception_if_processing_interrupted()
    if isinstance(video, InputImpl.VideoFromFile) and video_variant(video) == "":
        source = video.get_stream_source()
        if isinstance(source, io.BytesIO):
            # A clip can be connected more than once. Each demuxer needs its own cursor.
            source = io.BytesIO(source.getvalue())
    else:
        source = io.BytesIO()
        video.save_to(source, format=Types.VideoContainer.MP4, codec=Types.VideoCodec(codec))
        source.seek(0)
    return av.open(source, options={"protocol_whitelist": "file"})


def _append_video(source, output, track, offset):
    # Move both presentation and decode timestamps, preserving B-frame reordering.
    stream = source.streams.video[0]
    shift = round(offset / stream.time_base) - (stream.start_time or 0)
    end = offset
    for packet in source.demux(stream):
        comfy.model_management.throw_exception_if_processing_interrupted()
        if not packet.size:
            continue
        if packet.dts is None or packet.pts is None:
            raise BytePlusException(get_text("err_concat_video_inputs"))
        packet.dts += shift
        packet.pts += shift
        duration = packet.duration or round(1 / (stream.average_rate * stream.time_base))
        end = max(end, (packet.pts + duration) * stream.time_base)
        packet.stream = track
        output.mux(packet)
    if end == offset:
        raise BytePlusException(get_text("err_concat_video_empty"))
    return end


def _audio_blocks(source, codec):
    if not source.streams.audio:
        return
    video = source.streams.video[0]
    origin = (video.start_time or 0) * video.time_base
    source.seek(0)
    resampler = av.AudioResampler(format="fltp", layout=codec.layout.name, rate=codec.rate)
    cursor = 0
    for frame in chain(source.decode(audio=0), (None,)):
        comfy.model_management.throw_exception_if_processing_interrupted()
        for block in resampler.resample(frame):
            # Preserve delayed audio and trim samples before this clip's video origin.
            start = cursor
            if block.pts is not None and block.time_base:
                start = round((block.pts * block.time_base - origin) * codec.rate)
            while cursor < start:
                size = min(1024, start - cursor)
                yield np.zeros((codec.channels, size), dtype=np.float32)
                cursor += size
            if start + block.samples > cursor:
                yield block.to_ndarray()[:, cursor - start :]
                cursor = start + block.samples


def _append_audio(output, track, blocks, start, stop):
    # AAC pads the last packet. Trim each clip or fill a missing track with
    # silence so the next soundtrack starts on its own video boundary.
    codec = track.codec_context
    cursor = start
    while cursor < stop:
        comfy.model_management.throw_exception_if_processing_interrupted()
        block = next(blocks, None)
        if block is None:
            block = np.zeros((codec.channels, min(1024, stop - cursor)), dtype=np.float32)
        frame = av.AudioFrame.from_ndarray(
            np.ascontiguousarray(block[:, : stop - cursor]), format="fltp", layout=codec.layout.name
        )
        frame.sample_rate = codec.rate
        frame.pts = cursor
        frame.time_base = Fraction(1, codec.rate)
        output.mux(track.encode(frame))
        cursor += frame.samples


def _join(clips, audio):
    def config(clip):
        codec = clip.streams.video[0].codec_context
        return codec.width, codec.height, codec.name, codec.extradata

    first = config(clips[0])
    if any(config(clip) != first for clip in clips[1:]):
        raise BytePlusException(get_text("err_concat_video_inputs"))

    # Keep encoded video packets. Materializing three 720p clips as float
    # image batches would consume several GiB before SaveVideo runs.
    result = io.BytesIO()
    with av.open(result, "w", format="mp4") as output:
        video = output.add_stream_from_template(clips[0].streams.video[0], opaque=True)
        sound = next((clip.streams.audio[0].codec_context for clip in clips if clip.streams.audio), None)
        track = None
        if audio is not None:
            waveform = audio["waveform"][0]
            layout = {1: "mono", 2: "stereo", 6: "5.1"}[waveform.shape[0]]
            track = output.add_stream("aac", rate=int(audio["sample_rate"]), layout=layout)
        elif sound is not None:
            track = output.add_stream("aac", rate=sound.rate, layout=sound.layout.name)
        if track is not None:
            rate = track.codec_context.rate
        elapsed = Fraction()
        for clip in clips:
            end = _append_video(clip, output, video, elapsed)
            if track is not None and audio is None:
                _append_audio(
                    output, track, _audio_blocks(clip, track.codec_context), round(elapsed * rate), round(end * rate)
                )
            elapsed = end
        if track is not None:
            if audio is not None:
                samples = min(waveform.shape[-1], round(elapsed * rate))
                blocks = (chunk.float().cpu().numpy() for chunk in waveform[:, :samples].split(4096, dim=-1))
                _append_audio(output, track, blocks, 0, samples)
            output.mux(track.encode(None))
    result.seek(0)
    return InputImpl.VideoFromFile(result)


class _BytePlusConcatenateVideo(comfy_io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return comfy_io.Schema(
            node_id="ConcatenateVideo",
            display_name="Concatenate Video",
            category="video",
            essentials_category="Video Tools",
            description="Append compatible video clips in order.",
            inputs=[
                comfy_io.Autogrow.Input(
                    "videos",
                    template=comfy_io.Autogrow.TemplatePrefix(
                        comfy_io.Video.Input("video"), prefix="video", min=1, max=100
                    ),
                ),
                comfy_io.Combo.Input("codec", options=Types.VideoCodec.as_input(), default="auto", advanced=True),
                comfy_io.Audio.Input("complete_audio", optional=True, advanced=True),
            ],
            outputs=[comfy_io.Video.Output()],
            is_input_list=True,
        )

    @classmethod
    def execute(cls, videos, codec=None, complete_audio=None):
        segments = [clip for group in ordered_slot_values(videos) for clip in group]
        if not segments:
            raise BytePlusException(get_text("err_concat_video_empty"))
        try:
            with ExitStack() as stack:
                clips = [stack.enter_context(_open_clip(clip, codec[0] if codec else "auto")) for clip in segments]
                return comfy_io.NodeOutput(_join(clips, complete_audio[0] if complete_audio else None))
        except (av.error.FFmpegError, ValueError, IndexError, KeyError, TypeError, ArithmeticError):
            raise BytePlusException(get_text("err_concat_video_inputs")) from None
