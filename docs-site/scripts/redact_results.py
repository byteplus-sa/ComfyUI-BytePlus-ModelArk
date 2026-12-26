#!/usr/bin/env python3
"""
Mask account-specific IDs (asset IDs, group IDs, task IDs) in the result images of the live run
and collapse empty video areas. The importer runs the same processing on fresh panels.

  ~/ComfyUI-Installs/ComfyUI/ComfyUI/.venv/bin/python scripts/redact_results.py

Each rule: image slug, box (x0, y0, x1, y1) of the line to replace, text to draw instead.
"""

import hashlib
import io
import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

SITE = Path(__file__).resolve().parents[1]

RULES = {
    "video-and-audio-assets": [
        *[((24, y, 380, y + 24), "asset://asset-<id>") for y in (100, 124, 148, 172)],
        ((34, 572, 500, 596), '"asset_id": "asset-<id>",'),
        ((34, 596, 500, 620), '"asset_uri": "asset://asset-<id>",'),
        ((34, 644, 500, 668), '"group_id": "group-<id>",'),
        ((34, 834, 500, 858), '"asset_id": "asset-<id>",'),
        ((34, 858, 500, 882), '"asset_uri": "asset://asset-<id>",'),
        ((34, 906, 500, 930), '"group_id": "group-<id>",'),
    ],
    "virtual-portrait-new-asset": [
        ((34, 429, 500, 453), '"asset_id": "asset-<id>",'),
        ((34, 453, 500, 477), '"asset_uri": "asset://asset-<id>",'),
        ((34, 501, 500, 525), '"group_id": "group-<id>",'),
    ],
    "consistent-character-shots": [((24, 405, 380, 429), "asset://asset-<id>")],
    "video-smoothness-enhance": [((252, 710, 724, 736), '"amk-tool-enhance-video-smoothness-<id>"')],
}


COLLAPSE = {"vcube-video-enhance", "video-smoothness-enhance", "virtual-portrait-new-asset", "seedance-video-extension"}


def collapse_empty(im, min_run=90, keep=14):
    """Cut runs of empty (single colour) rows, such as video frames that did not render."""
    from PIL import Image

    px = im.load()
    w, h = im.size
    bg = px[w - 3, h // 2]
    empty = [all(px[x, y] == bg for x in range(0, w, 7)) for y in range(h)]
    rows, y = [], 0
    while y < h:
        if empty[y]:
            end = y
            while end < h and empty[end]:
                end += 1
            if end - y >= min_run:
                rows.extend(range(y, y + keep))
            else:
                rows.extend(range(y, end))
            y = end
        else:
            rows.append(y)
            y += 1
    out = Image.new("RGB", (w, len(rows)))
    for i, src in enumerate(rows):
        out.paste(im.crop((0, src, w, src + 1)), (0, i))
    return out


def add_frames(im, clip, count=3, width=440):
    """Append frames of the sample clip (public/media/<slug>.mp4) where the run's panel had none to show."""
    from PIL import Image

    duration = float(
        subprocess.run(
            [
                "/opt/homebrew/bin/ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-show_entries",
                "format=duration",
                "-of",
                "csv=p=0",
                clip,
            ],
            capture_output=True,
            check=True,
            text=True,
        ).stdout.strip()
        or 0
    )
    frames = []
    for i in range(count):
        t = duration * (0.08 + 0.84 * i / (count - 1))
        raw = subprocess.run(
            [
                "/opt/homebrew/bin/ffmpeg",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-ss",
                f"{t:.2f}",
                "-i",
                clip,
                "-frames:v",
                "1",
                "-vf",
                f"scale={width}:-2",
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
                "-",
            ],
            capture_output=True,
            check=True,
        ).stdout
        if raw:
            frames.append(Image.open(io.BytesIO(raw)).convert("RGB"))
    if not frames:
        return im
    bg = im.getpixel((im.width - 3, im.height - 3))
    height = max(f.height for f in frames)
    out = Image.new("RGB", (im.width, im.height + height + 24), bg)
    out.paste(im, (0, 0))
    x = 24
    for f in frames:
        out.paste(f, (x, im.height + 8))
        x += f.width + 12
    return out


PANELS = set(RULES) | COLLAPSE


def render_panel(src, dst, slug, clip=None, max_width=None):
    """Render from the original pixels before the sole WebP encode."""
    from PIL import Image, ImageDraw, ImageFont

    with Image.open(src) as source:
        im = source.convert("RGB")
    if max_width and im.width > max_width:
        im = im.resize((max_width, max(1, round(im.height * max_width / im.width))), Image.LANCZOS)
    if slug in RULES:
        font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 19)
        draw = ImageDraw.Draw(im)
        for (x0, y0, x1, y1), text in RULES[slug]:
            if x1 + 4 >= im.width or y1 > im.height:
                raise ValueError(f"Check {slug} redaction coordinates against the new layout")
            draw.rectangle((x0, y0, x1, y1), fill=im.getpixel((x1 + 4, y0 + 2)))
            draw.text((x0, y0 + 1), text, font=font, fill=(255, 255, 255))
    if slug in COLLAPSE:
        im = collapse_empty(im)
        if clip is not None:
            im = add_frames(im, clip)
    im.save(dst, "WEBP", quality=86, method=6)
    print(slug, im.size)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def site_path(site, relative):
    """Fail closed on symlinked files and directories in the publication paths."""
    path = site / relative
    if path.resolve() != site.resolve() / relative:
        raise ValueError("Expected a local documentation path")
    return path


@contextmanager
def staged(site):
    """Finish every conversion before replacing published media or its metadata."""
    manifest = Path("scripts/redacted.json")
    saved = site_path(site, manifest)
    processed = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else {}
    with TemporaryDirectory(dir=site) as folder:
        pending = Path(folder)
        panels = pending / "src/assets/templates"
        panels.mkdir(parents=True)
        yield pending, processed
        # Record the exact rendered bytes. Replacing a panel requires fresh redaction.
        updated = {}
        for slug in PANELS:
            path = panels / f"{slug}-result.webp"
            if path.exists():
                updated[slug] = digest(path)
        if updated:
            (pending / manifest).parent.mkdir()
            (pending / manifest).write_text(
                json.dumps(processed | updated, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        files = {p: site_path(site, p.relative_to(pending)) for p in pending.rglob("*") if p.is_file()}
        # Move metadata last. Restore prior results if a later rename fails.
        installed = {}
        try:
            for path in sorted(files, key=lambda p: p.suffix == ".json"):
                dst = files[path]
                dst.parent.mkdir(parents=True, exist_ok=True)
                backup = None
                if dst.exists():
                    if not dst.is_file():
                        raise ValueError("Expected a regular documentation file")
                    backup = dst.replace(pending / f"previous-{len(installed)}")
                installed[dst] = backup
                path.replace(dst)
        except BaseException:
            for dst, backup in reversed(installed.items()):
                if backup is None:
                    dst.unlink(missing_ok=True)
                else:
                    backup.replace(dst)
            raise


def main():
    with staged(SITE) as (pending, processed):
        for slug in sorted(PANELS):
            relative = Path(f"src/assets/templates/{slug}-result.webp")
            path = site_path(SITE, relative)
            if not path.exists() or processed.get(slug) == digest(path):
                continue
            clip = site_path(SITE, f"public/media/{slug}.mp4")
            render_panel(path, pending / relative, slug, clip if clip.exists() else None)


if __name__ == "__main__":
    main()
