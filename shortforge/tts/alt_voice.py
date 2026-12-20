"""Alternative voice backends: espeak-ng and a custom TTS_COMMAND.

Used when `TTS_ENGINE=espeak` (native, works on Termux where Piper's
glibc phonemizer wheels do not install) or when `TTS_COMMAND` points
at any other synthesiser (e.g. Piper running on a LAN machine over
ssh). Both produce one WAV for the whole script, then derive
sentence timestamps **proportionally** (character-weighted) — a
documented approximation compared with Piper's real per-sentence
timing. Output contract mirrors PiperVoice: voiceover.wav,
voiceover.mp3, timestamps.json, subtitles.srt.
"""

from __future__ import annotations

import json
import logging
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

from ..config import Config
from ..hardware import find_tool
from ..models import AudioSegment, GeneratedScript, VoiceResult
from .piper_voice import (
    apply_pronunciation, build_srt, measure_duration, split_sentences,
)

log = logging.getLogger("shortforge.tts")


def proportional_segments(sentences: list[str],
                          total_duration: float) -> list[AudioSegment]:
    """Split `total_duration` across sentences by character weight.

    Last segment absorbs rounding so the final end equals the real
    measured duration exactly.
    """
    if not sentences:
        return []
    weights = [max(len(s.strip()), 1) for s in sentences]
    total_w = sum(weights)
    segments: list[AudioSegment] = []
    cursor = 0.0
    for i, (sentence, weight) in enumerate(zip(sentences, weights)):
        if i == len(sentences) - 1:
            end = round(total_duration, 3)
        else:
            end = round(cursor + total_duration * weight / total_w, 3)
        segments.append(AudioSegment(
            text=sentence, start=round(cursor, 3), end=end, file="",
        ))
        cursor = end
    return segments


def render_tts_command(template: str, wav: Path, txt: Path) -> str:
    """Substitute {wav}/{txt} placeholders into the user's shell
    template with safe quoting (the template itself is authored by
    the operator)."""
    if "{wav}" not in template:
        raise ValueError("TTS_COMMAND must contain {wav}")
    rendered = template.replace("{wav}", shlex.quote(str(wav)))
    rendered = rendered.replace("{txt}", shlex.quote(str(txt)))
    return rendered


class AltVoice:
    """espeak-ng or TTS_COMMAND backend with PiperVoice's interface."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    # ------------------------------------------------------------------ #
    @staticmethod
    def _espeak_bin() -> str | None:
        for name in ("espeak-ng", "espeak"):
            found = shutil.which(name)
            if found:
                return found
        return None

    @property
    def available(self) -> bool:
        if self.cfg.tts_command.strip():
            return True
        return self._espeak_bin() is not None

    def setup_instructions(self) -> str:
        if self.cfg.tts_command.strip():
            return "TTS_COMMAND is set but failed to produce a WAV."
        return (
            "espeak-ng not found.\n"
            "  Termux: pkg install espeak-ng\n"
            "  Debian/Ubuntu: sudo apt install espeak-ng\n"
            "Or set TTS_COMMAND to any synthesiser that writes {wav}."
        )

    # ------------------------------------------------------------------ #
    def _synthesize_raw(self, text: str, out_wav: Path) -> None:
        if self.cfg.tts_command.strip():
            txt_path = out_wav.with_suffix(".txt")
            txt_path.write_text(text, encoding="utf-8")
            cmd = render_tts_command(
                self.cfg.tts_command, out_wav, txt_path,
            )
            proc = subprocess.run(
                cmd, shell=True, capture_output=True, text=True,
                timeout=600,
            )
            if proc.returncode != 0 or not out_wav.exists():
                raise RuntimeError(
                    "TTS_COMMAND failed (exit "
                    f"{proc.returncode}): "
                    f"{(proc.stderr or proc.stdout).strip()[:400]}"
                )
            return

        espeak = self._espeak_bin()
        if espeak is None:
            raise RuntimeError(self.setup_instructions())
        wpm = max(80, min(300, int(175 * (self.cfg.piper_speed or 1.0))))
        # espeak-ng voice code == our LANGUAGE code (en/hi/ta)
        voice = self.cfg.language if self.cfg.language in {
            "en", "hi", "ta"} else "en"
        proc = subprocess.run(
            [espeak, "-w", str(out_wav), "-s", str(wpm),
             "-v", voice, text],
            capture_output=True, text=True, timeout=300,
        )
        if proc.returncode != 0 or not out_wav.exists():
            raise RuntimeError(
                f"espeak failed (exit {proc.returncode}): "
                f"{proc.stderr.strip()[:400]}"
            )

    # ------------------------------------------------------------------ #
    def synthesize(self, script: GeneratedScript, out_dir: Path,
                   *, progress=None) -> VoiceResult:
        """Whole-script synthesis -> wav/mp3/timestamps/subtitles."""
        if not self.available:
            raise RuntimeError(self.setup_instructions())

        out_dir.mkdir(parents=True, exist_ok=True)
        sentences = split_sentences(apply_pronunciation(script.text))
        if not sentences:
            raise RuntimeError("Script is empty — nothing to speak.")

        tmp_root = Path(tempfile.mkdtemp(
            prefix="sf-tts-alt-", dir=self.cfg.tmp_dir))
        try:
            if progress:
                progress("Synthesizing voiceover (espeak/command)")
            raw_wav = tmp_root / "raw.wav"
            self._synthesize_raw(" ".join(sentences), raw_wav)

            duration = measure_duration(raw_wav)
            if duration <= 0:
                raise RuntimeError("Synthesized WAV has no duration")

            final_wav = out_dir / "voiceover.wav"
            shutil.copyfile(raw_wav, final_wav)

            mp3_path = out_dir / "voiceover.mp3"
            ffmpeg = find_tool("ffmpeg")
            if not ffmpeg:
                raise RuntimeError(
                    "ffmpeg is required to encode voiceover.mp3"
                )
            subprocess.run(
                [ffmpeg, "-y", "-i", str(final_wav),
                 "-c:a", "libmp3lame", "-b:a", "128k", "-ar", "44100",
                 str(mp3_path)],
                capture_output=True, timeout=300, check=True,
            )

            segments = proportional_segments(sentences, duration)
            timestamps = {
                "total_duration": round(duration, 3),
                "word_count": script.word_count,
                "approximate": True,  # proportional, not per-sentence
                "segments": [s.to_dict() for s in segments],
            }
            (out_dir / "timestamps.json").write_text(
                json.dumps(timestamps, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            (out_dir / "subtitles.srt").write_text(
                build_srt(segments), encoding="utf-8",
            )

            if progress:
                progress(f"Voiceover ready: {duration:.1f}s")
            return VoiceResult(
                wav_path=str(final_wav), mp3_path=str(mp3_path),
                duration=duration, segments=segments,
            )
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)
