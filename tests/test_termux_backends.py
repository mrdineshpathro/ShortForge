"""Termux/Android support (Phase 1): config keys, capture backends,
alternative TTS (espeak / TTS_COMMAND) and platform detection."""

from __future__ import annotations

import dataclasses
import os
import subprocess
import wave
from pathlib import Path

import pytest

from tests.conftest import FFMPEG

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Config: new keys + validation
# ---------------------------------------------------------------------------
def test_config_accepts_espeak_engine():
    from shortforge.config import Config, ConfigError

    Config(tts_engine="espeak")            # valid
    Config(tts_engine="piper")             # still valid
    with pytest.raises(ConfigError):
        Config(tts_engine="banana")


def test_config_tts_command_requires_wav_placeholder():
    from shortforge.config import Config, ConfigError

    with pytest.raises(ConfigError, match="wav"):
        Config(tts_command="ssh pc piper --output-file out.wav")
    Config(tts_command="ssh pc piper --output-file {wav} < {txt}")


def test_config_capture_backend_validation():
    from shortforge.config import Config, ConfigError

    Config(capture_backend="auto")
    Config(capture_backend="cdp",
           playwright_cdp_endpoint="http://10.0.0.2:9222")
    with pytest.raises(ConfigError):
        Config(capture_backend="mirror")
    with pytest.raises(ConfigError, match="PLAYWRIGHT_CDP_ENDPOINT"):
        Config(capture_backend="cdp",
               playwright_cdp_endpoint="10.0.0.2:9222")


def test_resolve_capture_backend():
    from shortforge.config import Config, resolve_capture_backend

    assert resolve_capture_backend(Config()) == "local"
    assert resolve_capture_backend(Config(
        playwright_cdp_endpoint="http://pc:9222")) == "cdp"
    # explicit setting wins over the endpoint heuristic
    assert resolve_capture_backend(Config(
        capture_backend="local",
        playwright_cdp_endpoint="http://pc:9222")) == "local"
    assert resolve_capture_backend(Config(
        capture_backend="cdp")) == "cdp"


def test_detect_font_file_picks_first_existing(tmp_path, monkeypatch):
    import shortforge.config as cfgmod

    missing = tmp_path / "nope.ttf"
    present = tmp_path / "DejaVu.ttf"
    present.write_bytes(b"x")
    monkeypatch.setattr(cfgmod, "FONT_CANDIDATES",
                        [str(missing), str(present)])
    assert cfgmod.detect_font_file() == str(present)

    monkeypatch.setattr(cfgmod, "FONT_CANDIDATES", [str(missing)])
    assert cfgmod.detect_font_file() == cfgmod.DEFAULT_FONT


def test_is_termux_detection(monkeypatch):
    import shortforge.config as cfgmod

    monkeypatch.setenv("PREFIX", "/data/data/com.termux/files/usr")
    assert cfgmod.is_termux() is True
    monkeypatch.setenv("PREFIX", "/usr")
    # sandbox/CI never has the Termux data dir
    assert cfgmod.is_termux() is False


# ---------------------------------------------------------------------------
# Voice: proportional timing, command rendering, espeak end-to-end
# ---------------------------------------------------------------------------
def test_proportional_segments_cover_total_duration():
    from shortforge.tts.alt_voice import proportional_segments

    segs = proportional_segments(["One sentence here.", "Two."], 40.0)
    assert len(segs) == 2
    assert segs[0].start == 0.0
    assert segs[0].end < segs[1].end
    assert segs[-1].end == 40.0
    # boundaries are monotonic and inside the total
    assert 0 < segs[0].end < 40.0
    assert all(s.start <= s.end for s in segs)


def test_render_tts_command_quotes_paths(tmp_path):
    from shortforge.tts.alt_voice import render_tts_command

    wav = tmp_path / "my out.wav"
    txt = tmp_path / "script.txt"
    rendered = render_tts_command(
        "ssh pc piper --output-file {wav} < {txt}", wav, txt)
    import shlex
    assert shlex.quote(str(wav)) in rendered   # spaces safely quoted
    assert shlex.quote(str(txt)) in rendered
    with pytest.raises(ValueError, match="wav"):
        render_tts_command("just say it", wav, txt)


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg/ffprobe not available")
def test_alt_voice_espeak_end_to_end(tmp_path, monkeypatch, cfg):
    """Fake espeak-ng on PATH + real ffmpeg -> full output contract."""
    from shortforge.models import GeneratedScript
    from shortforge.tts.alt_voice import AltVoice

    # fake espeak-ng: writes a valid 1-second mono WAV
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "espeak-ng"
    fake.write_text(
        "#!/bin/sh\n"
        "out=''\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in -w) out=\"$2\"; shift 2;; *) shift;; esac\n"
        "done\n"
        f"exec {os.sys.executable} - \"$out\" <<'PY'\n"
        "import sys, wave\n"
        "with wave.open(sys.argv[1], 'w') as w:\n"
        "    w.setnchannels(1); w.setsampwidth(2); w.setframerate(22050)\n"
        "    w.writeframes(b'\\x00\\x00' * 22050)\n"
        "PY\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    voice = AltVoice(dataclasses.replace(cfg, tts_engine="espeak"))
    assert voice.available

    script = GeneratedScript(
        text="Hello world. This is a short test.",
        hook="Hello world.", word_count=7, cta="Subscribe.",
        duration_target=40, category="developer-tools",
    )
    out_dir = tmp_path / "out"
    result = voice.synthesize(script, out_dir)

    assert result.duration == pytest.approx(1.0, abs=0.2)
    assert Path(result.wav_path).is_file()
    assert Path(result.mp3_path).is_file()
    assert (out_dir / "timestamps.json").is_file()
    srt = (out_dir / "subtitles.srt").read_text(encoding="utf-8")
    assert "Hello world." in srt and "short test." in srt
    # proportional segments end exactly at the measured duration
    assert result.segments[-1].end == pytest.approx(result.duration,
                                                    abs=0.01)
    import json
    stamps = json.loads((out_dir / "timestamps.json").read_text())
    assert stamps.get("approximate") is True


# ---------------------------------------------------------------------------
# Pipeline backend selection + recorder dispatch
# ---------------------------------------------------------------------------
def test_pipeline_voice_backend_selection(cfg, db):
    from shortforge.pipeline import Pipeline
    from shortforge.tts.alt_voice import AltVoice
    from shortforge.tts.piper_voice import PiperVoice

    pipe = Pipeline(cfg, db)
    assert isinstance(pipe._voice_backend(), PiperVoice)
    assert isinstance(
        Pipeline(dataclasses.replace(cfg, tts_engine="espeak"),
                 db)._voice_backend(),
        AltVoice,
    )
    assert isinstance(
        Pipeline(dataclasses.replace(
            cfg, tts_command="ssh pc piper --output-file {wav} < {txt}"),
            db)._voice_backend(),
        AltVoice,
    )


def test_recorder_dispatches_to_cdp(cfg, monkeypatch, tmp_path):
    from shortforge.capture.recorder import GitHubRecorder

    cdp_cfg = dataclasses.replace(
        cfg, capture_backend="cdp",
        playwright_cdp_endpoint="http://10.0.0.2:9222")
    rec = GitHubRecorder(cdp_cfg)
    called = {}

    def fake_cdp(cand, analysis, out_path, **kw):
        called["cdp"] = True
        return out_path

    monkeypatch.setattr(rec, "_record_cdp", fake_cdp)
    out = tmp_path / "rec.webm"
    got = rec._record_once(None, None, out, timestamps=None,
                           narration_duration=40.0, progress=None)
    assert called.get("cdp") and got == out


def test_recorder_dispatches_to_local(cfg, monkeypatch, tmp_path):
    from shortforge.capture.recorder import GitHubRecorder

    rec = GitHubRecorder(cfg)   # auto, no endpoint -> local
    called = {}

    def fake_local(cand, analysis, out_path, **kw):
        called["local"] = True
        return out_path

    monkeypatch.setattr(rec, "_record_local", fake_local)
    out = tmp_path / "rec.webm"
    got = rec._record_once(None, None, out, timestamps=None,
                           narration_duration=40.0, progress=None)
    assert called.get("local") and got == out


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg/ffprobe not available")
def test_assemble_screencast_frames(tmp_path):
    """Variable-timing JPEG frames -> fixed 30fps webm (CDP path)."""
    from shortforge.capture.recorder import GitHubRecorder
    from shortforge.hardware import find_tool

    ffmpeg = find_tool("ffmpeg")
    probe = find_tool("ffprobe")
    jpg = tmp_path / "one.jpg"
    subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "color=c=black:s=128x128:d=1",
         "-frames:v", "1", str(jpg)],
        capture_output=True, timeout=60, check=True,
    )
    data = jpg.read_bytes()
    frames = [(i * 0.1, data) for i in range(12)]  # ~1.2s of frames

    out = tmp_path / "recording.webm"
    result = GitHubRecorder._assemble_frames(frames, out)
    assert result == out and out.stat().st_size > 1024

    dur = subprocess.run(
        [probe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(out)],
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout.strip()
    assert float(dur) > 0.5


# ---------------------------------------------------------------------------
# Shell scripts stay valid
# ---------------------------------------------------------------------------
def test_install_and_termux_scripts_parse():
    subprocess.run(["bash", "-n", str(ROOT / "install.sh")],
                   check=True, capture_output=True, timeout=30)
    subprocess.run(["sh", "-n", str(ROOT / "termux" / "shortforge.run")],
                   check=True, capture_output=True, timeout=30)
    subprocess.run(["bash", "-n",
                    str(ROOT / "termux" / "proot-setup.sh")],
                   check=True, capture_output=True, timeout=30)


# ---------------------------------------------------------------------------
# Phase 2: card backend, proot script, watchdog
# ---------------------------------------------------------------------------
def test_config_accepts_card_backend():
    from shortforge.config import Config, ConfigError, \
        resolve_capture_backend

    assert Config(capture_backend="card").capture_backend == "card"
    assert resolve_capture_backend(Config(
        capture_backend="card")) == "card"
    # auto NEVER picks card (offline preview is opt-in only)
    assert resolve_capture_backend(Config()) == "local"
    assert resolve_capture_backend(Config(
        playwright_cdp_endpoint="http://pc:9222")) == "cdp"
    with pytest.raises(ConfigError):
        Config(capture_backend="poster")


def test_recorder_dispatches_to_card(cfg, monkeypatch, tmp_path):
    from shortforge.capture.recorder import GitHubRecorder

    card_cfg = dataclasses.replace(cfg, capture_backend="card")
    rec = GitHubRecorder(card_cfg)
    called = {}

    def fake_card(cand, analysis, out_path, **kw):
        called["card"] = True
        return out_path

    monkeypatch.setattr(rec, "_record_card", fake_card)
    out = tmp_path / "rec.webm"
    got = rec._record_once(None, None, out, timestamps=None,
                           narration_duration=40.0, progress=None)
    assert called.get("card") and got == out


def test_wrap_text_limits_and_truncates():
    from shortforge.capture.card_renderer import wrap_text

    lines = wrap_text("word " * 40, width=20, max_lines=3)
    assert len(lines) <= 3
    assert all(len(line) <= 25 for line in lines)
    assert wrap_text("") == []
    short = wrap_text("tiny description", width=30, max_lines=4)
    assert short == ["tiny description"]


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg/ffprobe not available")
def test_build_card_e2e(tmp_path):
    """Metadata card -> real 1080x1920 webm the pipeline can consume."""
    from shortforge.capture.card_renderer import build_card
    from shortforge.config import detect_font_file
    from shortforge.hardware import find_tool
    from shortforge.models import RepoAnalysis, RepoCandidate

    cand = RepoCandidate(
        github_id=42, full_name="example/cool-tool",
        html_url="https://github.com/example/cool-tool",
        description="A tool that does many useful things for developers "
                    "who care about security and speed every day.",
        stars=1234, language="Python",
        topics=["security", "cli", "python", "automation"],
    )
    analysis = RepoAnalysis(
        full_name="example/cool-tool",
        summary="Cool Tool scans dependencies and reports known issues "
                "locally without sending data anywhere.",
    )
    out = tmp_path / "recording.webm"
    result = build_card(cand, analysis, out, duration=3.0,
                        font_file=detect_font_file())
    assert result == out and out.stat().st_size > 1024

    probe = find_tool("ffprobe")
    dur = subprocess.run(
        [probe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(out)],
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout.strip()
    assert 2.0 <= float(dur) <= 4.0


def test_watchdog_quiet_when_running(cfg, monkeypatch):
    import shortforge.cli as cli
    from argparse import Namespace
    from shortforge.update.updater import ProcessLock

    monkeypatch.setattr(cli, "_scheduler_running", lambda: True)

    def must_not_restart(_cfg):
        raise AssertionError("watchdog must not restart a live scheduler")

    monkeypatch.setattr(cli, "_restart_scheduler", must_not_restart)
    assert cli.cmd_watchdog(Namespace(check=False)) == 0


def test_watchdog_restarts_when_down(cfg, monkeypatch):
    import shortforge.cli as cli
    from argparse import Namespace

    monkeypatch.setattr(cli, "_scheduler_running", lambda: False)
    restarted = {}
    monkeypatch.setattr(
        cli, "_restart_scheduler",
        lambda c: restarted.setdefault("yes", True) or True)
    assert cli.cmd_watchdog(Namespace(check=False)) == 0
    assert restarted.get("yes")


def test_watchdog_check_exit_codes(cfg, monkeypatch):
    import shortforge.cli as cli
    from argparse import Namespace

    monkeypatch.setattr(cli, "_scheduler_running", lambda: True)
    assert cli.cmd_watchdog(Namespace(check=True)) == 0
    monkeypatch.setattr(cli, "_scheduler_running", lambda: False)
    assert cli.cmd_watchdog(Namespace(check=True)) == 3


def test_watchdog_lock_probe_reflects_real_lock(cfg):
    """The probe must agree with the actual ProcessLock state."""
    import shortforge.cli as cli
    from shortforge.update.updater import ProcessLock

    lock = ProcessLock()
    assert lock.acquire()          # simulate a live scheduler
    try:
        assert cli._scheduler_running() is True
    finally:
        lock.release()
    assert cli._scheduler_running() is False


def test_watchdog_is_launcher_offline_command():
    """Must never take the launcher's process lock (deadlock)."""
    import shortforge_launcher as launcher

    assert "watchdog" in launcher.OFFLINE_COMMANDS
    command, is_job = launcher._classify(["watchdog", "--check"])
    assert command == "watchdog" and is_job is False


# ---------------------------------------------------------------------------
# Missing-browser auto-repair (v2.8.4): 'Executable doesn't exist …' is
# deterministic — installing once beats blindly retrying 3× into the wall.
# ---------------------------------------------------------------------------
_MISSING_MSG = (
    "BrowserType.launch: Executable doesn't exist at "
    "/home/u/.cache/ms-playwright/chromium_headless_shell-1260/"
    "chrome-headless-shell-linux64/chrome-headless-shell\n"
    "Looks like Playwright was just installed or updated.\n"
    "Please run the following command to download new browsers:\n"
    "    playwright install"
)


def test_record_auto_installs_missing_browser_then_retries(
        cfg, monkeypatch, tmp_path):
    from shortforge.capture.recorder import GitHubRecorder

    rec = GitHubRecorder(cfg)
    state = {"once": 0, "install": 0}

    def fake_once(self, cand, analysis, out_path, **kw):
        state["once"] += 1
        if state["once"] == 1:
            raise RuntimeError(_MISSING_MSG)
        return out_path

    def fake_install(progress=None):
        state["install"] += 1

    monkeypatch.setattr(GitHubRecorder, "_record_once", fake_once)
    monkeypatch.setattr(GitHubRecorder, "_install_browser",
                        staticmethod(fake_install))
    out = tmp_path / "rec.webm"
    got = rec.record(None, None, out, retries=3)
    assert got == out
    assert state == {"once": 2, "install": 1}   # one repair, then success


def test_record_does_not_install_for_ordinary_errors(cfg, monkeypatch,
                                                     tmp_path):
    from shortforge.capture import recorder as rec_mod
    from shortforge.capture.recorder import GitHubRecorder, RecorderError

    rec = GitHubRecorder(cfg)
    state = {"install": 0}

    def boom_once(self, cand, analysis, out_path, **kw):
        raise ValueError("network down")

    def fake_install(progress=None):
        state["install"] += 1

    monkeypatch.setattr(GitHubRecorder, "_record_once", boom_once)
    monkeypatch.setattr(GitHubRecorder, "_install_browser",
                        staticmethod(fake_install))
    monkeypatch.setattr(rec_mod.time, "sleep", lambda s: None)
    with pytest.raises(RecorderError, match="after 3 attempts"):
        rec.record(None, None, tmp_path / "rec.webm", retries=3)
    assert state["install"] == 0            # never installs for other errors


def test_record_install_failure_gives_actionable_guidance(
        cfg, monkeypatch, tmp_path):
    from shortforge.capture.recorder import GitHubRecorder, RecorderError

    rec = GitHubRecorder(cfg)

    def boom_once(self, cand, analysis, out_path, **kw):
        raise RuntimeError(_MISSING_MSG)

    def boom_install(progress=None):
        raise RecorderError(
            "Playwright browser install failed. Run manually … "
            "or set CAPTURE_BACKEND=card for offline rendering.")

    monkeypatch.setattr(GitHubRecorder, "_record_once", boom_once)
    monkeypatch.setattr(GitHubRecorder, "_install_browser",
                        staticmethod(boom_install))
    with pytest.raises(RecorderError, match="CAPTURE_BACKEND=card"):
        rec.record(None, None, tmp_path / "rec.webm", retries=3)


# ---------------------------------------------------------------------------
# Near-silent piper output must fail HERE with guidance, not ship a
# video whose "voiceover" is 0.6s of silence.
# ---------------------------------------------------------------------------
def test_piper_rejects_near_silent_sentence(cfg, monkeypatch, tmp_path):
    """No espeak fallback available → the error must name the fix."""
    import wave

    from shortforge.models import GeneratedScript
    from shortforge.tts.piper_voice import PiperVoice

    voice = PiperVoice(cfg)
    voice.piper = "/usr/bin/fake-piper"     # make `available` truthy
    voice.voice = "/fake/voice.onnx"

    def fake_piper(self, text, out_wav):
        with wave.open(str(out_wav), "w") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            w.writeframes(b"\x00\x00" * 1102)   # 0.05s of silence

    monkeypatch.setattr(PiperVoice, "_run_piper", fake_piper)
    monkeypatch.setattr(PiperVoice, "_espeak_fallback",
                        lambda self: None)

    script = GeneratedScript(
        text="Hello world. Second sentence here.",
        hook="Hello", word_count=6, cta="Subscribe.",
        duration_target=40, category="developer-tools",
    )
    with pytest.raises(RuntimeError, match="wrote silence"):
        voice.synthesize(script, tmp_path / "out")


def test_piper_silent_falls_back_to_espeak(cfg, monkeypatch, tmp_path):
    """Broken phonemizer + espeak-ng present → the video still ships."""
    import os
    import wave

    from shortforge.models import GeneratedScript
    from shortforge.tts.alt_voice import AltVoice
    from shortforge.tts.piper_voice import PiperVoice

    voice = PiperVoice(cfg)
    voice.piper = "/usr/bin/fake-piper"
    voice.voice = "/fake/voice.onnx"

    def fake_piper(self, text, out_wav):
        with wave.open(str(out_wav), "w") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            w.writeframes(b"\x00\x00" * 1102)   # digital silence

    monkeypatch.setattr(PiperVoice, "_run_piper", fake_piper)

    # fake espeak-ng: writes a valid 1-second mono WAV
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "espeak-ng"
    fake.write_text(
        "#!/bin/sh\n"
        "out=''\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in -w) out=\"$2\"; shift 2;; *) shift;; esac\n"
        "done\n"
        f"exec {os.sys.executable} - \"$out\" <<'PY'\n"
        "import sys, wave\n"
        "with wave.open(sys.argv[1], 'w') as w:\n"
        "    w.setnchannels(1); w.setsampwidth(2); w.setframerate(22050)\n"
        "    w.writeframes(b'\\x00\\x00' * 22050)\n"
        "PY\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setattr(AltVoice, "_espeak_bin",
                        staticmethod(lambda: str(fake)))

    script = GeneratedScript(
        text="Hello world. Second sentence here.",
        hook="Hello", word_count=6, cta="Subscribe.",
        duration_target=40, category="developer-tools",
    )
    result = voice.synthesize(script, tmp_path / "out")
    assert Path(result.wav_path).is_file()
    assert result.duration == pytest.approx(1.0, abs=0.2)


def test_wav_peak_separates_silence_from_speech(tmp_path):
    """Duration alone missed silent piper output — amplitude catches it."""
    import math
    import struct
    import wave

    from shortforge.tts.piper_voice import PiperVoice

    def write(path, samples):
        with wave.open(str(path), "w") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            w.writeframes(b"".join(struct.pack("<h", s) for s in samples))

    silent = tmp_path / "silence.wav"
    write(silent, [0] * 22050)          # 1s of digital silence
    speech = tmp_path / "speech.wav"
    write(speech, [
        int(0.4 * 32767 * math.sin(2 * math.pi * 440 * i / 22050))
        for i in range(22050)
    ])

    assert PiperVoice.wav_peak(silent) < 0.01
    assert PiperVoice.wav_peak(speech) > 0.3
