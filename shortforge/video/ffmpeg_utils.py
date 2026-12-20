"""FFmpeg / FFprobe helpers: encoder detection, probing, execution."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

from ..hardware import detect_hardware, find_tool

log = logging.getLogger("shortforge.ffmpeg")


class FfmpegError(RuntimeError):
    pass


def ffmpeg_bin() -> str:
    hw = detect_hardware()
    path = hw.ffmpeg_path or find_tool("ffmpeg")
    if not path:
        raise FfmpegError(
            "ffmpeg not found. Install it with: sudo apt install ffmpeg"
        )
    return path


def ffprobe_bin() -> str:
    hw = detect_hardware()
    path = hw.ffprobe_path or find_tool("ffprobe")
    if not path:
        raise FfmpegError(
            "ffprobe not found. Install it with: sudo apt install ffmpeg"
        )
    return path


def run_ffmpeg(args: list[str], *, timeout: int = 600,
               check: bool = True) -> subprocess.CompletedProcess:
    cmd = [ffmpeg_bin(), "-hide_banner", "-y", *args]
    log.debug("ffmpeg %s", " ".join(args[:12]) + (" ..." if len(args) > 12 else ""))
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise FfmpegError(f"ffmpeg timed out after {timeout}s") from exc
    if check and proc.returncode != 0:
        tail = (proc.stderr or "")[-800:]
        raise FfmpegError(f"ffmpeg failed (rc={proc.returncode}): {tail}")
    return proc


def probe(path: Path | str) -> dict[str, Any]:
    """Return {format: {...}, streams: [...]} via ffprobe."""
    cmd = [
        ffprobe_bin(), "-v", "error",
        "-show_format", "-show_streams",
        "-of", "json", str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise FfmpegError("ffprobe timed out") from exc
    if proc.returncode != 0:
        raise FfmpegError(
            f"ffprobe failed for {path}: {(proc.stderr or '')[-400:]}"
        )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise FfmpegError(f"ffprobe returned invalid JSON for {path}") from exc


def media_duration(path: Path | str) -> float:
    data = probe(path)
    fmt = data.get("format", {})
    try:
        return float(fmt.get("duration", 0.0))
    except (TypeError, ValueError):
        return 0.0


def video_size(path: Path | str) -> tuple[int, int]:
    data = probe(path)
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            return int(stream.get("width", 0)), int(stream.get("height", 0))
    return 0, 0


def has_audio(path: Path | str) -> bool:
    data = probe(path)
    return any(s.get("codec_type") == "audio"
               for s in data.get("streams", []))


def encoder_for(cfg_force_software: bool = False) -> tuple[str, list[str]]:
    """Return (codec_name, extra_args) honouring NVIDIA when available."""
    hw = detect_hardware()
    if hw.nvenc_available and not cfg_force_software:
        # GTX 1650: NVENC h264, low-latency quality preset
        return "h264_nvenc", [
            "-preset", "p4", "-tune", "hq", "-rc", "vbr",
            "-cq", "23", "-b:v", "0", "-spatial-aq", "1",
        ]
    return "libx264", [
        "-preset", "medium", "-crf", "20",
        "-profile:v", "high", "-level", "4.1",
    ]


def convert_recording(src: Path, dst: Path, *, fps: int = 30,
                      width: int = 1080, height: int = 1920,
                      timeout: int = 600) -> Path:
    """Normalise the Playwright webm into a stable mp4 intermediate."""
    codec, extra = encoder_for()
    # scale + crop to exact 9:16, force fps, keep audio (none in webm)
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},fps={fps},format=yuv420p"
    )
    head = ["-i", str(src), "-vf", vf]
    tail = ["-an", "-movflags", "+faststart", str(dst)]
    try:
        run_ffmpeg([*head, "-c:v", codec, *extra, *tail], timeout=timeout)
    except FfmpegError as exc:
        # Same resilience as VideoEditor.render: a broken/absent NVENC
        # device must never block the pipeline — fall back to libx264.
        if codec == "libx264":
            raise
        log.warning("Hardware encode failed (%s); "
                    "retrying convert with libx264", exc)
        codec, extra = "libx264", ["-preset", "fast", "-crf", "21"]
        run_ffmpeg([*head, "-c:v", codec, *extra, *tail], timeout=timeout)
    return dst
