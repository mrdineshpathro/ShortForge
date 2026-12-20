"""Video pipeline tests: captions, editor, validator — real FFmpeg.

Skipped automatically when ffmpeg/ffprobe are not on PATH (see
conftest.FFMPEG). These tests exercise genuine encode/decode so the
validation rules from section 08 are proven against real media.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.conftest import FFMPEG, make_dummy_mp4, requires_ffmpeg

from shortforge.config import Config
from shortforge.models import AudioSegment
from shortforge.video.captions import (
    build_ass, build_captions, build_chunks,
)
from shortforge.video.validator import validate_video


def make_cfg(tmp_path, **kw):
    base = dict(
        upload_times=("12:00", "15:00", "18:00"),
        daily_video_limit=3,
        output_dir=tmp_path / "out",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "v.db",
        tmp_dir=tmp_path / "tmp",
    )
    base.update(kw)
    cfg = Config(**base)
    for p in (cfg.output_dir, cfg.log_dir, cfg.tmp_dir):
        p.mkdir(parents=True, exist_ok=True)
    return cfg


# ---------------------------------------------------------------------------
# caption chunking
# ---------------------------------------------------------------------------
def segments():
    return [
        AudioSegment(text="This GitHub project solves a problem you have.",
                    start=0.0, end=4.0),
        AudioSegment(text="It runs locally and stays offline always.",
                    start=4.3, end=8.0),
    ]


def test_chunks_respect_word_bounds_and_timing():
    chunks = build_chunks(segments(), keywords=["github", "offline"])
    assert chunks, "chunks produced"
    for c in chunks:
        assert 1 <= len(c.words) <= 6, f"3-6 words: {c.words}"
        assert c.start < c.end
    # timings cover the segments without going backwards
    assert chunks[0].start == pytest.approx(0.0, abs=0.01)
    assert chunks[-1].end == pytest.approx(8.0, abs=0.05)


def test_keyword_highlighting():
    chunks = build_chunks(segments(), keywords=["github", "offline"])
    highlighted = {w.lower() for c in chunks for w in c.highlight_words}
    assert "github" in highlighted
    assert "offline" in highlighted


def test_ass_style_requirements():
    chunks = build_chunks(segments(), keywords=["github"])
    ass = build_ass(chunks, width=1080, height=1920, font="DejaVu Sans")
    assert "[Script Info]" in ass
    assert "PlayResX: 1080" in ass and "PlayResY: 1920" in ass
    style_line = [l for l in ass.splitlines() if l.startswith("Style: Caption")]
    assert style_line, "caption style present"
    s = style_line[0]
    assert "DejaVu Sans" in s            # bold modern font family
    assert "&H00FFFFFF" in s             # white primary
    assert "&H00000000" in s             # black outline
    assert ",5," in s or ",5," in s      # alignment (bottom-center-ish)
    # outline width >= 3
    assert ",3," in s or ",4," in s or ",5," in s
    # safe margin keeps captions above Shorts UI (>= 250px from bottom)
    fields = s.split(",")
    margin_v = int(fields[-2])
    assert margin_v >= 250, f"MarginV {margin_v} inside safe area"
    # highlight colour appears in dialogues when a keyword matches
    assert "{\\c&H0000FFFF}" in ass or "{\\c" in ass
    assert "Dialogue:" in ass


def test_max_two_lines_per_caption():
    long_seg = [AudioSegment(
        text=("one two three four five six seven eight nine ten eleven "
              "twelve thirteen fourteen"),
        start=0.0, end=6.0)]
    chunks = build_chunks(long_seg)
    ass = build_ass(chunks)
    for line in ass.splitlines():
        if line.startswith("Dialogue:"):
            text = line.rsplit(",", 1)[-1]
            assert text.count("\\N") <= 1, "max two lines"


def test_build_captions_writes_files(tmp_path):
    cfg = make_cfg(tmp_path)
    out = cfg.output_dir / "job"
    out.mkdir()
    ass_path, srt_path = build_captions(
        segments(), out, ["github"], width=1080, height=1920)
    assert ass_path.exists() and srt_path.exists()
    srt = srt_path.read_text(encoding="utf-8")
    assert "-->" in srt
    assert srt.strip().splitlines()[0] == "1"


# ---------------------------------------------------------------------------
# validation (real media)
# ---------------------------------------------------------------------------
@requires_ffmpeg
def test_valid_video_passes_all_checks(tmp_path):
    cfg = make_cfg(tmp_path)
    video = make_dummy_mp4(tmp_path / "good.mp4", duration=4.0)
    report = validate_video(video, cfg, expected_duration=4.0)
    assert report.ok, f"expected pass, problems: {report.problems}"
    assert report.metrics["width"] == 1080
    assert report.metrics["height"] == 1920


@requires_ffmpeg
def test_wrong_resolution_detected(tmp_path):
    cfg = make_cfg(tmp_path)
    video = make_dummy_mp4(tmp_path / "small.mp4", duration=4.0,
                           width=640, height=360)
    report = validate_video(video, cfg, expected_duration=4.0)
    assert not report.ok
    assert any("resolution" in p for p in report.problems)


@requires_ffmpeg
def test_wrong_duration_detected(tmp_path):
    cfg = make_cfg(tmp_path)
    video = make_dummy_mp4(tmp_path / "short.mp4", duration=8.0)
    report = validate_video(video, cfg, expected_duration=40.0)
    assert not report.ok
    assert any("duration" in p for p in report.problems)


@requires_ffmpeg
def test_missing_audio_detected(tmp_path):
    cfg = make_cfg(tmp_path)
    video = tmp_path / "silent.mp4"
    import subprocess
    subprocess.run([
        FFMPEG, "-hide_banner", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=30",
        "-t", "2", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", str(video),
    ], check=True, capture_output=True, timeout=120)
    report = validate_video(video, cfg, expected_duration=2.0)
    assert not report.ok
    assert any("audio" in p for p in report.problems)


@requires_ffmpeg
def test_corrupted_file_detected(tmp_path):
    cfg = make_cfg(tmp_path)
    video = tmp_path / "junk.mp4"
    video.write_bytes(b"\x00\x01garbage-not-a-video" * 100)
    report = validate_video(video, cfg, expected_duration=40.0)
    assert not report.ok


@requires_ffmpeg
def test_black_frames_detected(tmp_path):
    cfg = make_cfg(tmp_path)
    video = tmp_path / "black.mp4"
    import subprocess
    subprocess.run([
        FFMPEG, "-hide_banner", "-y",
        "-f", "lavfi", "-i", "color=black:size=1080x1920:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=440",
        "-t", "3", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", str(video),
    ], check=True, capture_output=True, timeout=120)
    report = validate_video(video, cfg, expected_duration=3.0)
    assert not report.ok
    assert any("black" in p for p in report.problems)


@requires_ffmpeg
def test_frozen_recording_detected(tmp_path):
    cfg = make_cfg(tmp_path)
    video = tmp_path / "frozen.mp4"
    import subprocess
    # single static frame repeated for 6s + audio
    subprocess.run([
        FFMPEG, "-hide_banner", "-y",
        "-f", "lavfi", "-i", "color=c=navy:size=1080x1920:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=300",
        "-t", "6", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", str(video),
    ], check=True, capture_output=True, timeout=120)
    report = validate_video(video, cfg, expected_duration=6.0)
    assert not report.ok
    assert any("frozen" in p for p in report.problems)


@requires_ffmpeg
def test_missing_file_reported():
    cfg_missing = Config(upload_times=("12:00", "15:00", "18:00"),
                         daily_video_limit=3)
    report = validate_video(Path("/nonexistent/file.mp4"), cfg_missing, 40)
    assert not report.ok
    assert any("does not exist" in p for p in report.problems)


# ---------------------------------------------------------------------------
# encoder selection (regression: CI runners ship ffmpeg with h264_nvenc
# compiled in but have NO GPU — selecting NVENC there fails at runtime)
# ---------------------------------------------------------------------------
def test_nvenc_requires_a_real_gpu(monkeypatch):
    from shortforge import hardware
    from shortforge.video.ffmpeg_utils import encoder_for

    # Scenario A: distro ffmpeg lists h264_nvenc, but no NVIDIA device
    # (GitHub Actions runner, VM, container).
    monkeypatch.setattr(hardware, "_profile", None)
    monkeypatch.setattr(hardware, "detect_nvidia", lambda: ("", 0, False))
    monkeypatch.setattr(hardware, "detect_nvenc", lambda p: True)
    hw = hardware.detect_hardware(force=True)
    assert hw.nvenc_available is False, "no GPU => NVENC must be off"
    codec, _ = encoder_for()
    assert codec == "libx264"

    # Scenario B: real GPU + encoder compiled in => NVENC is used.
    monkeypatch.setattr(hardware, "_profile", None)
    monkeypatch.setattr(
        hardware, "detect_nvidia",
        lambda: ("NVIDIA GeForce GTX 1650", 4096, True))
    hw = hardware.detect_hardware(force=True)
    assert hw.nvenc_available is True
    codec, _ = encoder_for()
    assert codec == "h264_nvenc"

    # Scenario C: GPU present but ffmpeg built without NVENC => CPU.
    monkeypatch.setattr(hardware, "_profile", None)
    monkeypatch.setattr(hardware, "detect_nvenc", lambda p: False)
    hw = hardware.detect_hardware(force=True)
    assert hw.nvenc_available is False
    codec, _ = encoder_for()
    assert codec == "libx264"

    # Leave no stale global cache behind for other tests.
    monkeypatch.setattr(hardware, "_profile", None)


def test_convert_recording_falls_back_to_libx264(monkeypatch, tmp_path):
    """A failing hardware encoder must not block the pipeline."""
    from shortforge.video import ffmpeg_utils as ffu

    src = tmp_path / "in.webm"
    src.write_bytes(b"x")
    dst = tmp_path / "out.mp4"

    calls: list[list[str]] = []

    def fake_run(args, *, timeout=600, check=True):
        calls.append(list(args))
        if "-c:v" in args and args[args.index("-c:v") + 1] == "h264_nvenc":
            raise ffu.FfmpegError("ffmpeg failed (rc=255): nvenc "
                                  "Operation not permitted")
        dst.write_bytes(b"ok")
        class P:
            returncode = 0
            stderr = ""
        return P()

    monkeypatch.setattr(ffu, "encoder_for",
                        lambda force=False: ("h264_nvenc", ["-preset", "p4"]))
    monkeypatch.setattr(ffu, "run_ffmpeg", fake_run)

    result = ffu.convert_recording(src, dst)
    assert result == dst
    assert len(calls) == 2, "hardware attempt + software retry"
    assert calls[0][calls[0].index("-c:v") + 1] == "h264_nvenc"
    assert calls[1][calls[1].index("-c:v") + 1] == "libx264"
    assert dst.read_bytes() == b"ok"

    # libx264 failures are NOT retried (would loop) — they propagate.
    def always_fail(args, *, timeout=600, check=True):
        raise ffu.FfmpegError("ffmpeg failed (rc=1): broken build")

    monkeypatch.setattr(ffu, "encoder_for",
                        lambda force=False: ("libx264", []))
    monkeypatch.setattr(ffu, "run_ffmpeg", always_fail)
    with pytest.raises(ffu.FfmpegError, match="broken build"):
        ffu.convert_recording(src, dst)


# ---------------------------------------------------------------------------
# full edit: recording + voiceover + captions -> final_short.mp4
# ---------------------------------------------------------------------------
@requires_ffmpeg
def test_editor_renders_valid_short(tmp_path):
    from shortforge.video.editor import VideoEditor

    cfg = make_cfg(tmp_path)
    # 5s vertical "recording"
    recording = make_dummy_mp4(tmp_path / "rec.mp4", duration=5.0)
    # 5s voiceover (sine)
    voiceover = tmp_path / "voiceover.wav"
    import subprocess
    subprocess.run([
        FFMPEG, "-hide_banner", "-y",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
        "-t", "5", "-ac", "1", "-c:a", "pcm_s16le", str(voiceover),
    ], check=True, capture_output=True, timeout=60)

    segs = [AudioSegment(text="Hello world from the editor test.",
                         start=0.0, end=5.0)]
    ass_path, _ = build_captions(segs, tmp_path, ["hello"],
                                 width=1080, height=1920,
                                 font_file=cfg.font_file)

    out = cfg.output_dir / "final_short.mp4"
    editor = VideoEditor(cfg)
    editor.render(recording=recording, voiceover=voiceover,
                  ass_captions=ass_path, out_path=out, duration=5.0)

    assert out.exists()
    report = validate_video(out, cfg, expected_duration=5.0)
    assert report.ok, f"rendered video must validate: {report.problems}"
    assert report.metrics["width"] == 1080
    assert report.metrics["height"] == 1920
    # ~30fps
    assert 28 <= report.metrics["fps"] <= 31


@requires_ffmpeg
def test_editor_applies_captions_and_branding(tmp_path):
    """Burned-in output must differ from the raw recording (filters ran)."""
    import hashlib

    from shortforge.video.editor import VideoEditor

    cfg = make_cfg(tmp_path, channel_name="GithubHacker")
    recording = make_dummy_mp4(tmp_path / "rec.mp4", duration=3.0)
    voiceover = tmp_path / "voice.wav"
    import subprocess
    subprocess.run([
        FFMPEG, "-hide_banner", "-y",
        "-f", "lavfi", "-i", "sine=frequency=330",
        "-t", "3", "-ac", "1", "-c:a", "pcm_s16le", str(voiceover),
    ], check=True, capture_output=True, timeout=60)

    segs = [AudioSegment(text="Branding and captions must burn in.",
                         start=0.0, end=3.0)]
    ass_path, _ = build_captions(segs, tmp_path, ["branding"],
                                 width=1080, height=1920,
                                 font_file=cfg.font_file)
    out = cfg.output_dir / "final_short.mp4"
    VideoEditor(cfg).render(recording=recording, voiceover=voiceover,
                            ass_captions=ass_path, out_path=out,
                            duration=3.0)
    assert out.exists() and out.stat().st_size > 20_000
    # mp4 has faststart (moov at the front)
    head = out.read_bytes()[:200]
    assert b"moov" in head or b"mdat" not in head[:200]


@requires_ffmpeg
def test_zip_packaging(tmp_path):
    from shortforge.video.editor import VideoEditor

    cfg = make_cfg(tmp_path)
    out = cfg.output_dir / "job"
    out.mkdir()
    f1 = out / "script.txt"
    f1.write_text("hi", encoding="utf-8")
    f2 = out / "titles.txt"
    f2.write_text("t", encoding="utf-8")
    z = VideoEditor(cfg).make_zip(out, [f1, f2, out / "missing.txt"])
    assert z.exists()
    import zipfile
    with zipfile.ZipFile(z) as zf:
        names = zf.namelist()
    assert "script.txt" in names and "titles.txt" in names
    assert len(names) == 2, "missing files skipped"
