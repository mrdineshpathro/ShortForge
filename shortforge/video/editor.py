"""Automatic video editing (section 08).

Combines the GitHub screen recording, AI voiceover, animated captions,
zoom/branding and optional background music into a 1080x1920 @30fps
H.264/AAC MP4 with faststart, then verifies it with FFprobe.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from ..config import Config
from ..hardware import detect_hardware, heavy_stage
from .ffmpeg_utils import (
    FfmpegError, encoder_for, ffmpeg_bin, media_duration, probe, run_ffmpeg,
)
from .validator import validate_video

log = logging.getLogger("shortforge.editor")


class RenderError(RuntimeError):
    pass


def _fmt_ts(seconds: float) -> str:
    if seconds < 0:
        seconds = 0.0
    ms = int(round(seconds * 1000))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


class VideoEditor:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    # ------------------------------------------------------------------
    def render(self, *, recording: Path, voiceover: Path,
               ass_captions: Path, out_path: Path,
               duration: float, progress=None) -> Path:
        """Full edit -> final_short.mp4 (validated before returning)."""
        with heavy_stage():
            if progress:
                progress("Rendering final video (FFmpeg)")
            self._render_pass(recording, voiceover, ass_captions, out_path,
                              duration, progress=progress)

            if progress:
                progress("Validating final video")
            report = validate_video(out_path, self.cfg, duration)
            if not report.ok:
                if progress:
                    progress("Validation failed — re-rendering with fallbacks")
                log.warning("Validation failed: %s", "; ".join(report.problems))
                # Second pass: software encoder + burned-in timing fixes
                self._render_pass(recording, voiceover, ass_captions,
                                  out_path, duration, fallback=True,
                                  progress=progress)
                report = validate_video(out_path, self.cfg, duration)
                if not report.ok:
                    raise RenderError(
                        "Final video failed validation: "
                        + "; ".join(report.problems)
                    )
            if progress:
                progress(f"Video ready: {out_path.name}")
        return out_path

    # ------------------------------------------------------------------
    def _render_pass(self, recording: Path, voiceover: Path,
                     ass_captions: Path, out_path: Path,
                     duration: float, *, fallback: bool = False,
                     progress=None) -> None:
        cfg = self.cfg
        if fallback:
            codec, extra = "libx264", ["-preset", "fast", "-crf", "21"]
        else:
            codec, extra = encoder_for(cfg.force_software_encoder)

        voice_dur = media_duration(voiceover)
        target = voice_dur if voice_dur > 1 else float(duration)

        # --- video filter chain ---------------------------------------
        # scale/crop to 9:16, gentle zoom-in effect, captions, branding
        zoom = (
            "zoompan=z='min(zoom+0.00045,1.06)'"
            ":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            f":d=1:s={cfg.video_width}x{cfg.video_height}:fps={cfg.video_fps}"
        )
        # caption burn-in (libass) with safe-area margins already in ASS
        ass_path = ass_captions.as_posix().replace(":", "\\:")
        captions = f"subtitles='{ass_path}'"
        # channel branding: small watermark top-left, above safe area
        brand_text = cfg.channel_name.replace("'", "").replace(":", "")
        font_file = cfg.font_file
        branding = ""
        if Path(font_file).exists():
            from ..theme import palette as theme_palette
            pal = theme_palette(cfg.theme, cfg.accent_color)
            font_esc = font_file.replace(":", "\\:").replace("'", "\\'")
            branding = (
                f",drawtext=fontfile='{font_esc}':text='{brand_text}'"
                f":fontsize=40:fontcolor={pal['brand_font']}"
                f":x=48:y=64:borderw=2:bordercolor={pal['brand_border']}"
                f":box=1:boxcolor={pal['brand_box']}:boxborderw=10"
            )
        vf = (
            f"scale={cfg.video_width}:{cfg.video_height}:"
            f"force_original_aspect_ratio=increase,"
            f"crop={cfg.video_width}:{cfg.video_height},"
            f"{zoom},fps={cfg.video_fps},"
            f"format=yuv420p,{captions}{branding}"
        )

        # --- audio chain ----------------------------------------------
        # Loop the recording so video always covers the (authoritative)
        # voiceover length; -t bounds the output either way.
        use_music = bool(
            cfg.background_music and cfg.music_file
            and Path(cfg.music_file).exists()
        )
        if use_music:
            audio_graph = (
                "[1:a]loudnorm=I=-16:TP=-1.5:LRA=11[voice];"
                f"[2:a]volume=0.12,afade=t=out:st={max(target - 2, 0):.2f}:d=2[bg];"
                "[voice][bg]amix=inputs=2:duration=first:"
                "dropout_transition=0[aout]"
            )
        else:
            audio_graph = "[1:a]loudnorm=I=-16:TP=-1.5:LRA=11[aout]"

        args = [
            "-stream_loop", "-1", "-i", str(recording),
            "-i", str(voiceover),
        ]
        if use_music:
            args += ["-i", cfg.music_file]
        args += [
            "-filter_complex", audio_graph,
            "-map", "0:v", "-map", "[aout]",
            "-vf", vf,
            "-t", f"{target:.3f}",
            "-c:v", codec, *extra,
            "-pix_fmt", "yuv420p",
            "-r", str(cfg.video_fps),
            "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
            "-movflags", "+faststart",
            str(out_path),
        ]

        try:
            run_ffmpeg(args, timeout=900)
        except FfmpegError as exc:
            if codec != "libx264":
                if progress:
                    progress("Hardware encode failed — falling back to libx264")
                log.warning("NVENC failed (%s); retrying with libx264", exc)
                codec, extra = "libx264", ["-preset", "fast", "-crf", "21"]
                args = self._replace_codec(args, codec, extra)
                run_ffmpeg(args, timeout=900)
            else:
                raise RenderError(str(exc)) from exc

        if not out_path.exists() or out_path.stat().st_size < 10_000:
            raise RenderError(
                f"Render produced an empty file: {out_path}"
            )

    @staticmethod
    def _replace_codec(args: list[str], codec: str, extra: list[str]) -> list[str]:
        out = list(args)
        try:
            i = out.index("-c:v")
            # find the end of previous codec args: from i to first flag after
            # the codec value group (we know the structure we built)
            # Simply splice: remove old codec + its known arg blocks.
            # Our arg lists always follow '-c:v <codec> <extra...>' before
            # '-pix_fmt'.
            j = out.index("-pix_fmt")
            out[i:j] = ["-c:v", codec, *extra]
        except ValueError:
            out += ["-c:v", codec, *extra]
        return out

    # ------------------------------------------------------------------
    def make_zip(self, out_dir: Path, files: list[Path],
                 zip_path: Path | None = None) -> Path:
        """Package generated assets for Telegram message 4."""
        import zipfile

        zip_path = zip_path or (out_dir / "content_package.zip")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in files:
                if f.exists() and f.is_file():
                    zf.write(f, arcname=f.name)
        return zip_path
