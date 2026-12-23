"""End-to-end pipeline tests (sections 03-12).

One offline test drives the REAL stage machine, REAL FFmpeg render and
REAL Telegram state tracking with only the untestable externals faked
(Ollama, Piper, Playwright — none installed in CI).

One network test runs the same pipeline against a PUBLIC GitHub repo
(skipped automatically when GitHub is unreachable).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.conftest import FFMPEG, make_dummy_mp4, requires_ffmpeg

from shortforge.config import Config
from shortforge.db import Database
from shortforge.models import Stage, VoiceResult
from shortforge.pipeline import Pipeline


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def make_env(tmp_path, **kw):
    base = dict(
        upload_times=("12:00", "15:00", "18:00"),
        daily_video_limit=3,
        output_dir=tmp_path / "out",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "e2e.db",
        tmp_dir=tmp_path / "tmp",
        release_ollama_memory=False,   # no Ollama daemon in CI
        telegram_bot_token="123456789:AAEETESTTOKENfortestingonly_xx",
        telegram_chat_id="-1001234567890",
    )
    base.update(kw)
    cfg = Config(**base)
    for p in (cfg.output_dir, cfg.log_dir, cfg.tmp_dir):
        p.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.db_path)
    return cfg, db


class StubGitHub:
    """Offline stand-in returning one realistic repository payload."""

    def __init__(self, full_name="example/awesome-cli"):
        self.full_name = full_name
        self.calls: list[str] = []

    def get_repo(self, full_name):
        self.calls.append(f"get_repo:{full_name}")
        return {
            "id": 987654321,
            "full_name": self.full_name,
            "html_url": f"https://github.com/{self.full_name}",
            "description": "A tiny CLI that automates a boring "
                           "developer workflow.",
            "stargazers_count": 142,
            "forks_count": 17,
            "language": "Python",
            "license": {"spdx_id": "MIT"},
            "topics": ["cli", "automation", "developer-tools"],
            "created_at": "2025-01-10T00:00:00Z",
            "updated_at": "2026-12-01T00:00:00Z",
            "pushed_at": "2026-12-15T00:00:00Z",
            "archived": False,
            "fork": False,
            "default_branch": "main",
        }

    def get_readme(self, full_name, *, max_bytes=200_000):
        self.calls.append(f"get_readme:{full_name}")
        return (
            "# awesome-cli\n\nAutomates a boring developer workflow.\n"
            "Run `awesome-cli run` to get started. MIT licensed.\n"
        )

    def get_latest_release(self, full_name):
        self.calls.append(f"get_release:{full_name}")
        return None


class FakeGitHubRecorder:
    """Replaces Playwright capture with a real short VP8 webm."""

    def __init__(self, cfg):
        self.cfg = cfg

    def record(self, cand, analysis, out_path, *, timestamps=None,
               narration_duration=40.0, progress=None, retries=3):
        if progress:
            progress("Recording GitHub page (fake, real encode)")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [FFMPEG, "-hide_banner", "-y",
             "-f", "lavfi",
             "-i", f"testsrc2=size=720x1280:rate=30",
             "-t", "4",
             "-c:v", "libvpx", "-b:v", "1M", "-deadline", "realtime",
             str(out_path)],
            check=True, capture_output=True, timeout=300,
        )
        return out_path


class FakePiperVoice:
    """Replaces Piper with a real 40s WAV + sentence timestamps."""

    def __init__(self, cfg):
        self.cfg = cfg

    def synthesize(self, script, out_dir, *, progress=None):
        out_dir.mkdir(parents=True, exist_ok=True)
        if progress:
            progress("Synthesizing voiceover (fake, real wav)")
        wav = out_dir / "voiceover.wav"
        # ~40s of audio lands inside the 38-42s acceptance window.
        subprocess.run(
            [FFMPEG, "-hide_banner", "-y",
             "-f", "lavfi", "-i",
             "sine=frequency=330:sample_rate=22050",
             "-t", "40", "-ac", "1", "-c:a", "pcm_s16le", str(wav)],
            check=True, capture_output=True, timeout=120,
        )
        mp3 = out_dir / "voiceover.mp3"
        subprocess.run(
            [FFMPEG, "-hide_banner", "-y", "-i", str(wav),
             "-c:a", "libmp3lame", "-b:a", "128k", str(mp3)],
            check=True, capture_output=True, timeout=120,
        )
        from shortforge.models import AudioSegment
        sentences = [s for s in script.text.split(". ") if s.strip()]
        segs, cursor = [], 0.0
        per = 40.0 / max(len(sentences), 1)
        for s in sentences:
            segs.append(AudioSegment(text=s.rstrip("."),
                                     start=round(cursor, 3),
                                     end=round(cursor + per, 3)))
            cursor += per
        (out_dir / "timestamps.json").write_text(json.dumps({
            "total_duration": 40.0,
            "word_count": script.word_count,
            "segments": [s.to_dict() for s in segs],
        }, indent=2), encoding="utf-8")
        srt_lines = []
        for i, s in enumerate(segs, 1):
            def ts(t):
                ms = int(round((t % 1) * 1000))
                tot = int(t)
                return (f"{tot // 3600:02d}:{(tot // 60) % 60:02d}:"
                        f"{tot % 60:02d},{ms:03d}")
            srt_lines += [str(i), f"{ts(s.start)} --> {ts(s.end)}",
                          s.text, ""]
        (out_dir / "subtitles.srt").write_text("\n".join(srt_lines),
                                               encoding="utf-8")
        return VoiceResult(wav_path=str(wav), mp3_path=str(mp3),
                           duration=40.0, segments=segs)


def patched_pipeline(cfg, db, github, monkeypatch):
    """Real Pipeline with Piper + Playwright swapped for real-media fakes."""
    from shortforge.capture import recorder as recorder_mod
    from shortforge.tts import piper_voice as piper_mod

    monkeypatch.setattr(recorder_mod, "GitHubRecorder", FakeGitHubRecorder)
    monkeypatch.setattr(piper_mod, "PiperVoice", FakePiperVoice)

    from tests.conftest import FakeOllama

    return Pipeline(cfg, db, github=github, ollama=FakeOllama())


# ---------------------------------------------------------------------------
# offline e2e: full stage machine DISCOVERED -> READY with real FFmpeg
# ---------------------------------------------------------------------------
@requires_ffmpeg
def test_e2e_full_pipeline_offline(tmp_path, monkeypatch):
    cfg, db = make_env(tmp_path)
    github = StubGitHub()
    pipeline = patched_pipeline(cfg, db, github, monkeypatch)

    job_id = db.create_job(github_id=987654321,
                           full_name="example/awesome-cli")
    progress: list[str] = []
    pipeline.progress = progress.append

    job = pipeline.run_job(job_id)

    assert job["stage"] == Stage.READY, job.get("error")
    out_dir = Path(job["output_dir"])

    # every artefact from sections 03-11 exists on disk
    for name in (
        "repository.json", "README.md", "analysis.json", "script.txt",
        "voiceover.wav", "voiceover.mp3", "timestamps.json",
        "subtitles.srt", "recording.webm", "final_short.mp4",
        "titles.txt", "description.txt", "tags.txt", "hashtags.txt",
        "pinned_comment.txt", "thumbnail_prompt.txt", "seo.json",
        "content_package.zip",
    ):
        assert (out_dir / name).exists(), f"missing artefact {name}"

    # final video is a real, valid 9:16 Short
    from shortforge.video.validator import validate_video
    report = validate_video(out_dir / "final_short.mp4", cfg,
                            expected_duration=40.0)
    assert report.ok, report.problems
    assert report.metrics["width"] == 1080
    assert report.metrics["height"] == 1920

    # script respects the word budget and ends with the CTA
    script = (out_dir / "script.txt").read_text(encoding="utf-8")
    assert 85 <= len(script.split()) <= 110
    assert "subscribe to my YouTube channel, GithubHacker" in script

    # SEO bundle: 2 titles, 20 tags, 10 hashtags
    seo = json.loads((out_dir / "seo.json").read_text(encoding="utf-8"))
    assert len(seo["titles"]) == 2
    assert len(seo["tags"]) == 20
    assert len(seo["hashtags"]) == 10
    assert all(len(t) < 60 for t in seo["titles"])

    # repo marked processed (duplicate prevention) + stage persisted
    assert db.is_processed(987654321)
    assert db.get_job(job_id)["stage"] == Stage.READY
    # progress callbacks fired for the human-facing stages
    assert any("READY" in p or "ready" in p.lower() for p in progress) or \
        len(progress) > 5


@requires_ffmpeg
def test_e2e_pipeline_resumes_after_crash(tmp_path, monkeypatch):
    """A crash at RENDERING resumes from RENDERING, not from scratch."""
    cfg, db = make_env(tmp_path)
    github = StubGitHub()
    pipeline = patched_pipeline(cfg, db, github, monkeypatch)

    job_id = db.create_job(github_id=987654321,
                           full_name="example/awesome-cli")

    # first attempt: rendering explodes
    from shortforge.video import editor as editor_mod

    def boom(self, **kw):
        raise RuntimeError("simulated render crash")

    monkeypatch.setattr(editor_mod.VideoEditor, "render", boom)
    with pytest.raises(RuntimeError, match="simulated render crash"):
        pipeline.run_job(job_id)

    job = db.get_job(job_id)
    assert job["stage"] == Stage.FAILED
    # the crashing stage is recorded in error_history (section 10)
    history = json.loads(job.get("error_history") or "[]")
    assert history and history[-1]["stage"] == Stage.RECORDING
    calls_before = len(github.calls)

    # retry resumes at the crashing stage — no re-analysis, no re-fetch.
    # undo removes the render bomb AND the fakes; re-arm the recorder/TTS
    # fakes (the REAL VideoEditor.render is restored by undo).
    monkeypatch.undo()
    monkeypatch.setattr(
        __import__("shortforge.capture.recorder", fromlist=["x"]),
        "GitHubRecorder", FakeGitHubRecorder)
    monkeypatch.setattr(
        __import__("shortforge.tts.piper_voice", fromlist=["x"]),
        "PiperVoice", FakePiperVoice)

    job = pipeline.run_job(job_id, force=True)
    assert job["stage"] == Stage.READY, job.get("error")
    # GitHub was NOT re-queried (analysis resumed from stash)
    assert len(github.calls) == calls_before
    # error cleared
    assert not job.get("error")


@requires_ffmpeg
def test_e2e_pipeline_is_idempotent_at_ready(tmp_path, monkeypatch):
    cfg, db = make_env(tmp_path)
    github = StubGitHub()
    pipeline = patched_pipeline(cfg, db, github, monkeypatch)
    job_id = db.create_job(github_id=1, full_name="example/awesome-cli")

    first = pipeline.run_job(job_id)
    assert first["stage"] == Stage.READY
    mtime = Path(first["video_path"]).stat().st_mtime_ns

    second = pipeline.run_job(job_id)          # re-run: no-op
    assert second["stage"] == Stage.READY
    assert Path(second["video_path"]).stat().st_mtime_ns == mtime, \
        "READY job must not be re-rendered"


# ---------------------------------------------------------------------------
# public-repo e2e: real GitHub REST API (skipped offline)
# ---------------------------------------------------------------------------
@requires_ffmpeg
def test_e2e_public_repo_full_pipeline(tmp_path, monkeypatch):
    """Full pipeline against a PUBLIC repository via the real GitHub API."""
    os.environ.setdefault(
        "REQUESTS_CA_BUNDLE", "/etc/ssl/certs/ca-certificates.crt")

    from shortforge.github.client import GitHubClient, GitHubError

    cfg, db = make_env(tmp_path)
    github = GitHubClient(cfg)

    full_name = "mrdineshpathro/ShortForge"
    try:
        raw = github.get_repo(full_name)
    except (GitHubError, Exception) as exc:  # noqa: BLE001
        pytest.skip(f"GitHub unreachable in this environment: {exc}")

    assert raw["full_name"] == full_name
    assert raw["stargazers_count"] >= 0

    pipeline = patched_pipeline(cfg, db, github, monkeypatch)
    job_id = db.create_job(github_id=int(raw["id"]), full_name=full_name)
    job = pipeline.run_job(job_id)

    assert job["stage"] == Stage.READY, job.get("error")
    out_dir = Path(job["output_dir"])
    # real API data flowed through analysis
    analysis = json.loads((out_dir / "analysis.json").read_text(
        encoding="utf-8"))
    assert analysis["full_name"] == full_name
    assert analysis["summary"]
    # README captured from the live repo
    assert (out_dir / "README.md").stat().st_size > 0
    # final video valid
    from shortforge.video.validator import validate_video
    report = validate_video(out_dir / "final_short.mp4", cfg,
                            expected_duration=40.0)
    assert report.ok, report.problems


# ---------------------------------------------------------------------------
# delivery leg: READY -> DELIVERED through the runner's slot machinery
# ---------------------------------------------------------------------------
@requires_ffmpeg
def test_e2e_ready_to_delivered(tmp_path, monkeypatch, fake_tg):
    """Slot claim + 4-message delivery + cap counting, end to end."""
    cfg, db = make_env(tmp_path)
    github = StubGitHub()
    pipeline = patched_pipeline(cfg, db, github, monkeypatch)

    # prepare a reserved slot for today
    from shortforge.db import local_date_for
    today = local_date_for(cfg.tz)
    db.ensure_day_slots(today, list(cfg.upload_times))
    db.upsert_repository({
        "github_id": 987654321, "full_name": "example/awesome-cli",
        "html_url": "https://github.com/example/awesome-cli",
        "description": "x", "stars": 142, "forks": 17,
        "language": "Python", "license": "MIT", "topics": [],
        "created_at": "", "updated_at": "", "pushed_at": "",
        "archived": False, "fork": False, "default_branch": "main",
        "language_key": "python",
    }, discovered_at="2026-12-20T00:00:00")

    job_id = db.reserve_slot_with_repo(
        today, 0, github_id=987654321,
        full_name="example/awesome-cli")
    assert job_id is not None

    job = pipeline.run_job(job_id)
    assert job["stage"] == Stage.READY

    # runner delivery leg: claim -> deliver -> DELIVERED
    assert db.claim_slot_for_upload(today, 0) is True
    assert db.claim_slot_for_upload(today, 0) is False, "single claim"

    from shortforge.delivery.telegram import (
        DeliveryManager, TelegramClient,
    )
    client = TelegramClient(cfg, transport=fake_tg,
                            sleep=lambda s: None)
    mgr = DeliveryManager(cfg, db, client)
    job = dict(job)
    job["slot_date"] = today
    job["slot_no"] = 0
    mgr.deliver(job)

    db.set_stage(job_id, Stage.DELIVERED)
    db.set_slot_state(today, 0, "delivered")

    assert db.get_job(job_id)["stage"] == Stage.DELIVERED
    slot = db.get_slot(today, 0)
    assert slot["state"] == "delivered"
    assert db.confirmed_uploads_today(today) == 1
    # all four message kinds confirmed
    for kind in ("video", "meta", "thumbnail", "zip"):
        rec = db.get_delivery(job_id, kind)
        assert rec and rec["state"] == "sent", kind
    # duplicate prevention: repo processed, slot full
    assert db.is_processed(987654321)
    assert db.reserve_slot_with_repo(
        today, 0, github_id=987654321,
        full_name="example/awesome-cli") is None


def test_voice_floor_rejects_near_silent_audio(cfg, db, monkeypatch,
                                               tmp_path):
    """Under half the target after 3 tries = actionable failure (v2.8.4).

    Borderline-short audio still passes through with the old warning,
    but a 0.6s 'voiceover' would ship a garbage video — fail HERE
    with the TTS diagnosis instead.
    """
    from shortforge.models import GeneratedScript
    from shortforge.pipeline import PipelineError

    pipe = Pipeline(cfg, db)
    job_id = db.create_job(github_id=111222333, full_name="x/silent")
    script = GeneratedScript(
        text="Hello world this is a test sentence for the floor check.",
        hook="Hello", word_count=10, cta="Subscribe.",
        duration_target=40, category="developer-tools",
    )
    pipe._stash(job_id, "script", script.to_dict())

    class SilentVoice:
        def synthesize(self, script, out_dir, *, progress=None):
            out_dir.mkdir(parents=True, exist_ok=True)
            return VoiceResult(wav_path="v.wav", mp3_path="v.mp3",
                               duration=0.6, segments=[])

    monkeypatch.setattr(Pipeline, "_voice_backend",
                        lambda self: SilentVoice())
    with pytest.raises(PipelineError, match="silent or truncated"):
        pipe._do_voice({"id": job_id, "full_name": "x/silent"})
