#!/usr/bin/env python3
"""
Copy the result images and sample media of a live end-to-end run into the docs, and write
src/data/evidence.json (which case ran each template, how long it took).

  ~/ComfyUI-Installs/ComfyUI/ComfyUI/.venv/bin/python scripts/import_evidence.py /path/to/e2e-report/2026-10-03

The report folder is not part of the repository (it is git-ignored); only the converted images
and short clips are committed. Match case IDs from evidence.json, preserving entries absent
from this report. Name the folder YYYY-MM-DD to record a test date. Needs Pillow and ffmpeg.
"""

import json
import math
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

from redact_results import render_panel, site_path, staged

SITE = Path(__file__).resolve().parents[1]
FFMPEG = "/opt/homebrew/bin/ffmpeg"


def load_json(path):
    with open(path, encoding="utf-8") as file:
        return json.load(file)


def transcode(source, target, *options):
    subprocess.run(
        [FFMPEG, "-nostdin", "-y", "-loglevel", "error", "-protocol_whitelist", "file", "-i", source, *options, target],
        check=True,
    )


def report_case(report, case):
    if not isinstance(case, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", case):
        raise ValueError("Invalid evidence case name")
    folder = report / case
    if folder.is_symlink() or (folder / "result.json").is_symlink():
        raise ValueError("Expected a local report case")
    if not folder.exists():
        return None
    result = load_json(folder / "result.json")
    if not isinstance(result, dict):
        raise ValueError(f"Invalid result for {case}")
    status = result.get("status")
    if not isinstance(status, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", status):
        raise ValueError(f"Invalid result status for {case}")
    seconds = result.get("seconds")
    if seconds is None:
        seconds = 0
    if type(seconds) not in (int, float) or not 0 <= seconds < math.inf:
        raise ValueError(f"Invalid result duration for {case}")
    return {"status": status, "seconds": round(seconds)}


def main(report):
    with staged(SITE) as (pending, _):
        evidence = load_json(site_path(SITE, "src/data/evidence.json"))
        updated = import_report(Path(report), evidence, pending)
        catalog = pending / "src/data/evidence.json"
        catalog.parent.mkdir()
        catalog.write_text(json.dumps(evidence, indent=1), encoding="utf-8")
    print(updated, "cases updated across", len(evidence), "templates")


def import_report(report, evidence, pending):
    if not report.is_dir() or report.is_symlink():
        raise ValueError("Expected a local report folder")
    assets = pending / "src/assets/templates"
    media_dir = pending / "public/media"
    try:
        tested = date.fromisoformat(report.name).isoformat()
    except ValueError:
        tested = None
    updated = 0
    # The catalog already maps slugs to case IDs. Reports cover different template
    # subsets, so never reconstruct unrelated results from a title or a guessed date.
    for slug, entry in evidence.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", slug):
            raise ValueError("Invalid evidence slug")
        for extra in entry["extra_runs"]:
            run = report_case(report, extra["case"])
            if run:
                extra.update(run)
                updated += 1
        if "case" not in entry and entry.get("status") == "not_run":
            continue
        case = entry.get("case")
        result = report_case(report, case)
        if result is None:
            continue
        folder = report / case
        updated += 1
        entry.update(result, tested=tested, media=[])
        if result["status"] == "success":
            panel, outputs = folder / "panel.png", folder / "outputs"
            if not panel.is_file() or panel.is_symlink() or outputs.is_symlink():
                raise ValueError("Expected local result media")
            files = sorted(outputs.iterdir()) if outputs.exists() else []
            if any(path.is_symlink() for path in files):
                raise ValueError("Unexpected symbolic link in result media")
            files = [path for path in files if path.is_file()]
            media_dir.mkdir(parents=True, exist_ok=True)
            clip = None
            videos = [f for f in files if f.suffix == ".mp4"]
            audios = [f for f in files if f.suffix in (".mp3", ".wav", ".flac")]
            if videos:
                clip = media_dir / f"{slug}.mp4"
                transcode(
                    videos[-1],
                    clip,
                    "-vf",
                    "scale=-2:540",
                    "-c:v",
                    "libx264",
                    "-crf",
                    "30",
                    "-preset",
                    "slow",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "64k",
                    "-movflags",
                    "+faststart",
                )
                entry["media"].append({"type": "video", "path": f"media/{slug}.mp4"})
            render_panel(panel, assets / f"{slug}-result.webp", slug, clip, max_width=1800)
            for i, name in enumerate(audios[:2]):
                dst = media_dir / f"{slug}-{i}.mp3"
                transcode(name, dst, "-ac", "1", "-b:a", "48k")
                entry["media"].append({"type": "audio", "path": f"media/{slug}-{i}.mp3"})
    if not updated:
        raise ValueError("No matching cases. Check the report path and the case IDs in evidence.json.")
    return updated


if __name__ == "__main__":
    main(sys.argv[1])
