"""Animated caption generation (section 08).

Style: bold modern font, white primary text, yellow / neon-green
highlighted keywords, black outline, max 2 lines, 3-6 words per caption,
accurate sync from actual audio segment durations, inside Shorts safe
areas (bottom third kept clear of UI).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from ..models import AudioSegment

log = logging.getLogger("shortforge.captions")

# ASS colours are &HAABBGGRR
WHITE = "&H00FFFFFF"
BLACK = "&H00000000"
YELLOW = "&H0000FFFF"       # yellow (BGR)
NEON_GREEN = "&H00FF32CD"   # neon green-ish (BGR: CD32FF -> #FF32CD? see below)
# Note: neon green #39FF14 -> BGR = &H0014FF39
NEON_GREEN = "&H0014FF39"

SAFE_MARGIN_V = 320   # keeps captions above YouTube Shorts UI chrome
MAX_WORDS = 6
MAX_LINES = 2


@dataclass
class CaptionChunk:
    index: int
    start: float
    end: float
    words: list[str]
    highlight_words: set[str]

    @property
    def text(self) -> str:
        return " ".join(self.words)


def _split_words(text: str) -> list[str]:
    # Split on whitespace/punctuation instead of matching word chars:
    # Python's \w excludes combining marks (Devanagari/Tamil matras),
    # which would shatter localized words into single letters.
    return re.findall(r"[^\s.,!?;:।]+|[.,!?;:।]", text)


def _word_spans(seg: AudioSegment) -> list[tuple[str, float, float]]:
    """Distribute a segment's words across its duration by char weight."""
    words = [w for w in _split_words(seg.text) if re.search(r"[A-Za-z0-9]", w)]
    if not words:
        return []
    total_len = sum(max(len(w), 1) for w in words)
    dur = max(seg.end - seg.start, 0.001)
    cursor = seg.start
    spans: list[tuple[str, float, float]] = []
    for w in words:
        frac = max(len(w), 1) / total_len
        w_dur = dur * frac
        spans.append((w, cursor, cursor + w_dur))
        cursor += w_dur
    return spans


def build_chunks(segments: list[AudioSegment],
                 keywords: list[str] | None = None) -> list[CaptionChunk]:
    """Chunk words into 3-6 word captions timed from real audio."""
    kw = {k.lower() for k in (keywords or [])}
    # also allow single words from keyword phrases (Unicode-safe so a
    # Latin key-term still highlights inside a Devanagari script)
    kw_words = set()
    for k in kw:
        kw_words.update(re.findall(r"[^\W\d_]+[+#\d]*", k, re.UNICODE))

    spans: list[tuple[str, float, float]] = []
    for seg in segments:
        spans.extend(_word_spans(seg))
    if not spans:
        return []

    chunks: list[CaptionChunk] = []
    i = 0
    idx = 1
    while i < len(spans):
        window = spans[i:i + MAX_WORDS]
        # try to end on punctuation for natural phrasing
        cut = len(window)
        for j in range(len(window) - 1, 1, -1):
            if window[j][0][-1] in ".!?":
                cut = j + 1
                break
        window = window[:cut]
        words = [w for w, _, _ in window]
        hl = {w for w in words if w.lower().strip(".,!?") in kw_words}
        chunks.append(CaptionChunk(
            index=idx,
            start=window[0][1],
            end=window[-1][2],
            words=words,
            highlight_words=hl,
        ))
        idx += 1
        i += len(window)

    # Enforce max 2 lines: split overlong chunks at the midpoint.
    final: list[CaptionChunk] = []
    for c in chunks:
        if len(c.words) <= 4:
            final.append(c)
            continue
        half = len(c.words) // 2
        mid_t = c.start + (c.end - c.start) * (half / len(c.words))
        final.append(CaptionChunk(
            index=0, start=c.start, end=mid_t,
            words=c.words[:half],
            highlight_words=c.highlight_words & set(c.words[:half]),
        ))
        final.append(CaptionChunk(
            index=0, start=mid_t, end=c.end,
            words=c.words[half:],
            highlight_words=c.highlight_words & set(c.words[half:]),
        ))
    for n, c in enumerate(final, 1):
        c.index = n
    return final


def _ass_time(seconds: float) -> str:
    if seconds < 0:
        seconds = 0.0
    cs = int(round(seconds * 100))
    h, rem = divmod(cs, 360_000)
    m, rem = divmod(rem, 6_000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _escape_ass(text: str) -> str:
    return (text.replace("\\", "")
                .replace("{", "(")
                .replace("}", ")"))


def build_ass(chunks: list[CaptionChunk], *, width: int = 1080,
              height: int = 1920, font: str = "DejaVu Sans",
              highlight_color: str = YELLOW,
              font_file: str | None = None,
              primary_color: str = WHITE,
              outline_color: str = BLACK) -> str:
    """Styled ASS subtitle file (burned in by the editor).

    ``primary_color``/``outline_color`` come from the active
    ``THEME`` palette (ASS ``&HAABBGGRR`` format); defaults keep the
    original white-on-black style.
    """
    fontsize = 72
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{font},{fontsize},{primary_color},{primary_color},{outline_color},&H80000000,-1,0,0,0,100,100,0,0,1,4,1,5,60,60,{SAFE_MARGIN_V},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines: list[str] = []
    for c in chunks:
        parts: list[str] = []
        for w in c.words:
            bare = w.lower().strip(".,!?")
            if bare in {h.lower() for h in c.highlight_words}:
                parts.append(r"{\c" + highlight_color + "}" + _escape_ass(w)
                             + "{\\c" + primary_color + "}")
            else:
                parts.append(_escape_ass(w))
        # manual line break for the 2-line limit
        text = " ".join(parts)
        if len(c.words) > 3:
            half = len(c.words) // 2
            left, right = parts[:half], parts[half:]
            text = (" ".join(left) + "\\N" + " ".join(right))
        lines.append(
            f"Dialogue: 0,{_ass_time(c.start)},{_ass_time(c.end)},"
            f"Caption,,0,0,0,,{text}"
        )
    return header + "\n".join(lines) + "\n"


def write_srt(chunks: list[CaptionChunk], path: Path) -> Path:
    def ts(sec: float) -> str:
        ms = int(round(sec * 1000))
        h, rem = divmod(ms, 3600_000)
        m, rem = divmod(rem, 60_000)
        s, ms = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    blocks = []
    for c in chunks:
        blocks.append(
            f"{c.index}\n{ts(c.start)} --> {ts(c.end)}\n{c.text}\n"
        )
    path.write_text("\n".join(blocks), encoding="utf-8")
    return path


def build_captions(segments: list[AudioSegment], out_dir: Path,
                   keywords: list[str], *, width: int = 1080,
                   height: int = 1920, font_file: str = "",
                   highlight: str = "yellow",
                   colors: dict[str, str] | None = None
                   ) -> tuple[Path, Path]:
    """Write captions.ass + refined subtitles.srt; return both paths.

    *colors* is a ``shortforge.theme`` palette (None = classic dark).
    """
    chunks = build_chunks(segments, keywords)
    if colors and highlight != "green":
        color = colors.get("ass_highlight", YELLOW)
    else:
        color = NEON_GREEN if highlight == "green" else YELLOW
    font_name = "DejaVu Sans"
    if font_file and Path(font_file).exists():
        # ASS uses the font's family name; DejaVu Sans Bold registers as such
        font_name = "DejaVu Sans"
    ass_path = out_dir / "captions.ass"
    ass_path.write_text(
        build_ass(chunks, width=width, height=height, font=font_name,
                  highlight_color=color, font_file=font_file or None,
                  primary_color=(colors or {}).get("ass_primary", WHITE),
                  outline_color=(colors or {}).get("ass_outline", BLACK)),
        encoding="utf-8",
    )
    srt_path = out_dir / "subtitles.srt"
    write_srt(chunks, srt_path)
    return ass_path, srt_path
