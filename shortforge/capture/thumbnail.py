"""Real thumbnail image renderer (v2.7.0).

FFmpeg composes a 1080x1920 JPG from repository metadata + the
generated hook — the same offline machinery as the card renderer,
but punchier: huge repo name, short tagline, stars badge, footer.

Best-effort by contract: callers catch ``ThumbnailError`` and fall
back to the legacy prompt-only thumbnail flow. Theme palette comes
from ``shortforge.theme`` so the image matches the video.
"""

from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path
from typing import Callable

from ..hardware import find_tool
from ..models import RepoAnalysis, RepoCandidate
from .card_renderer import _esc_path, wrap_text

log = logging.getLogger("shortforge.recorder")

THUMB_WIDTH = 1080
THUMB_HEIGHT = 1920


class ThumbnailError(RuntimeError):
    """Thumbnail rendering failed; message contains the exact cause."""


def _tagline(hook: str, analysis: RepoAnalysis | None,
             max_words: int = 6) -> str:
    """Short claim line: first words of the hook, else key terms."""
    words = (hook or "").split()
    if len(words) > max_words:
        words = words[:max_words]
    text = " ".join(words).strip(".,!?;:")
    if text:
        return text
    if analysis and analysis.key_terms:
        return " · ".join(analysis.key_terms[:3])
    return ""


def render_thumbnail(cand: RepoCandidate,
                     analysis: RepoAnalysis | None,
                     out_path: Path, *,
                     hook: str = "",
                     colors: dict[str, str] | None = None,
                     font_file: str = "",
                     progress: Callable[[str], None] | None = None
                     ) -> Path:
    """Render ``thumbnail.jpg`` (1080x1920, themed) to *out_path*."""
    from ..theme import palette as theme_palette

    _pal = colors or theme_palette("dark")
    bg = _pal["bg"]
    accent = _pal["accent"]
    primary = _pal["primary"]
    white = _pal["white"]
    muted = _pal["muted"]

    ffmpeg = find_tool("ffmpeg")
    if not ffmpeg:
        raise ThumbnailError("ffmpeg not found — cannot render thumbnail")
    if not font_file or not Path(font_file).exists():
        raise ThumbnailError(
            "No font found — set FONT_FILE or install fonts "
            "(pkg install fontconfig / apt install fonts-dejavu-core)."
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)

    # ---- text blocks ------------------------------------------------
    stars = f"★ {cand.stars} stars"
    if cand.language:
        stars += f"  ·  {cand.language}"
    blocks: list[tuple[str, int, int, int, str]] = []
    y = 560
    blocks.append((stars, 40, 80, y, primary))
    y += 90
    for line in wrap_text(cand.full_name, width=20, max_lines=3):
        blocks.append((line, 88, 80, y, white))
        y += 110
    y += 30
    tag = _tagline(hook, analysis)
    if tag:
        for line in wrap_text(tag, width=34, max_lines=2):
            blocks.append((line, 46, 80, y, accent))
            y += 64
    blocks.append(("Youtube  ·  GithubHacker", 36, 0, 1750, muted))

    work = out_path.parent / f"thumb-{int(time.time())}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        filters = [
            f"drawbox=x=0:y=0:w=iw:h=12:color={accent}@1:t=fill",
        ]
        for i, (text, size, x, y_pos, color) in enumerate(blocks):
            tf = work / f"t{i:02d}.txt"
            tf.write_text(text, encoding="utf-8")
            x_expr = "(w-text_w)/2" if x == 0 else str(x)
            filters.append(
                f"drawtext=fontfile='{_esc_path(font_file)}'"
                f":textfile='{_esc_path(str(tf))}'"
                f":fontsize={size}:fontcolor={color}"
                f":x={x_expr}:y={y_pos}"
            )
        filters.append("format=yuvj420p")
        vf = ",".join(filters)

        if progress:
            progress("Rendering thumbnail image")
        cmd = [
            ffmpeg, "-y",
            "-f", "lavfi",
            "-i", f"color=c={bg}:s={THUMB_WIDTH}x{THUMB_HEIGHT}:r=1:d=1",
            "-vf", vf,
            "-frames:v", "1",
            "-c:v", "mjpeg", "-q:v", "3",
            str(out_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=120)
        if proc.returncode != 0:
            tail = proc.stderr.decode("utf-8", "replace")[-500:]
            raise ThumbnailError(f"Thumbnail render failed: {tail}")
        if not out_path.exists() or out_path.stat().st_size < 1024:
            raise ThumbnailError(
                f"Thumbnail output missing/truncated: {out_path}")
        if progress:
            progress(f"Thumbnail saved: {out_path.name}")
        return out_path
    finally:
        # best-effort cleanup of the per-render text files
        for f in work.glob("t*.txt"):
            try:
                f.unlink()
            except OSError:
                pass
        try:
            work.rmdir()
        except OSError:
            pass
