"""Automatic SEO generation (section 09) and thumbnail prompts (section 10).

Produces: 2 titles (<60 chars), description, 20 tags, 10 hashtags,
one pinned comment, one thumbnail image-generation prompt.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from ..config import Config
from ..models import RepoAnalysis, SeoBundle
from .ollama import OllamaClient

log = logging.getLogger("shortforge.seo")

SEO_SCHEMA: dict[str, Any] = {
    "titles": ["[str]", 2],
    "description": ["str", 80],
    "tags": ["[str]", 10],
    "hashtags": ["[str]", 5],
    "pinned_comment": ["str", 10],
}

THUMB_SCHEMA: dict[str, Any] = {"prompt": ["str", 80]}

SYSTEM = """\
You are an SEO specialist for a YouTube Shorts channel called GithubHacker
that covers cybersecurity education, AI tools, hardware and developer
utilities. You write accurate, curiosity-driven metadata. Never invent
facts, never use misleading claims, never add irrelevant tags.
"""

THUMB_STYLE = """\
Thumbnail prompt requirements:
- Vertical 9:16 composition, 1080x1920.
- High-contrast cinematic lighting, dark technology background.
- Neon green, red and electric blue accent glow.
- Large bold centered headline text, MAXIMUM FOUR words, readable on
  mobile, high visual curiosity, professional YouTube Shorts look.
- Relevant visual elements derived from the repository's purpose.
- No human characters, no watermark, no logos of other brands.
"""


def _clean_tag(t: str) -> str:
    t = re.sub(r"[^A-Za-z0-9 \-_#]", "", t).strip().lower()
    return t[:30]


def _clean_hashtag(h: str) -> str:
    h = re.sub(r"[^A-Za-z0-9_]", "", h)
    return ("#" + h) if h else ""


def _truncate_title(t: str) -> str:
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) <= 60:
        return t
    cut = t[:59]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,.-")


def generate_seo_bundle(cfg: Config, ollama: OllamaClient,
                        analysis: RepoAnalysis,
                        script_text: str = "") -> SeoBundle:
    """Generate the full metadata bundle for one Short."""
    facts = (
        f"Repository: {analysis.full_name}\n"
        f"Summary: {analysis.summary}\n"
        f"What it does: {analysis.what_it_does}\n"
        f"Features: {'; '.join(analysis.interesting_features[:5])}\n"
        f"Audience: {analysis.target_audience}\n"
        f"Key terms: {', '.join(analysis.key_terms)}\n"
        f"Category: {analysis.category}"
    )
    prompt = (
        "Create YouTube Shorts metadata for this repository.\n"
        "- titles: EXACTLY 2 distinct engaging titles, each under 60 "
        "characters, curiosity-driven and factually accurate.\n"
        "- description: one SEO-optimized paragraph (2-4 sentences) "
        "mentioning the original GitHub repository URL "
        f"{analysis.full_name and 'https://github.com/' + analysis.full_name} "
        "naturally; no fake claims.\n"
        "- tags: EXACTLY 20 relevant comma-usable tags.\n"
        "- hashtags: EXACTLY 10 relevant hashtags (with #).\n"
        "- pinned_comment: one short question to spark comments.\n\n"
        "FACTS:\n" + facts
        + ("\n\nVoiceover excerpt for tone:\n" + script_text[:400]
           if script_text else "")
    )

    data = ollama.generate_json(
        prompt, schema=SEO_SCHEMA, system=SYSTEM,
        temperature=0.6, num_predict=900,
    )

    titles = [_truncate_title(t) for t in data.get("titles", []) if t][:2]
    titles = [t for t in titles if t]
    while len(titles) < 2:
        base = analysis.full_name.split("/")[-1].replace("-", " ").title()
        titles.append(_truncate_title(
            f"{base}: the tool you did not know you needed"
            if len(titles) == 0 else
            f"Why developers are starring {base} on GitHub"
        ))

    tags = []
    seen: set[str] = set()
    for t in data.get("tags", []):
        ct = _clean_tag(t)
        if ct and ct not in seen:
            seen.add(ct)
            tags.append(ct)
    # top-up from key terms
    for t in analysis.key_terms:
        ct = _clean_tag(t)
        if ct and ct not in seen and len(tags) < 20:
            seen.add(ct)
            tags.append(ct)
    tags = tags[:20]

    hashtags: list[str] = []
    hseen: set[str] = set()
    for h in data.get("hashtags", []):
        ch = _clean_hashtag(h)
        if ch and ch.lower() not in hseen:
            hseen.add(ch.lower())
            hashtags.append(ch)
    defaults = ["#GitHub", "#OpenSource", "#DevTools", "#Coding",
                "#LearnCoding", "#CyberSecurity", "#AI", "#LLM",
                "#Linux", "#Programming"]
    for h in defaults:
        if len(hashtags) >= 10:
            break
        if h.lower() not in hseen:
            hseen.add(h.lower())
            hashtags.append(h)
    hashtags = hashtags[:10]

    pinned = re.sub(r"\s+", " ", data.get("pinned_comment", "")).strip()
    if not pinned:
        pinned = (f"Have you tried {analysis.full_name} yet? "
                  "Tell me your use case below!")

    bundle = SeoBundle(
        titles=titles,
        description=re.sub(r"\s+", " ", data.get("description", "")).strip(),
        tags=tags,
        hashtags=hashtags,
        pinned_comment=pinned,
    )
    return bundle


def generate_thumbnail_prompt(cfg: Config, ollama: OllamaClient,
                              analysis: RepoAnalysis) -> str:
    """Unique image-generation prompt grounded in the repo's purpose."""
    from .script_gen import language_name

    prompt = (
        "Write ONE image-generation prompt for a YouTube Shorts thumbnail "
        "about this repository.\n"
        f"Repository purpose: {analysis.what_it_does}\n"
        f"Key visual idea from features: "
        f"{'; '.join(analysis.interesting_features[:3])}\n"
        f"Key terms: {', '.join(analysis.key_terms[:5])}\n"
        f"Any words rendered inside the image must be in "
        f"{language_name(cfg)}; keep code identifiers Latin.\n\n"
        + THUMB_STYLE
        + "\nReturn JSON {\"prompt\": \"...\"} where prompt is a single "
          "rich paragraph (80+ characters) an image model can render."
    )
    try:
        data = ollama.generate_json(
            prompt, schema=THUMB_SCHEMA, system=SYSTEM,
            temperature=0.85, num_predict=500,
        )
        text = re.sub(r"\s+", " ", data.get("prompt", "")).strip()
    except Exception as exc:  # noqa: BLE001
        log.warning("Thumbnail prompt generation failed: %s", exc)
        text = ""

    if not text:
        # Deterministic fallback derived strictly from verified facts.
        keyword = (analysis.key_terms[0] if analysis.key_terms
                   else analysis.full_name.split("/")[-1])
        text = (
            f"Vertical 9:16 cinematic tech thumbnail, dark server-room "
            f"background with neon green and electric blue glow, huge "
            f"bold centered text reading '{keyword.upper()[:4]}', "
            f"abstract UI panels and terminal windows referencing "
            f"{analysis.full_name}, high contrast, mobile readable, "
            f"no people, no watermark, professional YouTube Shorts "
            f"thumbnail, strong visual curiosity"
        )

    # Enforce the four-word headline ceiling on any quoted text.
    def _cap_words(m: re.Match) -> str:
        inner = m.group(1)
        words = inner.split()
        if len(words) <= 4:
            return m.group(0)
        return "'" + " ".join(words[:4]) + "'"

    text = re.sub(r"'([^']*)'", _cap_words, text)

    # Style guarantees are enforced in code, not just requested from the
    # model (vertical format, resolution, no humans, no watermark).
    guarantees = [
        "vertical 9:16 composition",
        "1080x1920",
        "no human characters",
        "no watermark",
    ]
    low = text.lower()
    missing = [g for g in guarantees if g.split()[0] not in low]
    if missing:
        text = text.rstrip(".") + ". " + ", ".join(
            ["high-contrast cinematic lighting",
             "dark technology background",
             "neon green, red and electric blue accents",
             "large bold centered headline text, maximum four words",
             "highly readable on mobile screens",
             "vertical 9:16 composition, 1080x1920",
             "no human characters, no watermark",
             "professional YouTube Shorts appearance"]
        ) + "."
    return text
