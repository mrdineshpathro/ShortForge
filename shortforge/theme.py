"""Named visual themes for cards, captions and branding overlays.

One palette drives all three render sites so a video never mixes
styles: the offline card (`capture/card_renderer.py`), the burned-in
captions (`video/captions.py`) and the channel watermark
(`video/editor.py`).

Colors are stored in the format each consumer needs:
  * ``bg``/``accent``/``primary``/``white``/``muted`` → FFmpeg ``0xRRGGBB``
  * ``ass_*`` → ASS ``&HAABBGGRR``
  * ``brand_*`` → drawtext ``color@alpha`` strings
"""

from __future__ import annotations

import re

THEMES: dict[str, dict[str, str]] = {
    # GitHub dark — the original look (default, byte-identical output)
    "dark": {
        "bg": "0x0d1117",
        "accent": "0x3fb950",
        "primary": "0xe6edf3",
        "white": "0xffffff",
        "muted": "0x8b949e",
        "ass_primary": "&H00FFFFFF",
        "ass_outline": "&H00000000",
        "ass_highlight": "&H0000FFFF",       # yellow (BGR)
        "brand_font": "white@0.85",
        "brand_border": "black@0.7",
        "brand_box": "black@0.35",
    },
    # Light: dark text on white, blue highlight (readable on paper-white)
    "light": {
        "bg": "0xffffff",
        "accent": "0x1a7f37",
        "primary": "0x1f2328",
        "white": "0x1f2328",
        "muted": "0x59636e",
        "ass_primary": "&H00000000",
        "ass_outline": "&H00FFFFFF",
        "ass_highlight": "&H00DD7722",       # accessible blue (BGR)
        "brand_font": "black@0.85",
        "brand_border": "white@0.7",
        "brand_box": "white@0.45",
    },
    # Ocean: deep navy + cyan accent
    "ocean": {
        "bg": "0x0b1e2d",
        "accent": "0x22d3ee",
        "primary": "0xe0f2fe",
        "white": "0xffffff",
        "muted": "0x7dd3fc",
        "ass_primary": "&H00FFFFFF",
        "ass_outline": "&H00101820",
        "ass_highlight": "&H0000D4FF",       # cyan (BGR)
        "brand_font": "white@0.85",
        "brand_border": "black@0.7",
        "brand_box": "black@0.4",
    },
}

_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def validate_theme(theme: str, accent: str = "") -> None:
    """Raise ``ValueError`` for an unknown theme or malformed accent."""
    if theme not in THEMES:
        raise ValueError(
            f"THEME must be one of {sorted(THEMES)}, got {theme!r}")
    if accent and not _HEX_RE.match(accent):
        raise ValueError(
            "ACCENT_COLOR must be #RRGGBB, "
            f"got {accent!r}")


def palette(theme: str = "dark", accent: str = "") -> dict[str, str]:
    """Resolved palette for *theme* (defaults to dark) with an
    optional ``#RRGGBB`` accent override."""
    if theme not in THEMES:
        theme = "dark"
    colors = dict(THEMES[theme])
    if accent:
        colors["accent"] = "0x" + accent.lstrip("#").lower()
    return colors
