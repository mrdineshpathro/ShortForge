"""Offline fallback card renderer (CAPTURE_BACKEND=card).

Generates a real 1080x1920 / 30 fps video from repository metadata
with FFmpeg (drawbox + drawtext + slow zoom + fades) — for platforms
where no browser can run (Termux without a LAN PC). Strictly opt-in:
`auto` never substitutes a card for a live-page recording.

Output honours the recorder contract: a webm the pipeline normalises
exactly like a Playwright capture.
"""

from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path
from typing import Callable

from ..hardware import find_tool
from ..models import RepoAnalysis, RepoCandidate

log = logging.getLogger("shortforge.recorder")

CARD_WIDTH = 1080
CARD_HEIGHT = 1920
CARD_FPS = 30

# GitHub dark palette
BG = "0x0d1117"
ACCENT = "0x3fb950"
TEXT_PRIMARY = "0xe6edf3"
TEXT_WHITE = "0xffffff"
TEXT_MUTED = "0x8b949e"


class CardError(RuntimeError):
    """Card rendering failed; message contains the exact cause."""


def wrap_text(text: str, width: int = 26, max_lines: int = 4) -> list[str]:
    """Greedy word wrap — one drawtext line per returned entry."""
    words = (text or "").split()
    if not words:
        return []
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if len(candidate) <= width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
            if len(lines) >= max_lines:
                break
    if current and len(lines) < max_lines:
        lines.append(current)
    if len(lines) == max_lines and words:
        # mark truncation on the last visible line
        joined = " ".join(lines)
        if len(joined) < len(" ".join(words)):
            lines[-1] = lines[-1].rstrip(".") + "…"
    return lines


def _esc_path(path: str) -> str:
    """Quote a filesystem path for use inside an ffmpeg filter."""
    return path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def build_card(cand: RepoCandidate,
               analysis: RepoAnalysis | None,
               out_path: Path, *,
               duration: float = 40.0,
               font_file: str = "",
               colors: dict[str, str] | None = None,
               progress: Callable[[str], None] | None = None) -> Path:
    """Render the metadata card to `out_path` (webm, VP8).

    *colors* is a ``shortforge.theme`` palette; ``None`` = classic
    GitHub dark (byte-identical to pre-theme output).
    """
    from ..theme import palette as theme_palette

    # Local shadowing keeps the layout code readable; defaults are the
    # original GitHub-dark constants above.
    _pal = colors or theme_palette("dark")
    BG = _pal["bg"]
    ACCENT = _pal["accent"]
    TEXT_PRIMARY = _pal["primary"]
    TEXT_WHITE = _pal["white"]
    TEXT_MUTED = _pal["muted"]

    ffmpeg = find_tool("ffmpeg")
    if not ffmpeg:
        raise CardError("ffmpeg not found — cannot render the card")
    if not font_file or not Path(font_file).exists():
        raise CardError(
            "No caption font found — set FONT_FILE or install fonts "
            "(pkg install fontconfig / apt install fonts-dejavu-core)."
        )

    duration = max(3.0, float(duration or 40.0))
    total_frames = int(duration * CARD_FPS)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # ---- text blocks (one textfile + one drawtext per line) ------------
    stars = f"★ {cand.stars} stars"
    if cand.language:
        stars += f"  ·  {cand.language}"
    blocks: list[tuple[str, int, int, int, str]] = [
        # (text, fontsize, x, y, color)
        (stars, 40, 80, 540, TEXT_PRIMARY),
    ]
    y = 610
    for line in wrap_text(cand.full_name, width=24, max_lines=2):
        blocks.append((line, 54, 80, y, TEXT_WHITE))
        y += 74
    y += 30
    for line in wrap_text(cand.description or "", width=30, max_lines=4):
        blocks.append((line, 36, 80, y, TEXT_MUTED))
        y += 52
    if cand.topics:
        y += 24
        topic_line = "  ·  ".join(cand.topics[:5])
        for line in wrap_text(topic_line, width=34, max_lines=2):
            blocks.append((line, 30, 80, y, ACCENT))
            y += 44
    if analysis and analysis.summary:
        y += 40
        for line in wrap_text(analysis.summary, width=32, max_lines=3):
            blocks.append((line, 34, 80, y, TEXT_PRIMARY))
            y += 48
    blocks.append((f"github.com/{cand.full_name}", 32, 80, 1660,
                   TEXT_MUTED))
    blocks.append(("Youtube  ·  GithubHacker", 36, 0, 1750, TEXT_WHITE))

    work = out_path.parent / f"card-{int(time.time())}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        filters = [
            f"drawbox=x=0:y=0:w=iw:h=12:color={ACCENT}@1:t=fill",
        ]
        for i, (text, size, x, y_pos, color) in enumerate(blocks):
            tf = work / f"t{i:02d}.txt"
            tf.write_text(text, encoding="utf-8")
            if x == 0:  # centered bottom line
                x_expr = "(w-text_w)/2"
            else:
                x_expr = str(x)
            filters.append(
                f"drawtext=fontfile='{_esc_path(font_file)}'"
                f":textfile='{_esc_path(str(tf))}'"
                f":fontsize={size}:fontcolor={color}"
                f":x={x_expr}:y={y_pos}"
            )

        filters.append(
            f"zoompan=z='min(1+0.08*on/{total_frames},1.08)'"
            f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            f":d=1:s={CARD_WIDTH}x{CARD_HEIGHT}:fps={CARD_FPS}"
        )
        fade_out_start = max(1.0, duration - 0.8)
        filters.append("fade=t=in:st=0:d=0.6")
        filters.append(f"fade=t=out:st={fade_out_start:.2f}:d=0.8")
        filters.append("format=yuv420p")
        vf = ",".join(filters)

        if progress:
            progress("Rendering offline card (no browser available)")
        cmd = [
            ffmpeg, "-y",
            "-f", "lavfi",
            "-i", f"color=c={BG}:s={CARD_WIDTH}x{CARD_HEIGHT}"
                  f":r={CARD_FPS}:d={duration:.3f}",
            "-vf", vf,
            "-c:v", "libvpx", "-b:v", "2M",
            "-pix_fmt", "yuv420p",
            str(out_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=600)
        if proc.returncode != 0:
            tail = proc.stderr.decode("utf-8", "replace")[-500:]
            raise CardError(f"Card render failed: {tail}")
        if not out_path.exists() or out_path.stat().st_size < 1024:
            raise CardError(f"Card output missing/truncated: {out_path}")
        if progress:
            progress(f"Card saved: {out_path.name}")
        return out_path
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)
