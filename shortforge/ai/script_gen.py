"""AI voiceover script generation (section 05).

Targets:
  * ~40 seconds, 85-100 words, English, conversational;
  * fixed micro-structure (hook / intro / features / benefits / CTA);
  * three hooks generated, strongest selected;
  * every factual claim traceable to repository content;
  * no emoji, markdown, URLs or stage directions in the spoken text;
  * category-specific subscription CTA (GithubHacker).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from ..config import Config
from ..models import GeneratedScript, RepoAnalysis
from .ollama import OllamaClient

log = logging.getLogger("shortforge.script")

WORD_MIN, WORD_MAX = 85, 100

CTA_BY_CATEGORY = {
    "cybersecurity": (
        "If you want more hacking tools, subscribe to my YouTube "
        "channel, GithubHacker."
    ),
    "ai": (
        "If you want more AI tools you can run yourself, subscribe to "
        "my YouTube channel, GithubHacker."
    ),
    "hardware": (
        "If you want more hardware projects, subscribe to my YouTube "
        "channel, GithubHacker."
    ),
    "linux": (
        "If you want more Linux tools, subscribe to my YouTube channel, "
        "GithubHacker."
    ),
    "developer-tools": (
        "If you want more developer tools, subscribe to my YouTube "
        "channel, GithubHacker."
    ),
}

# Translated CTAs for β localized runs (channel name stays Latin).
CTA_BY_LANGUAGE: dict[str, dict[str, str]] = {
    "hi": {
        "cybersecurity": (
            "अगर आपको और हैकिंग टूल्स चाहिए, तो मेरा YouTube चैनल "
            "GithubHacker सब्सक्राइब करें।"
        ),
        "ai": (
            "अगर आपको ऐसे AI टूल्स चाहिए जो आप खुद चला सकें, तो मेरा "
            "YouTube चैनल GithubHacker सब्सक्राइब करें।"
        ),
        "hardware": (
            "अगर आपको हार्डवेयर प्रोजेक्ट्स चाहिए, तो मेरा YouTube चैनल "
            "GithubHacker सब्सक्राइब करें।"
        ),
        "linux": (
            "अगर आपको और Linux टूल्स चाहिए, तो मेरा YouTube चैनल "
            "GithubHacker सब्सक्राइब करें।"
        ),
        "developer-tools": (
            "अगर आपको और डेवलपर टूल्स चाहिए, तो मेरा YouTube चैनल "
            "GithubHacker सब्सक्राइब करें।"
        ),
    },
    "ta": {
        "cybersecurity": (
            "மேலும் ஹேக்கிங் கருவிகள் வேண்டுமானால், என் YouTube சேனலான "
            "GithubHacker-ஐ சந்தா செய்யுங்கள்."
        ),
        "ai": (
            "நீங்களே இயக்கக்கூடிய AI கருவிகள் வேண்டுமானால், என் YouTube "
            "சேனலான GithubHacker-ஐ சந்தா செய்யுங்கள்."
        ),
        "hardware": (
            "ஹார்ட்வேர் திட்டங்கள் வேண்டுமானால், என் YouTube சேனலான "
            "GithubHacker-ஐ சந்தா செய்யுங்கள்."
        ),
        "linux": (
            "மேலும் Linux கருவிகள் வேண்டுமானால், என் YouTube சேனலான "
            "GithubHacker-ஐ சந்தா செய்யுங்கள்."
        ),
        "developer-tools": (
            "மேலும் டெவலப்பர் கருவிகள் வேண்டுமானால், என் YouTube சேனலான "
            "GithubHacker-ஐ சந்தா செய்யுங்கள்."
        ),
    },
}


def cta_for(category: str, language: str = "en") -> str:
    """Category CTA in the narration language (falls back per level)."""
    if language in CTA_BY_LANGUAGE:
        table = CTA_BY_LANGUAGE[language]
        return table.get(category, table["developer-tools"])
    return CTA_BY_CATEGORY.get(category, CTA_BY_CATEGORY["developer-tools"])


SYSTEM_PROMPT = """\
You write voiceover scripts for 40-second YouTube Shorts about GitHub
repositories. Your style: natural conversational English, high retention,
short powerful sentences, zero fluff, no robotic phrasing.

Hard rules for the spoken text:
- No emoji, no markdown, no asterisks, no hashtags.
- No URLs or "github.com" spoken aloud.
- No stage directions, no speaker labels, no brackets.
- Never fabricate features, numbers or claims — use only the facts given.
- Never include instructions for attacks or operational exploitation.
- Exactly the sentences that should be spoken, nothing else.
"""

# --- narration language (v2.6.0, β: en | hi | ta) --------------------------
LANGUAGE_NAMES = {
    "en": "English",
    "hi": "Hindi in Devanagari script",
    "ta": "Tamil script",
}
SUPPORTED_LANGUAGES = tuple(LANGUAGE_NAMES)


def language_name(cfg: Config) -> str:
    return LANGUAGE_NAMES.get(cfg.language, "English")


def language_note(cfg: Config) -> str:
    """Extra instruction appended to every prompt for non-English runs."""
    if cfg.language == "en":
        return ""
    return (
        f"\nLANGUAGE: Write the entire spoken text in "
        f"{language_name(cfg)}. Keep repository names, code "
        "identifiers, programming terms and the channel name "
        "'GithubHacker' in Latin script."
    )


def system_prompt(cfg: Config) -> str:
    return SYSTEM_PROMPT + language_note(cfg)


def count_words(text: str) -> int:
    # Split-on-separators (not \w): combining marks in Devanagari/
    # Tamil are not word characters and would shatter word counts.
    return len(re.findall(r"[^\s.,!?;:।]+", text))


def _clean_spoken(text: str) -> str:
    """Strip markdown / emoji / URLs / brackets from spoken text."""
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"www\.\S+", "", text)
    text = re.sub(r"[*_`#>|]+", "", text)
    text = re.sub(r"\[[^\]]*\]\([^)]*\)", "", text)   # md links
    # remove emoji-ish symbols but keep normal punctuation
    text = re.sub(
        r"[\U0001F000-\U0001FAFF\U00002600-\U000027BF⬀-⯿]",
        "", text,
    )
    text = re.sub(r"\([^)]*\)", "", text)             # parenthetical asides
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _facts_block(analysis: RepoAnalysis) -> str:
    lines = [
        f"Repository: {analysis.full_name}",
        f"Summary: {analysis.summary}",
        f"What it does: {analysis.what_it_does}",
        f"Problem it solves: {analysis.problem_it_solves}",
        "Documented features:",
        *[f"- {f}" for f in analysis.interesting_features],
        f"Differentiators: {analysis.differentiators}",
        f"Limitations: {analysis.limitations}",
        f"Audience: {analysis.target_audience}",
        "Verified claims you may reference:",
        *[f"- {c}" for c in analysis.verified_claims],
        f"Key terms: {', '.join(analysis.key_terms)}",
    ]
    return "\n".join(lines)


HOOK_SCHEMA: dict[str, Any] = {"hooks": ["[str]", 3]}
JUDGE_SCHEMA: dict[str, Any] = {
    "selected_index": "int",
    "reason": "str",
}
SCRIPT_SCHEMA: dict[str, Any] = {
    "script": ["str", 40],
    "cta": ["str", 5],
}
VERIFY_SCHEMA: dict[str, Any] = {
    "ok": "str",
    "unsupported_claims": ["[str]", 0],
    "corrected_script": ["str", 0],
}


def generate_hooks(cfg: Config, ollama: OllamaClient,
                   analysis: RepoAnalysis,
                   recent_hooks: list[str] | None = None) -> list[str]:
    """Generate three curiosity-driven hooks (0-3 s)."""
    avoid = ""
    if recent_hooks:
        avoid = (
            "\nAvoid reusing these openings from recent videos "
            "(vary the angle):\n- " + "\n- ".join(recent_hooks[:8])
        )
    prompt = (
        "Write 3 different curiosity-driven hooks for a 40-second Short "
        "about this repository. Each hook is ONE spoken sentence, max 14 "
        "words, that makes a viewer stop scrolling. No markdown, no emoji."
        + avoid
        + "\n\nFACTS:\n" + _facts_block(analysis)
        + language_note(cfg)
    )
    data = ollama.generate_json(
        prompt, schema=HOOK_SCHEMA, system=system_prompt(cfg),
        temperature=0.9, num_predict=300,
    )
    hooks = [_clean_spoken(h) for h in data["hooks"] if isinstance(h, str)]
    hooks = [h for h in hooks if h][:3]
    if len(hooks) < 3:
        # Deterministic fallback keeps the pipeline alive.
        name = analysis.full_name.split("/")[-1]
        term = analysis.key_terms[0] if analysis.key_terms else name
        if cfg.language == "hi":
            fallbacks = [
                f"यह GitHub प्रोजेक्ट {term} को बेहद आसान बना देता है।",
                f"कोई बात नहीं कर रहा {name} के बारे में, और यह एक असली समस्या हल करता है।",
                "यह टूल एक कमांड में वह कर देता है जिसमें पहले घंटे लगते थे।",
            ]
        elif cfg.language == "ta":
            fallbacks = [
                f"இந்த GitHub திட்டம் {term}-ஐ மிக எளிதாக்குகிறது.",
                f"{name} பற்றி யாரும் பேசவில்லை; இது உண்மையான பிரச்சினையைத் தீர்க்கிறது.",
                "மணிநேரம் எடுத்த வேலையை ஒரே கமாண்டில் இது செய்துவிடும்.",
            ]
        else:
            fallbacks = [
                f"This GitHub project just made {term} ridiculously easy.",
                f"Nobody is talking about {name}, and it solves a problem you definitely have.",
                f"Here is a tool that does in one command what used to take hours.",
            ]
        while len(hooks) < 3:
            hooks.append(fallbacks[len(hooks)])
    return hooks[:3]


def pick_strongest_hook(cfg: Config, ollama: OllamaClient,
                        analysis: RepoAnalysis,
                        hooks: list[str]) -> int:
    """Ask the model to pick the strongest hook; default 0 on failure."""
    prompt = (
        "You are picking the single strongest opening hook for maximum "
        "scroll-stopping power for a tech Shorts audience. Choose one "
        "index (0-based) and explain briefly.\n\nHooks:\n"
        + "\n".join(f"{i}. {h}" for i, h in enumerate(hooks))
        + "\n\nAudience: developers and cybersecurity learners."
    )
    try:
        data = ollama.generate_json(
            prompt, schema=JUDGE_SCHEMA, system=system_prompt(cfg),
            temperature=0.2, num_predict=200,
        )
        idx = int(data.get("selected_index", 0))
        if 0 <= idx < len(hooks):
            return idx
    except Exception as exc:  # noqa: BLE001 - judge is best-effort
        log.warning("Hook judge failed (%s); using first hook.", exc)
    return 0


def generate_script(cfg: Config, ollama: OllamaClient,
                    analysis: RepoAnalysis,
                    recent_hooks: list[str] | None = None) -> GeneratedScript:
    """Full script generation: hooks -> selection -> body -> verification."""
    category = analysis.category
    cta = cta_for(category, cfg.language)
    target_words = (WORD_MIN + WORD_MAX) // 2  # aim mid-range ~92

    hooks = generate_hooks(cfg, ollama, analysis, recent_hooks)
    chosen = pick_strongest_hook(cfg, ollama, analysis, hooks)
    hook = hooks[chosen]

    body_prompt = (
        f"Write the full spoken script for a {cfg.video_duration}-second "
        f"Short (~{target_words} words, hard range {WORD_MIN}-{WORD_MAX}).\n"
        "Structure:\n"
        "1. Open with this exact hook (you may adjust one word for flow):\n"
        f"   \"{hook}\"\n"
        "2. Next ~1 sentence: introduce the repository and its purpose.\n"
        "3. Then 3-4 short sentences on the most interesting VERIFIED "
        "features from the facts.\n"
        "4. Then 2 sentences on practical benefits and what makes it "
        "different.\n"
        "5. End with EXACTLY this call to action (verbatim):\n"
        f"   \"{cta}\"\n\n"
        f"Rules: natural spoken {language_name(cfg)}, short powerful "
        "sentences, no unnecessary intro, no fabricated claims, no "
        "emoji/markdown/URLs/stage directions. Return JSON " + json.dumps(
            {"script": "...", "cta": cta}
        ) + ".\n\nFACTS:\n" + _facts_block(analysis)
        + language_note(cfg)
    )

    data = ollama.generate_json(
        body_prompt, schema=SCRIPT_SCHEMA, system=system_prompt(cfg),
        temperature=0.75, num_predict=700,
    )
    script = _clean_spoken(data.get("script", ""))
    words = count_words(script)

    # Soft length repair: one targeted re-ask when outside range.
    if not (WORD_MIN <= words <= WORD_MAX):
        direction = "shorter" if words > WORD_MAX else "longer"
        retry = ollama.generate_json(
            body_prompt
            + f"\n\nYour last script was {words} words; make it clearly "
            f"{direction} so it lands between {WORD_MIN} and {WORD_MAX} "
            "words while keeping the same structure and verbatim CTA.",
            schema=SCRIPT_SCHEMA, system=system_prompt(cfg),
            temperature=0.6, num_predict=700,
        )
        candidate = _clean_spoken(retry.get("script", ""))
        if candidate and abs(count_words(candidate) - target_words) <= abs(words - target_words):
            script = candidate
            words = count_words(script)

    # Ensure CTA is present (append if the model dropped it).
    if cta.lower() not in script.lower():
        script = script.rstrip() + " " + cta
        words = count_words(script)

    # Factual verification pass against the analysis claims.
    script = _verify_claims(cfg, ollama, analysis, script)
    words = count_words(script)

    log.info("Script generated: %d words (target %d-%d)",
             words, WORD_MIN, WORD_MAX)
    return GeneratedScript(
        text=script,
        hook=hook,
        hooks_generated=hooks,
        selected_hook_index=chosen,
        word_count=words,
        cta=cta,
        duration_target=cfg.video_duration,
        category=category,
    )


def _verify_claims(cfg: Config, ollama: OllamaClient,
                   analysis: RepoAnalysis, script: str) -> str:
    """Ask the model to flag unsupported claims; rewrite only if needed."""
    prompt = (
        "Compare this spoken script against the verified claims and "
        "documented features. If every factual statement is supported, "
        "set ok=\"yes\" and leave corrected_script empty. If something "
        "is unsupported or exaggerated, set ok=\"no\", list the claims, "
        "and provide a corrected_script with the same structure, "
        "same verbatim CTA and similar length.\n\n"
        "SCRIPT:\n" + script + "\n\nFACTS:\n" + _facts_block(analysis)
    )
    try:
        data = ollama.generate_json(
            prompt, schema=VERIFY_SCHEMA, system=system_prompt(cfg),
            temperature=0.2, num_predict=800,
        )
    except Exception as exc:  # noqa: BLE001 - verification is best-effort
        log.warning("Claim verification skipped: %s", exc)
        return script
    if str(data.get("ok", "yes")).lower().startswith("y"):
        return script
    corrected = _clean_spoken(data.get("corrected_script", ""))
    if corrected and count_words(corrected) >= 60:
        log.info("Script rewritten after claim verification.")
        return corrected
    return script


def recent_hook_openings(scripts: list[str], limit: int = 8) -> list[str]:
    """First sentence of recent scripts — used to avoid repetitive hooks."""
    out: list[str] = []
    for s in scripts:
        if not s:
            continue
        # .!? plus the Hindi danda (।) for localized scripts
        first = re.split(r"(?<=[.!?।])\s+", s.strip())[0]
        if first:
            out.append(first)
    return out[:limit]
