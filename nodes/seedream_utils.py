"""
Seedream helpers for nodes_seedream.py: ComfyUI core's size presets, reference
image encoding, URL-result requests and layer output.
"""

import asyncio
import base64
import io
import math
import os
import threading
from contextlib import ExitStack

import comfy.model_management
import folder_paths
import numpy
import PIL.Image
import torch

from .nodes_shared import (
    _first_rgb_image,
    _image_to_base64,
    ordered_slot_values,
    slot_number as slot_number,
    get_text,
    format_api_error,
    BytePlusException,
    call_billed_interruptible,
    gather_cancelling,
    safe_cat_tensors,
)
from .utils_download import (
    download_url_to_image_tensor_async,
    download_url_to_rgba_tensor_async,
)
from .constants import REF_IMAGE_MAX_SIZE_MB
from .models_config import (
    SEEDREAM_PRO,
    SEEDREAM_FLASH,
    SEEDREAM_LITE,
    SEEDREAM_4_5,
    SEEDREAM_4_0,
    SEEDREAM_5_5,
    SEEDREAM_MODEL_CAPS,
)


# --- BytePlus Seedream (nodes_seedream.py): ComfyUI core's size presets ---
def _size_presets(level, square, size_3_4, size_16_9, size_2_3, size_21_9):
    """Expand the shared menu order without recalculating any provider dimensions."""
    sizes = [
        ("1:1", (square, square)),
        ("3:4", size_3_4),
        ("4:3", size_3_4[::-1]),
        ("16:9", size_16_9),
        ("9:16", size_16_9[::-1]),
        ("2:3", size_2_3),
        ("3:2", size_2_3[::-1]),
        ("21:9", size_21_9),
    ]
    return [(f"({level}) {w}x{h} ({ratio})", w, h) for ratio, (w, h) in sizes]


_PRESETS_SEEDREAM_1K = _size_presets("1K", 1024, (864, 1152), (1312, 736), (832, 1248), (1568, 672))
_PRESETS_SEEDREAM_2K = _size_presets("2K", 2048, (1728, 2304), (2848, 1600), (1664, 2496), (3136, 1344))
_PRESETS_SEEDREAM_3K = _size_presets("3K", 3072, (2592, 3456), (4096, 2304), (2496, 3744), (4704, 2016))
_PRESETS_SEEDREAM_4K = _size_presets("4K", 4096, (3520, 4704), (5504, 3040), (3328, 4992), (6240, 2656))
# Unlike core, the BytePlus console also offers the Flash 1.5K tier on Pro.
_PRESETS_SEEDREAM_1_5K = _size_presets("1.5K", 1536, (1344, 1792), (2048, 1152), (1248, 1872), (2352, 1008))
_PRESETS_SEEDREAM_5_FLASH = [
    *_size_presets("1K", 1024, (864, 1152), (1424, 800), (832, 1248), (1568, 672)),
    *_PRESETS_SEEDREAM_1_5K,
    *_size_presets("2K", 2048, (1776, 2368), (2816, 1584), (1664, 2496), (3136, 1344)),
]
_PRESETS_SEEDREAM_5_5 = [
    *_size_presets("1K", 1024, (880, 1184), (1360, 768), (832, 1248), (1568, 672)),
    *_size_presets("1.5K", 1536, (1328, 1776), (2048, 1152), (1248, 1888), (2352, 1008)),
    *_size_presets("2K", 2048, (1776, 2368), (2736, 1536), (1680, 2512), (3136, 1344)),
    # 5.5 UHD uses explicit dimensions, not the older models' ~16MP 4K tier.
    *_size_presets("4K", 2880, (2448, 3264), (3840, 2160), (2336, 3504), (4368, 1872)),
]
SEEDREAM_CUSTOM_SIZE = "Custom"
SEEDREAM_PRESETS = {
    SEEDREAM_PRO: _PRESETS_SEEDREAM_1K + _PRESETS_SEEDREAM_1_5K + _PRESETS_SEEDREAM_2K,
    SEEDREAM_FLASH: _PRESETS_SEEDREAM_5_FLASH,
    SEEDREAM_LITE: _PRESETS_SEEDREAM_2K + _PRESETS_SEEDREAM_3K + _PRESETS_SEEDREAM_4K,
    SEEDREAM_4_5: _PRESETS_SEEDREAM_2K + _PRESETS_SEEDREAM_4K,
    SEEDREAM_4_0: _PRESETS_SEEDREAM_1K + _PRESETS_SEEDREAM_2K + _PRESETS_SEEDREAM_4K,
    SEEDREAM_5_5: _PRESETS_SEEDREAM_5_5,
}


def seedream_adaptive_label(level):
    """Extra size preset that sends a ModelArk resolution level (e.g. "2K")."""
    return f"{level} (adaptive)"


def seedream_size_options(model):
    """
    size_preset options of a Seedream model: core's presets, then this pack's
    resolution levels ("2K (adaptive)", ...), then Custom (last, as in core).
    """
    return (
        [label for label, _, _ in SEEDREAM_PRESETS[model]]
        + [seedream_adaptive_label(level) for level in SEEDREAM_MODEL_CAPS[model]["adaptive_sizes"]]
        + [SEEDREAM_CUSTOM_SIZE]
    )


def _mask_to_alpha(mask, height, width):
    """ComfyUI MASK (1 = transparent) -> alpha array (1 = opaque) of the image size."""
    mask = mask if mask.ndim == 3 else mask.unsqueeze(0)
    mask = mask[:1].float()
    if mask.shape[-2:] != (height, width):
        mask = torch.nn.functional.interpolate(
            mask.unsqueeze(1), size=(height, width), mode="bilinear", align_corners=False
        ).squeeze(1)
    return 1.0 - mask[0].clamp(0.0, 1.0).cpu().numpy()


def _image_to_png_data_uri(image, mask=None, with_alpha=False):
    """
    Encode one image as a PNG data URI. With a ComfyUI mask, or with_alpha,
    the PNG gets an alpha channel (fully opaque when there is no mask).
    """
    pil_image = _first_rgb_image(image)
    if mask is not None:
        alpha = _mask_to_alpha(mask, pil_image.height, pil_image.width)
        pil_image.putalpha(PIL.Image.fromarray((alpha * 255.0).astype(numpy.uint8), "L"))
    elif with_alpha:
        pil_image.putalpha(255)
    buffer = io.BytesIO()
    pil_image.save(buffer, format="PNG")
    data_uri = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("utf-8")
    size_mb = len(data_uri) / (1024.0 * 1024.0)
    if size_mb > REF_IMAGE_MAX_SIZE_MB:
        raise BytePlusException(
            get_text("popup_ref_image_size_exceeded").format(max_mb=REF_IMAGE_MAX_SIZE_MB, size_mb=f"{size_mb:.3f}")
        )
    return data_uri


def _split_rgba(tensor):
    """(B, H, W, 3|4) -> RGB image and ComfyUI mask (1 = transparent)."""
    if tensor.shape[-1] == 4:
        return tensor[..., :3].contiguous(), 1.0 - tensor[..., 3].contiguous()
    return tensor, torch.zeros(tensor.shape[:3], dtype=tensor.dtype)


async def request_url_images(session, ark_client, request_kwargs, idx, model_id, transparent=False, *, stop=None):
    """
    One Seedream request with response_format="url": download
    every returned image. transparent keeps the alpha channel (RGBA tensor).
    Returns (tensor, metadata) for BytePlusGenerationExecutor.run_parallel_requests.
    """
    download = download_url_to_rgba_tensor_async if transparent else download_url_to_image_tensor_async
    try:
        comfy.model_management.throw_exception_if_processing_interrupted()
        response = await call_billed_interruptible(ark_client.images.generate, _stop=stop, **request_kwargs)
        comfy.model_management.throw_exception_if_processing_interrupted()

        items = [item for item in (getattr(response, "data", None) or []) if getattr(item, "url", None)]
        urls = [item.url for item in items]
        if not urls:
            raise BytePlusException(get_text("err_download_img"))

        downloaded = await gather_cancelling(download(session, url) for url in urls)
        downloaded = [tensor for tensor in downloaded if tensor is not None]
        if not downloaded:
            raise BytePlusException(get_text("err_download_img"))

        metadata = {
            "batch_index": idx,
            "model": getattr(response, "model", model_id),
            "created": getattr(response, "created", None),
            "urls": urls,
        }
        details = [
            {
                "url": item.url,
                "background": getattr(item, "background", None),
                "size": getattr(item, "size", None),
                "output_format": getattr(item, "output_format", None),
            }
            for item in items
        ]
        if any(item["background"] is not None for item in details):
            metadata["images"] = details
        return safe_cat_tensors(downloaded), metadata
    except (comfy.model_management.InterruptProcessingException, asyncio.CancelledError):
        if stop is not None:
            stop.set()
        raise
    except Exception as exc:
        if isinstance(exc, BytePlusException):
            raise
        raise BytePlusException(format_api_error(exc)) from exc


def _collect_image_tensors(images=None):
    """Connected reference images as a list of (1, H, W, 3) tensors, in input order."""
    tensors = ordered_slot_values(images) if isinstance(images, dict) or images is None else [images]
    refs = []
    for index, tensor in enumerate(tensors, start=1):
        if not isinstance(tensor, torch.Tensor) or tensor.ndim != 4 or not tensor.numel():
            raise BytePlusException(get_text("seedream_err_reference_invalid", index=index))
        refs.extend(tensor[i : i + 1] for i in range(tensor.shape[0]))
    return refs


def _encode_references(ref_tensors):
    """Encode in the same slot and batch order used when validating the references."""
    urls = [f"data:image/jpeg;base64,{_image_to_base64(image)}" for image in ref_tensors]
    return urls[0] if len(urls) == 1 else urls or None


def _b64_to_rgba_image(b64_data):
    return PIL.Image.open(io.BytesIO(base64.b64decode(b64_data))).convert("RGBA")


def _bbox_dict(item):
    bounding_box = getattr(item, "bounding_box", None)
    if bounding_box is None:
        return None
    box = (
        bounding_box.copy()
        if isinstance(bounding_box, dict)
        else {
            "absolute": getattr(bounding_box, "absolute", None),
            "normalized": getattr(bounding_box, "normalized", None),
        }
    )
    # Nonfinite coordinates cannot locate a layer or appear in valid JSON.
    for key in ("absolute", "normalized"):
        values = box.get(key)
        if isinstance(values, (list, tuple)) and any(isinstance(v, float) and not math.isfinite(v) for v in values):
            box[key] = None
    return box


_LAYER_NAME_LOCK = threading.Lock()


def _save_layer_pngs(filename_prefix, base, layers, output_format):
    """
    Save the base image and the original layer PNGs; return their relative
    paths, the base first and then the layers in response order. Files are
    named by position: z_index can be missing or repeated.
    """
    output_dir = folder_paths.get_output_directory()
    base_ext = "png" if output_format == "png" else "jpg"
    # ComfyUI suggests a counter without reserving it. Claim the base before
    # another export (possibly with a different base format) looks it up.
    with ExitStack() as stack:
        with _LAYER_NAME_LOCK:
            full_folder, filename, counter, subfolder, _ = folder_paths.get_save_image_path(
                filename_prefix, output_dir, base.width, base.height
            )
            os.makedirs(full_folder, exist_ok=True)
            # A prior export may have used JPEG or left only some layer files.
            existing = set()
            prefix = f"{filename}_"
            for name in os.listdir(full_folder):
                if name.startswith(prefix):
                    index, _, suffix = name[len(prefix) :].partition("_")
                    if suffix.startswith(("base.", "layer")):
                        existing.add(prefix + index)
            while True:
                stem = f"{filename}_{counter:05}"
                if stem in existing:
                    counter += 1
                    continue
                base_name = f"{stem}_base.{base_ext}"
                try:
                    base_file = stack.enter_context(open(os.path.join(full_folder, base_name), "xb"))
                    break
                except FileExistsError:
                    counter += 1
        if base_ext == "png":
            base.save(base_file, format="PNG")
        else:
            base.convert("RGB").save(base_file, format="JPEG")
    saved = [os.path.join(subfolder, base_name)]
    for position, layer in enumerate(layers, start=1):
        layer_name = f"{stem}_layer{position:02d}.png"
        with open(os.path.join(full_folder, layer_name), "xb") as handle:
            layer.save(handle, format="PNG")
        saved.append(os.path.join(subfolder, layer_name))
    return saved
