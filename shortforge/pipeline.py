"""End-to-end pipeline: resume-safe stage machine (sections 03-12).

Stage flow:
  DISCOVERED -> ANALYZING -> SCRIPT_GENERATED -> VOICE_GENERATED ->
  RECORDING -> RENDERING -> VALIDATING -> READY -> UPLOADING -> DELIVERED
  (any stage may jump to FAILED with error history + retry count)

Every stage persists its output under output/<owner>--<repo>/ and the
job row records the last successful stage, so interrupted runs resume.
"""

from __future__ import annotations

import json
import logging
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from .config import Config
from .db import Database
from .models import (
    GeneratedScript, RepoAnalysis, RepoCandidate, SeoBundle, Stage,
    VoiceResult,
)
from .hardware import (
    assert_disk_space, cleanup_temp, detect_hardware, heavy_stage,
    release_ollama_memory,
)

log = logging.getLogger("shortforge.pipeline")

ProgressFn = Callable[[str], None]


class PipelineError(RuntimeError):
    pass


class Pipeline:
    def __init__(self, cfg: Config, db: Database, *,
                 github=None, ollama=None, progress: ProgressFn | None = None):
        self.cfg = cfg
        self.db = db
        self.progress = progress or (lambda msg: None)
        # lazily constructed so `doctor`-style commands don't need them
        self._github = github
        self._ollama = ollama

    # ------------------------------------------------------------------
    @property
    def github(self):
        if self._github is None:
            from .github.client import GitHubClient
            self._github = GitHubClient(self.cfg)
        return self._github

    @property
    def ollama(self):
        if self._ollama is None:
            from .ai.ollama import OllamaClient
            self._ollama = OllamaClient(self.cfg)
        return self._ollama

    # ------------------------------------------------------------------
    def run_job(self, job_id: int, *, force: bool = False,
                skip_upload: bool = True) -> dict[str, Any]:
        """Run/resume a job through all stages up to READY (or DELIVERED
        when skip_upload=False and the job has slot metadata)."""
        job = self.db.get_job(job_id)
        if job is None:
            raise PipelineError(f"Job {job_id} not found")

        if job["stage"] == Stage.FAILED:
            if not force:
                raise PipelineError(
                    f"Job {job_id} previously failed: {job['error']}"
                )
            resume = self.db.reset_for_retry(job_id)
            self.progress(f"[{job['full_name']}] retry from {resume}")
            job = self.db.get_job(job_id)

        try:
            while True:
                stage = job["stage"]
                if stage in (Stage.DELIVERED, Stage.READY, Stage.UPLOADING):
                    # Upload is orchestrated by the runner/delivery layer.
                    return job
                if stage == Stage.FAILED and not force:
                    raise PipelineError(
                        f"Job {job_id} previously failed: {job['error']}"
                    )

                handler = self._stage_handler(stage)
                if handler is None:
                    raise PipelineError(f"Unknown stage {stage!r}")

                self.progress(f"[{job['full_name']}] {stage} -> next stage")
                handler(job)
                job = self.db.get_job(job_id)
                if job is None:
                    raise PipelineError(f"Job {job_id} vanished mid-run")
        except Exception as exc:
            # Persist failure with history; retry_count increments.
            self.db.set_stage(job_id, Stage.FAILED, error=str(exc)[:1500],
                              error_stage=job.get("stage"))
            log.error("Job %s failed at %s: %s",
                      job_id, job.get("stage"), exc)
            raise

    def _stage_handler(self, stage: str):
        return {
            Stage.DISCOVERED: self._do_analyze,
            Stage.ANALYZING: self._do_script,
            Stage.SCRIPT_GENERATED: self._do_voice,
            Stage.VOICE_GENERATED: self._do_recording,
            Stage.RECORDING: self._do_render,
            Stage.RENDERING: self._do_validate,
            Stage.VALIDATING: self._do_ready,
        }.get(stage)

    # ------------------------------------------------------------------
    # output directory helpers
    # ------------------------------------------------------------------
    @staticmethod
    def output_dir_for(cfg: Config, full_name: str) -> Path:
        safe = full_name.replace("/", "--")
        return cfg.output_dir / safe

    # ------------------------------------------------------------------
    def _do_analyze(self, job: dict[str, Any]) -> None:
        from .ai.analysis import run_analysis

        job_id = int(job["id"])
        # NOTE: stage is only advanced AFTER the work completes so a crash
        # mid-analysis resumes from DISCOVERED, not from script generation.
        assert_disk_space(self.cfg.output_dir, 2.0)

        full_name = job["full_name"]
        raw = self.github.get_repo(full_name)
        cand = self._candidate_from_api(raw)
        self.db.upsert_repository(
            cand.to_dict(),
            discovered_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
        )

        out_dir = self.output_dir_for(self.cfg, full_name)
        out_dir.mkdir(parents=True, exist_ok=True)

        facts, analysis = run_analysis(self.cfg, self.github, self.ollama, cand)

        (out_dir / "repository.json").write_text(
            json.dumps(raw, indent=2, ensure_ascii=False)[:500_000],
            encoding="utf-8",
        )
        if facts.get("readme"):
            (out_dir / "README.md").write_text(
                facts["readme"], encoding="utf-8"
            )
        (out_dir / "analysis.json").write_text(
            json.dumps(analysis.to_dict(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        self._stash(job_id, "analysis", analysis.to_dict())
        self._stash(job_id, "candidate", cand.to_dict())
        self.db.set_stage(job_id, Stage.ANALYZING, output_dir=str(out_dir))

    def _do_script(self, job: dict[str, Any]) -> None:
        from .ai.script_gen import generate_script, recent_hook_openings

        job_id = int(job["id"])
        analysis = RepoAnalysis.from_dict(self._load(job_id, "analysis") or {})
        if not analysis.full_name:
            raise PipelineError("Missing analysis — rerun from DISCOVERED")

        recent = [
            j["script"] for j in self.db.all_jobs()
            if j.get("script") and j["id"] != job_id
        ]
        script: GeneratedScript = generate_script(
            self.cfg, self.ollama, analysis,
            recent_hooks=recent_hook_openings(recent),
        )
        out_dir = self.output_dir_for(self.cfg, job["full_name"])
        (out_dir / "script.txt").write_text(script.text, encoding="utf-8")
        self._stash(job_id, "script", script.to_dict())
        self.db.set_stage(job_id, Stage.SCRIPT_GENERATED,
                          script=script.text, output_dir=str(out_dir))

    def _voice_backend(self):
        """Piper by default; espeak/TTS_COMMAND on platforms where the
        Piper phonemizer cannot install (Termux) or for LAN setups."""
        from .tts.piper_voice import PiperVoice

        if self.cfg.tts_command.strip() or self.cfg.tts_engine == "espeak":
            from .tts.alt_voice import AltVoice
            return AltVoice(self.cfg)
        return PiperVoice(self.cfg)

    def _do_voice(self, job: dict[str, Any]) -> None:
        from .tts.piper_voice import duration_ok

        job_id = int(job["id"])
        script_data = self._load(job_id, "script") or {}
        script = GeneratedScript(
            text=script_data.get("text", ""),
            hook=script_data.get("hook", ""),
            word_count=script_data.get("word_count", 0),
            cta=script_data.get("cta", ""),
            duration_target=script_data.get("duration_target",
                                            self.cfg.video_duration),
            category=script_data.get("category", "developer-tools"),
        )
        if not script.text:
            raise PipelineError("Empty script — cannot synthesize voice")

        out_dir = self.output_dir_for(self.cfg, job["full_name"])
        voice = self._voice_backend()

        result: VoiceResult | None = None
        attempts = 0
        while attempts < 3:
            attempts += 1
            self.progress(f"Synthesizing voiceover (attempt {attempts})")
            result = voice.synthesize(
                script, out_dir, progress=self.progress
            )
            if duration_ok(result.duration, script.duration_target):
                break
            if attempts >= 3:
                if result.duration < script.duration_target * 0.5:
                    # Borderline-short audio is accepted below, but a
                    # near-silent voice would produce a garbage video
                    # (and a confusing failure later) — stop here with
                    # an actionable cause instead.
                    raise PipelineError(
                        f"Voice duration {result.duration:.1f}s is under "
                        f"half the {script.duration_target}s target — TTS "
                        "output is silent or truncated. Run "
                        "`shortforge doctor` and check the TTS row "
                        "(PIPER_VOICE must match your LANGUAGE)."
                    )
                log.warning(
                    "Voice duration %.1fs still outside 38-42s after "
                    "%d attempts — accepting.", result.duration, attempts,
                )
                break
            # Rewrite the script for length (section 05).
            self.progress(
                f"Duration {result.duration:.1f}s outside 38-42s — "
                "rewriting script"
            )
            script = self._rewrite_for_duration(script, result.duration)
            (out_dir / "script.txt").write_text(script.text, encoding="utf-8")
            self._stash(job_id, "script", script.to_dict())

        assert result is not None
        self._stash(job_id, "voice", result.to_dict())
        self.db.set_stage(job_id, Stage.VOICE_GENERATED)

    def _rewrite_for_duration(self, script: GeneratedScript,
                              actual: float) -> GeneratedScript:
        from .ai.script_gen import (
            _clean_spoken,
            count_words,
            language_name,
            language_note,
        )

        direction = "shorter" if actual > 42 else "longer"
        prompt = (
            f"This script currently speaks for {actual:.1f} seconds "
            f"(target 38-42s, {script.word_count} words). Rewrite it "
            f"{direction}: same structure, same verbatim CTA, no "
            "markdown/emoji/URLs, only facts from these claims:\n"
            + "\n".join(f"- {c}" for c in (script.cta and [script.cta] or []))
            + f"\nWrite in {language_name(self.cfg)}."
            + language_note(self.cfg)
        )
        try:
            data = self.ollama.generate_json(
                prompt
                + "\n\nPrevious script:\n" + script.text
                + '\n\nReturn JSON {"script": "..."} with the full '
                  "rewritten spoken text.",
                schema={"script": ["str", 40]},
                system="You rewrite spoken video scripts to hit a precise "
                       "duration while keeping facts and the CTA.",
                temperature=0.6, num_predict=700,
            )
            text = _clean_spoken(data.get("script", ""))
            if text and count_words(text) >= 50:
                if script.cta and script.cta.lower() not in text.lower():
                    text = text.rstrip() + " " + script.cta
                script.text = text
                script.word_count = count_words(text)
        except Exception as exc:  # noqa: BLE001
            log.warning("Duration rewrite failed (%s); keeping script.", exc)
        return script

    def _do_recording(self, job: dict[str, Any]) -> None:
        from .capture.recorder import GitHubRecorder

        job_id = int(job["id"])
        cand_data = self._load(job_id, "candidate") or {}
        analysis = RepoAnalysis.from_dict(self._load(job_id, "analysis") or {})
        cand = self._candidate_from_dict(cand_data)
        voice = self._load(job_id, "voice") or {}
        duration = float(voice.get("duration", self.cfg.video_duration))

        out_dir = self.output_dir_for(self.cfg, job["full_name"])
        timestamps = None
        ts_file = out_dir / "timestamps.json"
        if ts_file.exists():
            try:
                timestamps = json.loads(
                    ts_file.read_text(encoding="utf-8")
                ).get("segments", [])
            except ValueError:
                timestamps = None

        with heavy_stage():
            release_ollama_memory(self.cfg)
            recorder = GitHubRecorder(self.cfg)
            webm = out_dir / "recording.webm"
            recorder.record(
                cand, analysis, webm,
                timestamps=timestamps,
                narration_duration=duration,
                progress=self.progress,
            )
        self.db.set_stage(job_id, Stage.RECORDING)

    def _do_render(self, job: dict[str, Any]) -> None:
        from .tts.piper_voice import PiperVoice
        from .video.captions import build_captions
        from .video.editor import VideoEditor
        from .video.ffmpeg_utils import convert_recording

        job_id = int(job["id"])
        out_dir = self.output_dir_for(self.cfg, job["full_name"])
        analysis = RepoAnalysis.from_dict(self._load(job_id, "analysis") or {})
        voice = self._load(job_id, "voice") or {}
        duration = float(voice.get("duration", self.cfg.video_duration))

        with heavy_stage():
            self.progress("Normalising recording")
            webm = out_dir / "recording.webm"
            if not webm.exists():
                raise PipelineError(f"Recording missing: {webm}")
            mp4_rec = out_dir / "recording_norm.mp4"
            convert_recording(
                webm, mp4_rec, fps=self.cfg.video_fps,
                width=self.cfg.video_width, height=self.cfg.video_height,
            )

            self.progress("Building animated captions")
            voiceover = out_dir / "voiceover.wav"
            segments = []
            ts_file = out_dir / "timestamps.json"
            if ts_file.exists():
                from .models import AudioSegment
                raw = json.loads(ts_file.read_text(encoding="utf-8"))
                segments = [
                    AudioSegment(text=s["text"], start=s["start"],
                                 end=s["end"])
                    for s in raw.get("segments", [])
                ]
            highlight = "green" if analysis.category in ("ai", "hardware") \
                else "yellow"
            from .theme import palette as theme_palette
            ass_path, srt_path = build_captions(
                segments, out_dir, analysis.key_terms,
                width=self.cfg.video_width, height=self.cfg.video_height,
                font_file=self.cfg.font_file, highlight=highlight,
                colors=theme_palette(self.cfg.theme,
                                     self.cfg.accent_color),
            )

            final = out_dir / "final_short.mp4"
            editor = VideoEditor(self.cfg)
            editor.render(
                recording=mp4_rec, voiceover=voiceover,
                ass_captions=ass_path, out_path=final,
                duration=duration, progress=self.progress,
            )
        self.db.set_stage(job_id, Stage.RENDERING, video_path=str(final))

    def _do_validate(self, job: dict[str, Any]) -> None:
        # Render already validates; this stage re-checks after any
        # manual intervention and marks VALIDATING complete.
        from .video.ffmpeg_utils import probe
        from .video.validator import validate_video

        job_id = int(job["id"])
        final = Path(job["video_path"] or "")
        if not final.exists():
            out_dir = self.output_dir_for(self.cfg, job["full_name"])
            final = out_dir / "final_short.mp4"
        voice = self._load(job_id, "voice") or {}
        expected = float(voice.get("duration", self.cfg.video_duration))
        report = validate_video(final, self.cfg, expected)
        if not report.ok:
            raise PipelineError(
                "Validation failed: " + "; ".join(report.problems)
            )
        self.db.set_stage(job_id, Stage.VALIDATING, video_path=str(final))

    def _do_ready(self, job: dict[str, Any]) -> None:
        """Write SEO artefacts + zip; job becomes READY."""
        from .ai.seo import generate_seo_bundle, generate_thumbnail_prompt

        job_id = int(job["id"])
        analysis = RepoAnalysis.from_dict(self._load(job_id, "analysis") or {})
        script_data = self._load(job_id, "script") or {}
        out_dir = self.output_dir_for(self.cfg, job["full_name"])

        self.progress("Generating SEO metadata")
        bundle: SeoBundle = generate_seo_bundle(
            self.cfg, self.ollama, analysis,
            script_text=script_data.get("text", ""),
        )
        thumb_prompt = generate_thumbnail_prompt(self.cfg, self.ollama,
                                                 analysis)
        bundle.thumbnail_prompt = thumb_prompt

        (out_dir / "titles.txt").write_text(
            bundle.titles_txt + "\n", encoding="utf-8")
        (out_dir / "description.txt").write_text(
            bundle.description + "\n", encoding="utf-8")
        (out_dir / "tags.txt").write_text(
            ", ".join(bundle.tags) + "\n", encoding="utf-8")
        (out_dir / "hashtags.txt").write_text(
            " ".join(bundle.hashtags) + "\n", encoding="utf-8")
        (out_dir / "pinned_comment.txt").write_text(
            bundle.pinned_comment + "\n", encoding="utf-8")
        (out_dir / "thumbnail_prompt.txt").write_text(
            thumb_prompt + "\n", encoding="utf-8")

        # Real thumbnail image (v2.7.0) — best-effort: any failure
        # keeps the legacy prompt-only thumbnail flow intact.
        try:
            from .capture.thumbnail import render_thumbnail
            from .theme import palette as theme_palette

            cand_data = self._load(job_id, "candidate") or {}
            if cand_data:
                render_thumbnail(
                    self._candidate_from_dict(cand_data), analysis,
                    out_dir / "thumbnail.jpg",
                    hook=str(script_data.get("hook", "")),
                    colors=theme_palette(self.cfg.theme,
                                         self.cfg.accent_color),
                    font_file=self.cfg.font_file,
                )
        except Exception as exc:  # noqa: BLE001 - thumbnail is optional
            log.warning("Thumbnail render skipped: %s", exc)

        (out_dir / "seo.json").write_text(
            json.dumps(bundle.to_dict(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

        self.progress("Packaging assets")
        from .video.editor import VideoEditor
        files = [
            out_dir / n for n in (
                "repository.json", "README.md", "analysis.json",
                "script.txt", "voiceover.wav", "voiceover.mp3",
                "recording.webm", "subtitles.srt", "timestamps.json",
                "final_short.mp4", "titles.txt", "description.txt",
                "tags.txt", "hashtags.txt", "thumbnail_prompt.txt",
                "thumbnail.jpg", "pinned_comment.txt", "seo.json",
            )
        ]
        VideoEditor(self.cfg).make_zip(out_dir, files)

        self.db.set_stage(job_id, Stage.READY,
                          video_path=str(out_dir / "final_short.mp4"))
        self.db.mark_processed_from_job(job_id)

        # temp cleanup after successful processing (section 12)
        cleanup_temp(self.cfg, max_age_hours=0)

    # ------------------------------------------------------------------
    # stage-local cache (analysis/script/voice/candidate) in job dir
    # ------------------------------------------------------------------
    def _stash_path(self, job_id: int) -> Path:
        return self.cfg.tmp_dir / f"job-{job_id}.json"

    def _stash(self, job_id: int, key: str, value: Any) -> None:
        path = self._stash_path(job_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                data = {}
        data[key] = value
        path.write_text(json.dumps(data, ensure_ascii=False),
                        encoding="utf-8")

    def _load(self, job_id: int, key: str) -> Any:
        path = self._stash_path(job_id)
        if not path.exists():
            # recovery: rebuild from output dir on restart
            return self._recover_stash(job_id, key)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return self._recover_stash(job_id, key)
        return data.get(key)

    def _recover_stash(self, job_id: int, key: str) -> Any:
        """Rebuild lost stash entries from on-disk artefacts."""
        job = self.db.get_job(job_id)
        if not job:
            return None
        out_dir = Path(job.get("output_dir") or
                       self.output_dir_for(self.cfg, job["full_name"]))
        try:
            if key == "analysis" and (out_dir / "analysis.json").exists():
                return json.loads(
                    (out_dir / "analysis.json").read_text(encoding="utf-8"))
            if key == "script" and (out_dir / "script.txt").exists():
                text = (out_dir / "script.txt").read_text(encoding="utf-8")
                return {"text": text, "word_count": len(text.split()),
                        "duration_target": self.cfg.video_duration,
                        "category": "developer-tools"}
            if key == "voice" and (out_dir / "timestamps.json").exists():
                raw = json.loads(
                    (out_dir / "timestamps.json").read_text(encoding="utf-8"))
                return {"duration": raw.get("total_duration", 40.0)}
            if key == "candidate" and (out_dir / "repository.json").exists():
                raw = json.loads(
                    (out_dir / "repository.json").read_text(encoding="utf-8"))
                return self._candidate_from_api(raw).to_dict()
        except (ValueError, OSError, KeyError):
            return None
        return None

    # ------------------------------------------------------------------
    @staticmethod
    def _candidate_from_api(raw: dict[str, Any]) -> RepoCandidate:
        lic = raw.get("license") or {}
        return RepoCandidate(
            github_id=raw["id"],
            full_name=raw["full_name"],
            html_url=raw["html_url"],
            description=(raw.get("description") or "")[:500],
            stars=raw.get("stargazers_count", 0),
            forks=raw.get("forks_count", 0),
            language=raw.get("language") or "",
            license=lic.get("spdx_id") or lic.get("name") or "",
            topics=raw.get("topics") or [],
            created_at=raw.get("created_at", ""),
            updated_at=raw.get("updated_at", ""),
            pushed_at=raw.get("pushed_at", ""),
            archived=bool(raw.get("archived")),
            fork=bool(raw.get("fork")),
            default_branch=raw.get("default_branch", "main"),
        )

    @staticmethod
    def _candidate_from_dict(d: dict[str, Any]) -> RepoCandidate:
        known = {f for f in RepoCandidate.__dataclass_fields__}
        return RepoCandidate(**{k: v for k, v in d.items() if k in known})

