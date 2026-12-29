# ComfyUI core's ByteDance partner nodes — comparison notes

Core ComfyUI ships its own ByteDance nodes in `comfy_api_nodes/nodes_bytedance.py` (+ `apis/bytedance.py` pydantic models). They call BytePlus **through the Comfy.org proxy** and bill Comfy credits; this pack calls ModelArk **directly** with the user's key. Core usually adds new Seedream/Seedance models quickly, so its code is a useful early signal for payload fields, limits and error codes. Deliberate gap: core's `seed-audio-1.0-multilingual` model option is not offered (the API ignores the model name, checked live 2026-10-18). The pack's 3D nodes follow the File3D output convention of core's Rodin nodes. ModelArk has no equivalent of core's proxy Idempotency-Key (a8686f2b3). The pack retries a billed SDK call only when ModelArk explicitly returns a rate-limit error (`nodes_shared.call_billed`).

## Seedance 2.6, December 23, 2026

Read on 2026-12-23 against [v0.49.3](https://github.com/Comfy-Org/ComfyUI/tree/a75193d3fb7218b5bc53d8be6f2542a6cbcc5def/comfy_api_nodes) and [master](https://github.com/Comfy-Org/ComfyUI/tree/908b255d84823bcd8449ce149bdd1ef3706a6490/comfy_api_nodes). Both include standard 2.6. Master also lists 2.6 Flash at 720p and 1080p. The [direct API](https://ai.byteplus.com/ark/region:ap-southeast-1/docs/create-video-generation-task-api) additionally offers 480p on Flash. Both variants support MP4 and MOV. Only standard 2.5 supports Draft.

Keep the released 2.5 node titles and search aliases for both core versions. New generation nodes default to standard Seedance 2.6. Use adaptive ratio and automatic duration for auto reference tasks. Flash supports 10 images, 5 videos and 5 audio clips across 20 asset slots. The [BytePlus 3D catalog](https://ai.byteplus.com/ark/region:ap-southeast-1/docs/model-list#3d-generation) has no counterpart for core's two Seed3D 3.0 nodes. The alias test excludes those IDs explicitly.

## Partner-node comparison, December 12, 2026

Read on 2026-12-12 against official [release v0.48.0](https://github.com/Comfy-Org/ComfyUI/tree/96489a738aa2b10cf8505d63348543d5d9e0595a/comfy_api_nodes) and [master](https://github.com/Comfy-Org/ComfyUI/tree/35415aed11de69d5aee991790e29648e3dabfacd/comfy_api_nodes). The live parity tests check the registered ByteDance and Seed LLM extensions. Each current partner node has a searchable BytePlus counterpart, including the four Audio 1.5 operations on the pack's mode selector. Core added Seed3D 3.0 and reverted it before the checked master revision. [Upstream revert](https://github.com/Comfy-Org/ComfyUI/commit/9cdcb79fe64a)

Seedream, Layer Separation, Seedance and Create Asset accept prompts that omit BytePlus batching, output and asset-management controls. Their documented defaults still apply. The pack retains the widget positions used by saved workflows, including the resolution selector appended to Draft to Final. Current Flash options are MP4/MOV, up to 10 image, five video and five audio references, and a 720p ceiling. These supersede the historical November 16 comparison. Lifted media sockets, direct-service models, limits and extra outputs continue to follow the BytePlus contracts below.

Seedance 2 checks draft output links against the expanded execution graph before submission. The original workflow remains the fallback when the runtime graph is unavailable.

Seed TTS 3 uses core's local seed default of 42 and retains the full unsigned 64-bit range for saved Speech workflows. The seed stays local. The node shares core's speed, volume and pitch controls, rejects a plain-text prompt containing only delivery tags or punctuation before synthesis, and suppresses incomplete SRT when the last cue trails the audio by more than five seconds. The direct node accounts for its explicit trailing-silence control. It retains the native voice IDs and language codes, opt-in subtitles, selectable PCM rate, SSML, custom voice and session inputs, and its published output order of audio, alignment JSON, SRT and session ID. The raw alignment remains available for inspection when SRT is incomplete. [Core TTS 3 addition](https://github.com/Comfy-Org/ComfyUI/commit/c43d1de3ed96) · [Native streaming contract](https://docs.byteplus.com/en/docs/byteplusvoice/seed-tts-3-0-http-streaming)

## Seedream size parity, December 8, 2026

Compared release `v0.47.0` (`4ff9e8438fef74e5953a852e9ce22b738f0c837a`) and master `5732bd4cd573ea2760cd7d1965acf80909e0945d`. Upstream adds Auto choices on 5.5, 5.0 Pro and 5.0 Flash, then adds eight fixed 4K choices on 5.5. The Auto choices send resolution levels, so the pack keeps its existing adaptive labels, placement and defaults. Its size tooltip now explains how adaptive dimensions are selected. [Auto sizes change](https://github.com/Comfy-Org/ComfyUI/commit/f781e421b87662bbd8d4244bb335cb371f8da506) · [Fixed 4K presets change](https://github.com/Comfy-Org/ComfyUI/commit/75cfc2c852c306e832e6a23e775a37bc4dd71616)

All eight fixed presets use explicit dimensions within ModelArk’s 8,294,400-pixel and 1:16–16:1 limits. The two previously shipped UHD strings are unchanged. Parity tests recognize the exact upstream Auto options and accept both the release before the new 4K presets and master with the complete 4K tier. [Seedream 5.5 size contract](https://docs.byteplus.com/en/docs/ModelArk/seedream-5-5)

## Seedream 5.5 parity refresh

Read on 2026-11-23 from ComfyUI v0.45.4 at `2aa4d535a76e4b6acf6a94f263bc482430c396dd`, including upstream Seedream 5.5 change `b40cca229d23cc1d0b16f4d5946cb14a35ba88f6`.

The v0.12.0 candidate follows core's shared 5.5 input order, fixed presets, background selector and layer-count control. New 5.5 layer nodes default to cropped outputs; Pro/Flash remain full canvas. The primary model stays Pro and 5.5 keeps its BytePlus adaptive 2K, PNG/auto defaults, local-only seed, pixel limits and additional controls. Search aliases retain current and previous names.

Parity tests now compare every shared field and complete option list, with explicit field-level BytePlus deviations. Mutation checks cover both upstream schema drift and incorrect local defaults, limits, options, references and input order. This is schema alignment, not new paid-API evidence.

## Seedance 2.5 unified 4K and Flash

On 2026-11-12 the maintainer supplied a console screenshot of standard
`dreamina-seedance-2-5-260628` with 480p/720p/1080p/4K choices. The pack now
uses that one model at every resolution, keeps its 720p default and removes
Premium and Premium Draft without aliases or historical query entries.

The maintainer also supplied a private-model screenshot and multimodal request
for `dreamina-seedance-2-5-flash-261115`: 480p/720p, 4-30 seconds,
image/video/audio references, edit, extension and first/last-frame generation.
Reference counts of 30 images, 10 videos and 10 audio clips were separately
confirmed. Flash uses the API's default output format, has no Draft option and
is not overridden by the standard 2.5 endpoint. Keep family membership,
explicit-format support and draft-final support in separate capability tables.
The supplied multimodal request is covered by mocked node tests, not a live
reference generation. The cached Ark MCP catalog omitted Flash and retained
Premium during implementation; use the supplied contract and live evidence.

Two approved text-only ComfyUI generations succeeded in Singapore, with
16:9, four seconds, watermark off and audio off. Standard 2.5 returned
3840x2160 HEVC in MP4 through the existing endpoint override, identifying its
canonical dated model; Flash returned 1280x720 H.264 in MP4 with its exact
dated ID. Both decoded completely: 97 frames at 24 fps (4.041667 seconds).
Native Save Video, Save Image and Preview Any outputs and local Chrome
playback passed. Provider JPEG last-frame previews matched the saved images,
but were not pixel-identical to the last decoded MP4 frame.

Draft previews remain 480p. On 2026-11-23, direct-API draft-to-4K conversion
was verified in Singapore: an 854x480 draft rendered as 3840x2160 HEVC,
97 frames at 24 fps. Draft to Final now offers optional `resolution`
values `1080p` (default) and `4k`, matching core. Endpoint-backed drafts
report the canonical model ID, so finals must use the same configured
endpoint or the API rejects them with `draft_task endpoint mismatch`.
Preserve older dated models and explicit endpoint IDs. Both renderers
preserved the final resolution and draft link across workflow reloads.
Maximum reference counts, live reference/audio generation, Europe and
Flash Draft remain unverified.
Upstream [fd7105477](https://github.com/Comfy-Org/ComfyUI/commit/fd7105477a348a5357f98d3a6b783027fa1ba3fe)
adds enterprise-only 4K and an optional final-resolution selector to the
Comfy.org proxy. Parity tests accept only the known older resolution list,
proxy entitlement tooltip and exact optional final-resolution schema;
the final selector also accepts the exact tooltip without enterprise wording
from upstream [b2f670744](https://github.com/Comfy-Org/ComfyUI/commit/b2f670744386d36d39c41cc37cd1e30151046222).
Other defaults, tooltips, options and inputs remain checked. Proxy pricing
and access handling are not copied into this direct-API pack.

### Flash upstream parity, 2026-11-16

Upstream [63351607b](https://github.com/Comfy-Org/ComfyUI/commit/63351607b4212284e8f2d1e319ffc4d6120217f0)
adds Flash to the same three generation nodes. Its proxy exposes a required
MP4-only output-format selector and 10 image / 5 video / 5 audio slots. This
pack retains the maintainer-approved API-default-only format and 30/10/10
reference limits. The parity comparison pins the exact proxy selector metadata
and reference templates before normalizing these differences; negative tests
reject changed formats, defaults, durations, resolutions, template shapes and
unexpected inputs. No new direct-API capability is inferred from the proxy.
Verified against current master `e9afbccc` without paid calls.

## Seedream 5.5 release parity check

Read on 2026-11-12 against release `v0.45.0` (`989d93d0`) and master `c5751c81`. Upstream [b40cca229](https://github.com/Comfy-Org/ComfyUI/commit/b40cca229d23cc1d0b16f4d5946cb14a35ba88f6) adds Seedream 5.5 to both existing nodes, renames their display names, and gives older size presets explicit defaults. The pack preserves both historical and current search aliases and compares every shared model, including 5.5, by its stable label without changing existing model selections.

Seedream 5.5 retains the supplied BytePlus API revision 579: adaptive sizes and its fixed presets, a 240-8600 side widget range subject to the stricter pixel/aspect validation, standard-only prompt optimization, output formats and safety identifiers. Core uses slightly different fixed presets, a fixed-square default and 8594 maximum side widgets. Background stays advanced and after the shared inputs; its supported values are identical. The seed remains a local rerun control because the direct contract does not document an API seed. Layer separation keeps full-canvas outputs by default, an optional advanced count ceiling and OCR. Shared metadata is checked field by field; only these exact known differences are normalized, with negative tests for changed defaults, limits, presets and unexpected inputs/models.

Upstream [b2f670744](https://github.com/Comfy-Org/ComfyUI/commit/b2f670744386d36d39c41cc37cd1e30151046222) removes enterprise-only 4k wording and proxy access handling. The parity check accepts the exact old and new final-resolution tooltips but still pins the optional selector's type, options and default. This does not enable new direct-API Seedance capabilities.

Read it with:

```bash
gh api repos/Comfy-Org/ComfyUI/contents/comfy_api_nodes/nodes_bytedance.py --jq .content | base64 -d > /tmp/nodes_bytedance.py
gh api "repos/Comfy-Org/ComfyUI/commits?path=comfy_api_nodes/nodes_bytedance.py&per_page=15" --jq '.[] | "\(.commit.author.date[:10]) \(.sha[:9]) \(.commit.message|split("\n")[0])"'
```

## Seed Audio 1.5 and Talking Avatar, December 12, 2026

ComfyUI v0.48.0 and master at `35415aed1` expose four Seed Audio 1.5 nodes. Their generation, video-to-audio, translation and stem-separation names all find the shipped BytePlus node. Its six modes, fixed media sockets, direct Singapore ModelArk contract and list of tracks in provider order are documented in the [Seed Audio 1.5 guide](../../../docs-site/src/content/docs/nodes/seed-audio-1-5.mdx). Keep the BytePlus video limits, opt-in subtitles and video, and single paid submission. Do not copy the proxy's automatic generation retry or infer support for its voice presets. Shared controls include pitch, speech rate, translation languages and dialogue enhancement. Multi-voice prompts require reference tags and glossaries allow up to 20 pairs. [Upstream Audio 1.5](https://github.com/Comfy-Org/ComfyUI/commit/07ba321a6)

Core's Talking Avatar maps to BytePlus OmniHuman 2.0. Image, audio, prompt and the first VIDEO output correspond. The BytePlus schema keeps flat optional media sockets for URL-only inputs, an opt-in workflow recovery path, a fixed local rerun seed, and the direct Vision AI watermark default. Task ID and redacted response follow the video. A failed task is terminal. An unusable result link blocks only video collection so the accepted ID can still be saved. [Upstream Talking Avatar](https://github.com/Comfy-Org/ComfyUI/commit/ce24002cb)

## Endpoints

Core: `/proxy/byteplus/api/v3/images/generations`, `/proxy/byteplus/api/v3/contents/generations/tasks` (+ `/{id}`); Seedance 2.x status via `/proxy/byteplus-seedance2/…`. Strip `/proxy/byteplus` → native ModelArk path under `https://ark.<region>.bytepluses.com/api/v3`.

## Image and video model IDs on December 12, 2026

| Core | This pack (`models_config.py`) |
|---|---|
| `seedream-5-5-261028` | `dola-seedream-5-5-261028` |
| `seedream-5-0-pro-260628` | `dola-seedream-5-0-pro-260628` |
| `seedream-5-0-flash-260915` | `dola-seedream-5-0-flash-260915` |
| `seedream-5-0-260128` (5.0 lite) | same |
| `seedream-4-5-251128`, `seedream-4-0-250828` | same |
| `dreamina-seedance-2-6-261215` | same |
| `dreamina-seedance-2-6-flash-261215` (master) | same |
| `dreamina-seedance-2-5-260628` (+ "Draft" variant = same ID with `draft`) | same |
| `dreamina-seedance-2-5-flash-261115` | same |
| `dreamina-seedance-2-0-260128`, `-fast-260128` | same |
| `dreamina-seedance-2-0-mini` (undated) | `dreamina-seedance-2-0-mini-260615` |
| `seedance-1-0-pro-250528`, `seedance-1-0-pro-fast-251015` | same |
| `seedance-1-5-pro-251215` | retired on BytePlus, available in Video Query Tasks |

Core's IDs are Comfy.org proxy aliases. The native BytePlus IDs carry BytePlus prefixes — e.g. Seedream 5.0 Pro is `dola-seedream-5-0-pro-260628` on BytePlus ("Dola" = BytePlus international prefix; Volcengine uses `doubao-`). **Never copy an ID from core; confirm it with `arkcli models list --modality image|video` (needs `arkcli auth login`) or the BytePlus model list.**

## Payload shapes (core's pydantic models)

- **Seedream** (`Seedream4TaskCreationRequest`): `model, prompt, response_format="url", image: list[str], size="WxH", seed (0..2147483647), sequential_image_generation, sequential_image_generation_options{max_images}, watermark, output_format, optimize_prompt_options{thinking|mode}`. 5.0 Pro/Flash: `sequential_*` = None.
  Limits core enforces: Pro/Flash 0.92–4.62 MP; 4.5 & 5.0 lite ≥ 3.68 MP; 4.0 ≥ 0.92 MP; all ≤ 16.78 MP; ≤ 14 refs (5.0 lite) / 10 (others); refs + outputs ≤ 15; ref aspect 1:16–16:1; `thinking` can only be disabled for text-to-image.
- **Seedance 1.x**: core appends `--resolution --ratio --duration --seed --camerafixed --watermark` to the prompt text (this pack sends JSON fields instead and forbids the flags in the prompt). `generate_audio` only for 1.5 pro (≥ 4 s). Frames: 300–6000 px, aspect 0.4–2.5. Content roles: `first_frame`, `last_frame`, `reference_image`.
- **Seedance 2.x** (`Seedance2TaskCreationRequest`): `model, content[], generate_audio, resolution, ratio, duration, seed, watermark, output_format, omni_reference_task_type (auto/reference/edit/extend), draft`. Content types: `text`, `image_url`, `video_url` (role `reference_video`), `audio_url` (role `reference_audio`), `draft_task{id}`. Edit → forces `ratio="adaptive", duration=-1`; extend → `ratio="adaptive"`. Reference limits 9 img / 3 vid / 3 audio / 15.1 s total (2.5: 30/10/10/30.1 s); each clip ≥ 1.8 s; min 409,600 px per reference video.
- Status: `queued | running | cancelled | succeeded | failed`; result `content.video_url`, `usage.completion_tokens`.

## Patterns worth copying

- Per-provider error-code translation into friendly messages (`_seedance2_poll_video_task`): `OutputAudioSensitiveContentDetected.PolicyViolation`, `InvalidParameter.TaskTypeConstraint`, `InvalidParameter.TaskTypeMismatch`.
- HTTP retry policy (`comfy_api_nodes/util/client.py`): retry `408/500/502/503/504` with backoff (3 retries, ×2), 429 handled separately honouring `Retry-After` (cap 150 s). This pack retries only 429 on paid calls (`call_billed`); polling and other GETs keep the Ark SDK's retries.
- Poll bounds: `max_poll_attempts=480` (queued polls not counted), per-poll timeout 120 s. This pack has no client-side poll limit (relies on task expiry + interrupt).
- Interruptible sleeps in 1 s slices checking `processing_interrupted()`.
- Status text under the node via `PromptServer.instance.send_progress_text(...)` ("Status: … / Time elapsed: …").
- Deprecation instead of deletion: old node IDs kept as `is_deprecated=True` subclasses so saved workflows still load. (This pack has not shipped yet, so it has no deprecated nodes; use the pattern once users have saved workflows.)
- Draft → final: separate output for `draft_task_id`, and a guard that a non-draft model can't run while that output is linked.

## Patterns not to copy

- `is_api_node=True` / `price_badge` in Comfy credits — this pack is billed by BytePlus directly; the flag makes the frontend treat nodes as Comfy partner nodes and auto-adds Comfy auth inputs.
- Importing `sync_op` / `poll_op` from `comfy_api_nodes.util` — they assume Comfy auth, write request bodies to `<temp>/api_logs/`, and their signatures changed repeatedly in 2025–2026. The only acceptable imports are the lazy, wrapped `upload_video_to_comfyapi` / `upload_image_to_comfyapi` / `upload_file_to_comfyapi`.
- Uploading references to Comfy.org and registering them as `asset://` via `/proxy/seedance/virtual-library/assets` — proxy-only; with a direct key use public URLs, Ark Files API, or user `asset://` IDs.

## Useful core helpers to mirror (not import)

`validate_image_dimensions`, `validate_image_aspect_ratio`, `validate_video_duration`, `validate_string`, `download_url_to_video_output` (streaming, retry, interruptible), `tensor_to_base64_string(t, total_pixels=2048*2048)`.
