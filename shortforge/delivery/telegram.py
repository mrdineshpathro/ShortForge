"""Telegram automatic delivery (section 11).

Proper diagnostics replace the old generic failure message:
  * getMe validates the bot token;
  * getChat validates the destination;
  * getChatMember checks the bot's channel posting rights;
  * the video is validated before upload;
  * file size is checked against the Bot API limit (50 MB) with
    automatic compression of oversized videos;
  * HTTP 400/401/403/413/429/5xx are mapped to precise causes;
  * retry_after is respected, transient network failures retried;
  * credentials never appear in logs or exception text;
  * uncertain upload outcomes are flagged for reconciliation.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests

from ..config import Config, redact

log = logging.getLogger("shortforge.telegram")

# Bot API hard limit for sendVideo uploads via HTTPS.
MAX_VIDEO_BYTES = 50 * 1024 * 1024   # 50 MB
CHUNK_WARN_BYTES = 45 * 1024 * 1024


class TelegramError(RuntimeError):
    """Base class; message is always credential-free."""

    def __init__(self, message: str, *, error_code: int = 0,
                 description: str = "", retry_after: float | None = None,
                 uncertain: bool = False):
        super().__init__(message)
        self.error_code = error_code
        self.description = description
        self.retry_after = retry_after
        self.uncertain = uncertain   # upload may have succeeded


class TelegramAuthError(TelegramError):
    pass


class TelegramPermissionError(TelegramError):
    pass


class TelegramBadRequest(TelegramError):
    pass


class TelegramTooLarge(TelegramError):
    pass


class TelegramRateLimit(TelegramError):
    pass


class TelegramServerBusy(TelegramError):
    pass


class TelegramNetworkError(TelegramError):
    def __init__(self, message: str, *, uncertain: bool = False, **kw):
        super().__init__(message, uncertain=uncertain, **kw)


@dataclass
class SentMessage:
    message_id: str
    chat_id: str


def _sanitize(text: str) -> str:
    return redact(text or "")


class TelegramClient:
    def __init__(self, cfg: Config, *,
                 sleep: Callable[[float], None] | None = None,
                 session: requests.Session | None = None,
                 transport=None):
        self.cfg = cfg
        self.token = cfg.telegram_bot_token
        self.chat_id = cfg.telegram_chat_id
        self.base = cfg.telegram_base_url
        self.session = session or requests.Session()
        self._sleep = sleep or __import__("time").sleep
        # injectable transport for tests: callable(method, url, **kw) -> Response
        self._transport = transport

    # ------------------------------------------------------------------
    @property
    def _api(self) -> str:
        # NOTE: token embedded in URL — never log this.
        return f"{self.base}/bot{self.token}"

    def _post(self, method: str, *, data: dict | None = None,
              files: dict | None = None, timeout: int = 120,
              max_retries: int = 4) -> Any:
        url = f"{self._api}/{method}"
        attempt = 0
        last: Exception | None = None
        while attempt <= max_retries:
            attempt += 1
            try:
                if self._transport is not None:
                    resp = self._transport(
                        method, url, data=data, files=files, timeout=timeout,
                    )
                elif files:
                    resp = self.session.post(
                        url, data=data or {}, files=files, timeout=timeout,
                    )
                else:
                    resp = self.session.post(
                        url, json=data or {}, timeout=timeout,
                    )
            except (requests.ConnectionError, requests.Timeout) as exc:
                # Temporary network failure — safe to retry; an upload that
                # timed out mid-flight is potentially ambiguous.
                last = TelegramNetworkError(
                    f"Network error calling {method}: {type(exc).__name__}",
                    uncertain=bool(files),
                )
                if attempt <= max_retries:
                    self._sleep(min(2.0 ** attempt, 30))
                    continue
                raise last from exc
            except requests.RequestException as exc:
                raise TelegramNetworkError(
                    f"Request failed for {method}: {type(exc).__name__}"
                ) from exc

            if resp.status_code == 429 or (
                resp.status_code == 400 and _is_rate_limited(resp)
            ):
                retry_after = _retry_after(resp)
                if attempt <= max_retries:
                    self._sleep(min(retry_after or 5.0, 60))
                    continue
                raise TelegramRateLimit(
                    f"Telegram rate limit on {method} — retry after "
                    f"{retry_after or '?'}s",
                    error_code=429, retry_after=retry_after,
                )

            if resp.status_code >= 500:
                if attempt <= max_retries:
                    self._sleep(min(2.0 ** attempt, 30))
                    continue
                raise TelegramServerBusy(
                    f"Telegram server error {resp.status_code} on {method}",
                    error_code=resp.status_code,
                )

            try:
                payload = resp.json()
            except ValueError:
                payload = {"ok": False,
                           "description": f"non-JSON response "
                                          f"(HTTP {resp.status_code})"}

            if payload.get("ok"):
                return payload.get("result")

            code = int(payload.get("error_code") or resp.status_code or 0)
            desc = _sanitize(str(payload.get("description", "")))
            raise self._map_error(method, code, desc, resp, files=bool(files))

        raise TelegramNetworkError(f"Exhausted retries for {method}: {last}")

    # ------------------------------------------------------------------
    @staticmethod
    def _map_error(method: str, code: int, desc: str, resp, *,
                   files: bool) -> TelegramError:
        low = desc.lower()
        common = {"error_code": code, "description": desc}

        if code == 401 or "unauthorized" in low:
            return TelegramAuthError(
                "Telegram rejected the bot token (HTTP 401). "
                "Check TELEGRAM_BOT_TOKEN in .env — getMe failed.",
                **common,
            )
        if code == 403:
            if "kicked" in low or "bot was blocked" in low:
                return TelegramPermissionError(
                    "The bot was removed from the destination chat. "
                    "Re-add it as an administrator with posting rights. "
                    f"({desc})", **common,
                )
            if "rights" in low or "not enough rights" in low \
                    or "can't post" in low or "permission" in low:
                return TelegramPermissionError(
                    "The bot lacks permission to post in this channel. "
                    "Make it an admin with 'Post Messages' enabled. "
                    f"({desc})", **common,
                )
            return TelegramPermissionError(
                f"Telegram refused access (HTTP 403): {desc}", **common,
            )
        if code == 413 or "too large" in low or "payload too large" in low:
            return TelegramTooLarge(
                "Video exceeds the Telegram Bot API upload limit "
                "(50 MB). It will be compressed and retried. "
                f"({desc})", **common,
            )
        if code == 400:
            if "file is too big" in low or "max file" in low:
                return TelegramTooLarge(
                    f"Telegram says the file is too large: {desc}", **common,
                )
            if "chat not found" in low or "chat_id" in low:
                return TelegramBadRequest(
                    "Destination chat not found (HTTP 400). Check "
                    "TELEGRAM_CHAT_ID and make sure the bot is a member "
                    f"of the channel. ({desc})", **common,
                )
            if "wrong file" in low or "wrong format" in low or "video" in low:
                return TelegramBadRequest(
                    f"Telegram rejected the video format: {desc}", **common,
                )
            if "message is too long" in low:
                return TelegramBadRequest(
                    f"Caption exceeds Telegram's 1024-character limit: {desc}",
                    **common,
                )
            return TelegramBadRequest(
                f"Telegram rejected the request (HTTP 400): {desc}", **common,
            )
        return TelegramError(
            f"Telegram error {code} on {method}: {desc}", **common,
        )

    # ------------------------------------------------------------------
    # credential / destination validation
    # ------------------------------------------------------------------
    def validate_setup(self) -> dict[str, Any]:
        """getMe + getChat + posting-rights check with clear diagnostics."""
        if not self.token:
            raise TelegramAuthError(
                "TELEGRAM_BOT_TOKEN is empty. Create a bot with "
                "@BotFather, then put the token in .env."
            )
        if not self.chat_id:
            raise TelegramAuthError(
                "TELEGRAM_CHAT_ID is empty. Add your bot to the target "
                "channel as admin, then read the chat id (e.g. -100...)."
            )

        me = self._post("getMe", timeout=15)
        bot_username = me.get("username", "")

        chat = self._post("getChat", data={"chat_id": self.chat_id},
                          timeout=15)
        chat_type = chat.get("type", "")
        chat_title = chat.get("title") or chat.get("username") or ""

        rights: dict[str, Any] = {"can_post": True, "detail": "n/a"}
        if chat_type in ("channel", "group", "supergroup"):
            try:
                member = self._post(
                    "getChatMember",
                    data={"chat_id": self.chat_id, "user_id": me["id"]},
                    timeout=15,
                )
                status = member.get("status", "")
                can_post = member.get("can_post")
                is_admin = status in ("creator", "administrator")
                if can_post is None:
                    can_post = is_admin
                rights = {"can_post": bool(can_post), "status": status,
                          "detail": f"bot status={status}"}
                if not can_post:
                    raise TelegramPermissionError(
                        f"Bot @{bot_username} is not allowed to post in "
                        f"'{chat_title}'. Promote it to administrator with "
                        "the 'Post Messages' permission."
                    )
            except TelegramError:
                raise
            except Exception as exc:  # noqa: BLE001
                rights = {"can_post": None,
                          "detail": f"rights check failed: {exc}"}

        return {
            "bot": bot_username,
            "chat_id": str(self.chat_id),
            "chat_type": chat_type,
            "chat_title": chat_title,
            **rights,
        }

    # ------------------------------------------------------------------
    # sending primitives
    # ------------------------------------------------------------------
    @staticmethod
    def _video_size(path: Path) -> int:
        return path.stat().st_size

    def compress_video(self, path: Path) -> Path:
        """Re-encode oversized videos until under the 50 MB limit."""
        from ..video.ffmpeg_utils import media_duration, run_ffmpeg

        out = path.with_name(path.stem + "_tg.mp4")
        dur = media_duration(path) or 40.0
        # aim bitrate so final size < 44 MB with headroom
        target_bits = (44 * 1024 * 1024 * 8) / max(dur, 1.0)
        crf = 26
        scale = "scale=1080:1920"
        for _ in range(4):
            v_bitrate = int(target_bits * 0.9)
            run_ffmpeg([
                "-i", str(path),
                "-vf", f"{scale},format=yuv420p",
                "-c:v", "libx264", "-preset", "fast", "-crf", str(crf),
                "-b:v", str(v_bitrate), "-maxrate", str(v_bitrate),
                "-bufsize", str(v_bitrate * 2),
                "-c:a", "aac", "-b:a", "96k", "-ar", "44100", "-ac", "2",
                "-movflags", "+faststart",
                str(out),
            ], timeout=900)
            if self._video_size(out) <= MAX_VIDEO_BYTES:
                return out
            crf += 3
            scale = "scale=720:1280"
        raise TelegramTooLarge(
            "Could not compress the video below Telegram's 50 MB limit. "
            "Reduce VIDEO_DURATION or lower the recording bitrate."
        )

    def send_video(self, path: Path, caption: str) -> SentMessage:
        """sendVideo with validation, size guard and precise errors."""
        path = Path(path)
        if not path.exists():
            raise TelegramBadRequest(f"Video file missing: {path.name}")

        from ..video.validator import validate_video
        # Light pre-flight: ensure the file is a playable MP4 (use a
        # generous expected duration so we only check integrity here).
        try:
            from ..video.ffmpeg_utils import probe
            data = probe(path)
            kinds = {s.get("codec_type") for s in data.get("streams", [])}
            if "video" not in kinds:
                raise TelegramBadRequest(
                    "Pre-upload validation failed: no video stream."
                )
            if "audio" not in kinds:
                raise TelegramBadRequest(
                    "Pre-upload validation failed: no audio stream."
                )
        except TelegramError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TelegramBadRequest(
                f"Pre-upload validation failed: {exc}"
            ) from exc

        size = self._video_size(path)
        if size > MAX_VIDEO_BYTES:
            log.info("Video is %.1f MB — compressing for Telegram.",
                     size / (1024 * 1024))
            path = self.compress_video(path)
            size = self._video_size(path)

        upload = path
        data: dict[str, Any] = {
            "chat_id": self.chat_id,
            "caption": caption[:1024],
            "supports_streaming": "true",
        }
        mime = mimetypes.guess_type(path.name)[0] or "video/mp4"
        files = {
            "video": (path.name, open(upload, "rb"), mime),
        }
        try:
            result = self._post("sendVideo", data=data, files=files,
                                timeout=300)
        finally:
            for f in files.values():
                try:
                    f[1].close()
                except Exception:  # noqa: BLE001
                    pass

        msg_id = str(result.get("message_id", ""))
        if not msg_id:
            raise TelegramNetworkError(
                "sendVideo returned success without a message id — "
                "outcome uncertain; flagged for reconciliation.",
                uncertain=True,
            )
        return SentMessage(message_id=msg_id, chat_id=str(self.chat_id))

    def send_text(self, text: str) -> SentMessage:
        result = self._post("sendMessage", data={
            "chat_id": self.chat_id,
            "text": text[:4096],
            "disable_web_page_preview": "true",
        }, timeout=60)
        return SentMessage(message_id=str(result.get("message_id", "")),
                           chat_id=str(self.chat_id))

    def send_document(self, path: Path, caption: str = "") -> SentMessage:
        path = Path(path)
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        files = {"document": (path.name, open(path, "rb"), mime)}
        data: dict[str, Any] = {"chat_id": self.chat_id}
        if caption:
            data["caption"] = caption[:1024]
        try:
            result = self._post("sendDocument", data=data, files=files,
                                timeout=300)
        finally:
            for f in files.values():
                try:
                    f[1].close()
                except Exception:  # noqa: BLE001
                    pass
        return SentMessage(message_id=str(result.get("message_id", "")),
                           chat_id=str(self.chat_id))


def _is_rate_limited(resp) -> bool:
    try:
        desc = str(resp.json().get("description", "")).lower()
    except Exception:  # noqa: BLE001
        return False
    return "too many requests" in desc or "retry after" in desc


def _retry_after(resp) -> float | None:
    try:
        params = resp.json().get("parameters", {})
        ra = params.get("retry_after")
        return float(ra) if ra is not None else None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Four-message delivery flow with independent per-message tracking
# ---------------------------------------------------------------------------

DELIVERY_KINDS = ("video", "meta", "thumbnail", "zip")


class DeliveryManager:
    """Sends the 4-message package, tracking each message separately.

    Guarantees:
      * a confirmed video (message id saved) is never re-uploaded;
      * missing extras (2/3/4) are retried without re-sending the video;
      * uncertain video uploads block the slot until reconciled;
      * restart-safe via the `deliveries` table.
    """

    def __init__(self, cfg: Config, db, client: TelegramClient):
        self.cfg = cfg
        self.db = db
        self.client = client

    # ------------------------------------------------------------------
    def deliver(self, job: dict[str, Any], *,
                progress=None) -> dict[str, str]:
        """Run all four messages; returns kind -> final state."""
        job_id = int(job["id"])
        results: dict[str, str] = {}

        # Validate credentials once per package (cheap, clear diagnostics).
        existing_video = self.db.get_delivery(job_id, "video")
        if not (existing_video and existing_video["state"] == "sent"):
            if progress:
                progress("Validating Telegram credentials")
            self.client.validate_setup()

        outcomes = {
            "video": lambda: self._send_video(job),
            "meta": lambda: self._send_meta(job),
            "thumbnail": lambda: self._send_thumbnail(job),
            "zip": lambda: self._send_zip(job),
        }

        for kind in DELIVERY_KINDS:
            record = self.db.get_delivery(job_id, kind)
            if record and record["state"] == "sent":
                results[kind] = "sent"   # never duplicate
                continue
            if progress:
                progress(f"Sending {kind} message")
            try:
                msg_id = outcomes[kind]()
                self.db.upsert_delivery(job_id, kind, "sent",
                                        message_id=msg_id)
                results[kind] = "sent"
            except TelegramError as exc:
                state = "uncertain" if exc.uncertain else "failed"
                self.db.upsert_delivery(job_id, kind, state,
                                        error=str(exc))
                results[kind] = state
                log.error("Delivery '%s' %s: %s", kind, state, exc)
                if kind == "video" and state == "uncertain":
                    # Block the slot until an operator reconciles.
                    self._block_slot(job)
                    raise
                if kind == "video":
                    raise
                # Extras failing do not fail the video; continue.
        return results

    # ------------------------------------------------------------------
    def retry_missing(self, job: dict[str, Any], *,
                      progress=None,
                      reconcile_uncertain: bool = False) -> dict[str, str]:
        """Retry only messages that are not 'sent' (no video re-upload).

        An 'uncertain' video is NOT re-sent automatically (that could
        duplicate a message the user already received) unless
        *reconcile_uncertain* is set — the operator explicitly vouches
        for the resend via `shortforge resend <job>`.
        """
        job_id = int(job["id"])
        results: dict[str, str] = {}
        for kind in DELIVERY_KINDS:
            record = self.db.get_delivery(job_id, kind)
            if record and record["state"] == "sent":
                results[kind] = "sent"
                continue
            if kind == "video" and not reconcile_uncertain:
                video = self.db.get_delivery(job_id, "video")
                if video and video["state"] == "uncertain":
                    results[kind] = "uncertain"   # needs reconciliation
                    continue
            if progress:
                progress(f"Retrying {kind} message")
            try:
                if kind == "video":
                    msg_id = self._send_video(job)
                elif kind == "meta":
                    msg_id = self._send_meta(job)
                elif kind == "thumbnail":
                    msg_id = self._send_thumbnail(job)
                else:
                    msg_id = self._send_zip(job)
                self.db.upsert_delivery(job_id, kind, "sent",
                                        message_id=msg_id)
                results[kind] = "sent"
            except TelegramError as exc:
                state = "uncertain" if exc.uncertain else "failed"
                self.db.upsert_delivery(job_id, kind, state, error=str(exc))
                results[kind] = state
                log.error("Retry '%s' %s: %s", kind, state, exc)
        return results

    # ------------------------------------------------------------------
    def _block_slot(self, job: dict[str, Any]) -> None:
        if job.get("slot_date") and job.get("slot_no") is not None:
            self.db.set_slot_state(job["slot_date"], int(job["slot_no"]),
                                   "blocked")

    def _send_video(self, job: dict[str, Any]) -> str:
        video = Path(job["video_path"])
        title = self._recommended_title(job)
        repo_name = job["full_name"]
        url = f"https://github.com/{repo_name}"
        caption = f"{title}\n\nRepo: {repo_name}\n{url}"
        sent = self.client.send_video(video, caption)
        # Record the confirmed upload (daily-cap counting point).
        if job.get("slot_date") is not None:
            self.db.record_upload(
                int(job["id"]), job["slot_date"], int(job["slot_no"]),
                sent.message_id,
            )
            self.db.set_slot_state(
                job["slot_date"], int(job["slot_no"]), "delivered",
                delivered_at=__import__("datetime").datetime.utcnow()
                .isoformat(timespec="seconds"),
            )
        return sent.message_id

    def _send_meta(self, job: dict[str, Any]) -> str:
        bundle = self._load_seo(job)
        out_dir = Path(job["output_dir"])
        alt_title = (bundle.get("titles") or [""] * 2)[1] or \
            (bundle.get("titles") or [""])[0]
        parts = [
            f"Alt title: {alt_title}",
            "",
            "Description:",
            bundle.get("description", ""),
            "",
            "Tags:",
            ", ".join(bundle.get("tags", [])),
            "",
            "Hashtags:",
            " ".join(bundle.get("hashtags", [])),
            "",
            "Pinned comment:",
            bundle.get("pinned_comment", ""),
        ]
        sent = self.client.send_text("\n".join(parts))
        return sent.message_id

    def _send_thumbnail(self, job: dict[str, Any]) -> str:
        out_dir = Path(job["output_dir"])
        # Real rendered image (v2.7.0) — lossless document, ready to
        # upload to YouTube as-is.
        jpg = out_dir / "thumbnail.jpg"
        if jpg.exists() and jpg.stat().st_size > 0:
            sent = self.client.send_document(
                jpg,
                caption=f"Thumbnail — {job.get('full_name', '')} "
                        f"({jpg.stat().st_size // 1024} KB)",
            )
            return sent.message_id
        # Legacy fallback: prompt text for external image generators.
        prompt_file = out_dir / "thumbnail_prompt.txt"
        prompt = prompt_file.read_text(encoding="utf-8") \
            if prompt_file.exists() else ""
        text = (
            "Thumbnail generation prompt:\n\n"
            + prompt
            + "\n\n(1080x1920, vertical 9:16, dark tech background, "
              "neon accents, max 4 words, no humans, no watermark)"
        )
        sent = self.client.send_text(text)
        return sent.message_id

    def _send_zip(self, job: dict[str, Any]) -> str:
        out_dir = Path(job["output_dir"])
        zip_path = out_dir / "content_package.zip"
        if not zip_path.exists():
            from ..video.editor import VideoEditor
            files = [
                out_dir / n for n in (
                    "repository.json", "README.md", "analysis.json",
                    "script.txt", "voiceover.mp3", "subtitles.srt",
                    "timestamps.json", "titles.txt", "description.txt",
                    "tags.txt", "hashtags.txt", "thumbnail_prompt.txt",
                    "thumbnail.jpg", "pinned_comment.txt",
                    "final_short.mp4",
                )
            ]
            VideoEditor(self.cfg).make_zip(out_dir, files, zip_path)
        sent = self.client.send_document(
            zip_path, caption=f"ShortForge asset pack — {job['full_name']}"
        )
        return sent.message_id

    # ------------------------------------------------------------------
    @staticmethod
    def _load_seo(job: dict[str, Any]) -> dict[str, Any]:
        import json

        out_dir = Path(job["output_dir"])
        seo_file = out_dir / "seo.json"
        if seo_file.exists():
            try:
                return json.loads(seo_file.read_text(encoding="utf-8"))
            except ValueError:
                pass
        # Reconstruct from individual txt files when present.
        def rd(name: str) -> str:
            p = out_dir / name
            return p.read_text(encoding="utf-8").strip() if p.exists() else ""
        titles = [t for t in rd("titles.txt").splitlines() if t.strip()]
        return {
            "titles": titles,
            "description": rd("description.txt"),
            "tags": [t.strip() for t in rd("tags.txt").split(",") if t.strip()],
            "hashtags": rd("hashtags.txt").split(),
            "pinned_comment": rd("pinned_comment.txt"),
        }

    @staticmethod
    def _recommended_title(job: dict[str, Any]) -> str:
        out_dir = Path(job["output_dir"])
        titles_file = out_dir / "titles.txt"
        if titles_file.exists():
            for line in titles_file.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    return line.strip()[:95]
        return f"Look what I found on GitHub: {job['full_name']}"
