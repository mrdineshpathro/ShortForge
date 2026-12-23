"""Phase 5 (v2.6.0): localization β — LANGUAGE=en|hi|ta end to end."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path

import pytest

from shortforge.config import Config, ConfigError


# ---------------------------------------------------------------------------
# 5A config + prompts
# ---------------------------------------------------------------------------
def test_language_config_validation():
    assert Config(language="en").language == "en"
    assert Config(language="hi").language == "hi"
    assert Config(language="ta").language == "ta"
    with pytest.raises(ConfigError, match="LANGUAGE"):
        Config(language="fr")


def test_language_note_and_system_prompt():
    from shortforge.ai.script_gen import (
        SYSTEM_PROMPT,
        language_note,
        system_prompt,
    )

    en = Config()
    assert language_note(en) == ""
    assert system_prompt(en) == SYSTEM_PROMPT

    hi = Config(language="hi")
    note = language_note(hi)
    assert "Devanagari" in note
    assert "GithubHacker" in note
    assert system_prompt(hi) == SYSTEM_PROMPT + note

    ta = Config(language="ta")
    assert "Tamil" in language_note(ta)


def test_cta_translations():
    from shortforge.ai.script_gen import CTA_BY_CATEGORY, cta_for

    assert cta_for("linux", "en") == CTA_BY_CATEGORY["linux"]
    hi = cta_for("linux", "hi")
    assert "GithubHacker" in hi
    assert any("ऀ" <= ch <= "ॿ" for ch in hi)      # Devanagari present
    ta = cta_for("ai", "ta")
    assert "GithubHacker" in ta
    assert any("஀" <= ch <= "௿" for ch in ta)      # Tamil present
    # unknown category falls back within the language table
    assert cta_for("nope", "hi") == cta_for("developer-tools", "hi")


def test_count_words_unicode():
    from shortforge.ai.script_gen import count_words

    assert count_words("यह एक शानदार टूल है") == 5
    assert count_words("வணக்கம் இது ஒரு கருவி") == 4
    assert count_words("this is a good tool") == 5


class _FakeOllama:
    """Captures every (prompt, system) pair; replies by schema shape."""

    def __init__(self, script_text: str = ""):
        self.calls: list[tuple[str, str]] = []
        self.script_text = script_text

    def generate_json(self, prompt, schema, system="", **kw):
        self.calls.append((prompt, system))
        if "hooks" in schema:
            return {"hooks": ["हुक एक", "हुक दो", "हुक तीन"]}
        if "selected_index" in schema:
            return {"selected_index": 0, "reason": "x"}
        if "corrected_script" in schema:
            return {"ok": "yes", "unsupported_claims": [],
                    "corrected_script": []}
        if "cta" in schema:
            return {"script": self.script_text or "यह एक टूल है।",
                    "cta": ""}
        if "prompt" in schema:
            return {"prompt": "a bold thumbnail with Hindi text"}
        return {}


def test_generate_script_prompts_are_hindi():
    from shortforge.ai.script_gen import (
        generate_hooks,
        generate_script,
    )
    from shortforge.models import RepoAnalysis

    cfg = Config(language="hi")
    ollama = _FakeOllama()
    analysis = RepoAnalysis(
        full_name="a/b", summary="s", what_it_does="w",
        problem_it_solves="p", interesting_features=["f"],
        differentiators="d", limitations="l", target_audience="t",
        verified_claims=["c"], key_terms=["python"],
    )

    hooks = generate_hooks(cfg, ollama, analysis)
    assert len(hooks) == 3
    assert "Devanagari" in ollama.calls[0][1]        # system prompt
    assert "LANGUAGE" in ollama.calls[0][0]          # user prompt

    script = generate_script(cfg, ollama, analysis)
    # translated CTA is enforced verbatim in the final script
    from shortforge.ai.script_gen import cta_for
    assert cta_for(analysis.category, "hi") in script.text
    # every stage ran with the localized system prompt
    assert all("Devanagari" in sys for _p, sys in ollama.calls)
    # body prompt asked for natural spoken Hindi
    body = next(p for p, _s in ollama.calls
                if "full spoken script" in p)
    assert "Hindi" in body


def test_thumbnail_prompt_language():
    from shortforge.ai.seo import generate_thumbnail_prompt
    from shortforge.models import RepoAnalysis

    cfg = Config(language="ta")
    ollama = _FakeOllama()
    analysis = RepoAnalysis(full_name="a/b", summary="s",
                            what_it_does="w")
    generate_thumbnail_prompt(cfg, ollama, analysis)
    prompt, _system = ollama.calls[0]
    assert "Tamil" in prompt


# ---------------------------------------------------------------------------
# 5B espeak routing
# ---------------------------------------------------------------------------
def test_espeak_argv_uses_language_voice(cfg, monkeypatch, tmp_path):
    import shortforge.tts.alt_voice as av_mod
    from shortforge.tts.alt_voice import AltVoice

    hi_cfg = Config(
        language="hi",
        tmp_dir=cfg.tmp_dir,
        piper_speed=1.0,
    )
    voice = AltVoice(hi_cfg)
    monkeypatch.setattr(AltVoice, "_espeak_bin",
                        lambda self: "/usr/bin/espeak-ng")

    captured: dict = {}

    class _Resp:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, **kw):
        captured["argv"] = argv
        # create the -w target so the success path is taken
        out = Path(argv[argv.index("-w") + 1])
        out.write_bytes(b"RIFF")
        return _Resp()

    monkeypatch.setattr(av_mod.subprocess, "run", fake_run)
    voice._synthesize_raw("नमस्ते दुनिया", tmp_path / "out.wav")
    argv = captured["argv"]
    assert argv[argv.index("-v") + 1] == "hi"
    assert "-ven" not in argv


def test_espeak_defaults_to_english(cfg, monkeypatch, tmp_path):
    import shortforge.tts.alt_voice as av_mod
    from shortforge.tts.alt_voice import AltVoice

    voice = AltVoice(cfg)          # fixture default language=en
    monkeypatch.setattr(AltVoice, "_espeak_bin",
                        lambda self: "/usr/bin/espeak-ng")
    captured: dict = {}

    class _Resp:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, **kw):
        captured["argv"] = argv
        Path(argv[argv.index("-w") + 1]).write_bytes(b"RIFF")
        return _Resp()

    monkeypatch.setattr(av_mod.subprocess, "run", fake_run)
    voice._synthesize_raw("hello world", tmp_path / "out.wav")
    argv = captured["argv"]
    assert argv[argv.index("-v") + 1] == "en"


# ---------------------------------------------------------------------------
# 5C Unicode captions + sentence splitting
# ---------------------------------------------------------------------------
def test_split_words_keeps_script_words_intact():
    from shortforge.video.captions import _split_words

    hi = _split_words("यह एक शानदार टूल है।")
    assert "शानदार" in hi
    assert hi.count("।") == 1

    ta = _split_words("வணக்கம் இது ஒரு கருவி ஆகும்")
    assert ta[0] == "வணக்கம்"

    en = _split_words("It's state-of-the-art. Really!")
    assert en[0] == "It's"
    assert "state-of-the-art" in en


def test_split_sentences_danda():
    from shortforge.tts.piper_voice import split_sentences

    parts = split_sentences("यह पहला वाक्य है। यह दूसरा वाक्य है।")
    assert len(parts) == 2
    assert parts[0].endswith("।")
    # English behavior unchanged
    assert split_sentences("One. Two! Three?") == ["One.", "Two!",
                                                   "Three?"]


# ---------------------------------------------------------------------------
# 5B doctor row
# ---------------------------------------------------------------------------
def test_doctor_narration_language_rows(cfg, monkeypatch, capsys):
    import shortforge.cli as cli

    # default: OK row mentioning the language
    cli.cmd_doctor(Namespace(online=False))
    out = capsys.readouterr().out
    assert "Narration language" in out
    assert "EN" in out

    # piper voice mismatch is flagged loudly
    # (namespaced var — bare LANGUAGE belongs to gettext, see config)
    monkeypatch.setenv("SHORTFORGE_LANGUAGE", "hi")
    monkeypatch.setenv("TTS_ENGINE", "piper")
    monkeypatch.setenv("PIPER_VOICE", "/voices/en_US-lessac-medium.onnx")
    cli.cmd_doctor(Namespace(online=False))
    out = capsys.readouterr().out
    assert "MISMATCH" in out
    assert "en_US-lessac-medium.onnx" in out


# ---------------------------------------------------------------------------
# LANGUAGE must never come from the bare process env (gettext owns it)
# ---------------------------------------------------------------------------
def test_system_gettext_language_is_ignored(tmp_home, monkeypatch):
    """GNU gettext sets LANGUAGE=en_in:en — config must stay English."""
    from shortforge.config import load_config

    monkeypatch.setenv("LANGUAGE", "en_in:en")   # system locale variable
    cfg = load_config()
    assert cfg.language == "en"


def test_language_shortforge_var_and_locale_normalization(tmp_home,
                                                          monkeypatch):
    from shortforge.config import load_config

    for raw, expected in [
        ("en_in:en", "en"),
        ("hi_IN", "hi"),
        ("ta:ta_LK", "ta"),
        ("EN", "en"),
        ("", "en"),
    ]:
        monkeypatch.setenv("SHORTFORGE_LANGUAGE", raw)
        assert load_config().language == expected, raw


def test_language_from_env_file_beats_system_locale(tmp_home, monkeypatch):
    """LANGUAGE inside .env is honoured even when gettext set the env."""
    from shortforge.config import load_config

    env_file = tmp_home / "lang.env"
    env_file.write_text("LANGUAGE=hi\n", encoding="utf-8")
    monkeypatch.setenv("SHORTFORGE_ENV_FILE", str(env_file))
    monkeypatch.setenv("LANGUAGE", "fr_fr:fr")   # system var must lose
    assert load_config().language == "hi"


def test_invalid_language_still_rejected(tmp_home, monkeypatch):
    from shortforge.config import ConfigError, load_config

    monkeypatch.setenv("SHORTFORGE_LANGUAGE", "fr")
    with pytest.raises(ConfigError, match="LANGUAGE"):
        load_config()


def test_config_accepts_locale_style_language_directly():
    # direct construction (docs, tests, library use) normalizes too
    assert Config(language="en_in:en").language == "en"
    assert Config(language="hi_IN").language == "hi"
