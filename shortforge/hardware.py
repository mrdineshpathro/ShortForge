"""Hardware detection and performance optimisation (section 01).

Targets: Intel i5-10300H, 8 GB RAM, GTX 1650 (4 GB VRAM), Kali Linux.

Responsibilities:
  * detect CPU cores, RAM and NVIDIA GPUs;
  * choose NVENC hardware encoding when available, else libx264;
  * expose low-memory helpers (Ollama memory release, temp cleanup);
  * guarantee sequential execution of resource-heavy stages.
"""

from __future__ import annotations

import gc
import logging
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config

log = logging.getLogger("shortforge.hardware")

# One heavy stage at a time (section 01: sequential processing).
# Reentrant: pipeline stage handlers hold the lock and nested helpers
# (VideoEditor.render, convert_recording) acquire it again on the same
# thread — a plain Lock would self-deadlock.
_HEAVY_LOCK = threading.RLock()


@dataclass
class HardwareProfile:
    cpu_count: int = 4
    ram_total_mb: int = 8192
    ram_available_mb: int = 8192
    gpu_name: str = ""
    gpu_vram_mb: int = 0
    has_nvidia: bool = False
    nvenc_available: bool = False
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    detected_at: float = field(default_factory=time.time)

    @property
    def low_memory(self) -> bool:
        """8 GB machines (and below) run in low-memory mode."""
        return self.ram_total_mb <= 8192

    @property
    def encoder(self) -> tuple[str, str]:
        """Return (ffmpeg codec, human label) for video encoding."""
        if self.nvenc_available:
            return "h264_nvenc", f"NVIDIA NVENC ({self.gpu_name})"
        return "libx264", "CPU libx264"


def _run(cmd: list[str], timeout: int = 15) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def detect_ram_mb() -> tuple[int, int]:
    """Return (total_mb, available_mb) using /proc/meminfo."""
    total = avail = None
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    total = int(line.split()[1]) // 1024
                elif line.startswith("MemAvailable:"):
                    avail = int(line.split()[1]) // 1024
                if total is not None and avail is not None:
                    break
    except OSError:
        pass
    if total is None:
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)
    if avail is None:
        avail = total
    return total, avail


def detect_nvidia() -> tuple[str, int, bool]:
    """Return (gpu_name, vram_mb, present) via nvidia-smi when available."""
    if not shutil.which("nvidia-smi"):
        return "", 0, False
    proc = _run([
        "nvidia-smi",
        "--query-gpu=name,memory.total",
        "--format=csv,noheader,nounits",
    ])
    if proc is None or proc.returncode != 0 or not proc.stdout.strip():
        return "", 0, False
    line = proc.stdout.strip().splitlines()[0]
    parts = [p.strip() for p in line.split(",")]
    name = parts[0] if parts else "NVIDIA GPU"
    vram = 0
    if len(parts) > 1:
        try:
            vram = int(float(parts[1]))
        except ValueError:
            vram = 0
    return name, vram, True


def detect_nvenc(ffmpeg_path: str) -> bool:
    """Ask ffmpeg whether h264_nvenc is compiled in."""
    if not ffmpeg_path:
        return False
    proc = _run([ffmpeg_path, "-hide_banner", "-encoders"], timeout=20)
    if proc is None or proc.returncode != 0:
        return False
    return "h264_nvenc" in proc.stdout


def find_tool(name: str, explicit: str = "") -> str:
    """Locate ffmpeg/ffprobe: explicit path > PATH > common locations."""
    if explicit and Path(explicit).exists():
        return explicit
    found = shutil.which(name)
    if found:
        return found
    for candidate in (
        f"/usr/local/bin/{name}",
        f"/usr/bin/{name}",
        str(Path.home() / ".local/bin" / name),
        str(Path(__file__).resolve().parent.parent / ".local-tools" / name),
    ):
        if Path(candidate).exists():
            return candidate
    return ""


_profile: HardwareProfile | None = None


def detect_hardware(cfg: Config | None = None, *, force: bool = False) -> HardwareProfile:
    """Detect hardware once and cache the result."""
    global _profile
    if _profile is not None and not force:
        return _profile

    total, avail = detect_ram_mb()
    gpu_name, vram, present = detect_nvidia()
    ffmpeg_path = find_tool("ffmpeg")
    ffprobe_path = find_tool("ffprobe")
    nvenc = detect_nvenc(ffmpeg_path) if ffmpeg_path else False

    if nvenc and not present:
        # h264_nvenc may be compiled into ffmpeg on machines with no GPU
        # at all (distro builds, CI runners, VMs). Opening the encoder
        # then fails at runtime ("Operation not permitted"), so require a
        # real NVIDIA device before selecting it.
        log.debug("h264_nvenc compiled in but no NVIDIA GPU present "
                  "— falling back to libx264")
        nvenc = False

    if cfg is not None and cfg.force_software_encoder:
        nvenc = False

    _profile = HardwareProfile(
        cpu_count=os.cpu_count() or 4,
        ram_total_mb=total,
        ram_available_mb=avail,
        gpu_name=gpu_name,
        gpu_vram_mb=vram,
        has_nvidia=present,
        nvenc_available=nvenc,
        ffmpeg_path=ffmpeg_path,
        ffprobe_path=ffprobe_path,
    )
    log.info(
        "Hardware: %d cores, RAM %d/%d MB free, GPU=%s, encoder=%s",
        _profile.cpu_count, _profile.ram_available_mb, _profile.ram_total_mb,
        gpu_name or "none", _profile.encoder[1],
    )
    return _profile


def heavy_stage():
    """Context manager serialising resource-intensive pipeline stages."""
    return _HEAVY_LOCK


def release_ollama_memory(cfg: Config) -> None:
    """Ask Ollama to unload models from RAM before video rendering."""
    if not cfg.release_ollama_memory:
        return
    try:
        import requests

        resp = requests.post(
            f"{cfg.ollama_base_url}/api/generate",
            json={"model": cfg.ollama_model, "keep_alive": 0, "prompt": ""},
            timeout=10,
        )
        if resp.ok:
            log.info("Ollama memory released (keep_alive=0).")
        else:
            log.debug("Ollama keep_alive=0 returned %s", resp.status_code)
    except requests.RequestException as exc:
        log.debug("Ollama not reachable for memory release: %s", exc)
    finally:
        gc.collect()


def cleanup_temp(cfg: Config, *, max_age_hours: int = 24,
                 dry_run: bool = False) -> list[tuple[Path, int]]:
    """Remove stale files from the temp directory.

    Returns ``[(path, size_bytes), ...]`` — files removed, or files
    that *would* be removed when ``dry_run=True`` (nothing is deleted
    in that mode; empty directories are only removed on a real run).
    """
    stale: list[tuple[Path, int]] = []
    if not cfg.tmp_dir.exists():
        return stale
    now = time.time()
    cutoff = now - max_age_hours * 3600
    for path in sorted(cfg.tmp_dir.rglob("*"), reverse=True):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                size = path.stat().st_size
                if not dry_run:
                    path.unlink(missing_ok=True)
                stale.append((path, size))
            elif path.is_dir() and not dry_run and not any(path.iterdir()):
                path.rmdir()
        except OSError:
            continue
    if stale and not dry_run:
        log.info("Cleaned %d stale temp file(s).", len(stale))
    return stale


def disk_free_gb(path: Path) -> float:
    """Free space for *path* in gigabytes."""
    try:
        return shutil.disk_usage(path).free / (1024 ** 3)
    except OSError:
        return 0.0


def assert_disk_space(path: Path, required_gb: float = 2.0) -> None:
    free = disk_free_gb(path)
    if free < required_gb:
        raise RuntimeError(
            f"Insufficient disk space: {free:.1f} GB free, "
            f"{required_gb:.1f} GB required in {path}"
        )
