"""Final video validation with FFprobe/FFmpeg (section 08).

Checks: missing audio, wrong resolution, wrong duration, black frames,
frozen recording, audio clipping, corruption, A/V sync problems.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from ..config import Config
from .ffmpeg_utils import ffprobe_bin, ffmpeg_bin, probe

log = logging.getLogger("shortforge.validator")


@dataclass
class ValidationReport:
    ok: bool = True
    problems: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    def fail(self, msg: str) -> None:
        self.ok = False
        self.problems.append(msg)


def _run(cmd: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def validate_video(path: Path, cfg: Config,
                   expected_duration: float) -> ValidationReport:
    report = ValidationReport()
    if not path.exists():
        report.fail("file does not exist")
        return report
    if path.stat().st_size < 50_000:
        report.fail(f"file suspiciously small ({path.stat().st_size} bytes)")

    # --- structural probe ------------------------------------------
    try:
        data = probe(path)
    except Exception as exc:  # noqa: BLE001
        report.fail(f"corrupted or unreadable: {exc}")
        return report

    streams = data.get("streams", [])
    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]

    stream_problems = 0
    if not vstreams:
        report.fail("missing video stream")
        stream_problems += 1
    if not astreams:
        report.fail("missing audio stream")
        stream_problems += 1
    if stream_problems:
        return report

    vs, ast = vstreams[0], astreams[0]

    # --- resolution -------------------------------------------------
    w, h = int(vs.get("width", 0)), int(vs.get("height", 0))
    report.metrics["width"], report.metrics["height"] = w, h
    if (w, h) != (cfg.video_width, cfg.video_height):
        report.fail(f"incorrect resolution {w}x{h} "
                    f"(expected {cfg.video_width}x{cfg.video_height})")

    # --- frame rate -------------------------------------------------
    def _fps(s) -> float:
        rate = s.get("avg_frame_rate") or s.get("r_frame_rate") or "0/1"
        try:
            num, den = rate.split("/")
            return float(num) / float(den) if float(den) else 0.0
        except (ValueError, ZeroDivisionError):
            return 0.0

    fps = _fps(vs)
    report.metrics["fps"] = round(fps, 2)
    if fps and abs(fps - cfg.video_fps) > 1.5:
        report.fail(f"incorrect frame rate {fps:.1f} "
                    f"(expected {cfg.video_fps})")

    # --- duration ---------------------------------------------------
    try:
        duration = float(data.get("format", {}).get("duration", 0.0))
    except (TypeError, ValueError):
        duration = 0.0
    report.metrics["duration"] = round(duration, 2)
    lo, hi = expected_duration - 2.5, expected_duration + 2.5
    if duration < lo or duration > hi:
        report.fail(f"incorrect duration {duration:.1f}s "
                    f"(expected {expected_duration:.1f}s +/- 2.5s)")

    # --- A/V sync: stream durations must agree ----------------------
    try:
        v_dur = float(vs.get("duration", duration))
        a_dur = float(ast.get("duration", duration))
    except (TypeError, ValueError):
        v_dur = a_dur = duration
    drift = abs(v_dur - a_dur)
    report.metrics["av_drift"] = round(drift, 3)
    if drift > 0.75:
        report.fail(f"audio/video sync problem (drift {drift:.2f}s)")

    # --- decode integrity (corruption) ------------------------------
    proc = _run([
        ffmpeg_bin(), "-v", "error", "-i", str(path),
        "-f", "null", "-",
    ], timeout=300)
    if proc.returncode != 0:
        report.fail(f"corrupted video (decode rc={proc.returncode})")
    elif proc.stderr.strip():
        err_lines = [l for l in proc.stderr.splitlines()
                     if "error" in l.lower()]
        if err_lines:
            report.fail(f"decode errors: {err_lines[0][:160]}")

    # --- black frames ----------------------------------------------
    proc = _run([
        ffmpeg_bin(), "-i", str(path),
        "-vf", "blackdetect=d=1.0:pix_th=0.10",
        "-an", "-f", "null", "-",
    ], timeout=300)
    blacks = [l for l in (proc.stderr or "").splitlines()
              if "black_start" in l]
    report.metrics["black_segments"] = len(blacks)
    if blacks:
        # tolerate sub-second flashes; flag real black runs
        report.fail(f"black frames detected ({len(blacks)} segment(s))")

    # --- frozen recording ------------------------------------------
    proc = _run([
        ffmpeg_bin(), "-i", str(path),
        "-vf", "freezedetect=n=0.001:d=4",
        "-an", "-f", "null", "-",
    ], timeout=300)
    freezes = [l for l in (proc.stderr or "").splitlines()
               if "freeze_start" in l]
    report.metrics["freeze_segments"] = len(freezes)
    if freezes:
        report.fail(f"frozen recording detected ({len(freezes)} segment(s))")

    # --- audio clipping --------------------------------------------
    proc = _run([
        ffmpeg_bin(), "-i", str(path),
        "-af", "volumedetect", "-vn", "-f", "null", "-",
    ], timeout=300)
    max_vol = None
    for line in (proc.stderr or "").splitlines():
        if "max_volume" in line:
            try:
                max_vol = float(line.rsplit("max_volume", 1)[1]
                                .split()[0])
            except (ValueError, IndexError):
                pass
    if max_vol is not None:
        report.metrics["max_volume_db"] = max_vol
        if max_vol >= -0.1:
            report.fail(f"audio clipping (max_volume {max_vol} dB)")

    # --- codec sanity ----------------------------------------------
    if vs.get("codec_name") not in ("h264", "hevc"):
        report.fail(f"unexpected video codec {vs.get('codec_name')}")
    if ast.get("codec_name") not in ("aac", "mp3", "opus"):
        report.fail(f"unexpected audio codec {ast.get('codec_name')}")

    return report
