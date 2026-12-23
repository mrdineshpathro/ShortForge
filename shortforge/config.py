"""Configuration loading and validation for ShortForge.

Precedence (highest wins):
  1. Real process environment variables
  2. `.env` file next to the project root (or SHORTFORGE_ENV_FILE)
  3. Built-in defaults

Exception — LANGUAGE: GNU gettext owns that name in the process
environment (locales set e.g. `en_in:en`), so the narration language
is read from SHORTFORGE_LANGUAGE or the .env FILE only, and locale
spellings normalize to their base tag (see _language_raw).

Security rules:
  * credentials are never hardcoded;
  * `.env` permissions are tightened to 0600 on load when possible;
  * secrets are redacted before they reach any log sink.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import dotenv_values, load_dotenv

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output"
DEFAULT_LOG_DIR = PROJECT_ROOT / "logs"
DEFAULT_DB_PATH = PROJECT_ROOT / "shortforge.db"
DEFAULT_TMP_DIR = PROJECT_ROOT / "tmp"

# Caption/brand font: first existing candidate wins (Linux desktop,
# Termux prefix, then the Android system font as a last resort).
DEFAULT_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_CANDIDATES = [
    DEFAULT_FONT,
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/data/data/com.termux/files/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/data/data/com.termux/files/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/system/fonts/Roboto-Bold.ttf",
    "/system/fonts/Roboto-Regular.ttf",
]

# Indic-capable fonts (v2.7.0): preferred first for LANGUAGE=hi/ta so
# Devanagari/Tamil glyphs actually render. Noto also ships Latin
# glyphs, so the fallback chain stays sane if only Indic fonts exist.
INDIC_FONT_CANDIDATES: dict[str, list[str]] = {
    "hi": [
        "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",
        "/usr/share/fonts/truetype/lohit-devanagari/LohitDevanagari.ttf",
        "/data/data/com.termux/files/usr/share/fonts/TTF/"
        "NotoSansDevanagari-Bold.ttf",
        "/system/fonts/NotoSansDevanagari-Bold.ttf",
        "/system/fonts/NotoSansDevanagari-Regular.ttf",
    ],
    "ta": [
        "/usr/share/fonts/truetype/noto/NotoSansTamil-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansTamil-Regular.ttf",
        "/usr/share/fonts/truetype/lohit-tamil/LohitTamil.ttf",
        "/data/data/com.termux/files/usr/share/fonts/TTF/"
        "NotoSansTamil-Bold.ttf",
        "/system/fonts/NotoSansTamil-Bold.ttf",
        "/system/fonts/NotoSansTamil-Regular.ttf",
    ],
}


def detect_font_file(language: str = "en") -> str:
    """Best font for *language*: Indic candidates first for hi/ta,
    then the regular chain; falls back to the default path."""
    for path in INDIC_FONT_CANDIDATES.get(language, []):
        if Path(path).exists():
            return path
    for path in FONT_CANDIDATES:
        if Path(path).exists():
            return path
    return DEFAULT_FONT


def is_termux() -> bool:
    """True when running inside Termux on Android."""
    prefix = os.environ.get("PREFIX", "")
    if "com.termux" in prefix:
        return True
    return Path("/data/data/com.termux").exists()


def resolve_capture_backend(cfg: "Config") -> str:
    """Effective capture backend: explicit setting wins; `auto` prefers
    a configured CDP endpoint (Termux/LAN browser), else local.

    `card` is NEVER chosen by `auto` — the offline preview renderer is
    strictly opt-in (it is not a live-page recording)."""
    if cfg.capture_backend != "auto":
        return cfg.capture_backend
    return "cdp" if cfg.playwright_cdp_endpoint else "local"


_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


class ConfigError(ValueError):
    """Raised when configuration values are invalid."""


def _get(key: str, default: str = "") -> str:
    val = os.environ.get(key)
    if val is None:
        return default
    return val.strip()


def _get_bool(key: str, default: bool) -> bool:
    raw = _get(key)
    if raw == "":
        return default
    low = raw.lower()
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    raise ConfigError(f"{key} must be a boolean (true/false), got {raw!r}")


def _get_int(key: str, default: int, *, minimum: int | None = None,
             maximum: int | None = None) -> int:
    raw = _get(key)
    if raw == "":
        value = default
    else:
        try:
            value = int(raw)
        except ValueError as exc:
            raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{key} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{key} must be <= {maximum}, got {value}")
    return value


def load_env_file(path: Path | None = None) -> Path | None:
    """Load the .env file (if present) and tighten its permissions."""
    env_path = Path(
        os.environ.get("SHORTFORGE_ENV_FILE")
        or path
        or PROJECT_ROOT / ".env"
    )
    if not env_path.exists():
        return None
    try:
        current = env_path.stat().st_mode
        if current & (stat.S_IRWXG | stat.S_IRWXO):
            env_path.chmod(current & ~ (stat.S_IRWXG | stat.S_IRWXO))
    except OSError:
        pass  # best effort; never block startup on chmod
    load_dotenv(env_path, override=False)
    return env_path


def _language_raw(env_path: Path | None) -> str:
    """Narration language from the namespaced var or the .env FILE only.

    ``LANGUAGE`` is a standard GNU gettext variable — English-India
    locales routinely set ``LANGUAGE=en_in:en`` in the process
    environment, and reading it from os.environ leaked the system
    locale into config (validation then failed with
    ``LANGUAGE must be en|hi|ta (beta), got 'en_in:en'``).

    Sources, highest first:
      1. ``SHORTFORGE_LANGUAGE`` (real process env)
      2. ``LANGUAGE`` inside the .env file (read directly — never the
         process env, where gettext may have overruled the file)
      3. default ``en``
    """
    raw = _get("SHORTFORGE_LANGUAGE")
    if not raw and env_path is not None:
        try:
            raw = (dotenv_values(env_path).get("LANGUAGE") or "").strip()
        except Exception:  # noqa: BLE001 - never block startup on this
            raw = ""
    return raw or "en"


def normalize_language(value: str) -> str:
    """Locale/gettext spellings → base tag (``en_in:en``→``en``,
    ``hi_IN``→``hi``, ``ta:ta_LK``→``ta``). Unknown tags pass through
    as their base so validation can reject them."""
    base = re.split(r"[:_-]", (value or "").strip().lower())[0].strip()
    return base or "en"


# Secrets that must never be printed or logged.
_SECRET_KEYS = (
    "GITHUB_TOKEN",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)
_SECRET_PATTERNS = [
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"),      # telegram bot token
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),       # github tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"(bot)(\d{8,10}:[A-Za-z0-9_-]{30,})", re.IGNORECASE),
]


def redact(text: str) -> str:
    """Mask known credential shapes inside arbitrary text."""
    out = text
    for pat in _SECRET_PATTERNS:
        if pat.groups:
            out = pat.sub(r"\1***REDACTED***", out)
        else:
            out = pat.sub("***REDACTED***", out)
    return out


def redact_env(d: dict[str, str]) -> dict[str, str]:
    """Return a copy of *d* with secret values masked."""
    masked = dict(d)
    for key in _SECRET_KEYS:
        if masked.get(key):
            masked[key] = "***REDACTED***"
    return masked


# ---------------------------------------------------------------------------
# Validated configuration object
# ---------------------------------------------------------------------------

@dataclass
class Config:
    # GitHub
    github_token: str = ""
    update_repo: str = "mrdineshpathro/ShortForge"

    # Telegram
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # Ollama
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:3b"
    ollama_num_ctx: int = 4096          # bounded context for 8 GB RAM
    ollama_timeout: int = 300

    # Branding
    channel_name: str = "GithubHacker"

    # TTS
    tts_engine: str = "piper"        # piper | espeak
    tts_command: str = ""            # override: shell template, {wav}/{txt}
    piper_bin: str = ""
    piper_voice: str = ""
    piper_speed: float = 1.0

    # Capture (screen recording)
    capture_backend: str = "auto"    # auto | local | cdp
    playwright_cdp_endpoint: str = ""  # e.g. http://192.168.1.10:9222

    # Presentation (v2.5.0)
    theme: str = "dark"              # dark | light | ocean
    accent_color: str = ""           # optional #RRGGBB accent override

    # Narration language (v2.6.0, β): spoken script + TTS voice code
    language: str = "en"             # en | hi | ta

    # Weekly Telegram digest (opt-in, never sends by default)
    weekly_digest: bool = False

    # Video
    video_width: int = 1080
    video_height: int = 1920
    video_fps: int = 30
    video_duration: int = 40
    font_file: str = DEFAULT_FONT

    # Discovery
    discovery_mode: str = "mixed"       # hidden | popular | mixed
    max_stars: int = 999
    popular_min_stars: int = 1000
    repo_age_days: int = 7
    repo_age_expanded_days: int = 30
    min_results_before_expanding: int = 5

    # Scheduling
    daily_video_limit: int = 3
    prepare_minutes_before: int = 45
    timezone_name: str = "Asia/Kolkata"
    upload_times: tuple[str, ...] = ("12:00", "15:00", "18:00")
    auto_send: bool = True

    # Media extras
    background_music: bool = False
    music_file: str = ""

    # Hardware
    force_software_encoder: bool = False
    release_ollama_memory: bool = True

    # Paths
    output_dir: Path = field(default_factory=lambda: DEFAULT_OUTPUT_DIR)
    log_dir: Path = field(default_factory=lambda: DEFAULT_LOG_DIR)
    db_path: Path = field(default_factory=lambda: DEFAULT_DB_PATH)
    tmp_dir: Path = field(default_factory=lambda: DEFAULT_TMP_DIR)
    log_level: str = "INFO"

    # Telegram API override (tests / proxies); empty = official endpoint
    telegram_api_base: str = ""

    # ------------------------------------------------------------------
    def __post_init__(self) -> None:
        self._validate()

    def _validate(self) -> None:
        if self.discovery_mode not in {"hidden", "popular", "mixed"}:
            raise ConfigError(
                f"DISCOVERY_MODE must be hidden|popular|mixed, got {self.discovery_mode!r}"
            )
        if self.tts_engine not in {"piper", "espeak"}:
            raise ConfigError(
                f"Unsupported TTS_ENGINE {self.tts_engine!r}; "
                "expected 'piper' or 'espeak'."
            )
        if self.tts_command and "{wav}" not in self.tts_command:
            raise ConfigError(
                "TTS_COMMAND must contain the {wav} placeholder "
                "(target WAV path), e.g. "
                "'ssh pc piper --output-file {wav} < {txt}'."
            )
        if self.capture_backend not in {"auto", "local", "cdp", "card"}:
            raise ConfigError(
                f"CAPTURE_BACKEND must be auto|local|cdp|card, "
                f"got {self.capture_backend!r}"
            )
        from .theme import validate_theme
        try:
            validate_theme(self.theme, self.accent_color)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        # Accept locale-style spellings everywhere (en_in:en → en,
        # hi_IN → hi); unknown tags still fail validation below.
        self.language = normalize_language(self.language)
        if self.language not in {"en", "hi", "ta"}:
            raise ConfigError(
                f"LANGUAGE must be en|hi|ta (beta), got {self.language!r}"
            )
        if self.playwright_cdp_endpoint and not \
                self.playwright_cdp_endpoint.startswith(
                    ("ws://", "http://", "https://")):
            raise ConfigError(
                "PLAYWRIGHT_CDP_ENDPOINT must start with ws:// or "
                f"http(s)://, got {self.playwright_cdp_endpoint!r}"
            )
        if self.daily_video_limit < 1:
            raise ConfigError("DAILY_VIDEO_LIMIT must be >= 1")
        if self.prepare_minutes_before < 0:
            raise ConfigError("PREPARE_MINUTES_BEFORE must be >= 0")
        if self.max_stars < 0:
            raise ConfigError("MAX_STARS must be >= 0")
        if self.repo_age_days < 1:
            raise ConfigError("REPO_AGE_DAYS must be >= 1")

        for t in self.upload_times:
            try:
                datetime.strptime(t, "%H:%M")
            except ValueError as exc:
                raise ConfigError(
                    f"UPLOAD_TIMES entries must be HH:MM, got {t!r}"
                ) from exc
        if len(self.upload_times) != self.daily_video_limit:
            raise ConfigError(
                "UPLOAD_TIMES must contain exactly DAILY_VIDEO_LIMIT entries "
                f"({self.daily_video_limit}), got {len(self.upload_times)}"
            )
        ordered = sorted(self.upload_times)
        if ordered != list(self.upload_times):
            raise ConfigError("UPLOAD_TIMES must be in ascending order")
        if len(set(self.upload_times)) != len(self.upload_times):
            raise ConfigError("UPLOAD_TIMES must not contain duplicates")

        if (self.video_width, self.video_height) != (1080, 1920):
            # Allowed, but shorts are defined as 9:16 1080x1920 by spec.
            # 9:16  =>  width * 16 == height * 9
            if self.video_width * 16 != self.video_height * 9:
                raise ConfigError(
                    "VIDEO_WIDTH/VIDEO_HEIGHT must form a 9:16 aspect ratio"
                )
        if self.video_fps not in {24, 25, 30, 60}:
            raise ConfigError(f"VIDEO_FPS must be 24/25/30/60, got {self.video_fps}")
        if not 20 <= self.video_duration <= 60:
            raise ConfigError("VIDEO_DURATION must be between 20 and 60 seconds")

        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(self.timezone_name)
        except Exception as exc:  # noqa: BLE001 - zoneinfo raises several types
            raise ConfigError(
                f"TIMEZONE {self.timezone_name!r} is not a valid tzdata name"
            ) from exc

        if self.piper_speed < 0.5 or self.piper_speed > 2.0:
            raise ConfigError("PIPER_SPEED must be between 0.5 and 2.0")

    # ------------------------------------------------------------------
    @property
    def tz(self):
        from zoneinfo import ZoneInfo

        return ZoneInfo(self.timezone_name)

    @property
    def slot_minutes(self) -> list[int]:
        """Slot times as minutes past midnight, ascending."""
        out = []
        for t in self.upload_times:
            hh, mm = t.split(":")
            out.append(int(hh) * 60 + int(mm))
        return out

    @property
    def github_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ShortForge/2.0 (+https://github.com/mrdineshpathro/ShortForge)",
        }
        if self.github_token:
            headers["Authorization"] = f"Bearer {self.github_token}"
        return headers

    @property
    def telegram_base_url(self) -> str:
        base = self.telegram_api_base or "https://api.telegram.org"
        return base.rstrip("/")

    def redacted_dict(self) -> dict[str, Any]:
        """Flat dict safe for logging."""
        data = {
            "github_token": self.github_token,
            "telegram_bot_token": self.telegram_bot_token,
            "telegram_chat_id": self.telegram_chat_id,
            "update_repo": self.update_repo,
            "ollama_base_url": self.ollama_base_url,
            "ollama_model": self.ollama_model,
            "discovery_mode": self.discovery_mode,
            "max_stars": self.max_stars,
            "daily_video_limit": self.daily_video_limit,
            "upload_times": list(self.upload_times),
            "timezone": self.timezone_name,
            "output_dir": str(self.output_dir),
        }
        return redact_env({k: str(v) for k, v in data.items()})


def load_config(*, env_file: Path | None = None, require_env_file: bool = False) -> Config:
    """Load, validate and return the application configuration."""
    loaded = load_env_file(env_file)
    if require_env_file and loaded is None:
        raise ConfigError(
            "No .env file found. Run `shortforge setup` or "
            "`cp .env.example .env` first."
        )

    # Never from the bare process env (gettext collision) — see helper.
    language = normalize_language(_language_raw(loaded))

    output_dir = Path(_get("OUTPUT_DIR") or DEFAULT_OUTPUT_DIR).expanduser()
    log_dir = Path(_get("LOG_DIR") or DEFAULT_LOG_DIR).expanduser()
    db_path = Path(_get("SHORTFORGE_DB") or DEFAULT_DB_PATH).expanduser()
    tmp_dir = Path(_get("SHORTFORGE_TMP") or DEFAULT_TMP_DIR).expanduser()

    upload_raw = _get("UPLOAD_TIMES", "12:00,15:00,18:00")
    upload_times = tuple(
        part.strip() for part in upload_raw.split(",") if part.strip()
    )

    music = _get("MUSIC_FILE")
    background_music = _get_bool("BACKGROUND_MUSIC", False)
    if music and not background_music:
        # A provided file implies the feature is wanted.
        background_music = True

    cfg = Config(
        github_token=_get("GITHUB_TOKEN"),
        update_repo=_get("SHORTFORGE_UPDATE_REPO", "mrdineshpathro/ShortForge"),
        telegram_bot_token=_get("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_get("TELEGRAM_CHAT_ID"),
        ollama_base_url=_get("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/"),
        ollama_model=_get("OLLAMA_MODEL", "qwen2.5:3b"),
        ollama_num_ctx=_get_int("OLLAMA_NUM_CTX", 4096, minimum=512, maximum=32768),
        ollama_timeout=_get_int("OLLAMA_TIMEOUT", 300, minimum=10),
        channel_name=_get("CHANNEL_NAME", "GithubHacker"),
        tts_engine=_get("TTS_ENGINE", "piper").lower(),
        tts_command=_get("TTS_COMMAND"),
        piper_bin=_get("PIPER_BIN"),
        piper_voice=_get("PIPER_VOICE"),
        piper_speed=float(_get("PIPER_SPEED", "1.0") or 1.0),
        capture_backend=_get("CAPTURE_BACKEND", "auto").lower(),
        playwright_cdp_endpoint=_get("PLAYWRIGHT_CDP_ENDPOINT").rstrip("/"),
        video_width=_get_int("VIDEO_WIDTH", 1080, minimum=320),
        video_height=_get_int("VIDEO_HEIGHT", 1920, minimum=320),
        video_fps=_get_int("VIDEO_FPS", 30),
        video_duration=_get_int("VIDEO_DURATION", 40),
        font_file=_get("FONT_FILE") or detect_font_file(language),
        discovery_mode=_get("DISCOVERY_MODE", "mixed").lower(),
        max_stars=_get_int("MAX_STARS", 999, minimum=0),
        popular_min_stars=_get_int("POPULAR_MIN_STARS", 1000, minimum=1),
        repo_age_days=_get_int("REPO_AGE_DAYS", 7, minimum=1),
        repo_age_expanded_days=_get_int("REPO_AGE_EXPANDED_DAYS", 30, minimum=1),
        min_results_before_expanding=_get_int("MIN_RESULTS_BEFORE_EXPANDING", 5, minimum=1),
        daily_video_limit=_get_int("DAILY_VIDEO_LIMIT", 3, minimum=1, maximum=10),
        prepare_minutes_before=_get_int("PREPARE_MINUTES_BEFORE", 45, minimum=0),
        timezone_name=_get("TIMEZONE", "Asia/Kolkata"),
        upload_times=upload_times,
        auto_send=_get_bool("AUTO_SEND", True),
        theme=(_get("THEME") or "dark").strip().lower(),
        accent_color=_get("ACCENT_COLOR").strip(),
        language=language,
        weekly_digest=_get_bool("WEEKLY_DIGEST", False),
        background_music=background_music,
        music_file=music,
        force_software_encoder=_get_bool("FORCE_SOFTWARE_ENCODER", False),
        release_ollama_memory=_get_bool("RELEASE_OLLAMA_MEMORY", True),
        output_dir=output_dir,
        log_dir=log_dir,
        db_path=db_path,
        tmp_dir=tmp_dir,
        log_level=_get("LOG_LEVEL", "INFO").upper(),
        telegram_api_base=_get("TELEGRAM_API_BASE"),
    )

    if cfg.background_music and cfg.music_file and not Path(cfg.music_file).exists():
        raise ConfigError(f"MUSIC_FILE does not exist: {cfg.music_file}")

    for path in (cfg.output_dir, cfg.log_dir, cfg.tmp_dir):
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigError(f"Cannot create directory {path}: {exc}") from exc

    return cfg


def now_tz(cfg: Config) -> datetime:
    """Current time in the configured timezone."""
    return datetime.now(cfg.tz)
