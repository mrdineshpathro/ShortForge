"""Free local voiceover with Piper TTS (section 07).

Features:
  * sentence-level synthesis with natural pauses;
  * pronunciation corrections for technical terms;
  * audio normalisation (loudnorm) and silence trimming via FFmpeg;
  * precise duration measurement with FFprobe;
  * outputs: voiceover.wav, voiceover.mp3, timestamps.json, subtitles.srt.
"""

from __future__ import annotations

import json
import logging
import math
import re
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path

from ..config import Config
from ..hardware import detect_hardware, find_tool
from ..models import AudioSegment, GeneratedScript, VoiceResult

log = logging.getLogger("shortforge.tts")

# Technical terms -> phonetic-friendly spellings for neural TTS.
PRONUNCIATION = [
    (r"\bGitHub\b", "Git Hub"),
    (r"\bGitHubs\b", "Git Hubs"),
    (r"\bLLMs?\b", "L L Ms"),
    (r"\bGPT\b", "G P T"),
    (r"\bAPIs?\b", "A P Is"),
    (r"\bCLI\b", "C L I"),
    (r"\bCVE\b", "C V E"),
    (r"\bOSINT\b", "O SINT"),
    (r"\bCTF\b", "C T F"),
    (r"\bAI\b", "A I"),
    (r"\bIoT\b", "I O T"),
    (r"\bUSB\b", "U S B"),
    (r"\bSQLite\b", "S Q Lite"),
    (r"\bFFmpeg\b", "F Fmpeg"),
    (r"\bOllama\b", "Ollama"),
    (r"\bPiper\b", "Piper"),
    (r"\bKali\b", "Kali"),
    (r"\bNVIDIA\b", "Nvidia"),
    (r"\bGPU\b", "G P U"),
    (r"\bCPU\b", "C P U"),
    (r"\bRAM\b", "ram"),
    (r"\bHTTPS?\b", "H T T Ps"),
    (r"\bURLs?\b", "U R Ls"),
    (r"\bJSON\b", "JAY son"),
    (r"\bYAML\b", "YAML"),
    (r"\bDocker\b", "Docker"),
    (r"\bKubernetes\b", "Kubernetes"),
    (r"\bLinux\b", "Linux"),
    (r"\bMarkdown\b", "Mark down"),
]


def apply_pronunciation(text: str) -> str:
    out = text
    for pattern, repl in PRONUNCIATION:
        out = re.sub(pattern, repl, out)
    return out


def split_sentences(text: str) -> list[str]:
    """Split into sentence units for natural pause control.

    Splits after . ! ? and the Hindi danda (।) so localized scripts
    get the same per-sentence timing as English ones.
    """
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    # Split after . ! ? । but keep abbreviations intact (they were mapped).
    parts = re.split(r"(?<=[.!?।])\s+", text)
    return [p.strip() for p in parts if p.strip()]


class PiperVoice:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.hw = detect_hardware(cfg)
        self.piper = self._find_piper()
        self.voice = self._find_voice()

    # ------------------------------------------------------------------
    def _find_piper(self) -> str:
        if self.cfg.piper_bin and Path(self.cfg.piper_bin).exists():
            return self.cfg.piper_bin
        for name in ("piper", "piper-tts"):
            found = shutil.which(name)
            if found:
                return found
        # python -m piper_tts works when installed via pip
        try:
            import piper  # noqa: F401
            return "python -m piper"
        except ImportError:
            return ""

    def _find_voice(self) -> str:
        if self.cfg.piper_voice and Path(self.cfg.piper_voice).exists():
            return self.cfg.piper_voice
        if not self.cfg.piper_voice:
            # Language-aware search (v2.7.0): non-English runs only
            # accept voices for THEIR language — silently picking an
            # English voice would produce wrong-accent narration.
            # English keeps the classic preference order.
            lang_patterns = {
                "hi": ["*hi_IN*.onnx"],
                "ta": ["*ta_IN*.onnx"],
            }
            patterns = lang_patterns.get(self.cfg.language, [
                "*en_US*medium*.onnx",
                "*en_US*low*.onnx",
                "*en_GB*medium*.onnx",
                "*en*male*.onnx",
                "*en*.onnx",
            ])
            search_roots = [
                Path.home() / ".local/share/piper/voices",
                Path.home() / ".piper/voices",
                Path("/usr/share/piper/voices"),
                self.cfg.tmp_dir / "piper-voices",
            ]
            for root in search_roots:
                if not root.exists():
                    continue
                for pat in patterns:
                    hits = sorted(root.rglob(pat))
                    if hits:
                        return str(hits[0])
        return ""

    @property
    def available(self) -> bool:
        return bool(self.piper and self.voice)

    def setup_instructions(self) -> str:
        return (
            "Piper TTS setup for ShortForge\n"
            "--------------------------------\n"
            f"1. Piper binary : {'FOUND ' + self.piper if self.piper else 'MISSING'}\n"
            "   Install with : pip install piper-tts\n"
            "   (Kali: sudo apt install espeak-ng libespeak-ng1 first)\n"
            f"2. Voice model  : {'FOUND ' + self.voice if self.voice else 'MISSING'}\n"
            "   Download one:\n"
            "   mkdir -p ~/.local/share/piper/voices\n"
            "   wget -O ~/.local/share/piper/voices/en_US-lessac-medium.onnx \\\n"
            "     https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx\n"
            "   wget -O ~/.local/share/piper/voices/en_US-lessac-medium.onnx.json \\\n"
            "     https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json\n"
            "   Or set PIPER_BIN / PIPER_VOICE in .env\n"
            "3. Verify with   : shortforge test-voice\n"
        )

    # ------------------------------------------------------------------
    def _run_piper(self, text: str, out_wav: Path) -> None:
        cmd_parts = self.piper.split()
        if cmd_parts[:2] == ["python", "-m"]:
            import sys
            cmd = [sys.executable, "-m", "piper"]
        else:
            cmd = list(cmd_parts)
        cmd += ["--output_file", str(out_wav)]
        if self.voice:
            # support both legacy (--model) and new (--voice) CLIs;
            # probe --help once per instance (it used to spawn a
            # piper process for EVERY sentence).
            help_text = getattr(self, "_piper_help_text", None)
            if help_text is None:
                help_text = _piper_help(cmd)
                self._piper_help_text = help_text
            cmd += ["--voice", self.voice] if "--voice" in help_text \
                else ["--model", self.voice]
        if abs(self.cfg.piper_speed - 1.0) > 1e-6:
            cmd += ["--length-scale", str(round(1.0 / self.cfg.piper_speed, 3))]
        proc = subprocess.run(
            cmd, input=text + "\n", capture_output=True, text=True, timeout=300,
        )
        if proc.returncode != 0 or not out_wav.exists():
            raise RuntimeError(
                f"Piper failed (rc={proc.returncode}): {proc.stderr[-500:]}"
            )

    # ------------------------------------------------------------------
    def _espeak_fallback(self):
        """AltVoice (espeak-ng / TTS_COMMAND) when Piper is silent.

        Returns None when no fallback synthesiser is available so the
        caller can raise the Piper-specific diagnostics instead.
        """
        try:
            import dataclasses

            from .alt_voice import AltVoice
            alt = AltVoice(dataclasses.replace(self.cfg,
                                               tts_engine="espeak"))
            return alt if alt.available else None
        except Exception:  # noqa: BLE001 - fallback is best-effort
            return None

    def _silent_error(self, idx: int, total: int, dur: float,
                      peak: float) -> RuntimeError:
        dbfs = 20 * math.log10(peak) if peak > 0 else -120.0
        return RuntimeError(
            f"Piper wrote silence for sentence {idx + 1}/{total} "
            f"({dur:.2f}s, peak {dbfs:.0f} dBFS) — its phonemizer "
            "isn't working.\n"
            f"  piper : {self.piper or 'MISSING'}\n"
            f"  voice : {self.voice or 'MISSING'}\n"
            f"  lang  : {self.cfg.language}\n"
            "Fix (in order):\n"
            "  1. sudo apt install espeak-ng libespeak-ng1   "
            "# phoneme data\n"
            "  2. shortforge test-voice                     "
            "# should speak aloud\n"
            "  3. PIPER_VOICE must match LANGUAGE (.env)\n"
            "Or set TTS_ENGINE=espeak in .env to skip Piper."
        )

    # ------------------------------------------------------------------
    @staticmethod
    def wav_duration(path: Path) -> float:
        with wave.open(str(path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            return frames / float(rate) if rate else 0.0

    @staticmethod
    def wav_peak(path: Path) -> float:
        """Peak absolute amplitude (0.0–1.0) of a 16-bit PCM WAV.

        Duration alone cannot spot Piper's failure mode: it exits 0
        writing *silence* that is long enough to pass a duration
        floor. Real speech peaks well above 0.01; digital silence
        sits at 0.0. Unreadable/non-16-bit files return 1.0 (give
        the benefit of the doubt — other checks will catch them).
        """
        try:
            with wave.open(str(path), "rb") as wf:
                if wf.getsampwidth() != 2:
                    return 1.0
                frames = wf.readframes(wf.getnframes())
        except (wave.Error, OSError):
            return 1.0
        if not frames:
            return 0.0
        import array
        samples = array.array("h")
        samples.frombytes(frames)
        return max(abs(s) for s in samples) / 32768.0

    @staticmethod
    def probe_duration(path: Path) -> float:
        ffprobe = detect_hardware().ffprobe_path or find_tool("ffprobe")
        if not ffprobe:
            return PiperVoice.wav_duration(path)
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        try:
            return float(proc.stdout.strip())
        except ValueError:
            return PiperVoice.wav_duration(path)

    # ------------------------------------------------------------------
    def _ffmpeg(self, args: list[str], *, timeout: int = 120) -> None:
        ffmpeg = detect_hardware().ffmpeg_path or find_tool("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("ffmpeg not found — install it first "
                               "(sudo apt install ffmpeg)")
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-y", *args],
            capture_output=True, text=True, timeout=timeout,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"ffmpeg failed: {proc.stderr[-600:]}"
            )

    def _normalise_and_trim(self, src: Path, dst: Path) -> float:
        """loudnorm + silence trim; returns final duration."""
        filter_graph = (
            "loudnorm=I=-16:TP=-1.5:LRA=11,"
            "silenceremove=start_periods=1:start_threshold=-45dB:"
            "start_silence=0.3:"
            "stop_periods=1:stop_threshold=-45dB:stop_silence=0.3,"
            "aresample=44100"
        )
        self._ffmpeg([
            "-i", str(src), "-af", filter_graph,
            "-ac", "1", "-c:a", "pcm_s16le", str(dst),
        ])
        return self.probe_duration(dst)

    # ------------------------------------------------------------------
    def synthesize(self, script: GeneratedScript, out_dir: Path,
                   *, progress=None) -> VoiceResult:
        """Sentence-level synthesis -> wav/mp3/timestamps/subtitles."""
        if not self.available:
            raise RuntimeError(self.setup_instructions())

        out_dir.mkdir(parents=True, exist_ok=True)
        sentences = split_sentences(script.text)
        if not sentences:
            raise RuntimeError("Script is empty — nothing to speak.")

        tmp_root = Path(tempfile.mkdtemp(prefix="sf-tts-", dir=self.cfg.tmp_dir))
        try:
            raw_segments: list[tuple[str, Path]] = []
            for i, sentence in enumerate(sentences):
                if progress:
                    progress(f"Synthesizing sentence {i + 1}/{len(sentences)}")
                spoken = apply_pronunciation(sentence)
                seg_wav = tmp_root / f"seg_{i:03d}.wav"
                self._run_piper(spoken, seg_wav)
                seg_dur = self.wav_duration(seg_wav)
                peak = self.wav_peak(seg_wav)
                if seg_dur < 0.2 or peak < 0.01:
                    # Piper exits 0 while writing SILENCE (broken
                    # phonemizer / missing espeak data). Duration
                    # alone missed it — the amplitude check catches
                    # it. Fall back to espeak-ng when available so
                    # the video still ships; otherwise fail with the
                    # exact fix instead of a confusing floor error.
                    fallback = self._espeak_fallback()
                    if fallback is not None:
                        dbfs = (20 * math.log10(peak)
                                if peak > 0 else -120.0)
                        log.warning(
                            "Piper wrote silence for sentence %d/%d "
                            "(%.2fs, peak %.0f dBFS) — falling back "
                            "to espeak-ng for this voiceover.",
                            i + 1, len(sentences), seg_dur, dbfs)
                        if progress:
                            progress("Piper silent — using espeak-ng "
                                     "fallback voice")
                        return fallback.synthesize(
                            script, out_dir, progress=progress)
                    raise RuntimeError(
                        self._silent_error(i, len(sentences),
                                           seg_dur, peak))
                raw_segments.append((sentence, seg_wav))

            # Natural pauses: 0.28s between sentences, 0.55s before CTA.
            silence_files: dict[float, Path] = {}

            def silence_for(seconds: float) -> Path:
                key = round(seconds, 2)
                if key not in silence_files:
                    path = tmp_root / f"sil_{key}.wav"
                    self._ffmpeg([
                        "-f", "lavfi", "-i",
                        f"anullsrc=r=22050:cl=mono",
                        "-t", f"{key}", "-c:a", "pcm_s16le", str(path),
                    ])
                    silence_files[key] = path
                return silence_files[key]

            concat_list = tmp_root / "concat.txt"
            segments: list[AudioSegment] = []
            cursor = 0.0
            lines: list[str] = []
            for i, (sentence, wav) in enumerate(raw_segments):
                if i > 0:
                    pause = 0.55 if i == len(raw_segments) - 1 else 0.28
                    sil = silence_for(pause)
                    lines.append(f"file '{sil}'")
                    cursor += pause
                dur = self.wav_duration(wav)
                segments.append(AudioSegment(
                    text=sentence, start=round(cursor, 3),
                    end=round(cursor + dur, 3), file=str(wav),
                ))
                lines.append(f"file '{wav}'")
                cursor += dur
            concat_list.write_text("\n".join(lines) + "\n", encoding="utf-8")

            raw_full = tmp_root / "raw_full.wav"
            self._ffmpeg([
                "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-c:a", "pcm_s16le", str(raw_full),
            ], timeout=300)

            final_wav = out_dir / "voiceover.wav"
            duration = self._normalise_and_trim(raw_full, final_wav)

            # Compensate segments for any leading-trim shift (approximate
            # by proportional scaling when the trim changed duration).
            raw_duration = cursor
            if raw_duration > 0 and abs(duration - raw_duration) > 0.05:
                factor = duration / raw_duration
                for seg in segments:
                    seg.start = round(seg.start * factor, 3)
                    seg.end = round(seg.end * factor, 3)

            mp3_path = out_dir / "voiceover.mp3"
            self._ffmpeg([
                "-i", str(final_wav), "-c:a", "libmp3lame",
                "-b:a", "128k", "-ar", "44100", str(mp3_path),
            ])

            timestamps = {
                "total_duration": round(duration, 3),
                "word_count": script.word_count,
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


def _piper_help(cmd: list[str]) -> str:
    try:
        proc = subprocess.run(cmd + ["--help"], capture_output=True,
                              text=True, timeout=20)
        return proc.stdout + proc.stderr
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _srt_timestamp(seconds: float) -> str:
    if seconds < 0:
        seconds = 0.0
    ms = int(round(seconds * 1000))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def build_srt(segments: list[AudioSegment]) -> str:
    """Sentence-level SRT (captions refine this into 3-6 word chunks)."""
    blocks: list[str] = []
    for i, seg in enumerate(segments, 1):
        blocks.append(
            f"{i}\n{_srt_timestamp(seg.start)} --> {_srt_timestamp(seg.end)}\n"
            f"{seg.text}\n"
        )
    return "\n".join(blocks)


def measure_duration(path: Path) -> float:
    return PiperVoice.probe_duration(path)


def duration_ok(duration: float, target: int, *,
                low: float = 38.0, high: float = 42.0) -> bool:
    """Section 05: rewrite when outside 38-42 s for a 40 s target."""
    if target != 40:
        return abs(duration - target) <= 2.0
    return low <= duration <= high
