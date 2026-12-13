"""Creative-asset verification. Never infers image/video content from a filename.

Each check separates: file existence, ability to open it, container metadata, and (when a tool is available)
OCR text. Without an OCR/vision tool the content is reported as ``content_unverified``.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

try:  # Pillow is optional; absence is reported as a tool limitation, not as a pass
    from PIL import Image
except Exception:  # noqa: BLE001
    Image = None

VIDEO_EXT = (".mp4", ".mov", ".m4v", ".webm")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def split_paths(media_path: str | None) -> list[str]:
    """Catalog cells may hold several newline-separated paths (carousels)."""
    return [p.strip() for p in (media_path or "").splitlines() if p.strip()]


def inspect_asset(root: Path, rel: str) -> dict:
    f = Path(root) / rel
    out = {"path": rel, "exists": f.exists(), "kind": None, "status": None, "metadata": {}, "ocr": "ocr_unavailable",
           "content": "content_unverified"}
    if not out["exists"]:
        out["status"] = "missing_file"
        return out
    low = rel.lower()
    if low.endswith(IMAGE_EXT):
        out["kind"] = "image"
        if Image is None:
            out["status"] = "extraction_failed"
            out["error"] = "Pillow not installed"
            return out
        try:
            with Image.open(f) as im:
                im.verify()
            with Image.open(f) as im:
                out["metadata"] = {"width": im.width, "height": im.height, "format": im.format, "bytes": f.stat().st_size}
            out["status"] = "verified_metadata"
        except Exception as e:  # noqa: BLE001
            out["status"], out["error"] = "extraction_failed", str(e)[:120]
    elif low.endswith(VIDEO_EXT):
        out["kind"] = "video"
        if not shutil.which("ffprobe"):
            out["status"], out["error"] = "extraction_failed", "ffprobe not installed"
            return out
        r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(f)],
                           capture_output=True, text=True, timeout=30)
        try:
            info = json.loads(r.stdout or "{}")
            vs = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
            if not vs or "duration" not in info.get("format", {}):
                raise ValueError(r.stderr.strip()[:100] or "no video stream")
            out["metadata"] = {"duration_s": float(info["format"]["duration"]), "width": vs[0].get("width"),
                               "height": vs[0].get("height"), "codec": vs[0].get("codec_name"), "bytes": f.stat().st_size}
            out["status"] = "verified_metadata"
        except Exception as e:  # noqa: BLE001
            out["status"], out["error"] = "extraction_failed", str(e)[:120]
    else:
        out["kind"], out["status"] = "unknown", "extraction_failed"
        out["error"] = "unsupported extension"
    return out


def inspect_ad(root: Path, ad: dict | None) -> dict:
    """Per-ad asset status: not_applicable (text-only) | verified_metadata | missing_file | extraction_failed."""
    paths = split_paths((ad or {}).get("media_path"))
    if not paths:
        return {"status": "not_applicable", "assets": []}
    assets = [inspect_asset(root, p) for p in paths]
    bad = [a for a in assets if a["status"] != "verified_metadata"]
    status = "verified_metadata" if not bad else bad[0]["status"]
    return {"status": status, "assets": assets}


def segment_fits(asset: dict, end_ms: int) -> bool | None:
    """True/False if the cited segment lies inside the real video; None if duration unknown."""
    d = asset.get("metadata", {}).get("duration_s")
    return None if d is None else end_ms / 1000 <= d + 0.05
