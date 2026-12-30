"""Support the two multi-clip templates on hosts predating core's ConcatenateVideo."""

import io
from contextlib import ExitStack
from fractions import Fraction

import av
import comfy.model_management
from comfy_api.latest import InputImpl, Types, io as comfy_io

from .audio_utils import clip_audio_blocks, mux_audio_blocks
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


def _video_packets(packets):
    # Matroska can omit the leading decode timestamps of a B-frame sequence.
    # Buffer at most one H.264 reorder window and require a real DTS anchor.
    leading = []
    last_dts = None
    for packet in packets:
        comfy.model_management.throw_exception_if_processing_interrupted()
        if not packet.size:
            continue
        if packet.pts is None:
            raise BytePlusException(get_text("err_concat_video_inputs"))
        if packet.dts is None:
            if last_dts is not None or len(leading) >= 16 or (packet.duration or 0) <= 0:
                raise BytePlusException(get_text("err_concat_video_inputs"))
            leading.append(packet)
            continue
        if packet.dts > packet.pts or (last_dts is not None and packet.dts <= last_dts):
            raise BytePlusException(get_text("err_concat_video_inputs"))
        if leading:
            dts = packet.dts
            for prior in reversed(leading):
                dts -= prior.duration
                if dts > prior.pts:
                    raise BytePlusException(get_text("err_concat_video_inputs"))
                prior.dts = dts
            yield from leading
            leading.clear()
        last_dts = packet.dts
        yield packet
    if leading:
        raise BytePlusException(get_text("err_concat_video_inputs"))


def _append_video(source, output, track, offset):
    # Move both presentation and decode timestamps, preserving B-frame reordering.
    stream = source.streams.video[0]
    origin = stream.start_time or 0
    shift = round(offset / stream.time_base) - origin
    rate = stream.average_rate
    step = 1 / (rate * stream.time_base) if rate else Fraction()
    ticks, scale = step.as_integer_ratio()
    quantized = scale > 1
    end = last_index = count = 0
    for packet in _video_packets(source.demux(stream)):
        pts = packet.pts - origin
        if not packet.duration and not step:
            raise BytePlusException(get_text("err_concat_video_inputs"))
        duration = packet.duration or round(step)
        end = max(end, pts + duration)
        if quantized:
            # B-frames arrive out of order. Check each PTS against the nearest
            # frame within half a tick, using integers (24 fps = 125/3 ms).
            position = pts * scale
            index = (position + ticks // 2) // ticks
            quantized = (
                pts >= 0 and 2 * abs(position - index * ticks) <= scale and abs(duration * scale - ticks) < scale
            )
            last_index = max(last_index, index)
            count += 1
        packet.dts += shift
        packet.pts += shift
        packet.stream = track
        output.mux(packet)
    if not end:
        raise BytePlusException(get_text("err_concat_video_empty"))
    # Keep the exact accumulated offset. A 24 fps Matroska packet can carry
    # only 41 ms, so adding its rounded end at every join would lose time.
    if quantized and last_index + 1 == count:
        return offset + count / rate
    return offset + end * stream.time_base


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
                mux_audio_blocks(
                    output,
                    track,
                    clip_audio_blocks(clip, track.codec_context),
                    round(elapsed * rate),
                    round(end * rate),
                )
            elapsed = end
        if track is not None:
            if audio is not None:
                samples = min(waveform.shape[-1], round(elapsed * rate))
                blocks = (chunk.float().cpu().numpy() for chunk in waveform[:, :samples].split(4096, dim=-1))
                mux_audio_blocks(output, track, blocks, 0, samples)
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
