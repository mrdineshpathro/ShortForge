"""Shared pytest fixtures: temp config, fake Ollama, fake Telegram."""

from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def tmp_home(tmp_path, monkeypatch):
    """Isolated SHORTFORGE_HOME + env for every test."""
    home = tmp_path / "sf-home"
    home.mkdir()
    monkeypatch.setenv("SHORTFORGE_HOME", str(home))
    monkeypatch.setenv("SHORTFORGE_ENV_FILE", str(tmp_path / "no.env"))
    # make sure stray env never leaks in
    for key in ("GITHUB_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
                "OUTPUT_DIR", "SHORTFORGE_DB", "UPLOAD_TIMES",
                "DAILY_VIDEO_LIMIT", "DISCOVERY_MODE", "MAX_STARS"):
        monkeypatch.delenv(key, raising=False)
    return home


@pytest.fixture()
def cfg(tmp_home, tmp_path, monkeypatch):
    from shortforge.config import Config

    monkeypatch.setenv("UPLOAD_TIMES", "12:00,15:00,18:00")
    monkeypatch.setenv("DAILY_VIDEO_LIMIT", "3")
    monkeypatch.setenv("PREPARE_MINUTES_BEFORE", "45")
    monkeypatch.setenv("TIMEZONE", "Asia/Kolkata")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:TESTTOKEN_ABCDEFGHijklmnopQRSTUV_wxyz")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-1001234567890")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434")
    monkeypatch.setenv("AUTO_SEND", "true")
    c = Config(
        telegram_bot_token=os.environ["TELEGRAM_BOT_TOKEN"],
        telegram_chat_id=os.environ["TELEGRAM_CHAT_ID"],
        output_dir=tmp_path / "output",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "test.db",
        tmp_dir=tmp_path / "tmp",
        upload_times=("12:00", "15:00", "18:00"),
        daily_video_limit=3,
        prepare_minutes_before=45,
        timezone_name="Asia/Kolkata",
        update_repo="",     # updates off unless a test enables them
        telegram_api_base="http://127.0.0.1:0",  # never hit for real
    )
    c.output_dir.mkdir(parents=True, exist_ok=True)
    c.log_dir.mkdir(parents=True, exist_ok=True)
    c.tmp_dir.mkdir(parents=True, exist_ok=True)
    return c


@pytest.fixture()
def db(cfg):
    from shortforge.db import Database

    database = Database(cfg.db_path)
    yield database
    database.close()


# ---------------------------------------------------------------------------
# Fake Telegram API (section 11/14 testing requirement)
# ---------------------------------------------------------------------------
class FakeTelegram:
    """In-memory Telegram Bot API with controllable failure modes.

    Records every sendVideo with its wall-clock time so tests can assert
    distinct upload times and duplicate prevention.
    """

    def __init__(self):
        self.sent_videos: list[dict] = []
        self.sent_texts: list[str] = []
        self.sent_documents: list[str] = []
        self.message_counter = 1000
        self.fail_mode: str | None = None   # '401','403','400','429','500','timeout','uncertain'
        self.retry_after: float = 1.0
        self.video_calls = 0
        self._lock = threading.Lock()
        self.on_send = None                 # optional hook(call_type)

    def next_id(self) -> str:
        with self._lock:
            self.message_counter += 1
            return str(self.message_counter)

    def reset(self, fail_mode: str | None = None):
        self.fail_mode = fail_mode
        self.video_calls = 0

    # -- transport used by TelegramClient ------------------------------
    def __call__(self, method, url, *, data=None, files=None, timeout=120):
        return self._handle(method, data or {}, files)

    def _handle(self, method: str, data: dict, files):
        import requests

        class Resp:
            def __init__(self, status, payload):
                self.status_code = status
                self._payload = payload
                self.headers = {}

            def json(self):
                return self._payload

        if self.on_send:
            self.on_send(method)

        mode = self.fail_mode
        if method == "getMe":
            if mode == "401":
                return Resp(401, {"ok": False, "error_code": 401,
                                  "description": "Unauthorized"})
            return Resp(200, {"ok": True, "result": {
                "id": 42, "is_bot": True, "username": "shortforge_bot"}})

        if method == "getChat":
            if mode == "403":
                return Resp(200, {"ok": True, "result": {
                    "id": data.get("chat_id"), "type": "channel",
                    "title": "GithubHacker"}})
            if mode == "400chat":
                return Resp(400, {"ok": False, "error_code": 400,
                                  "description": "Bad Request: chat not found"})
            return Resp(200, {"ok": True, "result": {
                "id": data.get("chat_id"), "type": "channel",
                "title": "GithubHacker"}})

        if method == "getChatMember":
            if mode == "403":
                return Resp(200, {"ok": True, "result": {
                    "status": "administrator", "can_post": False,
                    "user": {"id": 42}}})
            return Resp(200, {"ok": True, "result": {
                "status": "administrator", "can_post": True,
                "user": {"id": 42}}})

        if method == "sendVideo":
            self.video_calls += 1
            if mode == "timeout":
                raise requests.exceptions.ConnectTimeout("simulated timeout")
            if mode == "uncertain":
                # connection dropped after bytes may have been sent
                raise requests.exceptions.ConnectionError(
                    "simulated mid-upload drop")
            if mode == "429":
                return Resp(429, {"ok": False, "error_code": 429,
                                  "description": "Too Many Requests: retry after",
                                  "parameters": {"retry_after": int(self.retry_after)}})
            if mode == "500":
                return Resp(503, {"ok": False, "error_code": 503,
                                  "description": "Internal Server Error"})
            if mode == "401":
                return Resp(401, {"ok": False, "error_code": 401,
                                  "description": "Unauthorized"})
            if mode == "403":
                return Resp(403, {"ok": False, "error_code": 403,
                                  "description": "Forbidden: bot was kicked"})
            if mode == "413":
                return Resp(413, {"ok": False, "error_code": 413,
                                  "description": "Payload Too Large"})
            if mode == "400":
                return Resp(400, {"ok": False, "error_code": 400,
                                  "description": "Bad Request: video too large"})
            mid = self.next_id()
            with self._lock:
                self.sent_videos.append({
                    "message_id": mid,
                    "caption": (data or {}).get("caption", ""),
                    "at": __import__("datetime").datetime.now(
                        __import__("zoneinfo").ZoneInfo("Asia/Kolkata")),
                    "filename": (list(files.values())[0][0] if files else ""),
                })
            return Resp(200, {"ok": True, "result": {"message_id": int(mid)}})

        if method == "sendMessage":
            if mode == "meta400":
                return Resp(400, {"ok": False, "error_code": 400,
                                  "description": "Bad Request: message too long"})
            mid = self.next_id()
            self.sent_texts.append((data or {}).get("text", ""))
            return Resp(200, {"ok": True, "result": {"message_id": int(mid)}})

        if method == "sendDocument":
            mid = self.next_id()
            self.sent_documents.append((data or {}).get("caption", ""))
            return Resp(200, {"ok": True, "result": {"message_id": int(mid)}})

        return Resp(400, {"ok": False, "error_code": 400,
                          "description": f"unknown method {method}"})


@pytest.fixture()
def fake_tg():
    return FakeTelegram()


@pytest.fixture()
def delivery(cfg, db, fake_tg, monkeypatch):
    """DeliveryManager wired to the fake Telegram transport."""
    from shortforge.delivery.telegram import DeliveryManager, TelegramClient

    client = TelegramClient(cfg, transport=fake_tg,
                            sleep=lambda s: None)
    return DeliveryManager(cfg, db, client)


# ---------------------------------------------------------------------------
# Fake Ollama
# ---------------------------------------------------------------------------
class FakeOllama:
    """Deterministic stand-in for OllamaClient."""

    def __init__(self):
        self.calls: list[str] = []
        self.script_words = 92
        self.fail_json = 0          # force N invalid JSON attempts

    def ensure_ready(self):
        return None

    def ping(self, timeout: float = 3.0) -> bool:
        return True

    def unload_memory(self) -> bool:
        return True

    def generate(self, prompt, **kw):
        self.calls.append(prompt[:80])
        return "{}"

    def generate_json(self, prompt, *, schema, **kw):
        self.calls.append(prompt[:120])
        keys = set(schema)
        if "hooks" in keys:
            return {"hooks": [
                "You will not believe what this GitHub project just did.",
                "This tiny tool replaced hours of my work overnight.",
                "Stop scrolling — this repo fixes a problem you did not know you had.",
            ]}
        if "selected_index" in keys:
            return {"selected_index": 0, "reason": "punchiest"}
        if "script" in keys:
            cta = kw.get("system", "")
            # ~92 words of neutral filler plus mandated CTA
            body = ("This GitHub project does something genuinely useful for "
                    "developers. It solves a real everyday problem with a "
                    "simple command. The documented features include quick "
                    "setup, clear output and sensible defaults. You get "
                    "useful results without a long configuration guide. "
                    "It runs locally, respects your machine and stays out "
                    "of your way. The maintainers also wrote proper "
                    "documentation, which makes the whole thing easier to "
                    "trust and adopt. Anyone who works with these tools "
                    "should give it a look today.")
            cta_text = ("If you want more developer tools, subscribe to my "
                        "YouTube channel, GithubHacker.")
            text = body + " " + cta_text
            if "corrected_script" in keys:
                return {"ok": "yes", "unsupported_claims": [],
                        "corrected_script": ""}
            return {"script": text, "cta": cta_text}
        if "unsupported_claims" in keys:
            return {"ok": "yes", "unsupported_claims": [],
                    "corrected_script": ""}
        if "titles" in keys:
            return {
                "titles": [
                    "This GitHub Tool Solved A Problem I Didn't Know I Had",
                    "Why Developers Are Starring This Repo Right Now",
                ],
                "description": (
                    "Check out this open-source project on GitHub: "
                    "https://github.com/example/repo — it solves a real "
                    "problem for developers with a simple, local-first "
                    "workflow. Star it on GitHub and subscribe for more."
                ),
                "tags": ["github", "opensource", "developer", "cli",
                         "tools", "python", "linux", "automation",
                         "ai", "security", "selfhosted", "privacy",
                         "local", "free", "terminal", "productivity",
                         "coding", "devops", "utilities", "new"],
                "hashtags": ["#GitHub", "#OpenSource", "#DevTools",
                             "#Coding", "#LearnCoding", "#Programming",
                             "#Python", "#Linux", "#Automation",
                             "#Developer"],
                "pinned_comment": "What would you build with this?",
            }
        if "prompt" in keys:
            return {"prompt": (
                "Vertical 9:16 cinematic tech thumbnail, dark server-room "
                "background with neon green and electric blue glow, huge "
                "bold centered text reading 'DO IT', abstract terminal "
                "panels, high contrast, mobile readable, no people, no "
                "watermark, professional YouTube Shorts thumbnail"
            )}
        # analysis schema
        return {
            "summary": "A focused open-source tool that automates a "
                       "common developer workflow.",
            "what_it_does": "Automates repetitive developer tasks "
                            "through a simple local CLI.",
            "problem_it_solves": "Removes manual steps from everyday "
                                 "development workflows.",
            "interesting_features": ["One-command setup",
                                     "Local-first architecture",
                                     "Clear documentation"],
            "target_audience": "Developers and Linux users",
            "differentiators": "Runs entirely offline with sensible "
                               "defaults.",
            "limitations": "Still maturing; smaller community.",
            "educational_uses": ["Learning CLI design and local-first "
                                 "automation patterns"],
            "platforms": ["Linux", "macOS", "Windows"],
            "languages": ["Python"],
            "verified_claims": ["Open source with documentation",
                                "Runs locally"],
            "category": "developer-tools",
            "key_terms": ["automation", "cli", "developer", "local",
                          "open-source"],
        }


@pytest.fixture()
def fake_ollama():
    return FakeOllama()


# ---------------------------------------------------------------------------
# Fake pipeline (skips AI/recording/rendering; keeps state machine real)
# ---------------------------------------------------------------------------
class FakePipeline:
    """Runs the real stage machine but fakes heavy work."""

    def __init__(self, cfg, db, fake_ollama=None, fail_stages=None):
        self.cfg = cfg
        self.db = db
        self.ollama = fake_ollama or FakeOllama()
        self.fail_stages = set(fail_stages or ())
        self.progress = lambda m: None
        self.executed: list[str] = []

    def run_job(self, job_id, *, force=False, skip_upload=True):
        from shortforge.models import Stage
        from shortforge.pipeline import PipelineError

        job = self.db.get_job(job_id)
        if job is None:
            raise PipelineError(f"Job {job_id} not found")

        if job["stage"] == Stage.FAILED and not force:
            raise PipelineError(job["error"] or "previously failed")

        # Simulate stage progression through READY.
        order = [Stage.DISCOVERED, Stage.ANALYZING, Stage.SCRIPT_GENERATED,
                 Stage.VOICE_GENERATED, Stage.RECORDING, Stage.RENDERING,
                 Stage.VALIDATING, Stage.READY]
        idx = order.index(job["stage"]) if job["stage"] in order else 0
        for stage in order[idx:]:
            if stage in self.fail_stages:
                self.db.set_stage(job_id, Stage.FAILED,
                                  error=f"simulated failure at {stage}",
                                  error_stage=stage)
                raise PipelineError(f"simulated failure at {stage}")
            self.executed.append(stage)
            # create artefacts like the real pipeline does
            out_dir = self.cfg.output_dir / job["full_name"].replace("/", "--")
            out_dir.mkdir(parents=True, exist_ok=True)
            if stage == Stage.ANALYZING:
                (out_dir / "analysis.json").write_text("{}", encoding="utf-8")
            if stage == Stage.SCRIPT_GENERATED:
                (out_dir / "script.txt").write_text(
                    "Hello world script.", encoding="utf-8")
                self.db.set_stage(job_id, stage,
                                  script="Hello world script.",
                                  output_dir=str(out_dir))
                continue
            if stage == Stage.READY:
                video = out_dir / "final_short.mp4"
                if FFMPEG:
                    make_dummy_mp4(video, duration=1.0)
                else:
                    video.write_bytes(b"\x00" * 60_000)
                (out_dir / "titles.txt").write_text(
                    "Title One\nTitle Two\n", encoding="utf-8")
                (out_dir / "thumbnail_prompt.txt").write_text(
                    "prompt", encoding="utf-8")
                self.db.set_stage(job_id, stage,
                                  video_path=str(video),
                                  output_dir=str(out_dir))
                self.db.mark_processed_from_job(job_id)
                continue
            self.db.set_stage(job_id, stage,
                              output_dir=str(out_dir))
        return self.db.get_job(job_id)


@pytest.fixture()
def fake_pipeline_factory(cfg, db, fake_ollama):
    def factory():
        return FakePipeline(cfg, db, fake_ollama)
    return factory


# ---------------------------------------------------------------------------
# Real tiny MP4 (pre-upload validation runs ffprobe, so the file must be
# a genuine playable video). Skipped when ffmpeg is unavailable.
# ---------------------------------------------------------------------------
def _find_ffmpeg() -> str | None:
    import shutil as _sh
    import sys as _sys
    from pathlib import Path as _P
    found = _sh.which("ffmpeg")
    if found:
        return found
    local = _P(__file__).resolve().parent.parent / ".local-tools" / "ffmpeg"
    return str(local) if local.exists() else None


FFMPEG = _find_ffmpeg()
requires_ffmpeg = pytest.mark.skipif(
    FFMPEG is None, reason="ffmpeg not available")


def make_dummy_mp4(path, *, duration: float = 1.0, width: int = 1080,
                   height: int = 1920) -> Path:
    """Create a short valid H.264/AAC MP4 for upload validation tests."""
    import subprocess
    from pathlib import Path

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        FFMPEG, "-hide_banner", "-y",
        "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
        "-t", f"{duration}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k",
        "-movflags", "+faststart",
        str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    return path
