"""
Seed LLM node shaped like ComfyUI core's ByteDanceSeedNode (nodes_bytedance_llm.py).

Same inputs as core (prompt, model with images / videos / temperature, seed,
system_prompt), with this pack's extras after core's inputs as advanced
widgets. Calls the ModelArk Responses API directly
with the user's key; images, videos and audio go through the Ark Files API.
Seed 2.0 Lite and Mini also take audio clips (the other models do not hear audio).
"""

import json
import os
import tempfile

from comfy_api.latest import io as comfy_io

from .audio_utils import audio_duration, audio_to_wav_bytes
from .core_style import core_search_aliases, seed_input
from .media_inputs import lift_media_inputs, merge_media_inputs
from .executor import BytePlusVisualExecutor
from .models_config import (
    SEED_LLM_AUDIO_MODELS,
    SEED_LLM_MAX_AUDIO_SECONDS,
    SEED_LLM_MAX_AUDIOS,
    SEED_LLM_MAX_IMAGES,
    SEED_LLM_MAX_VIDEOS,
    SEED_LLM_MODEL_MAP,
    SEED_LLM_NO_REASONING_EFFORT,
    SEED_LLM_UI_OPTIONS,
)
from .nodes_shared import (
    checked_number,
    client_owner,
    get_client,
    with_client,
    GLOBAL_CATEGORY,
    BytePlusException,
    _tensor2images,
    get_node_count_in_workflow,
    get_text,
    log_msg,
    ordered_slot_values,
    run_file_worker,
    upload_file_to_ark,
    workflow_client_id,
    is_local_single_user,
    is_resource_id,
)

FILE_EXPIRE_MIN_SECONDS = 86400
FILE_EXPIRE_MAX_SECONDS = 2592000
FILE_EXPIRE_DEFAULT_SECONDS = 604800
MAX_TURNS = 10

# Last stored response per workflow session and node. Provider credentials,
# region and model must also match to continue.
SEED_LAST_RESPONSES: dict[tuple, dict] = {}
SEED_LAST_RESPONSES_MAX = 256


def _seed_model_inputs(max_images=SEED_LLM_MAX_IMAGES, max_videos=SEED_LLM_MAX_VIDEOS, max_audios=0):
    """
    Core's per-model inputs: Autogrow images and videos, then temperature. Models that
    understand audio get this pack's extra `audios` input after them.
    """
    inputs = [
        comfy_io.Autogrow.Input(
            "images",
            template=comfy_io.Autogrow.TemplateNames(
                comfy_io.Image.Input("image"),
                names=[f"image_{i}" for i in range(1, max_images + 1)],
                min=0,
            ),
            tooltip=f"Optional image(s) to use as context for the model. Up to {max_images} images.",
        ),
        comfy_io.Autogrow.Input(
            "videos",
            template=comfy_io.Autogrow.TemplateNames(
                comfy_io.Video.Input("video"),
                names=[f"video_{i}" for i in range(1, max_videos + 1)],
                min=0,
            ),
            tooltip=f"Optional video(s) to use as context for the model. Up to {max_videos} videos.",
        ),
        comfy_io.Float.Input(
            "temperature",
            default=1.0,
            min=0.0,
            max=2.0,
            step=0.01,
            tooltip="Controls randomness. 0.0 is deterministic, higher values are more random.",
            advanced=True,
        ),
    ]
    if max_audios:
        inputs.append(
            comfy_io.Autogrow.Input(
                "audios",
                template=comfy_io.Autogrow.TemplateNames(
                    comfy_io.Audio.Input("audio"),
                    names=[f"audio_{i}" for i in range(1, max_audios + 1)],
                    min=0,
                ),
                tooltip=(
                    f"Optional audio clip(s) to use as context for the model (speech, music, sounds). "
                    f"Up to {max_audios} clips, {SEED_LLM_MAX_AUDIO_SECONDS // 60} minutes in total."
                ),
            )
        )
    return inputs


def _model_options():
    return [
        comfy_io.DynamicCombo.Option(
            label,
            _seed_model_inputs(max_audios=SEED_LLM_MAX_AUDIOS if label in SEED_LLM_AUDIO_MODELS else 0),
        )
        for label in SEED_LLM_UI_OPTIONS
    ]


def _extra_inputs():
    """
    This pack's extras, after core's inputs. Optional (widgets still always send a
    value) so the frontend lists them after core's optional system_prompt.
    """
    return [
        comfy_io.Combo.Input(
            "detail",
            options=["low", "high"],
            default="high",
            tooltip="Image detail level sent with each image.",
            optional=True,
            advanced=True,
        ),
        comfy_io.Float.Input(
            "fps",
            default=1.0,
            min=0.2,
            max=5.0,
            step=0.1,
            tooltip="Frames per second sampled from each video.",
            optional=True,
            advanced=True,
        ),
        comfy_io.Combo.Input(
            "reasoning_mode",
            options=["auto", "enabled", "disabled"],
            default="auto",
            tooltip="Deep thinking (thinking.type). auto sends nothing: the model default (enabled) applies.",
            optional=True,
            advanced=True,
        ),
        comfy_io.Combo.Input(
            "reasoning_effort",
            options=["minimal", "low", "medium", "high", "max"],
            default="medium",
            tooltip=(
                "Chain-of-thought length (reasoning.effort). max thinks the longest (and costs "
                "the most); models that do not tell two levels apart treat them alike. Not sent "
                "when reasoning_mode is disabled."
            ),
            optional=True,
            advanced=True,
        ),
        comfy_io.Int.Input(
            "turns",
            default=1,
            min=1,
            max=MAX_TURNS,
            tooltip=(
                "1: every run starts a new conversation (the response is not stored). "
                "2 or more: the length of a conversation. Each run continues this node's last "
                "conversation (with the same model) with the new prompt until it has this many "
                "turns; the next run starts a new one. Images, videos and audio from the first "
                "turn stay in the conversation."
            ),
            optional=True,
            advanced=True,
        ),
        comfy_io.Boolean.Input(
            "stream",
            default=False,
            tooltip="Stream the answer to the console while it is generated.",
            optional=True,
            advanced=True,
        ),
        comfy_io.Int.Input(
            "file_expire_seconds",
            default=FILE_EXPIRE_DEFAULT_SECONDS,
            min=FILE_EXPIRE_MIN_SECONDS,
            max=FILE_EXPIRE_MAX_SECONDS,
            step=1,
            tooltip="How long uploaded images, videos and audio are kept in Ark Files (1 to 30 days).",
            optional=True,
            advanced=True,
        ),
    ]


def _media_staging_parent():
    import folder_paths

    served_roots = {
        os.path.normcase(os.path.realpath(path))
        for path in (
            folder_paths.get_temp_directory(),
            folder_paths.get_input_directory(),
            folder_paths.get_output_directory(),
        )
    }

    def outside_served_roots(path):
        path = os.path.normcase(path)
        return not any(path == root or path.startswith(os.path.join(root, "")) for root in served_roots)

    for directory in (tempfile.gettempdir(), folder_paths.get_user_directory()):
        path = os.path.realpath(directory)
        if os.path.isdir(path) and outside_served_roots(path):
            return path
    raise BytePlusException(get_text("err_seed_llm_private_staging"))


def image_files(image_tensors, directory):
    """Stage every image in a private file for the Files API."""
    paths = []
    for tensor in image_tensors:
        batch = tensor if tensor.ndim == 4 else tensor.unsqueeze(0)
        for frame in batch:
            picture = _tensor2images(frame.unsqueeze(0))[0]
            if picture.mode != "RGB":
                picture = picture.convert("RGB")
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".jpg", delete=False) as output:
                picture.save(output, format="JPEG", quality=95)
                paths.append(output.name)
    return paths


def video_file(video, directory):
    """
    A VIDEO input -> a private MP4 file. MP4 sources are
    stream-copied (no re-encode); trims, crops and other containers are encoded.
    """
    from comfy_api.latest import Types

    handle, path = tempfile.mkstemp(dir=directory, suffix=".mp4")
    os.close(handle)
    video.save_to(path, format=Types.VideoContainer.MP4)
    return path


def _stage_bytes(data, directory, suffix):
    handle, path = tempfile.mkstemp(dir=directory, suffix=suffix)
    with os.fdopen(handle, "wb") as f:
        f.write(data)
    return path


def audio_files(audios, directory):
    """Stage each audio input as a private 16-bit WAV file."""
    return [_stage_bytes(audio_to_wav_bytes(audio), directory, ".wav") for audio in audios]


async def _upload_seed_media(client, images, videos, audios, *, detail, fps, expire_seconds, model_id):
    content = []
    with tempfile.TemporaryDirectory(prefix="byteplus-seed-", dir=_media_staging_parent()) as directory:
        paths = await run_file_worker(image_files, images, directory) if images else []
        for path in paths:
            file_id = await upload_file_to_ark(client, path, expire_seconds=expire_seconds)
            content.append({"type": "input_image", "file_id": file_id, "detail": detail})
        for index, video in enumerate(videos, start=1):
            try:
                path = await run_file_worker(video_file, video, directory)
            except Exception as e:
                raise BytePlusException(get_text("seed_llm_video_convert_failed", index=index, e=e)) from e
            file_id = await upload_file_to_ark(client, path, fps=fps, expire_seconds=expire_seconds, model=model_id)
            content.append({"type": "input_video", "file_id": file_id})
        paths = await run_file_worker(audio_files, audios, directory) if audios else []
        for path in paths:
            file_id = await upload_file_to_ark(client, path, expire_seconds=expire_seconds)
            content.append({"type": "input_audio", "file_id": file_id})
    return content


def image_count(image_tensors):
    return sum(int(t.shape[0]) if getattr(t, "ndim", 0) == 4 else 1 for t in image_tensors)


def build_seed_payload(
    model_id,
    content,
    temperature,
    system_prompt="",
    reasoning_mode="auto",
    reasoning_effort="medium",
    supports_effort=True,
    previous_response_id=None,
    store=None,
):
    """Responses API request for the Seed node (SDK responses.create kwargs)."""
    payload = {
        "model": model_id,
        "input": [{"role": "user", "content": content}],
        "temperature": float(temperature),
    }
    if (system_prompt or "").strip():
        # Not carried over by previous_response_id, so it is sent every turn.
        payload["instructions"] = system_prompt
    if previous_response_id:
        payload["previous_response_id"] = previous_response_id
    if store is not None:
        payload["store"] = store
    if reasoning_mode != "auto":
        payload["thinking"] = {"type": reasoning_mode}
    # With thinking disabled the API only accepts effort "minimal", which is the same thing.
    if supports_effort and reasoning_mode != "disabled":
        payload["reasoning"] = {"effort": reasoning_effort}
    return payload


def response_text(response, *, separator="\n"):
    """Text of all assistant output_text blocks; API errors and refusals raise."""
    if not isinstance(response, dict):
        return ""
    error = response.get("error")
    if error:
        code = error.get("code") if isinstance(error, dict) else ""
        message = error.get("message") if isinstance(error, dict) else str(error)
        raise BytePlusException(get_text("seed_llm_api_error", code=code or "-", message=message or ""))
    details = response.get("incomplete_details") or {}
    if (
        response.get("status") not in (None, "completed", "completed (stream)")
        or not isinstance(details, dict)
        or details.get("reason")
        or details.get("content_filter")
    ):
        raise BytePlusException(get_text("seed_llm_incomplete"))
    output = response.get("output")
    if not isinstance(output, list):
        return ""
    chunks = []
    for item in output:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "message" and item.get("role") != "assistant":
            continue
        if item.get("status") not in (None, "completed"):
            raise BytePlusException(get_text("seed_llm_incomplete"))
        for block in item.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "output_text" and block.get("text"):
                chunks.append(block["text"])
            elif block.get("type") == "refusal" and block.get("refusal"):
                raise BytePlusException(get_text("seed_llm_refusal", refusal=block["refusal"]))
    return separator.join(chunks)


class BytePlusSeed(comfy_io.ComfyNode):
    """Text responses from BytePlus Seed, DeepSeek and GLM models (Responses API)."""

    @classmethod
    def define_schema(cls) -> comfy_io.Schema:
        return comfy_io.Schema(
            node_id="BytePlusSeed",
            display_name="BytePlus LLM",
            search_aliases=core_search_aliases(
                "BytePlusSeed", "BytePlus Seed", "Seed", "DeepSeek", "GLM", "chat", "multimodal"
            ),
            essentials_category="Text Generation",  # as core's ByteDance Seed node
            category=GLOBAL_CATEGORY,
            description=(
                "Generate text responses with BytePlus ModelArk LLMs: Seed 2.0 Pro, Lite and Mini, "
                "Seed 2.1 Turbo, DeepSeek V4.1 Flash and GLM 5.3 Flash. Provide a text prompt and "
                "optionally images or videos for multimodal context; Seed 2.0 Lite and Mini also "
                "accept audio clips."
            ),
            inputs=[
                comfy_io.String.Input(
                    "prompt",
                    multiline=True,
                    default="",
                    tooltip="Text input to the model.",
                ),
                *lift_media_inputs(
                    comfy_io.DynamicCombo.Input(
                        "model",
                        options=_model_options(),
                        tooltip="The model used to generate the response.",
                    ),
                    {"images", "videos", "audios"},
                    copy_inputs=False,
                ),
                seed_input(),
                comfy_io.String.Input(
                    "system_prompt",
                    multiline=True,
                    default="",
                    optional=True,
                    advanced=True,
                    tooltip="Foundational instructions that dictate the model's behavior.",
                ),
                *_extra_inputs(),
            ],
            outputs=[
                comfy_io.String.Output(),
                comfy_io.String.Output(display_name="raw_json"),
            ],
            hidden=[comfy_io.Hidden.unique_id, comfy_io.Hidden.prompt],
        )

    @classmethod
    @with_client("client", get_client)
    async def execute(
        cls,
        client,
        prompt,
        model,
        seed=0,
        system_prompt="",
        detail="high",
        fps=1.0,
        reasoning_mode="auto",
        reasoning_effort="medium",
        turns=1,
        stream=False,
        file_expire_seconds=FILE_EXPIRE_DEFAULT_SECONDS,
        *,
        images=None,
        videos=None,
        audios=None,
    ) -> comfy_io.NodeOutput:
        if not (prompt or "").strip():
            raise BytePlusException(get_text("seed_llm_prompt_empty"))
        model = merge_media_inputs(model or {}, images=images, videos=videos, audios=audios)
        label = model.get("model")
        model_id = SEED_LLM_MODEL_MAP.get(label)
        if model_id is None:
            raise BytePlusException(get_text("seed_llm_unknown_model", model=label))
        turns = checked_number("turns", 1 if turns is None else turns, 1, MAX_TURNS)
        temperature = checked_number("temperature", model.get("temperature", 1.0), 0.0, 2.0, integer=False)

        images = ordered_slot_values(model.get("images"), "images")
        count = image_count(images)
        if count > SEED_LLM_MAX_IMAGES:
            raise BytePlusException(get_text("seed_llm_too_many_images", max=SEED_LLM_MAX_IMAGES, count=count))
        videos = ordered_slot_values(model.get("videos"), "videos")
        if len(videos) > SEED_LLM_MAX_VIDEOS:
            raise BytePlusException(get_text("seed_llm_too_many_videos", max=SEED_LLM_MAX_VIDEOS, count=len(videos)))
        if videos and fps is not None:
            fps = checked_number("fps", fps, 0.2, 5.0, integer=False)

        audios = ordered_slot_values(model.get("audios"), "audios")
        if audios and label not in SEED_LLM_AUDIO_MODELS:
            raise BytePlusException(get_text("err_media_input_mode", name="audios", mode=label))
        if len(audios) > SEED_LLM_MAX_AUDIOS:
            raise BytePlusException(get_text("seed_llm_too_many_audios", max=SEED_LLM_MAX_AUDIOS, count=len(audios)))
        total_audio_seconds = sum(audio_duration(a) for a in audios)
        if total_audio_seconds > SEED_LLM_MAX_AUDIO_SECONDS:
            raise BytePlusException(
                get_text(
                    "seed_llm_audio_too_long",
                    max=SEED_LLM_MAX_AUDIO_SECONDS // 60,
                    minutes=f"{total_audio_seconds / 60:.1f}",
                )
            )

        node_id = cls.hidden.unique_id
        conversation = (workflow_client_id(), node_id) if node_id and is_local_single_user() else None
        owner = (*client_owner(client), model_id)
        if turns > 1 and conversation is None:
            raise BytePlusException(get_text("err_seed_llm_session_required"))
        previous_response_id = None
        turn = 1
        if conversation and turns > 1:
            last = SEED_LAST_RESPONSES.get(conversation)
            if last and last.get("owner") == owner and last.get("turn", 1) < turns:
                previous_response_id = last["id"]
                turn = last.get("turn", 1) + 1
        elif conversation:
            SEED_LAST_RESPONSES.pop(conversation, None)

        content = []
        if previous_response_id:
            log_msg("visual_cont_conv", turn=turn, turns=turns)
        else:
            log_msg("visual_new_conv")
            if images or videos or audios:
                expire_seconds = max(
                    FILE_EXPIRE_MIN_SECONDS,
                    min(int(file_expire_seconds or FILE_EXPIRE_DEFAULT_SECONDS), FILE_EXPIRE_MAX_SECONDS),
                )
                content = await _upload_seed_media(
                    client,
                    images,
                    videos,
                    audios,
                    detail=detail,
                    fps=fps,
                    expire_seconds=expire_seconds,
                    model_id=model_id,
                )
        content.append({"type": "input_text", "text": prompt})

        payload = build_seed_payload(
            model_id,
            content,
            temperature,
            system_prompt=system_prompt,
            reasoning_mode=reasoning_mode,
            reasoning_effort=reasoning_effort,
            supports_effort=label not in SEED_LLM_NO_REASONING_EFFORT,
            previous_response_id=previous_response_id,
            # Like core, a single-turn response is not stored; multi-turn needs it stored.
            store=False if turns <= 1 else None,
        )

        executor = BytePlusVisualExecutor(client)
        if stream:
            node_count = get_node_count_in_workflow("BytePlusSeed", prompt=cls.hidden.prompt)
            text, raw_json = await executor.stream_response_task(payload, is_single_node=node_count <= 1)
            try:
                response = json.loads(raw_json)
            except ValueError:
                raise BytePlusException(get_text("seed_llm_incomplete")) from None
            # Lifecycle completion carries the authoritative text, even if a
            # delta was missing. Preserve the stream's exact block boundaries.
            text = response_text(response, separator="") or text
        else:
            task_id = await executor.create_response_task(payload)
            response = await executor.poll_response_result(task_id)
            text = response_text(response)
            raw_json = json.dumps(response, indent=2, ensure_ascii=False, default=str)

        if not text:
            raise BytePlusException(get_text("seed_llm_empty_response"))

        response_id = response.get("id") if isinstance(response, dict) else None
        if response_id is not None and not is_resource_id(response_id, client):
            raise BytePlusException(get_text("seed_llm_invalid_id"))
        if conversation and turns > 1:
            SEED_LAST_RESPONSES.pop(conversation, None)
            if response_id:
                SEED_LAST_RESPONSES[conversation] = {"id": response_id, "owner": owner, "turn": turn}
                while len(SEED_LAST_RESPONSES) > SEED_LAST_RESPONSES_MAX:
                    SEED_LAST_RESPONSES.pop(next(iter(SEED_LAST_RESPONSES)))

        return comfy_io.NodeOutput(text, raw_json)


# Registered in __init__.py.
NODES = [BytePlusSeed]
