import io
import math
import wave
from collections.abc import Iterable
from fractions import Fraction
from importlib import import_module
from itertools import chain

import comfy.model_management
import numpy
import torch

from .nodes_shared import BytePlusException, get_text


def _sample_rate(value):
    try:
        rate = int(value)
    except (TypeError, ValueError, OverflowError):
        raise BytePlusException(get_text("speech_audio_invalid")) from None
    if (
        rate <= 0
        or isinstance(value, (bool, numpy.bool_))
        or (isinstance(value, (float, numpy.floating)) and value != rate)
    ):
        raise BytePlusException(get_text("speech_audio_invalid"))
    return rate


def _audio_input(audio):
    """Validate shape and rate without copying sample data to inspect clip metadata."""
    if not isinstance(audio, dict):
        raise BytePlusException(get_text("speech_audio_invalid"))
    waveform = audio.get("waveform")
    if not isinstance(waveform, torch.Tensor) or waveform.ndim not in (2, 3) or not waveform.numel():
        raise BytePlusException(get_text("speech_audio_invalid"))
    return waveform, _sample_rate(audio.get("sample_rate", audio.get("sampler_rate")))


def audio_waveform(audio):
    """First clip of a ComfyUI AUDIO as ([channels, samples] float tensor on CPU, sample_rate)."""
    waveform, sample_rate = _audio_input(audio)
    clip = waveform[0] if waveform.ndim == 3 else waveform
    return clip.detach().cpu().float(), sample_rate


def audio_duration(audio):
    waveform, sample_rate = _audio_input(audio)
    return waveform.shape[-1] / sample_rate


def reported_duration(value):
    """A finite, non-negative duration in the provider's units, or None if missing or invalid."""
    if isinstance(value, bool):
        return None
    try:
        duration = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return duration if 0 <= duration < math.inf else None


def audio_channels(audio):
    waveform, _ = _audio_input(audio)
    return int(waveform.shape[-2])


def pcm16_wav_size(audio, sample_rate=None, mono=False):
    """First clip including its 44-byte WAV header, rounded up to whole frames."""
    waveform, source = _audio_input(audio)
    frames = waveform.shape[-1]
    if sample_rate is not None:
        frames = (frames * _sample_rate(sample_rate) + source - 1) // source
    return 44 + 2 * frames * (1 if mono else waveform.shape[-2])


def _resample(waveform, source_rate, target_rate):
    if source_rate == target_rate:
        return waveform
    # The sinc kernel grows with the product of the reduced rates. The polyphase
    # filter grows linearly. Bound both, allowing every EmptyAudio rate.
    factor = max(source_rate, target_rate) // math.gcd(source_rate, target_rate)
    if factor > 192000:
        raise BytePlusException(get_text("speech_resample_rate", source=source_rate, target=target_rate))
    if factor <= 512:  # Includes 44.1 kHz to 16 kHz (441:160).
        for module in ("comfy.audio", "torchaudio.functional"):
            try:
                resample = getattr(import_module(module), "resample", None)
            except ImportError:
                continue
            if resample is not None:
                return resample(waveform, source_rate, target_rate)

    from scipy.signal import resample_poly

    return torch.from_numpy(resample_poly(waveform.numpy(), target_rate, source_rate, axis=-1))


def audio_to_wav_bytes(audio, sample_rate=None, mono=False):
    """
    Encode a ComfyUI AUDIO as 16-bit PCM WAV bytes, optionally downmixed to
    mono and resampled.
    """
    waveform, source_rate = audio_waveform(audio)
    if mono and waveform.shape[0] > 1:
        waveform = waveform.mean(dim=0, keepdim=True)
    target_rate = source_rate if sample_rate is None else _sample_rate(sample_rate)
    waveform = _resample(waveform, source_rate, target_rate)
    # Scale only the new clamp result. Interleave the channels while casting to PCM.
    frames = torch.clamp(waveform, -1.0, 1.0).mul_(32767.0).T.to(torch.int16, memory_format=torch.contiguous_format)
    with io.BytesIO() as buffer:
        with wave.open(buffer, "wb") as wav_file:
            wav_file.setnchannels(int(waveform.shape[0]))
            wav_file.setsampwidth(2)
            wav_file.setframerate(target_rate)
            wav_file.writeframes(frames.numpy())
        return buffer.getvalue()


def pcm16_to_audio(data, sample_rate, channels=1):
    """Raw little-endian 16-bit PCM -> ComfyUI AUDIO."""
    if type(channels) is not int or channels <= 0:
        raise BytePlusException(get_text("speech_audio_invalid"))
    sample_rate = _sample_rate(sample_rate)
    frame_bytes = 2 * channels
    usable = len(data) - len(data) % frame_bytes
    if usable <= 0:
        raise BytePlusException(get_text("speech_audio_decode_failed", e="no audio samples"))
    # Deinterleave directly into the final, writable channel-first buffer.
    samples = numpy.frombuffer(data, dtype="<i2", count=usable // 2).reshape(-1, channels)
    waveform = numpy.multiply(samples.T, 1.0 / 32768.0, dtype=numpy.float32, order="C")
    return {"waveform": torch.from_numpy(waveform)[None], "sample_rate": sample_rate}


_SAMPLE_SCALES = {"u8": None, "s16": 32768.0, "s32": 2147483648.0, "flt": 1.0, "dbl": 1.0}


def decode_audio_bytes(data):
    """Decode encoded audio (wav, mp3, ogg/opus, ...) with PyAV -> ComfyUI AUDIO."""
    try:
        import av

        chunks = []
        sample_rate = None
        with av.open(io.BytesIO(data)) as container:
            stream = container.streams.audio[0]
            for frame in container.decode(stream):
                array = frame.to_ndarray()
                channels = len(frame.layout.channels)
                if not frame.format.is_planar:
                    array = array.reshape(-1, channels).T
                kind = frame.format.name.rstrip("p")
                if kind == "u8":
                    array = (array.astype(numpy.float32) - 128.0) / 128.0
                else:
                    array = array.astype(numpy.float32) / _SAMPLE_SCALES.get(kind, 1.0)
                chunks.append(array)
                sample_rate = frame.sample_rate
        if not chunks or not sample_rate:
            raise ValueError("no audio frames")
        waveform = torch.from_numpy(numpy.concatenate(chunks, axis=1).copy())
        return {"waveform": waveform[None], "sample_rate": int(sample_rate)}
    except BytePlusException:
        raise
    except Exception as e:
        raise BytePlusException(get_text("speech_audio_decode_failed", e=e)) from e


def clip_audio_blocks(source, codec):
    """Decode a clip on its own video timeline, resampled for the destination AAC track."""
    import av

    if not source.streams.audio:
        return
    video = source.streams.video[0]
    origin = (video.start_time or 0) * video.time_base
    # A video seek to zero can skip the AAC priming packet and erase the first sound.
    audio = source.streams.audio[0]
    source.seek((audio.start_time or 0) - 1, stream=audio)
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
                yield numpy.zeros((codec.channels, size), dtype=numpy.float32)
                cursor += size
            if start + block.samples > cursor:
                yield block.to_ndarray()[:, cursor - start :]
                cursor = start + block.samples


def mux_audio_blocks(output, track, blocks, start, stop):
    import av

    # AAC pads the last packet. Trim each clip or fill a missing track with
    # silence so the next soundtrack starts on its own video boundary.
    codec = track.codec_context
    cursor = start
    while cursor < stop:
        comfy.model_management.throw_exception_if_processing_interrupted()
        block = next(blocks, None)
        if block is None:
            block = numpy.zeros((codec.channels, min(1024, stop - cursor)), dtype=numpy.float32)
        frame = av.AudioFrame.from_ndarray(
            numpy.ascontiguousarray(block[:, : stop - cursor]), format="fltp", layout=codec.layout.name
        )
        frame.sample_rate = codec.rate
        frame.pts = cursor
        frame.time_base = Fraction(1, codec.rate)
        output.mux(track.encode(frame))
        cursor += frame.samples


def _time_ms(item, ms_key, seconds_key):
    value = item.get(ms_key)
    if type(value) in (int, float) and 0 <= value < math.inf:
        return int(value)
    value = item.get(seconds_key)
    if type(value) in (int, float) and 0 <= value * 1000 < math.inf:
        return round(value * 1000)
    return None


def _timed_word(words):
    for word in words:
        if not isinstance(word, dict):
            continue
        start = _time_ms(word, "start_time", "startTime")
        end = _time_ms(word, "end_time", "endTime")
        if start is not None and end is not None:
            return start, end
    return None, None


def subtitle_segments(items):
    """
    Normalize utterance/sentence lists from Seed Speech responses into
    [{"start_ms", "end_ms", "text", "speaker", "channel"}]. Accepts millisecond fields
    (start_time/end_time) and second fields (startTime/endTime), and falls back
    to the first/last timed word.
    """
    if isinstance(items, dict):
        items = (items,)
    elif not isinstance(items, Iterable):
        return []
    segments = []
    for item in items:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        start = _time_ms(item, "start_time", "startTime")
        end = _time_ms(item, "end_time", "endTime")
        if not text or start is None or end is None:
            words = item.get("words")
            if not isinstance(words, (list, tuple)):
                continue
            if not text:
                text = "".join(str(w.get("word") or w.get("text") or "") for w in words if isinstance(w, dict))
            if start is None:
                start, _ = _timed_word(words)
            if end is None:
                _, end = _timed_word(reversed(words))
        text = str(text or "").strip()
        if start is None or end is None or not text:
            continue
        additions = item.get("additions") if isinstance(item.get("additions"), dict) else {}
        speaker = additions.get("speaker")
        if speaker is None or speaker == "":
            speaker = item.get("speaker")
        channel = additions.get("channel_id")
        segments.append(
            {
                "start_ms": start,
                "end_ms": max(end, start),
                "text": text,
                "speaker": str(speaker) if speaker is not None else "",
                "channel": str(channel) if channel is not None else "",
            }
        )
    return segments


def _srt_time(ms):
    hours, rest = divmod(int(ms), 3600000)
    minutes, rest = divmod(rest, 60000)
    seconds, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def build_srt(segments, with_speaker=False):
    """SRT text; with_speaker prefixes channel and speaker labels when present."""
    blocks = []
    for index, segment in enumerate(segments, start=1):
        text = segment["text"]
        if with_speaker:
            labels = []
            if segment.get("channel"):
                labels.append(f"Channel {segment['channel']}")
            if segment.get("speaker"):
                labels.append(f"Speaker {segment['speaker']}")
            if labels:
                text = f"{' / '.join(labels)}: {text}"
        blocks.append(f"{index}\n{_srt_time(segment['start_ms'])} --> {_srt_time(segment['end_ms'])}\n{text}\n")
    return "\n".join(blocks)
