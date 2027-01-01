# BytePlus ModelArk constants and console messages

# Data-plane endpoints per region. The first entry is the default.
REGION_BASE_URLS = {
    "ap-southeast-1": "https://ark.ap-southeast.bytepluses.com/api/v3",
    "eu-west-1": "https://ark.eu-west.bytepluses.com/api/v3",
}
DEFAULT_REGION = "ap-southeast-1"

# generation_count on every node: each generation is a separate paid request.
MAX_GENERATION_COUNT = 16

# Asset library (virtual portraits / verified real people): signed OpenAPI,
# service "ark", separate host per region, IAM AK/SK instead of the API key.
ASSET_API_HOSTS = {
    "ap-southeast-1": "ark.ap-southeast-1.byteplusapi.com",
    "eu-west-1": "ark.eu-west-1.byteplusapi.com",
}
ASSET_API_VERSION = "2024-01-01"
ASSET_URI_PREFIX = "asset://"
ASSET_POLL_SECONDS = 3
ASSET_ACTIVE_TIMEOUT_SECONDS = 600

# Seed Speech (Seed Audio 1.0, TTS, ASR): a separate BytePlus product with its
# own API key (Seed Speech console -> Settings -> API Keys), sent as X-Api-Key.
# ModelArk keys are not accepted. Singapore is the only endpoint.
SPEECH_REGION_BASE_URLS = {
    "ap-southeast-1": "https://voice.ap-southeast-1.bytepluses.com",
}
DEFAULT_SPEECH_REGION = "ap-southeast-1"
SPEECH_API_KEY_ENV = "BYTEPLUS_SEED_SPEECH_API_KEY"
SPEECH_API_KEYS_CONSOLE_URL = "https://console.byteplus.com/voice/new/setting/apikeys"

# BytePlus VOD AI MediaKit (vCube Video Enhance): its own API key (Bearer).
MEDIAKIT_REGION_BASE_URLS = {
    "ap-southeast-1": "https://mediakit.ap-southeast-1.bytepluses.com/api/v1",
}
DEFAULT_MEDIAKIT_REGION = "ap-southeast-1"
MEDIAKIT_API_KEY_ENV = "BYTEPLUS_VOD_MEDIAKIT_API_KEY"
MEDIAKIT_API_KEYS_CONSOLE_URL = (
    "https://console.byteplus.com/vodpaas/region:vodpaas+ap-southeast-1/ai-mediakit/settings?tab=apiKey"
)
MEDIAKIT_REQUEST_TIMEOUT_SECONDS = 60
MEDIAKIT_POLL_SECONDS = 10
# Synchronous tools (Image Quality Enhance) answer when done; max-version
# images can take minutes.
MEDIAKIT_SYNC_TIMEOUT_SECONDS = 600
# Result downloads can be gigabytes: no total limit, only a stall limit.
MEDIAKIT_DOWNLOAD_STALL_SECONDS = 120
MEDIAKIT_MAX_POLL_ERRORS = 5
# Submit retries after network errors, timeouts, 429 and 5xx (safe: same client_token).
MEDIAKIT_SUBMIT_RETRIES = 2
OMNIHUMAN_API_KEY_ENV = "BYTEPLUS_CV_API_KEY"
OMNIHUMAN_BASE_URL = "https://openapi.cv.bytepluses.com"
OMNIHUMAN_API_KEYS_GUIDE_URL = "https://docs.byteplus.com/en/docs/byteplus-vision/api-key-usage-instructions"
OMNIHUMAN_REQ_KEY = "realman_avatar_picture_omni20_cv"
SEED_AUDIO_PATH = "/api/v3/tts/create"
SEED_TTS_PATH = "/api/v3/tts/unidirectional"
SEED_ASR_FAST_PATH = "/api/v3/auc/bigmodel/recognize/flash"
SEED_ASR_SUBMIT_PATH = "/api/v3/auc/bigmodel/submit"
SEED_ASR_QUERY_PATH = "/api/v3/auc/bigmodel/query"
SEED_VOICE_CLONE_PATH = "/api/v3/tts/voice_clone"
SEED_VOICE_STATUS_PATH = "/api/v3/tts/get_voice"
# Fixed X-Api-App-Key value required by the TTS HTTP API.
SEED_TTS_APP_KEY = "aGjiRDfUWi"
# Seed Audio answers code 0; TTS/ASR end with 20000000.
SPEECH_SUCCESS_CODES = (0, 20000000)
SPEECH_ASR_PENDING_CODES = (20000001, 20000002)
SPEECH_ASR_SILENT_AUDIO_CODE = 20000003
SPEECH_REQUEST_TIMEOUT_SECONDS = 600
# Status queries (ASR query, voice training status) tolerate this many transient
# failures in a row (network, timeout, 429, 5xx) before giving up.
SPEECH_POLL_MAX_ERRORS = 5
SPEECH_ASR_POLL_SECONDS = 2
SEED_AUDIO_MAX_PROMPT_CHARS = 3000
SEED_AUDIO_MAX_AUDIO_REFS = 3
SEED_AUDIO_REF_MAX_SECONDS = 30.0
SEED_AUDIO_REF_MAX_BYTES = 10 * 1024 * 1024
SEED_AUDIO_FORMATS = ["wav", "mp3", "ogg_opus", "pcm"]
# Always sent (like ComfyUI core's node), so raw PCM output has a known rate.
SEED_AUDIO_SAMPLE_RATES = ["8000", "16000", "24000", "32000", "44100", "48000"]
SEED_AUDIO_DEFAULT_SAMPLE_RATE = "24000"
# A reference image is scaled to at least this many pixels (as core does) and
# at most 2048 x 2048 before it is sent inline.
SEED_AUDIO_IMAGE_MIN_PIXELS = 160_000
SEED_AUDIO_IMAGE_MAX_PIXELS = 2048 * 2048
SEED_TTS_SAMPLE_RATES = ["24000", "16000", "8000", "22050", "32000", "44100", "48000"]
SEED_TTS_2_SAMPLE_RATES = ("24000", "16000", "8000")
# explicit_language values of the TTS API ("auto" sends nothing).
SEED_TTS_LANGUAGES = [
    "auto",
    "en",
    "zh-cn",
    "ja",
    "ko",
    "id",
    "th",
    "vi",
    "ms",
    "fil",
    "es",
    "es-mx",
    "pt",
    "pt-br",
    "de",
    "fr",
    "it",
    "ru",
    "pl",
    "tr",
    "sv",
    "ar",
]
# Fast and standard ASR 2.5 share the short audio.language codes. "auto" omits the field.
# https://docs.byteplus.com/en/docs/byteplusvoice/asraudiofile-flash
# https://docs.byteplus.com/en/docs/byteplusvoice/asraudiofilesubmittask
SEED_ASR_LANGUAGES = [
    "auto",
    "en",
    "zh",
    "yue",
    "ja",
    "id",
    "es",
    "pt",
    "de",
    "fr",
    "ko",
    "fil",
    "ms",
    "th",
    "ar",
    "it",
    "bn",
    "el",
    "nl",
    "ru",
    "tr",
    "vi",
    "pl",
    "ro",
    "uk",
    "az",
    "bg",
    "cs",
    "da",
    "fi",
    "hi",
    "hu",
    "kk",
    "km",
    "my",
    "no",
    "pa",
    "sv",
    "sw",
    "ur",
    "sk",
    "sl",
    "hr",
    "sr",
    "lt",
    "lv",
    "et",
    "fa",
    "af",
    "is",
    "sq",
    "ca",
    "ceb",
    "ga",
    "jv",
    "uz",
    "am",
    "hy",
    "as",
    "ast",
    "be",
    "bs",
    "ny",
    "gl",
    "ka",
    "gu",
    "ha",
    "he",
    "ig",
    "kea",
    "kam",
    "kn",
    "ky",
    "lo",
    "ln",
    "lg",
    "luo",
    "lb",
    "mk",
    "ml",
    "mt",
    "mr",
    "mn",
    "mi",
    "ne",
    "fuv",
    "oc",
    "ory",
    "om",
    "ps",
    "nso",
    "sn",
    "sd",
    "so",
    "ckb",
    "tg",
    "ta",
    "te",
    "umb",
    "cy",
    "wo",
    "xh",
    "yo",
    "zu",
]
# Hotwords and dialogue context only work with the Chinese-English model.
SEED_ASR_CONTEXT_LANGUAGES = ("auto", "zh")
# audio.format for URL input. The fast mode accepts only raw/wav/mp3/ogg; the
# standard mode also pcm/spx/amr/aac/m4a (and requires the field).
SEED_ASR_AUDIO_FORMATS = ["auto", "wav", "mp3", "ogg", "m4a", "aac", "amr", "spx", "pcm", "raw"]
SEED_ASR_FAST_FORMATS = ("raw", "wav", "mp3", "ogg")
SEED_ASR_EXTENSION_FORMATS = {
    "wav": "wav",
    "mp3": "mp3",
    "ogg": "ogg",
    "opus": "ogg",
    "oga": "ogg",
    "m4a": "m4a",
    "aac": "aac",
    "amr": "amr",
    "spx": "spx",
    "pcm": "pcm",
    "raw": "raw",
}
# Standard-mode results arrive within 3 hours.
SEED_ASR_MAX_WAIT_SECONDS = 12600
# context_language: reference language for Western European text.
SEED_TTS_CONTEXT_LANGUAGES = ["default", "id", "es", "pt"]
SEED_TTS_DEFAULT_UNSUPPORTED_CHAR_RATIO = 0.3
SEED_ASR_ZH_VARIANTS = ["none", "traditional", "tw", "hk"]
SEED_ASR_SAMPLE_RATE = 16000
SEED_ASR_FAST_MAX_BYTES = 100 * 1024 * 1024
SEED_ASR_STANDARD_MAX_BYTES = 512 * 1024 * 1024 - 1  # Standard mode requires less than 512 MB.
# ASR 2.5 visual context image limit.
SEED_ASR_CONTEXT_IMAGE_MAX_PIXELS = 768 * 768

# Voice Replication 2.0 (voice cloning for TTS / Seed Audio)
SEED_VOICE_CLONE_MAX_BYTES = 10 * 1024 * 1024
SEED_VOICE_CLONE_LANGUAGES = {
    "en": 1,
    "zh": 0,
    "ja": 2,
    "es": 3,
    "id": 4,
    "pt": 5,
    "de": 6,
    "fr": 7,
    "ko": 8,
    "it": 9,
    "th": 10,
    "vi": 11,
    "ru": 12,
    "fil": 13,
    "ms": 14,
    "ar": 15,
    "mx": 16,
    "pt-br": 17,
    "pl": 19,
    "tr": 20,
    "sv": 21,
}
# Training status: 0 NotFound, 1 Training, 2 Success, 3 Failed, 4 Active.
SEED_VOICE_READY_STATUSES = (2, 4)
SEED_VOICE_FAILED_STATUS = 3
SEED_VOICE_NOT_FOUND_STATUS = 0
SEED_VOICE_POLL_SECONDS = 2
# New postpaid IDs can take over a minute to resolve. Space out the same five
# transient status attempts without delaying a healthy poll or resending audio.
SEED_VOICE_CUSTOM_RETRY_SECONDS = 20
SEED_VOICE_TRAINING_TIMEOUT_SECONDS = 600
# Postpaid custom voice IDs must not match this (reserved prefixes/suffixes, format).
SEED_CUSTOM_VOICE_ID_REJECT = (
    r"^((?i:S_|ICL_|MIX_|DiT_|BV)|[a-z]{2}_|(?i:(wvae|moon|mercury|venus|earth|mars|jupiter|saturn"
    r"|uranus|neptune|pluto|umm)_)).*|.*_(?i:bigtts|bigtts_cc|tob|cs_tob|streaming)$|^[^a-zA-Z]"
    r"|.*[-_]$|^.{0,7}$|^.{257,}$|.*[^a-zA-Z0-9_-].*"
)
# Uploads of connected media to Comfy.org storage (for APIs that need a URL).

# Seed Speech error codes without a dedicated MESSAGES key (Voice Replication).
SPEECH_ERROR_TEXT = {
    45001001: "Invalid request parameters.",
    45001101: "Audio upload failed. Check the audio format and size.",
    45001102: "Transcription of the reference audio failed. Use a clearer recording.",
    45001104: "Voiceprint check failed. Try a different sample or speaker.",
    45001105: "Could not read the audio data.",
    45001107: "Speaker ID not found. Check the voice slot ID in the Seed Speech console.",
    45001108: "Audio transcoding failed. Use a different sample.",
    45001109: "The reference audio does not match reference_text.",
    45001112: "The reference audio is too noisy (SNR check failed).",
    45001113: "Denoising failed. Use a different sample.",
    45001114: "The reference audio quality is too low.",
    45001122: "No speech was found in the reference audio.",
    45001123: "This voice slot has no training attempts left (15 per slot). Use another speaker ID.",
    45001124: "The reference audio content was rejected by review.",
    45001125: "demo_text was rejected by review.",
    45001126: "demo_text must be 4 to 80 characters.",
    45001127: "The reference audio was rejected by review.",
    45001128: "The reference audio text was rejected by review.",
    55001307: "Voice cloning failed on the server. Try again.",
}


MIN_ASPECT_RATIO = 1.0 / 16.0
MAX_ASPECT_RATIO = 16.0

# Video limits
VIDEO_MAX_SEED = 2147483647
# List video generation tasks: page_num and page_size are both 1-500.
VIDEO_TASK_LIST_MAX_PAGE = 500
VIDEO_DEFAULT_TIMEOUT = 172800
IMAGE_MIN_EDGE = 300
IMAGE_MAX_EDGE = 6000
IMAGE_MIN_RATIO = 0.4
IMAGE_MAX_RATIO = 2.5
REF_IMAGE_MAX_SIZE_MB = 30.0
REF_IMAGE_MAX_TOTAL_REQUEST_MB = 64.0
REF_MEDIA_MIN_DURATION = 2.0
REF_MEDIA_MAX_DURATION = 15.2
REF_MEDIA_MAX_DURATION_OMNI = 30.2
REF_VIDEO_MAX_SIZE_MB = 200.0
SEEDANCE_EDIT_MIN_DURATION = 4.0
REF_VIDEO_MIN_PIXELS = 407696
REF_VIDEO_MAX_PIXELS = 8_295_044
REF_VIDEO_MAX_PIXELS_OMNI = 4096 * 2160
REF_VIDEO_MIN_FPS = 24.0
REF_VIDEO_MAX_FPS = 60.0
SEEDANCE_REQUEST_MAX_BYTES = 64 * 1024 * 1024
REF_AUDIO_MIN_DURATION = REF_MEDIA_MIN_DURATION
REF_AUDIO_MAX_DURATION = REF_MEDIA_MAX_DURATION
REF_AUDIO_MAX_SIZE_MB = 15.0
REF_AUDIO_MAX_TOTAL_REQUEST_MB = 64.0

MESSAGES = {
    "err_media_input_conflict": "Media input {name} is supplied both at the top level and inside a mode/model. Connect only one source.",
    "err_media_slots": "Invalid {name} input. Connect media to the numbered sockets or provide a mapping of slot names to media.",
    "err_control_integer": "{name} must be an integer between {min} and {max}.",
    "err_control_number": "{name} must be a finite number between {min} and {max}.",
    "err_control_choice": "Invalid {name}. Choose an available option for the selected model or mode.",
    "err_media_input_mode": "Media input {name} is not supported in {mode}. Disconnect it or select a compatible mode/model.",
    "init_credentials_routes_failed": "Could not register the BytePlus credentials routes ({e}); Settings > BytePlus will not work. The nodes still load.",
    "init_sdk_ver_low": "BytePlus SDK {current} is older than the required {min}; the BytePlus nodes are disabled. Update it, then restart ComfyUI:\n  {cmd}",
    "init_sdk_not_found": "BytePlus SDK is not installed; the BytePlus nodes are disabled. Install the requirements, then restart ComfyUI:\n  {cmd}",
    "init_sdk_version_unknown": "Could not read the BytePlus SDK version (no package metadata); loading anyway. The nodes need byteplus-python-sdk-v2 >= {min}.",
    "init_sdk_version_invalid": "Invalid BytePlus SDK version. The BytePlus nodes are disabled. Reinstall the requirements and restart ComfyUI:\n  {cmd}",
    "init_dep_check_err": "Dependency check error; the BytePlus nodes are disabled: {e}",
    "err_file_upload_failed": "File upload to ModelArk failed: {e}",
    "err_file_no_id": "File upload to ModelArk returned no usable file ID. Check the upload before retrying.",
    "err_file_bad_status": "ModelArk returned invalid file metadata for {id}.",
    "err_task_acceptance_unknown": "ModelArk did not return a usable task ID. Work may still be billed. Check the ModelArk console before resubmitting.",
    "err_task_status_unavailable": "ModelArk did not return a recognized task status.",
    "err_query_tasks_invalid_id": "ModelArk returned an invalid task ID. Check the task list in the ModelArk console.",
    "err_query_model": "Invalid model filter. Select a model or choose all to search across models.",
    "err_query_tasks_unrequested": "ModelArk returned a task outside the requested IDs. Check the task IDs and try the lookup again.",
    "err_task_identity_mismatch": "A status lookup for task {task_id} returned another task. Check the original task before resubmitting.",
    "err_file_identity": "The Files API returned a different file when checking the upload. Verify the file before trying again.",
    "err_files_api_missing": "This BytePlus SDK has no Files API; update byteplus-python-sdk-v2.",
    "err_file_processing_failed": "ModelArk could not process file {id}: {reason}",
    "err_file_processing_timeout": "File {id} was not ready after {seconds} s. Try again, or use a smaller file.",
    "err_file_status_check": "Could not check the status of file {id}: {e}",
    "est_fallback": "Fallback Default",
    "est_history": "History Average",
    "est_regression": "Linear Regression",
    "est_recent": "Recent Load Adjustment",
    "task_submitted_est": "Task submitted. Est. time: {time}s (Method: {method})",
    "task_info_simple": "Task ID: {task_id} | Model: {model}",
    "progress_non_blocking_submitted": "Submitted {count} task(s).",
    "progress_non_blocking_pending": "Waiting for {count} task(s).",
    "batch_submit_start": "Submitting batch of {count} tasks (Model: {model})...",
    "batch_submit_result": "Submission complete. Created: {created}, Failed: {failed}.",
    "batch_failed_summary": "⚠️ {count} tasks failed to create. Reason summary:",
    "batch_failed_reason": "  - {msg}: {count} times",
    "upload_ref_video_start": "Uploading reference video (done: {done}, pending: {pending})...",
    "upload_ref_video_done": "Reference video upload completed.",
    "upload_ref_video_cache_hit": "Reference video cache hit; reused uploaded result.",
    # Updated
    "polling_single": "Task {task_id}: Running... {elapsed}s / {max}s elapsed",
    "node_poll_long_wait": " Waiting for {minutes} min already. Interrupt can miss queued tasks. Running tasks finish and are billed. Check Video Query Tasks before retrying.",
    "node_poll_status": "{running} running, {queued} queued, {done}/{total} done · waiting {elapsed}s{remaining}",
    "node_poll_remaining": " · about {seconds}s left",
    "polling_single_waiting": "Task {task_id}: Queued and waiting for resources... (Status: {status})",
    "polling_batch_stats": "Batch Progress: {done}/{total} done. {pending} pending... (Elapsed {elapsed}s / {max}s) [Run: {running}, Queue: {queued}]",
    "interrupted": "\n" + "Processing interrupted by user. Cancelling pending tasks...",
    "cancel_task_success": "Successfully cancelled task: {task_id}",
    "cancel_running_billed": "{count} task(s) were already running and cannot be cancelled: they will finish and be billed. Look them up with Video Query Tasks: {ids}",
    "cancel_task_failed": "Failed to cancel task {task_id}: {msg}",
    "cancel_batch_summary": "Batch cancellation finished. Success: {success}, Failed: {failed}.",
    "cancel_batch_reason": "  - {msg}",
    "task_finished_single": "Task completed successfully.",
    "batch_finished_stats": "Batch finished. Success: {success}, Failed: {failed}.",
    "batch_handling": "Handling {count} successful tasks. Downloading...",
    "batch_last_frame_missing": "No last frame for {missing} of {total} videos, so last_frame is blocked (its frames would no longer match the videos). The videos are not affected.",
    "err_download_url": "Async download failed, URL: {url}, Error: {e}",
    "err_concat_video_empty": "Concatenate Video needs at least one non-empty video.",
    "err_concat_video_inputs": "Concatenate Video requires matching video dimensions and compatible video and audio formats. Check the clips or update ComfyUI.",
    "err_video_download_failed": "The task(s) succeeded (and were billed) but their videos could not be downloaded: {task_ids}. The videos stay available for 24 hours: fetch them with the Video Query Tasks node or from the ModelArk console.",
    "batch_video_download_partial": "Downloaded {done} of {total} videos; could not download task(s) {task_ids}. They stay available for 24 hours (Video Query Tasks node or the ModelArk console).",
    "check_status": "Checking status of {count} pending task(s)...",
    "err_on_tasks_created": "Failed to record created task IDs: {e}",
    "err_task_fail_msg": "Task {tid} failed: {msg}",
    "err_generation_count": "generation_count must be an integer between 1 and {maximum}.",
    "err_batch_fail_all": "Batch failed: No tasks succeeded.",
    "err_task_poll_failed": "Could not check task {task_id} ({count} attempt(s)): {reason} The task may still finish and be billed; check it with the Video Query Tasks node or in the ModelArk console.",
    "err_convert_tensor": "Failed to convert frame to tensor: {e}",
    "err_check_status_batch": "API Error checking batch status: {e}",
    "err_task_fail_ignored": "⚠️ Node {node_id} task failed (Ignored in concurrent mode): {msg}",
    "download_retry": "Warning: Download failed (Attempt {attempt}/{total}). Retrying in {delay}s... Error: {e}",
    "stream_recv_image": "Streaming: Image {index} generated.",
    "stream_partial_fail": "Streaming Warning: Image {index} failed: {msg}",
    "popup_req_failed": "Request failed: {msg}",
    "popup_task_failed": "Task {task_id} failed: {msg}",
    "popup_param_not_allowed": "Parameter Error: Parameter '--{param}' is not allowed in the prompt. Please use the node's widget for this value.",
    "popup_first_frame_missing": "Parameter Error: A first frame image must be provided when using a last frame image.",
    "popup_audio_invalid": "Parameter Error: Invalid reference audio input. Please provide a valid ComfyUI audio object.",
    "popup_ref_image_hw_out_of_range": "Parameter Error: Reference image width/height must be between {min}px and {max}px. Current: {width}x{height}",
    "popup_ref_image_ratio_out_of_range": "Parameter Error: Reference image ratio must be between {min} and {max}. Current: {ratio}",
    "popup_ref_image_size_exceeded": "Parameter Error: Single reference image Base64 size cannot exceed {max_mb}MB. Current: {size_mb}MB",
    "popup_ref_image_total_size_exceeded": "Parameter Error: Total reference image Base64 size cannot exceed {max_mb}MB. Current: {size_mb}MB",
    "popup_ref_video_hw_out_of_range": "Parameter Error: Reference video width/height must be between {min}px and {max}px. Current: {width}x{height}",
    "popup_ref_video_ratio_out_of_range": "Parameter Error: Reference video ratio must be between {min} and {max}. Current: {ratio}",
    "popup_ref_video_size_exceeded": "Parameter Error: Single reference video size cannot exceed {max_mb}MB. Current: {size_mb}MB",
    "popup_ref_video_fps_out_of_range": "Parameter Error: Reference video frame rate must be between {min} and {max} FPS. Current: {fps} FPS",
    "popup_ref_audio_duration_out_of_range": "Parameter Error: Single reference audio duration must be between {min}s and {max}s. Current: {duration}s",
    "popup_ref_audio_size_exceeded": "Parameter Error: Single reference audio size cannot exceed {max_mb}MB. Current: {size_mb}MB",
    "popup_ref_audio_total_size_exceeded": "Parameter Error: Total reference audio request size cannot exceed {max_mb}MB. Current: {size_mb}MB",
    "err_download_img": "Error: Failed to download the generated image.",
    "err_model_not_supported": "This node does not support model {model}.",
    "err_seedance2_resolution_unsupported": "Model {model} does not support {resolution}. Supported resolutions: {supported}.",
    "err_seedance2_duration_unsupported": "Model {model} requires a duration between {min} and {max} seconds. Current: {duration}",
    "err_seedance2_output_format_unsupported": "Seedance output_format must be mp4 or mov. Current: {format}",
    "err_asset_credentials_missing": "The asset library needs IAM AK/SK with asset-library permission (plus Dreamina Seedance Advanced Creation Rights on the account). Add them in Settings > BytePlus (Asset library IAM AK/SK), or set BYTEPLUS_ACCESS_KEY / BYTEPLUS_SECRET_KEY (and BYTEPLUS_SESSION_TOKEN for STS keys) in user/.env or the environment.",
    "err_asset_api": "Asset library {action} failed: {code}: {message}{hint}",
    "hint_asset_auth": " Check the IAM AK/SK in Settings > BytePlus.",
    "hint_asset_denied": " The IAM user needs asset-library permission in this project, and the account needs Dreamina Seedance Advanced Creation Rights.",
    "hint_asset_throttled": " CreateAsset is rate-limited by your Advanced Creation Rights tier (Entry 3, Advanced 120, Premium 300 per minute); wait and retry.",
    "err_asset_image_shape": "Provide at least one RGB or RGBA image.",
    "err_asset_lookup_invalid": "Asset library {action} returned an invalid result. Check your library before retrying.",
    "err_asset_no_id": "Asset library {action} returned no ID. Try again; if it repeats, check the asset library in the ModelArk console.",
    "err_asset_group_ambiguous": "{count} asset groups are named '{name}'. Set group_id to choose one.",
    "err_asset_failed": "Asset {asset_id} failed processing or review (status {status}). Check the material and try another image.",
    "err_asset_timeout": "Asset {asset_id} is still {status} after {seconds}s. It may still become Active; list it with Asset Library before creating it again.",
    "err_comfy_image_upload_unavailable": "Local images are uploaded through Comfy.org storage to get the HTTPS URL CreateAsset needs, which is unavailable in this ComfyUI ({e}). Pass a public image_url instead.",
    "err_comfy_image_upload_failed": "Uploading the image to Comfy.org storage failed: {e}. Log in to your Comfy.org account in ComfyUI (or set a Comfy.org API key), or pass a public image_url instead.",
    "asset_group_created": "Created asset group {group_id} ('{name}').",
    "asset_created": "Created asset {asset_id}; waiting for it to become Active...",
    "asset_status": "Asset {asset_id}: {status}",
    "asset_reused": "Reusing asset {asset_id} created for the same image in this session.",
    "err_request_body_too_large": "The final request body exceeds the 64 MiB limit (maximum {max_bytes} bytes; current {current_bytes} bytes). Reduce reference media.",
    "err_transparent_needs_one_image": "Transparent background needs exactly one reference image with an alpha channel (connect its mask to reference_mask). Current reference images: {n}.",
    "err_transparent_needs_png": "Transparent background returns PNG; set output_format to png.",
    # Visual Understanding
    "visual_found_file": "Reusing the earlier upload of {path} (still active in Ark Files).",
    "visual_uploading": "Uploading file: {path}",
    "visual_uploaded": "Uploaded file_id: {id}, Status: {status}",
    "visual_wait_active": "Waiting for file {id} to be active...",
    "visual_file_status": "File {id} status: {status}",
    "visual_new_conv": "Starting new conversation.",
    "visual_cont_conv": "Continuing conversation (turn {turn} of {turns})...",
    "visual_stream_start": "Starting Streaming Response...",
    "visual_task_created": "Response Task Created",
    "visual_task_complete": "Task {id} completed.",
    "visual_task_failed": "Task {id} failed: {msg}",
    # Default credentials (Settings > BytePlus, BYTEPLUS_* variables, user/.env)
    "err_no_api_key": "No BytePlus API key is set. Add it in Settings > BytePlus, or put BYTEPLUS_API_KEY=... in {path} (or set the BYTEPLUS_API_KEY environment variable).",
    "err_no_speech_key": "No Seed Speech API key is set. Add it in Settings > BytePlus, or put BYTEPLUS_SEED_SPEECH_API_KEY=... in {path} (or set the environment variable).",
    "err_seed_audio15_input": "Invalid Seed Audio 1.5 input: {detail}",
    "err_seed_audio15_region": "This Seed Audio 1.5 integration supports the documented Singapore endpoint only. Select ap-southeast-1 in Settings > BytePlus. Availability in other regions has not been verified.",
    "err_seed_audio15_request": "Seed Audio 1.5 request failed: {detail}. No automatic retry was made; accepted work may still be billed.",
    "err_seed_audio15_response": "Seed Audio 1.5 returned an invalid response or no audio tracks. Check before retrying; the request may have been billed.",
    "err_seed_audio15_upload": "Could not upload connected video through Comfy.org. Sign in to Comfy.org or use video_url instead.",
    "err_seed_audio15_download": "Could not collect Seed Audio 1.5 generation {id} ({reason}). Use the returned URLs or response to recover the artifacts before they expire; do not regenerate just to download again.",
    "seed_audio15_generating": "Seed Audio 1.5 is generating. Cancel stops local waiting only; accepted work may continue and be billed.",
    "seed_audio15_downloading": "Seed Audio 1.5 finished. Downloading audio, video and subtitle artifacts.",
    "err3d_no_input": "[BytePlus] {node} needs a prompt or at least one image.",
    "err3d_face_range": "[BytePlus] {mode}: the face count must be between {min} and {max}, got {count}.",
    "err3d_too_many_images": "[BytePlus] {node} accepts at most {max} images, got {count}.",
    "err3d_no_images": "[BytePlus] {node} needs at least one image.",
    "err3d_prompt_too_long": "[BytePlus] The prompt is {count} characters long; Hyper3D accepts at most {max}.",
    "err3d_prompt_flags": "[BytePlus] Remove the --{flag} option from the prompt: use the node's inputs instead.",
    "err3d_views_invalid": "[BytePlus] views must be 4 characters of 0 and 1 (front, back, left, right), with one 1 per image; got '{views}' for {count} image(s).",
    "err3d_task_failed": "[BytePlus] The 3D task {task_id} failed: {reason}",
    "err3d_task_ended": "[BytePlus] The 3D task {task_id} ended with status {status}.",
    "err3d_no_file_url": "[BytePlus] The 3D task {task_id} succeeded but returned no file. The result link expires after 24 hours.",
    "err3d_download_failed": "[BytePlus] The 3D result of task {task_id} could not be downloaded ({reason}). The result link expires after 24 hours; task ID: {task_id}.",
    "err3d_archive_unsafe": "[BytePlus] The 3D result archive contains an unsafe path ({name}) and was not extracted.",
    "err3d_archive_too_large": "[BytePlus] The 3D result archive is larger than {max_mb} MB when extracted and was not extracted.",
    "err3d_no_model_in_archive": "[BytePlus] The 3D result archive of task {task_id} holds no 3D model file (found: {names}).",
    "err3d_poll_failed": "[BytePlus] Checking the 3D task {task_id} failed repeatedly: {reason}",
    "msg3d_cancelled": "[BytePlus] Cancelled the 3D task {task_id}.",
    "msg3d_cancel_failed": "[BytePlus] Could not cancel the 3D task {task_id}: {reason}",
    "err_no_mediakit_key": "No AI MediaKit API key is set. Add it in Settings > BytePlus, or put BYTEPLUS_VOD_MEDIAKIT_API_KEY=... in {path} (or set the environment variable).",
    "err_no_omnihuman_key": "No Vision AI API key is set. Add the OmniHuman Vision AI key in Settings > BytePlus, or set BYTEPLUS_CV_API_KEY in {path} or the environment. Other BytePlus product keys do not work here.",
    "err_omnihuman_input": "Invalid OmniHuman input: {detail}",
    "err_omnihuman_api": "OmniHuman request failed (HTTP {status}, code {code}): {message}",
    "err_omnihuman_protocol": "Unexpected OmniHuman response: {detail}",
    "err_omnihuman_network": "OmniHuman request did not complete ({reason}).",
    "err_omnihuman_submit_unknown": "OmniHuman task acceptance is unknown. Do not submit again: remote work may continue and be billed. Check Vision AI for the task ID, then use existing_task_id or OmniHuman Task Result.",
    "err_omnihuman_task": "Could not collect OmniHuman task {task_id}: {detail}. Recover the same ID with OmniHuman Task Result; do not submit generation again.",
    "err_omnihuman_unresolved": "This node has unresolved OmniHuman work. Restore its original credentials, inputs and fixed seed to resume. If you saved the task ID, use OmniHuman Task Result. Use a new node only for intentional new paid work.",
    "err_omnihuman_handle": "Could not read or save OmniHuman recovery information. No new work is submitted until local recovery storage is available.",
    "err_omnihuman_download": "Could not download OmniHuman task {task_id} ({reason}). Recover the same ID with OmniHuman Task Result. Video links expire after one hour.",
    "omnihuman_waiting": "OmniHuman status: {status}. Interrupting stops local waiting; remote work may continue and be billed.",
    "omnihuman_submitted": "OmniHuman accepted the task. Recovery is saved locally. Only queued tasks can be canceled.",
    "omnihuman_cancel_unavailable": "OmniHuman task {task_id} could not be canceled because it already started or finished. Remote processing may continue and be billed.",
    "omnihuman_cancel_recheck": "Check the original generation ID in OmniHuman Task Result with wait_for_completion off. Request cancellation again only if the task is still in_queue.",
    "err_omnihuman_upload": "Could not upload connected {kind} through Comfy.org. Sign in to Comfy.org or use a persistent public URL.",
    "cred_unknown": "Unknown credential.",
    "cred_bad_request": "The request is not valid.",
    "cred_forbidden_origin": "Requests from another origin are not accepted.",
    "cred_empty": "Paste a key first.",
    "cred_endpoint_invalid": "Enter a ModelArk endpoint ID starting with ep- (letters, numbers and hyphens only), not a URL or API key.",
    "cred_endpoint_env_conflict": "The {variable} environment variable overrides this endpoint. Change or remove it there, then restart ComfyUI.",
    "cred_endpoint_duplicate": "Each endpoint must belong to one model. This endpoint is already configured for another model.",
    "cred_endpoint_saved": "Saved. Endpoint model, region and access are not checked; use an endpoint for this model in the ModelArk key's region.",
    "cred_endpoint_cleared": "Saved endpoint removed. The built-in model is used unless an environment variable overrides it.",
    "err_endpoint_invalid": "Invalid default endpoint in {variable}. Set a ModelArk ep- ID in Settings > BytePlus or remove the value.",
    "err_endpoint_duplicate": "A default endpoint is assigned to more than one model. Use a different endpoint for each model in Settings > BytePlus.",
    "cred_key_env_conflict": "The BYTEPLUS_API_KEY environment variable keeps another key active in {region}. To switch the key and region, remove that variable, restart ComfyUI and save again.",
    "cred_key_rejected": "BytePlus rejected this API key for the selected region, so it was not saved.",
    "non_blocking_dropped": "This run does not collect the pending non_blocking task(s) {ids} (the inputs changed or non_blocking is off); they still run and are billed. Find their results with Video Query Tasks.",
    "cred_key_unchecked": "Saved. The key could not be checked with the selected regional endpoint. Check the key and region if a node reports an authentication error.",
    "cred_region_env_conflict": "The BYTEPLUS_REGION environment variable is set to {region}, and it overrides the region picked here. Change or remove that variable (then restart ComfyUI), or pick {region}.",
    "cred_iam_env_conflict": "An IAM environment variable conflicts with this pair. Set the access key, secret key and any session token together in one place, then restart ComfyUI.",
    "cred_pair_incomplete": "The IAM access key and secret key go together: fill in both.",
    "cred_write_failed": "Could not write {path}: {e}",
    "cred_saved": "Saved.",
    "cred_cleared": "Removed.",
    "cred_saved_log": "Default credentials updated in {path}: {names}.",
    # Seed Speech (Seed Audio, TTS, ASR)
    "speech_request_failed": "Seed Speech {operation} failed (HTTP {status}, code {code}): {message}{logid}",
    "speech_network_error": "Could not reach Seed Speech ({operation}): {e}",
    "speech_timeout": "Seed Speech {operation} timed out after {seconds} s.",
    "speech_err_auth": "Invalid Seed Speech API key. Create one in the Seed Speech console ({url}) and activate the service there; ModelArk API keys do not work with Seed Speech.",
    "speech_err_speaker": "The voice is not available for this key or model. For seed-tts-1.0, enter a TTS 1.0 voice ID in custom_speaker_id. Preset TTS 2.0 voices need seed-tts-2.0 and cloned voices need seed-icl-*.",
    "speech_err_text_limit": "The text is longer than the model accepts.",
    "speech_err_busy": "Seed Speech is busy. Try again later.",
    "speech_err_concurrency": "Seed Speech concurrency limit reached. Wait for running requests to finish, then try again.",
    "speech_err_params": "Invalid request parameters.",
    "speech_err_provider": "Seed Speech reported an error.",
    "speech_err_empty_input_audio": "The input audio is empty.",
    "speech_err_audio_format": "The audio format is not supported.",
    "speech_empty_audio": "Seed Speech {operation} returned no audio.",
    "speech_audio_decode_failed": "Could not decode the audio returned by Seed Speech: {e}",
    "speech_audio_invalid": "Invalid audio input. Connect a ComfyUI AUDIO output.",
    "speech_resample_rate": "Cannot safely resample {source} Hz to {target} Hz. Use a standard audio rate.",
    "seed_audio_done": "Seed Audio generated {duration} s of audio (billed duration: {billed} s).",
    "speech_bad_url": "{field} must be a public HTTP(S) URL without embedded credentials.",
    "seed_audio_prompt_empty": "text_prompt is empty.",
    "seed_audio_no_subtitles": "Seed Audio returned no subtitles for this {duration} s clip although enable_subtitle is on; its srt output is empty. Run it again to get them.",
    "seed_audio_prompt_too_long": "text_prompt has {count} characters; the maximum is {max}.",
    "seed_audio_slot_conflict": "Reference slot {slot}: connect reference_audio_{slot} or fill ref_audio_{slot}_source, not both.",
    "seed_audio_slot_gap": "Connect reference audio in order without gaps: reference_audio_1 (or ref_audio_1_source), then _2, then _3. Slot {slot} is used but slot {missing} is empty; slot N is @AudioN in the prompt.",
    "seed_audio_image_conflict": "Use reference_image or ref_image_url, not both.",
    "seed_audio_ref_too_long": "Reference audio {slot} is {duration} s long; the maximum is {max} s.",
    "seed_audio_ref_too_large": "Reference {kind} is {size_mb} MB; the maximum is {max_mb} MB.",
    "tts_text_empty": "text is empty.",
    "tts_input_invalid": "Invalid {name}. Choose a supported TTS model, sample rate and speaker ID.",
    "tts_voice_required": "{model} needs custom_speaker_id: the voice list only holds TTS 2.0 voices.",
    "tts_tone_fidelity_icl2_only": "tone_fidelity only works with seed-icl-2.0 cloned voices.",
    "tts3_invalid_input": "[BytePlus] Seed TTS 3: invalid {field}. {hint}",
    "tts3_input_spoken_words": "Write some words outside the square-bracket delivery tags.",
    "tts3_input_text": "Provide exactly one of text or ssml; text accepts up to 10000 characters.",
    "tts3_input_voice": "Choose a TTS 3 preset or enter an authorized custom_speaker_id.",
    "tts3_input_string": "Use a text value.",
    "tts3_input_range": "Use a finite number between {minimum} and {maximum}.",
    "tts3_input_integer": "Use a whole number.",
    "tts3_input_boolean": "Use true or false.",
    "tts3_input_option": "Choose one of the listed options.",
    "tts3_input_subtitles": "This language does not support subtitle timestamps. Turn off enable_subtitle or choose a supported language.",
    "tts3_stream_invalid": "[BytePlus] Seed TTS 3 returned an invalid or incomplete stream; no partial audio was returned.",
    "tts3_request_failed": "[BytePlus] Seed TTS 3 failed (HTTP {status}, code {code}, type {error_type}): {message} (parameter: {param}; request ID: {request_id}; log ID: {logid}).",
    "tts3_error_unknown": "The service did not return a readable error. Check the Seed Speech key, model and voice access.",
    "asr_lid_standard_only": "enable_lid requires Seed ASR 2.5 Standard (seed-asr-2.5).",
    "asr_end_window_out_of_range": "end_window_size must be 0 (off) or between 300 and 5000 ms.",
    "asr_channel_split_needs_stereo": "enable_channel_split needs stereo audio (2 channels).",
    "tts_sample_rate_unsupported": "seed-tts-2.0 supports the sample rates 24000, 16000 and 8000 Hz.",
    "asr_no_input": "Connect audio or fill audio_url.",
    "asr_both_inputs": "Use audio or audio_url, not both.",
    "asr_audio_too_large": "The audio is {size_mb} MB as 16 kHz WAV. seed-asr-2.5-fast accepts up to {max_mb} MB. Use a public audio_url with seed-asr-2.5 instead.",
    "asr_standard_too_large": "The audio is {size_mb} MB as 16 kHz WAV. Standard ASR requires less than 512 MB. Split the clip or use a smaller file.",
    "voice_clone_speaker_empty": "speaker_id is empty: enter a voice slot ID (S_...) from the Seed Speech console, or your own postpaid custom voice ID.",
    "voice_clone_custom_id_invalid": "'{value}' is not a valid custom voice ID: 8-256 letters, digits, - or _, starting with a letter, not ending with - or _, and without reserved prefixes (S_, ICL_, MIX_, xx_) or suffixes (_bigtts, _tob, _streaming).",
    "voice_clone_audio_too_large": "The reference audio is {size_mb} MB; voice cloning accepts up to {max_mb} MB. Trim it to 10-15 s.",
    "voice_clone_demo_text_length": "demo_text must be 4 to 80 characters.",
    "voice_clone_failed": "Voice cloning failed for {speaker}: {message}",
    "voice_clone_not_found": "Voice {speaker} was not found. Check the speaker ID.",
    "voice_clone_timeout": "Could not confirm voice {speaker} within {seconds} s. Check get_voice for a custom ID or the Seed Speech console for a purchased slot before training again.",
    "voice_clone_started": "Training voice {speaker}...",
    "voice_clone_ready": "Voice {speaker} is ready (status {status}). The first regular TTS call activates a postpaid slot and locks its voice.",
    "voice_clone_no_demo": "No demo audio was returned for {speaker}; outputting silence.",
    "speech_upload_unavailable": "This Seed Speech option needs a URL, so the connected {kind} is uploaded through Comfy.org storage, which is unavailable in this ComfyUI ({e}). Pass a public URL instead.",
    "speech_upload_failed": "Uploading the {kind} to Comfy.org storage failed: {e}. Log in to your Comfy.org account in ComfyUI (or set a Comfy.org API key), or pass a public URL instead.",
    "speech_upload_done": "Uploaded the {kind} to Comfy.org storage.",
    "asr_standard_needs_url": "{model} takes audio as a URL: connected audio is uploaded to Comfy.org storage first.",
    "asr_invalid_model": "Choose a current ASR model. Use seed-asr-2.5-fast for Fast or seed-asr-2.5 for Standard. Update the linked model value if needed.",
    "asr_invalid_language": "Select a supported ASR language code or auto.",
    "asr_format_unknown": "Set audio_format: the audio_url has no recognizable extension, its format could not be read from the file, and {model} requires the format.",
    "asr_format_fast_unsupported": "seed-asr-2.5-fast accepts raw, wav, mp3 and ogg audio; use seed-asr-2.5 for {format}.",
    "asr_context_language": "Hotwords and context only work with the Chinese-English model: set language to auto or zh and turn off enable_auto_lang.",
    "asr_wait_timeout": "The ASR task {task_id} had no result after {seconds} s.",
    "tts_context_text_2_only": "context_text only works with seed-tts-2.0.",
    "speech_stream_unreadable": "Seed Speech returned a stream that could not be read (at character {position}).",
    "speech_unexpected_response": "Seed Speech {operation} returned an unexpected response.",
    "asr_context_image_conflict": "Use context_image or context_image_url, not both.",
    "asr_context_image_invalid": "Connect a nonempty context image that can be encoded as a JPEG within 500 KB.",
    "asr_hotwords_limit": "Use up to 5,000 distinct hotwords per ASR request.",
    "asr_silent_audio": "No speech was found in the audio.",
    "asr_task_submitted": "ASR task submitted: {task_id}",
    # Shared helpers in core_style.py
    "err_output_linked": "{reason} (currently linked: {consumers}).",
    "err_reference_value_invalid": "Not a valid reference: '{value}'. Use an asset ID, asset://<asset_id> or an https:// link.",
    "err_reference_url_invalid": "{field} must be a public HTTPS URL without embedded credentials.",
    "err_reference_value_multiple": "Each reference input takes one asset ID, asset://<asset_id> or https:// link, but got several (or spaces): '{value}'. Connect each reference to its own asset_N slot.",
    "err_reference_url_type_unknown": "Could not tell whether {url} is an image, video or audio file. Use a link ending in the file extension (for example .png, .mp4 or .mp3).",
    "err_reference_video_container": "The supplied link reports an unsupported video type. Use an MP4 or MOV reference video.",
    "err_reference_asset_needs_credentials": "Asset {asset_id}: looking up whether an asset is an image, video or audio needs IAM AK/SK. Add them in Settings > BytePlus (Asset library IAM AK/SK).",
    "err_reference_asset_not_active": "Reference asset {asset_id} is not Active (status: {status}).",
    "err_reference_asset_type_unknown": "Reference asset {asset_id} has an unknown asset type.",
    "err_reference_type_mismatch": "'{value}' is {kind}, but this input needs {expected}.",
    # Seedance 2.x and asset creation (nodes_seedance2.py, nodes_assets.py)
    "err_seedance2_prompt_empty": "Enter a prompt.",
    "err_seedance2_draft_output_linked": "Only the Seedance 2.5 Draft model produces a draft_task_id. Select it as the model, or disconnect the draft_task_id output",
    "err_seedance2_first_frame_both": "Provide only one of first_frame or first_frame_asset_id, not both.",
    "err_seedance2_first_frame_missing": "Either first_frame or first_frame_asset_id is required.",
    "err_seedance2_last_frame_both": "Provide only one of last_frame or last_frame_asset_id, not both.",
    "err_seedance2_reference_required": "At least one reference image or video or asset is required.",
    "err_seedance2_too_many_references": "Too many reference {kind}s: {total} ({kind}s={local}, {kind} assets={assets}). Maximum is {max}.",
    "err_seedance2_task_type_unsupported": "Choose auto, reference, edit or extend for task_type on a Seedance 2.5 or 2.6 Reference node.",
    "err_seedance2_task_type_needs_video": "A '{task_type}' task needs at least one reference video. Connect the video you want to {verb}, or set task_type to 'reference' to generate a new video from the references you have.",
    "err_seedance2_ref_video_too_small": "Reference video {index} is too small: {width}x{height} = {pixels} total pixels. Minimum for this model is {min} total pixels. Turn on auto_upscale or use a larger video.",
    "err_seedance2_ref_video_too_large": "Reference video {index} is too large: {width}x{height} = {pixels} total pixels. Maximum for this model and resolution is {max} total pixels. Turn on auto_downscale or downscale the video.",
    "err_seedance2_ref_video_resize_failed": "Could not resize reference video {index}: {e}",
    "err_seedance2_ref_media_too_short": "Reference {kind} {index} is too short: {duration}s. Minimum duration is {min} seconds.",
    "err_seedance2_edit_video_too_short": "The video to edit must be at least {min} seconds long. All connected videos are shorter.",
    "err_seedance2_ref_media_total_too_long": "Total reference {kind} duration is {duration}s. Maximum is {max} seconds.",
    "err_comfy_upload_unavailable_reference": "Connected reference videos are uploaded through Comfy.org storage, which is unavailable in this ComfyUI ({e}). Update ComfyUI, remove --disable-api-nodes, or put a public mp4/mov link or an asset ID in an asset_N slot instead.",
    "err_comfy_upload_failed_reference": "Uploading the reference video to Comfy.org storage failed: {e}. Log in to your Comfy.org account in ComfyUI (or set a Comfy.org API key), or put a public mp4/mov link or an asset ID in an asset_N slot instead.",
    "err_invalid_task_id": "Enter task IDs only, separated by commas or newlines.",
    "err_draft_metadata": "ModelArk returned invalid details for draft {task_id}. Check the task before rendering.",
    "err_draft_task_id_empty": "Enter a draft task ID: the draft_task_id output of a Seedance 2.5 Draft run, or a pasted ID.",
    "err_draft_lookup_failed": "Could not look up draft task {task_id}: {e}",
    "err_query_tasks_not_found": "No task found for {ids}. Check the task IDs and service tier. Set model_version and status to all to search across endpoints and states. Current draft IDs last 14 days. Other video IDs last 7 days.",
    "query_tasks_some_not_found": "Not found with the selected filters: {ids}.",
    "err_query_settings_changed": "ModelArk settings changed while this query was queued. Check the credentials, region and endpoint, then run the query again.",
    "query_tasks_partial_error": "Could not list some tasks: {e}",
    "err_draft_not_a_draft": "Task {task_id} is not a draft. Use the draft_task_id of a Seedance 2.5 Draft run.",
    "err_draft_is_final": "Task {task_id} is a final video rendered from draft {draft_task_id}, not a draft. Use the draft task ID.",
    "err_draft_expired": "Draft task {task_id} is more than {days} days old. Generate a new draft.",
    "err_draft_not_ready": "Draft task {task_id} is {status}. Render the final video after the draft has succeeded.",
    "err_draft_failed": "Draft task {task_id} is {status} and cannot be rendered. Generate a new draft.",
    "err_draft_model_unsupported": "Draft task {task_id} was made with {model}, which cannot render a final from a draft. Supported: Seedance 2.5 drafts.",
    "err_draft_mixed_models": "The draft task IDs come from different models ({models}). Render each model's drafts in its own node.",
    "draft_final_render": "Rendering the {resolution} final video of {count} draft(s) with {model}.",
    "err_asset_media_missing": "Connect the {media} input or set {url_input} (a public HTTPS URL).",
    "err_asset_media_and_url": "Use either the {media} input or {url_input}, not both.",
    "err_asset_image_size": "Asset image width and height must be between {min} and {max} px. Current: {width}x{height}.",
    "err_asset_image_ratio": "Asset image aspect ratio (W/H) must be greater than {min} and less than {max}. Current: {ratio}.",
    "err_asset_video_duration": "Asset video must be {min} to {max} seconds long. Current: {duration}s.",
    "err_asset_video_size": "Asset video width and height must be between {min} and {max} px. Current: {width}x{height}.",
    "err_asset_video_ratio": "Asset video aspect ratio (W/H) must be between {min} and {max}. Current: {ratio} ({width}x{height}).",
    "err_asset_video_pixels": "Asset video total pixels (W x H) must be between {min} and {max}. Current: {pixels} ({width}x{height}).",
    "err_asset_video_too_large": "The video is {size_mb} MB; video assets can be at most {max_mb} MB.",
    "err_asset_video_fps": "Asset video frame rate must be between {min} and {max} FPS. Current: {fps}.",
    "err_asset_audio_duration": "Asset audio must be {min} to {max} seconds long. Current: {duration}s.",
    "err_asset_audio_size": "Asset audio must be at most {max_mb} MB (WAV). Current: {size_mb} MB. Trim it, or pass a public mp3 link in audio_url.",
    "err_asset_audio_format": "audio_url must link to a .wav or .mp3 file.",
    "err_comfy_video_upload_unavailable_asset": "Connected videos are uploaded through Comfy.org storage to get the HTTPS URL CreateAsset needs, which is unavailable in this ComfyUI ({e}). Pass a public video_url instead.",
    "err_comfy_video_upload_failed_asset": "Uploading the video to Comfy.org storage failed: {e}. Log in to your Comfy.org account in ComfyUI (or set a Comfy.org API key), or pass a public video_url instead.",
    "err_comfy_audio_upload_unavailable_asset": "Connected audio is uploaded through Comfy.org storage to get the HTTPS URL CreateAsset needs, which is unavailable in this ComfyUI ({e}). Pass a public audio_url instead.",
    "err_comfy_audio_upload_failed_asset": "Uploading the audio to Comfy.org storage failed: {e}. Log in to your Comfy.org account in ComfyUI (or set a Comfy.org API key), or pass a public audio_url instead.",
    "asset_ids_saved_hint": "Save the asset_id and group_id for reuse.\n\nasset_id: {asset_id}\n\ngroup_id: {group_id}",
    # Seedance 1.x (nodes_seedance1.py)
    "err_model_region_unavailable": "{model} is not available in {region}. Pick another model, or another region in Settings > BytePlus.",
    "err_seedance1_prompt_empty": "prompt is empty. Describe the video to generate.",
    "err_seedance1_image_missing": "{name} is required.",
    "err_seedance1_image_size": "{name}: width and height must be between {min} and {max} pixels (got {width}x{height}).",
    "err_seedance1_image_ratio": "{name}: aspect ratio (width / height) must be between {min} and {max} (got {ratio}).",
    # Seedream and Layer Separation (nodes_seedream.py)
    "seedream_err_reference_invalid": "Reference image {index} must contain a nonempty batch of images.",
    "seedream_err_max_images": "max_images must be an integer from 1 to {maximum}.",
    "seedream_err_prompt_empty": "Prompt cannot be empty.",
    "seedream_err_unknown_model": "Unknown Seedream model: {model}.",
    "seedream_err_size_preset": "The size preset {preset} is not exposed for {model}. Select a listed size preset.",
    "seedream_err_output_format": "The output format {format} is not exposed for {model}. Select a listed output format.",
    "seedream_err_background": "Invalid background mode. Select one of: {modes}.",
    "seedream_err_safety_identifier": "safety_identifier must be a printable ASCII string of at most 64 characters. Use a hashed identifier, not personal data.",
    "seedream_err_prompt_optimization": "Invalid prompt optimization mode. Select one of: {modes}.",
    "seedream_err_min_pixels": "Minimum image resolution for the selected model is {min_mp:.2f}MP, but {mp:.2f}MP provided.",
    "seedream_err_max_pixels": "Maximum image resolution for the selected model is {max_mp:.2f}MP, but {mp:.2f}MP provided.",
    "seedream_err_size_aspect": "Size {width}x{height} is outside the supported aspect ratio range (1:{max} to {max}:1).",
    "seedream_err_ref_dimensions": "Invalid reference image {index}: each side must be greater than 14 pixels and the total pixel count cannot exceed 36,000,000.",
    "seedream_err_ref_count": "Maximum of {max} reference images are supported, but {count} received.",
    "seedream_err_refs_plus_outputs": "The maximum number of generated images ({max_images}) plus the number of reference images ({count}) cannot exceed {limit}.",
    "seedream_err_thinking_with_refs": "'thinking' can only be disabled for text-to-image; enable it when using reference images.",
    "seedream_err_ref_aspect": "Reference image {index} has aspect ratio {ratio:.3f}; it must be between 1:16 and 16:1.",
    "seedream_err_partial": "Only {received} of {requested} images were generated before error.",
    "seedream_err_partial_generations": "Only {received} of {requested} generations succeeded (fail_on_partial is on).",
    "seedream_layers_err_single_image": "Only a single input image is supported.",
    "seedream_layers_err_background": "background is not supported for layer decomposition.",
    "seedream_layers_err_max_images": "max_images must be an integer between 2 and {max}, including the base image.",
    "seedream_layers_err_text_recognition": "text_recognition must be a boolean.",
    "seedream_layers_err_incomplete": "The API returned an incomplete layer decomposition. Partial layer results are not supported.",
    "seedream_layers_err_min_size": "Image must have at least {min} pixels in total, got {width}x{height}.",
    "seedream_layers_err_aspect": "Image aspect ratio {ratio:.3f} must be between 1:16 and 16:1.",
    "seedream_layers_err_no_base": "Unexpected response: no base image returned.",
    "seedream_layers_err_first_not_base": "Unexpected response: the first item is not the base image.",
    "seedream_layers_err_no_layers": "The model returned no layers. Try a different prompt or input image.",
    "seedream_layers_err_decode": "Could not decode layer {index} of {count} (name={name}): {error}",
    "seedream_layers_warn_base_bbox": "Seedream layer separation: base item unexpectedly carries a bounding_box; ignoring it.",
    "seedream_layers_warn_dropped": "Seedream layer separation: {dropped} of {count} returned elements had no image data and were dropped.",
    "seedream_layers_warn_flagged": "Seedream layer separation: layer {index} ({name}) flagged {flags}.",
    # Seed LLM and Seed Audio (nodes_seed.py, nodes_speech.py)
    "seed_llm_prompt_empty": "prompt is empty.",
    "seed_llm_unknown_model": "Unknown model: {model}.",
    "seed_llm_too_many_images": "Up to {max} images are supported per request; {count} are connected.",
    "seed_llm_too_many_videos": "Up to {max} videos are supported per request; {count} are connected.",
    "seed_llm_too_many_audios": "Up to {max} audio clips are supported per request; {count} are connected.",
    "seed_llm_audio_too_long": "The audio clips total {minutes} minutes; ModelArk accepts at most {max} minutes of audio per request.",
    "seed_llm_video_convert_failed": "Could not convert video_{index} to MP4 for upload; re-export it as MP4 (H.264). Error: {e}",
    "seed_llm_api_error": "API error ({code}): {message}",
    "seed_llm_refusal": "The model refused to respond: {refusal}",
    "seed_llm_empty_response": "Empty response from the model.",
    "seed_llm_incomplete": "ModelArk did not complete this response. Partial text was not used or saved as a conversation turn.",
    "seed_llm_invalid_id": "ModelArk returned an invalid response ID.",
    "seed_llm_close_failed": "Could not close the ModelArk response stream ({e}).",
    "seed_audio_unknown_mode": "Unknown reference mode: {mode}",
    "seed_audio_tag_text_only": "The prompt references @Audio{tag}, but reference mode is 'text only'. Switch to 'audio reference' and connect the reference clip(s).",
    "seed_audio_needs_reference": "Reference mode 'audio reference' requires at least one reference_audio input or ref_audio_N_source (or switch to 'text only').",
    "seed_audio_tag_out_of_range": "The prompt references @Audio{tag}, but only {count} reference audio(s) are connected.",
    "seed_audio_image_required": "Reference mode 'image reference' requires a reference_image input (or ref_image_url).",
    "seed_audio_tag_image_mode": "@AudioN tags are not used in 'image reference' mode; the prompt should contain only the text to synthesize.",
    "seed_audio_preset_required": "Reference mode 'preset voice' requires selecting a preset voice.",
    "seed_audio_tag_preset_mode": "'preset voice' mode uses a single voice, so @Audio{tag} is out of range. Remove the @AudioN tags; the whole prompt is read in the selected voice.",
    # BytePlus VOD AI MediaKit (nodes_mediakit.py)
    "mediakit_hint_auth": " Check the MediaKit API key (AI MediaKit console > Settings > API key: {url}); ModelArk and Seed Speech keys do not work here.",
    "err_mediakit_api": "MediaKit request failed: {code}{param}: {message}.{request_id}{hint}",
    "err_mediakit_network": "Could not reach AI MediaKit: {e}",
    "err_mediakit_timeout": "AI MediaKit did not answer within {seconds}s. The request may still have been processed and billed; check the AI MediaKit console before running it again.",
    "err_mediakit_unexpected": "AI MediaKit returned an unexpected response ({status}).",
    "err_mediakit_task_failed": "MediaKit task {task_id} failed: {detail}",
    "err_mediakit_poll": "MediaKit accepted task {task_id}. Check its status before running again to avoid another charge. {detail}",
    "err_mediakit_collect": "MediaKit completed task {task_id}. Retrieve its result before running again to avoid another charge. {detail}",
    "err_mediakit_download_failed": "Could not download {url} ({reason}).",
    "vcube_task_submitted": "vCube enhancement task submitted: {task_id}",
    "err_mediakit_source_both": "Connect a video or set video_url, not both.",
    "err_mediakit_source_missing": "Connect a video, or set video_url to a public link.",
    "err_mediakit_url_invalid": "{name} must be a public http(s) link, got '{url}'.",
    "err_mediakit_image_source_both": "Connect an image or set image_url, not both.",
    "err_mediakit_image_source_missing": "Connect an image, or set image_url to a public link.",
    "err_vcube_too_long": "The video is {duration}s long; vCube accepts at most {max}s.",
    "err_vcube_input_too_large": "Video resolution must be at most {max_w}x{max_h} (2K), got {width}x{height}. Scale the video down before enhancing it.",
    "err_mediakit_comparison_no_frames": "No video frames could be decoded for the comparison.",
    "mediakit_comparison_skipped": "Comparison skipped: {e}. The result is returned without it.",
    "err_vcube_bitrate": "bitrate must be 0 (use bitrate_level) or {min}-{max} kbps, got {value}.",
    "smooth_task_submitted": "Video Smoothness task submitted: {task_id}",
    "smooth_summary": "Video Smoothness: {inserted} frame(s) to insert for periodic stutter, {duplicates} duplicate frame(s).",
    "err_smooth_source_unavailable": "Video Smoothness repaired nothing, so its video output is the source, but the source could not be downloaded ({reason}). The frame counts and response are still available.",
    "smooth_no_repair": "Video Smoothness returned no repaired video (repairs set to detect only, nothing to fix, or the repair was skipped by MediaKit's quality check), so the output is the source video. Billed as detection only.",
    "err_smooth_too_long": "The video is {duration}s long; Video Smoothness repairs videos up to {max}s. Set both repairs to 'detect only' to analyse a longer video.",
    "err_smooth_input_too_large": "Video resolution must be at most {max_w}x{max_h} (4K), got {width}x{height}.",
    "err_smooth_frame_indices": "insert_frame_indices takes distinct zero-based frame numbers separated by commas (for example 80, 120); got '{value}'.",
    "image_enhance_submitted": "Image Quality Enhance ({version}): image {index}/{count}",
    "image_enhance_done": "Image Quality Enhance: {width}x{height} {format} ({task_id}).",
    "image_enhance_source_unavailable": "Image Quality Enhance: the source image could not be downloaded ({e}); the original output is skipped.",
    "image_enhance_max_slow": "Image Quality Enhance: a max-version output of {width}x{height} can time out; MediaKit recommends staying within 8000x8000.",
    "err_image_enhance_input_size": "The {version} version takes images with {rule}; this one is {width}x{height}.",
    "err_image_enhance_output_size": "The {version} output would be {width}x{height}, but {version} allows {rule}. Lower the scale.",
    "err_image_enhance_multiple": "multiple must be between 1 and {max} for the {version} version, got {value}.",
    "err_image_enhance_target_missing": "Set target_width, target_height or both (0 leaves a side to follow the aspect ratio).",
    "err_image_enhance_target_range": "{name} must be between {min} and {max} px for the {version} version, got {value}.",
    "err_image_enhance_too_big": "The image is larger than 10 MB even as a JPEG ({size} bytes); scale it down first.",
    "err_comfy_image_upload_unavailable_mediakit": "Connected images are uploaded through Comfy.org storage to get the public URL MediaKit needs, which is unavailable in this ComfyUI ({e}). Set image_url to a public link instead.",
    "err_comfy_image_upload_failed_mediakit": "Uploading the image to Comfy.org storage failed: {e}. Log in to your Comfy.org account in ComfyUI (or set a Comfy.org API key), or set image_url to a public link instead.",
    "err_comfy_video_upload_unavailable_mediakit": "Connected videos are uploaded through Comfy.org storage to get the public URL MediaKit needs, which is unavailable in this ComfyUI ({e}). Set video_url to a public link instead.",
    "err_comfy_video_upload_failed_mediakit": "Uploading the video to Comfy.org storage failed: {e}. Log in to your Comfy.org account in ComfyUI (or set a Comfy.org API key), or set video_url to a public link instead.",
    "err_pending_video_unknown": "Cannot verify that the connected video matches pending tasks {ids}. No new generation was submitted. Check these IDs with Video Query Tasks before starting another run.",
    "err_non_blocking_session_required": "Non-blocking collection requires a single-user ComfyUI server bound to loopback. Turn off non_blocking to wait for the result.",
    "cancel_running_progress": "{count} running task(s) will finish and be billed. See Video Query Tasks.",
    "err_invalid_modelark_key": "The configured ModelArk API key contains invalid characters. Re-enter it in Settings > BytePlus or the environment.",
    "msg3d_progress": "3D task: {status}",
    "err3d_result_directory": "The 3D result directory is outside the ComfyUI temporary directory.",
    "err_seed_llm_session_required": "Multiple conversation turns require a single-user ComfyUI server bound to loopback. Set turns to 1 for a stateless run.",
    "err_seed_llm_private_staging": "Could not find a private staging directory outside the ComfyUI input, output and temp media roots.",
    "mediakit_task_progress": "MediaKit task: {status} ({elapsed}s)",
    "err_mediakit_comparison_timestamp": "Comparison video contains a frame without a valid timestamp.",
    "err_mediakit_comparison_limit": "Comparison video exceeds the supported render duration.",
    "api_errors": {
        "AuthenticationError": "Invalid API Key (401). Check the key in Settings > BytePlus, and that the region there matches the region the key was created in.",
        "AccessDenied": "Access Denied (403). No permission or IP whitelist issue.",
        "AccountOverdueError": "Account Overdue (403). Top up your BytePlus account in the BytePlus console billing center.",
        "ServiceOverdue": "Service Overdue (403). Top up your BytePlus account in the BytePlus console billing center.",
        "ServiceNotOpen": "Service Not Open (403). Activate the model in the ModelArk console (Model activation).",
        "ModelNotOpen": "The model is not activated. Activate it in the ModelArk console (Model activation) for the region selected in Settings > BytePlus.",
        "TaskRunningCannotCancel": "Task is currently running and cannot be cancelled (409). It keeps running and will be billed; only queued tasks can be cancelled.",
        "RateLimitExceeded": "Rate Limit Exceeded (429). Please try again later.",
        "RateLimitExceeded.EndpointRPMExceeded": "Endpoint RPM limit exceeded (429). Please try again later.",
        "RateLimitExceeded.EndpointTPMExceeded": "Endpoint TPM limit exceeded (429). Please try again later.",
        "QuotaExceeded": "The model's free trial quota is exhausted (429). Activate the model service in the ModelArk console.",
        "SetLimitExceeded": "The model's inference limit was reached (429). Adjust the limit or disable Safe Experience Mode on the ModelArk Model activation page.",
        "ServerOverloaded": "Server Overloaded (429). Please try again later.",
        "InternalServiceError": "Internal Service Error (500). Please try again later.",
        "SensitiveContentDetected": "Sensitive Content Detected (400). Please change your prompt.",
        "InputTextSensitiveContentDetected": "Input text contains sensitive content (400).",
        "InputImageSensitiveContentDetected": "Input image contains sensitive content (400).",
        "InputVideoSensitiveContentDetected": "Input video contains sensitive content (400).",
        "InputAudioSensitiveContentDetected": "Input audio contains sensitive content (400).",
        "OutputTextSensitiveContentDetected": "Generated text contains sensitive content (400).",
        "OutputImageSensitiveContentDetected": "Generated image contains sensitive content (400). This filter sometimes rejects harmless content: run again with another seed, or rephrase the prompt.",
        "OutputVideoSensitiveContentDetected": "Generated video contains sensitive content (400). This filter sometimes rejects harmless content: run again with another seed, or rephrase the prompt.",
        "OutputVideoSensitiveContentDetected.PolicyViolation": "Generated video may be restricted due to copyright policy (400).",
        "OutputAudioSensitiveContentDetected": "Generated audio contains sensitive content (400). This filter sometimes rejects harmless content: run again with another seed, or rephrase the prompt.",
        "InputMediaMayContainRealPerson": "Request failed: input image or video may contain a real person.",
        "InvalidImageURL": "Invalid Image URL (400).",
        "InvalidImageDetail": "Invalid Image Detail parameter (400).",
        "MissingParameter": "Missing Parameter (400).",
        "InvalidParameter": "Invalid Parameter (400).",
        "InvalidParameter.TaskTypeConstraint": "The task type is incompatible with the current parameters. Video editing requires the adaptive aspect ratio and auto duration; video extension requires the adaptive aspect ratio. Automatic reference tasks use both. Set task_type to reference, edit or extend for explicit intent: reference makes a new video with a fixed duration, edit modifies the source, and extend continues it.",
        "InvalidParameter.TaskTypeMismatch": "The model detected a different task type than the one selected in task_type. Adjust the prompt or set task_type to auto.",
        "InvalidParameter.DraftEndpointMismatch": "The final must use the same Seedance 2.5 endpoint that created the draft. Restore that endpoint in Settings > BytePlus; if the draft used the model directly, clear the endpoint override. Reuse the existing draft task ID.",
        "RequestBodyTooLarge": "Request body exceeds the service limit. Reduce reference media and try again.",
        "ModelParameterNotSupported": "One or more request parameters are not supported by the selected model.",
        "MediaInvalid": "Reference media violates a format, codec, size, duration, or frame-rate limit.",
        "InvalidResolutionParameter": "Invalid resolution for current model (400). Please choose a supported resolution.",
        "LastFrameNotSupported": "Last frame input is not supported by this model. Remove it or choose a model that supports first and last frames.",
        "RefImageNotSupported": "Reference image input is not supported by this model.",
        "PromptEmpty": "Prompt cannot be empty (400).",
    },
}

ERROR_TEXT_MATCH_RULES = {
    "draft_task endpoint mismatch": "InvalidParameter.DraftEndpointMismatch",
    "output image may contain sensitive information": "OutputImageSensitiveContentDetected",
    "input text may contain sensitive information": "InputTextSensitiveContentDetected",
    "input image may contain sensitive information": "InputImageSensitiveContentDetected",
    "the request failed because the input video may contain real person": "InputMediaMayContainRealPerson",
    "the request failed because the input image may contain real person": "InputMediaMayContainRealPerson",
    "input video may contain sensitive information": "InputVideoSensitiveContentDetected",
    "input audio may contain sensitive information": "InputAudioSensitiveContentDetected",
    "output video may contain sensitive information": "OutputVideoSensitiveContentDetected",
    "output audio may contain sensitive information": "OutputAudioSensitiveContentDetected",
    "output video may be related to copyright restrictions": "OutputVideoSensitiveContentDetected.PolicyViolation",
    "policy violation": "OutputVideoSensitiveContentDetected.PolicyViolation",
    "requests per minute (rpm) limit of the associated endpoint": "RateLimitExceeded.EndpointRPMExceeded",
    "tokens per minute (tpm) limit of the associated endpoint": "RateLimitExceeded.EndpointTPMExceeded",
    "has reached the set inference limit": "SetLimitExceeded",
    "safe experience mode": "SetLimitExceeded",
    "generated text contains sensitive content": "OutputTextSensitiveContentDetected",
    "API key or AK/SK in the request is missing or invalid": "AuthenticationError",
    "account has an overdue balance": "AccountOverdueError",
    "has not activated the model": "ModelNotOpen",
    "please activate the model service in the ark console": "ModelNotOpen",
    "exceeded the quota": "QuotaExceeded",
    "limit of the associated endpoint": "RateLimitExceeded",
    "Request failed because it is missing": "MissingParameter",
    "the task is determined as video editing": "InvalidParameter.TaskTypeConstraint",
    "parameters specified in the request are not valid": "InvalidParameter",
    "parameter resolution specified in the request is not valid": "InvalidResolutionParameter",
    "not permitted to access": "AccessDenied",
    "service is unavailable": "ServiceNotOpen",
    "does not support last frame image": "LastFrameNotSupported",
    "does not support reference image": "RefImageNotSupported",
    "prompt cannot be empty": "PromptEmpty",
    "text content must contain a prompt description": "PromptEmpty",
    "because it is currently running": "TaskRunningCannotCancel",
}
