"""Regression cases for partially malformed Seed Speech replies."""

import base64
import itertools
import json
import unittest
from unittest import mock

from tests.support import COMFY_ROOT, isolate_credentials, requires_comfyui

if COMFY_ROOT:
    from byteplus_plugin_test.nodes import nodes_speech, speech_api
    from byteplus_plugin_test.nodes.nodes_shared import BytePlusException


def setUpModule():
    if COMFY_ROOT:
        unittest.addModuleCleanup(isolate_credentials())


def response(payload, headers=None):
    return speech_api.SpeechResponse(200, headers, json.dumps(payload).encode())


@requires_comfyui
class SpeechProperties(unittest.IsolatedAsyncioTestCase):
    def test_tts_chunks_keep_order_across_padding_and_whitespace(self):
        for size, padded, separator in itertools.product(range(1, 7), (True, False), ("", " \t\r\n")):
            chunks = [bytes(range(size)), b"\x10\x20", bytes(reversed(range(size)))]
            stream = []
            for chunk in chunks:
                encoded = base64.b64encode(chunk).decode()
                if not padded:
                    encoded = encoded.rstrip("=")
                stream.append({"code": 0, "data": separator.join(encoded)})
            with self.subTest(size=size, padded=padded, separator=separator):
                pcm, _ = nodes_speech.parse_tts_stream("TTS", response(stream))
                self.assertEqual(pcm, b"".join(chunks))

    def test_malformed_audio_cannot_silently_drop_or_truncate_a_middle_chunk(self):
        for bad in ("A", "!!!!", "AA==AA==", "AAA=!!!", "AA=", " \r\n", "AA?A", "AA\u2603A", 0, 123, False, [], {}):
            chunks = [{"code": 0, "data": data} for data in ("AQI=", bad, "AwQ=")]
            with self.subTest(bad=bad), self.assertRaises(BytePlusException):
                nodes_speech.parse_tts_stream("TTS", response(chunks))

    def test_audio_and_subtitle_events_survive_null_and_empty_metadata_frames(self):
        cues = [{"text": "one"}, {"text": "two"}]
        frames = [
            {"code": 0, "data": "AQI="},
            {"code": 0, "sentence": cues[0]},
            {"code": 0, "data": "", "subtitle": [cues[1]]},
            {"code": 0, "data": "AwQ="},
            {"code": 20000000, "data": None},
        ]
        self.assertEqual(nodes_speech.parse_tts_stream("TTS", response(frames)), (bytes(range(1, 5)), cues))

    def test_framing_preserves_speech_events_and_ignores_sse_metadata(self):
        frames = [
            '{"code":0,"data":"AQI="}',
            '{"sentence":{"text":"cue"}}',
            '{"data":"AwQ="}',
            '{"code":20000000,"data":null}',
        ]
        expected = (bytes(range(1, 5)), [{"text": "cue"}])
        forms = ["".join(frames), "[" + ",".join(frames) + "]", "\n".join(frames)]
        for newline in ("\n", "\r\n", "\r"):
            lines = ['\ufeff: keepalive {"code":45000151}', "id: 3", "event: audio", "retry: 1000", ""]
            lines.extend("data: " + frame for frame in frames)
            forms.append(newline.join(lines))
        for index, text in enumerate(forms):
            with self.subTest(form=index):
                stream = speech_api.SpeechResponse(200, {}, text.encode())
                self.assertEqual(nodes_speech.parse_tts_stream("TTS", stream), expected)

    def test_malformed_stream_records_fail_without_echoing_the_payload(self):
        private = "private transcript"
        for prefix, bad in itertools.product(
            ("", "data: "), (private, json.dumps(private), f'["{private}"]', '{"data":')
        ):
            text = f'{{"data":"AQI="}}\n{prefix}{bad}\n{{"data":"AwQ="}}'
            stream = speech_api.SpeechResponse(200, {}, text.encode())
            with self.subTest(prefix=prefix, bad=bad):
                with self.assertRaises(BytePlusException) as error:
                    nodes_speech.parse_tts_stream("TTS", stream)
                self.assertNotIn(private, str(error.exception))

    def test_streamed_service_errors_still_use_provider_codes_and_sanitized_guidance(self):
        data = b'data: {"data":"AQI="}\ndata: {"code":45000151,"message":"private transcript"}\n'
        with self.assertRaisesRegex(BytePlusException, "45000151") as error:
            nodes_speech.parse_tts_stream("TTS", speech_api.SpeechResponse(200, {}, data))
        self.assertNotIn("private transcript", str(error.exception))

    async def test_seed_audio_preserves_clip_and_raw_subtitles_when_optional_fields_are_malformed(self):
        cue = {"text": "first", "start_time": 0, "end_time": 10}
        other = {**cue, "text": "alternate"}
        for sentences, duration in itertools.product(
            (3, True, [None], cue, [cue]), ("unknown", float("inf"), -1, True, 10**400, 2)
        ):
            subtitle = {"sentences": sentences, "utterances": [other], "metadata": {"language": "en"}}
            payload = {
                "code": 0,
                "audio": base64.b64encode(bytes(3200)).decode(),
                "subtitle": subtitle,
                "duration": duration,
            }
            with (
                self.subTest(sentences=sentences, duration=duration),
                mock.patch.object(nodes_speech, "speech_post", return_value=response(payload)) as post,
            ):
                audio, subtitles, srt, seconds, _ = await nodes_speech._seed_audio_once(object(), {}, "pcm", 16000)
                post.assert_awaited_once()
                self.assertEqual(audio["waveform"].shape[-1], 1600)
                self.assertEqual(seconds, 2.0 if duration == 2 else 0.1)
                decoded = json.loads(subtitles)
                self.assertEqual(decoded["raw"], subtitle)
                expected = "first" if sentences in (cue, [cue]) else "alternate"
                self.assertEqual([s["text"] for s in decoded["segments"]], [expected])
                self.assertIn(expected, srt)

    def test_asr_duration_uses_finite_metadata_and_keeps_the_transcript(self):
        for primary, fallback in itertools.product((None, -1, "NaN", "inf", True, 10**400, 2500), (None, -5, "1250")):
            result = {"text": "sample", "utterances": [], "additions": [{"duration": fallback}]}
            body = {"audio_info": [{"duration": primary}], "result": [result]}
            with self.subTest(primary=primary, fallback=fallback):
                text, _, _, duration = nodes_speech._asr_outputs("ASR", body, False).args
                self.assertEqual(text, "sample")
                self.assertEqual(duration, 2.5 if primary == 2500 else 1.25 if fallback == "1250" else 0.0)

    async def test_asr_failure_code_always_precedes_a_partial_transcript(self):
        for where, code, status in itertools.product(
            ("error", "header", "root"), (None, 0, "20000000", 20000002), (20000000, 20000001, 20000003)
        ):
            fields = {"code": code, "status_code": "45000151"}
            payload = fields if where == "root" else {where: fields}
            payload["result"] = {"text": "private transcript"}
            reply = response(payload, {"X-Api-Status-Code": status})
            with (
                self.subTest(where=where, code=code, status=status),
                mock.patch.object(nodes_speech, "speech_post", return_value=reply) as post,
            ):
                with self.assertRaisesRegex(BytePlusException, "45000151") as error:
                    await nodes_speech.BytePlusSeedASR.execute(
                        object(), "seed-asr-2.5-fast", audio_url="https://example.org/a.wav"
                    )
                post.assert_awaited_once()
                self.assertNotIn("private transcript", str(error.exception))
