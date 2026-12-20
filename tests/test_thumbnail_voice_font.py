"""Phase 6 (v2.7.0): real thumbnails, language-aware voice search,
Indic font auto-detection."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from shortforge.config import Config

FFMPEG = bool(__import__("shutil").which("ffmpeg"))


def _cand():
    from shortforge.models import RepoCandidate
    return RepoCandidate(
        github_id=1, full_name="example/cool-tool",
        html_url="https://github.com/example/cool-tool",
        description="A tool", stars=1234, language="Python",
    )


# ---------------------------------------------------------------------------
# 6A real thumbnail
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not FFMPEG, reason="ffmpeg not available")
def test_render_thumbnail_e2e(tmp_path):
    from shortforge.capture.thumbnail import render_thumbnail
    from shortforge.config import detect_font_file
    from shortforge.models import RepoAnalysis
    from shortforge.theme import palette

    out = tmp_path / "thumbnail.jpg"
    result = render_thumbnail(
        _cand(), RepoAnalysis(full_name="example/cool-tool", summary="s"),
        out, hook="This tool makes scanning ridiculously easy.",
        colors=palette("dark"), font_file=detect_font_file())
    assert result == out
    assert out.stat().st_size > 1024

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0",
         str(out)],
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout.strip()
    assert probe == "1080,1920"


def test_render_thumbnail_requires_font(tmp_path):
    from shortforge.capture.thumbnail import ThumbnailError, \
        render_thumbnail

    with pytest.raises(ThumbnailError, match="FONT_FILE"):
        render_thumbnail(_cand(), None, tmp_path / "t.jpg",
                         font_file="")


def test_render_thumbnail_requires_ffmpeg(tmp_path, monkeypatch):
    import shortforge.capture.thumbnail as thumb_mod
    from shortforge.capture.thumbnail import ThumbnailError, \
        render_thumbnail

    monkeypatch.setattr(thumb_mod, "find_tool", lambda name: None)
    with pytest.raises(ThumbnailError, match="ffmpeg"):
        render_thumbnail(_cand(), None, tmp_path / "t.jpg",
                         font_file="/fonts/x.ttf")


def test_send_thumbnail_prefers_rendered_image(cfg, db, fake_tg,
                                               delivery, tmp_path):
    out = tmp_path / "job"
    out.mkdir()
    jpg = out / "thumbnail.jpg"
    jpg.write_bytes(b"\xff\xd8\xff" + b"x" * 2048)   # JPEG-ish
    (out / "thumbnail_prompt.txt").write_text("prompt", encoding="utf-8")

    seen: list[str] = []
    fake_tg.on_send = seen.append
    job = {"output_dir": str(out), "full_name": "a/b"}
    msg_id = delivery._send_thumbnail(job)
    assert msg_id
    assert "sendDocument" in seen
    assert "sendMessage" not in seen        # image replaces the prompt


def test_send_thumbnail_falls_back_to_prompt(cfg, db, fake_tg,
                                             delivery, tmp_path):
    out = tmp_path / "job"
    out.mkdir()
    (out / "thumbnail_prompt.txt").write_text("a nice prompt",
                                              encoding="utf-8")
    seen: list[str] = []
    fake_tg.on_send = seen.append
    job = {"output_dir": str(out), "full_name": "a/b"}
    msg_id = delivery._send_thumbnail(job)
    assert msg_id
    assert "sendMessage" in seen
    assert "sendDocument" not in seen


def test_zip_includes_thumbnail_when_present(cfg, tmp_path):
    from shortforge.video.editor import VideoEditor
    import zipfile

    out = tmp_path / "pkg"
    out.mkdir()
    (out / "thumbnail.jpg").write_bytes(b"jpg")
    (out / "script.txt").write_text("s", encoding="utf-8")
    z = VideoEditor(cfg).make_zip(out, [
        out / "script.txt", out / "thumbnail.jpg",
        out / "missing.txt",          # skipped, as before
    ])
    with zipfile.ZipFile(z) as zf:
        names = zf.namelist()
    assert "thumbnail.jpg" in names
    assert "missing.txt" not in names


# ---------------------------------------------------------------------------
# 6B language-aware voice auto-selection
# ---------------------------------------------------------------------------
def _voice_cfg(tmp_path, language: str) -> Config:
    voices = tmp_path / "piper-voices"
    voices.mkdir(exist_ok=True)
    (voices / "en_US-lessac-medium.onnx").write_bytes(b"x")
    (voices / "hi_IN-pratham-medium.onnx").write_bytes(b"x")
    return Config(language=language, tmp_dir=tmp_path)


def test_find_voice_picks_language_match(tmp_path):
    from shortforge.tts.piper_voice import PiperVoice

    cfg = _voice_cfg(tmp_path, "hi")
    voice = PiperVoice(cfg)._find_voice()
    assert Path(voice).name == "hi_IN-pratham-medium.onnx"

    cfg_en = _voice_cfg(tmp_path, "en")
    voice_en = PiperVoice(cfg_en)._find_voice()
    assert Path(voice_en).name == "en_US-lessac-medium.onnx"


def test_find_voice_never_cross_languages(tmp_path):
    """LANGUAGE=ta with only en/hi voices installed must fail honestly
    rather than narrate Tamil through an English voice."""
    from shortforge.tts.piper_voice import PiperVoice

    voices = tmp_path / "piper-voices"
    voices.mkdir(exist_ok=True)
    (voices / "en_US-lessac-medium.onnx").write_bytes(b"x")
    (voices / "hi_IN-pratham-medium.onnx").write_bytes(b"x")

    cfg = Config(language="ta", tmp_dir=tmp_path)
    assert PiperVoice(cfg)._find_voice() == ""


def test_explicit_piper_voice_still_wins(tmp_path):
    from shortforge.tts.piper_voice import PiperVoice

    cfg = _voice_cfg(tmp_path, "en")
    explicit = tmp_path / "piper-voices" / "hi_IN-pratham-medium.onnx"
    cfg2 = Config(language="en", tmp_dir=tmp_path,
                  piper_voice=str(explicit))
    assert PiperVoice(cfg2)._find_voice() == str(explicit)


# ---------------------------------------------------------------------------
# 6C Indic font auto-detection
# ---------------------------------------------------------------------------
def test_detect_font_file_language_preference(tmp_path, monkeypatch):
    import shortforge.config as config_mod

    indic = tmp_path / "indic" / "NotoSansDevanagari-Bold.ttf"
    latin = tmp_path / "latin" / "DejaVuSans-Bold.ttf"
    indic.parent.mkdir()
    latin.parent.mkdir()
    indic.write_bytes(b"font")
    latin.write_bytes(b"font")

    monkeypatch.setattr(config_mod, "INDIC_FONT_CANDIDATES",
                        {"hi": [str(indic)], "ta": []})
    monkeypatch.setattr(config_mod, "FONT_CANDIDATES", [str(latin)])

    # hi prefers the Indic font when present
    assert config_mod.detect_font_file("hi") == str(indic)
    # en ignores Indic candidates entirely
    assert config_mod.detect_font_file("en") == str(latin)
    # ta has no candidate here -> regular chain
    assert config_mod.detect_font_file("ta") == str(latin)


def test_detect_font_file_missing_everything(tmp_path, monkeypatch):
    import shortforge.config as config_mod

    monkeypatch.setattr(config_mod, "INDIC_FONT_CANDIDATES",
                        {"hi": [str(tmp_path / "nope.ttf")]})
    monkeypatch.setattr(config_mod, "FONT_CANDIDATES",
                        [str(tmp_path / "gone.ttf")])
    assert config_mod.detect_font_file("hi") == config_mod.DEFAULT_FONT
