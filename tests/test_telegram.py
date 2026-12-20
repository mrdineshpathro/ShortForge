"""Telegram delivery tests (section 11) with a fake API transport.

Cover: credential validation, precise error mapping for 400/401/403/413/
429/5xx, retry_after handling, size guard + compression, per-message
tracking, duplicate prevention, uncertain outcomes and credential
redaction in error text.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from shortforge.config import Config
from shortforge.delivery.telegram import (
    DELIVERY_KINDS, MAX_VIDEO_BYTES, DeliveryManager, TelegramAuthError,
    TelegramBadRequest, TelegramClient, TelegramError,
    TelegramNetworkError, TelegramPermissionError, TelegramRateLimit,
    TelegramServerBusy, TelegramTooLarge,
)


def make_cfg(tmp_path, **kw):
    base = dict(
        telegram_bot_token="123456789:AAAtesttokentesttokentestto",
        telegram_chat_id="-1009999",
        upload_times=("12:00", "15:00", "18:00"),
        daily_video_limit=3,
        output_dir=tmp_path / "out",
        log_dir=tmp_path / "logs",
        db_path=tmp_path / "t.db",
        tmp_dir=tmp_path / "tmp",
    )
    base.update(kw)
    cfg = Config(**base)
    for p in (cfg.output_dir, cfg.log_dir, cfg.tmp_dir):
        p.mkdir(parents=True, exist_ok=True)
    return cfg


@pytest.fixture()
def env(tmp_path):
    from shortforge.db import Database

    cfg = make_cfg(tmp_path)
    db = Database(cfg.db_path)
    yield cfg, db, tmp_path
    db.close()


class ScriptedTransport:
    """Returns queued responses/exceptions per method call."""

    def __init__(self):
        self.queue: dict[str, list] = {}
        self.calls: list[tuple[str, dict]] = []
        self.default = None

    def push(self, method, payload):
        self.queue.setdefault(method, []).append(payload)

    def __call__(self, method, url, *, data=None, files=None, timeout=120):
        self.calls.append((method, data or {}))
        q = self.queue.get(method)
        if q:
            item = q.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        if self.default is not None:
            return self.default(method, data or {})
        raise AssertionError(f"unexpected call {method}")


def ok(payload):
    class R:
        status_code = 200
        headers = {}

        def json(self):
            return {"ok": True, "result": payload}
    return R()


def err(code, description, *, parameters=None):
    class R:
        status_code = code
        headers = {}

        def json(self):
            body = {"ok": False, "error_code": code,
                    "description": description}
            if parameters:
                body["parameters"] = parameters
            return body
    return R()


# ---------------------------------------------------------------------------
# validate_setup diagnostics
# ---------------------------------------------------------------------------
def test_validate_setup_requires_credentials(tmp_path):
    cfg = make_cfg(tmp_path, telegram_bot_token="", telegram_chat_id="")
    client = TelegramClient(cfg, transport=ScriptedTransport())
    with pytest.raises(TelegramAuthError, match="TELEGRAM_BOT_TOKEN"):
        client.validate_setup()
    with pytest.raises(TelegramAuthError, match="TELEGRAM_CHAT_ID"):
        # token present now
        cfg2 = make_cfg(tmp_path, telegram_chat_id="")
        TelegramClient(cfg2, transport=ScriptedTransport()).validate_setup()


def test_validate_setup_maps_401_to_clear_message(env):
    cfg = env[0]
    t = ScriptedTransport()
    t.push("getMe", err(401, "Unauthorized"))
    client = TelegramClient(cfg, transport=t)
    with pytest.raises(TelegramAuthError) as exc:
        client.validate_setup()
    assert "TELEGRAM_BOT_TOKEN" in str(exc.value)
    assert "getMe" in str(exc.value)


def test_validate_setup_maps_missing_chat(env):
    cfg = env[0]
    t = ScriptedTransport()
    t.push("getMe", ok({"id": 1, "username": "bot"}))
    t.push("getChat", err(400, "Bad Request: chat not found"))
    client = TelegramClient(cfg, transport=t)
    with pytest.raises(TelegramError) as exc:
        client.validate_setup()
    assert "chat not found" in str(exc.value).lower() or \
           "TELEGRAM_CHAT_ID" in str(exc.value)


def test_validate_setup_detects_missing_post_rights(env):
    cfg = env[0]
    t = ScriptedTransport()
    t.push("getMe", ok({"id": 1, "username": "bot"}))
    t.push("getChat", ok({"id": cfg.telegram_chat_id, "type": "channel",
                          "title": "Chan"}))
    t.push("getChatMember", ok({"status": "member", "user": {"id": 1}}))
    client = TelegramClient(cfg, transport=t)
    with pytest.raises(TelegramPermissionError) as exc:
        client.validate_setup()
    assert "administrator" in str(exc.value)


def test_validate_setup_success(env):
    cfg = env[0]
    t = ScriptedTransport()
    t.push("getMe", ok({"id": 1, "username": "sf_bot"}))
    t.push("getChat", ok({"id": cfg.telegram_chat_id, "type": "channel",
                          "title": "GithubHacker"}))
    t.push("getChatMember", ok({"status": "administrator",
                                "can_post": True, "user": {"id": 1}}))
    client = TelegramClient(cfg, transport=t)
    info = client.validate_setup()
    assert info["bot"] == "sf_bot"
    assert info["can_post"] is True


# ---------------------------------------------------------------------------
# error mapping for every status the spec lists
# ---------------------------------------------------------------------------
def test_401_403_400_413_mapping(env):
    cfg = env[0]

    def send_with(resp):
        t = ScriptedTransport()
        t.push("sendVideo", resp)
        client = TelegramClient(cfg, transport=t, sleep=lambda s: None)
        video = cfg.output_dir / "v.mp4"
        # bypass pre-flight by faking probe via monkeypatch
        import shortforge.delivery.telegram as tgmod
        orig = TelegramClient.send_video

        def fake_probe(path):
            class R:
                ok = True
            return R()

        # patch the probe used inside send_video
        import shortforge.video.ffmpeg_utils as fu
        old = fu.probe
        fu.probe = lambda p: {"streams": [
            {"codec_type": "video"}, {"codec_type": "audio"}]}
        try:
            video.write_bytes(b"x" * 100)
            with pytest.raises(TelegramError) as exc:
                client.send_video(video, "cap")
            return exc.value
        finally:
            fu.probe = old

    e = send_with(err(401, "Unauthorized"))
    assert isinstance(e, TelegramAuthError)
    e = send_with(err(403, "Forbidden: bot was kicked from the channel"))
    assert isinstance(e, TelegramPermissionError)
    assert "Re-add" in str(e) or "kicked" in str(e)
    e = send_with(err(400, "Bad Request: VIDEO_TITLE_MISSING"))
    assert isinstance(e, TelegramBadRequest)
    e = send_with(err(413, "Payload Too Large"))
    assert isinstance(e, TelegramTooLarge)


def test_429_respects_retry_after(env):
    cfg = env[0]
    slept: list[float] = []
    t = ScriptedTransport()
    t.push("sendVideo", err(429, "Too Many Requests: retry after 7",
                            parameters={"retry_after": 7}))
    t.push("sendVideo", err(429, "Too Many Requests: retry after 7",
                            parameters={"retry_after": 7}))
    t.push("sendVideo", err(429, "Too Many Requests: retry after 7",
                            parameters={"retry_after": 7}))
    t.push("sendVideo", err(429, "Too Many Requests: retry after 7",
                            parameters={"retry_after": 7}))
    t.push("sendVideo", err(429, "Too Many Requests: retry after 7",
                            parameters={"retry_after": 7}))
    client = TelegramClient(cfg, transport=t, sleep=slept.append)
    import shortforge.video.ffmpeg_utils as fu
    old = fu.probe
    fu.probe = lambda p: {"streams": [
        {"codec_type": "video"}, {"codec_type": "audio"}]}
    video = cfg.output_dir / "v.mp4"
    video.write_bytes(b"x" * 100)
    try:
        with pytest.raises(TelegramRateLimit) as exc:
            client.send_video(video, "cap")
    finally:
        fu.probe = old
    assert exc.value.retry_after == 7
    assert slept, "waited between retries"
    assert all(s <= 60 for s in slept), "bounded waits"


def test_5xx_retries_then_server_busy(env):
    cfg = env[0]
    t = ScriptedTransport()
    for _ in range(6):
        t.push("sendVideo", err(503, "Service Unavailable"))
    client = TelegramClient(cfg, transport=t, sleep=lambda s: None)
    import shortforge.video.ffmpeg_utils as fu
    old = fu.probe
    fu.probe = lambda p: {"streams": [
        {"codec_type": "video"}, {"codec_type": "audio"}]}
    video = cfg.output_dir / "v.mp4"
    video.write_bytes(b"x" * 100)
    try:
        with pytest.raises(TelegramServerBusy):
            client.send_video(video, "cap")
    finally:
        fu.probe = old
    assert len([m for m, _ in t.calls if m == "sendVideo"]) >= 5, \
        "retried transient 5xx"


def test_network_timeout_during_upload_is_uncertain(env):
    cfg = env[0]
    import requests as rq
    t = ScriptedTransport()
    for _ in range(5):
        t.push("sendVideo", rq.exceptions.ConnectTimeout("boom"))
    client = TelegramClient(cfg, transport=t, sleep=lambda s: None)
    import shortforge.video.ffmpeg_utils as fu
    old = fu.probe
    fu.probe = lambda p: {"streams": [
        {"codec_type": "video"}, {"codec_type": "audio"}]}
    video = cfg.output_dir / "v.mp4"
    video.write_bytes(b"x" * 100)
    try:
        with pytest.raises(TelegramNetworkError) as exc:
            client.send_video(video, "cap")
    finally:
        fu.probe = old
    assert exc.value.uncertain is True, "flagged uncertain for reconciliation"


# ---------------------------------------------------------------------------
# size guard / compression
# ---------------------------------------------------------------------------
def test_oversized_video_triggers_compression(env, monkeypatch):
    cfg = env[0]
    client = TelegramClient(cfg, transport=ScriptedTransport(),
                            sleep=lambda s: None)
    big = cfg.output_dir / "big.mp4"
    big.write_bytes(b"0" * (MAX_VIDEO_BYTES + 1024))

    compressed = cfg.output_dir / "big_tg.mp4"
    called = {}

    def fake_compress(path):
        called["yes"] = True
        compressed.write_bytes(b"0" * 1000)
        return compressed

    monkeypatch.setattr(client, "compress_video", fake_compress)
    import shortforge.video.ffmpeg_utils as fu
    old = fu.probe
    fu.probe = lambda p: {"streams": [
        {"codec_type": "video"}, {"codec_type": "audio"}]}
    t = ScriptedTransport()
    t.push("sendVideo", ok({"message_id": 55}))
    client._transport = t
    try:
        sent = client.send_video(big, "cap")
    finally:
        fu.probe = old
    assert called.get("yes"), "compression path entered"
    assert sent.message_id == "55"


def test_missing_video_fails_before_upload(env):
    cfg = env[0]
    client = TelegramClient(cfg, transport=ScriptedTransport())
    with pytest.raises(TelegramBadRequest, match="missing"):
        client.send_video(cfg.output_dir / "nope.mp4", "cap")


# ---------------------------------------------------------------------------
# DeliveryManager: 4-message flow, independent tracking, dedupe
# ---------------------------------------------------------------------------
def seeded_job(cfg, db, tmp_path):
    from tests.conftest import FFMPEG, make_dummy_mp4

    out = cfg.output_dir / "owner--repo"
    out.mkdir(parents=True, exist_ok=True)
    (out / "titles.txt").write_text("Title A\nTitle B\n", encoding="utf-8")
    (out / "description.txt").write_text("Desc here\n", encoding="utf-8")
    (out / "tags.txt").write_text("a, b, c\n", encoding="utf-8")
    (out / "hashtags.txt").write_text("#x #y\n", encoding="utf-8")
    (out / "pinned_comment.txt").write_text("Hello?\n", encoding="utf-8")
    (out / "thumbnail_prompt.txt").write_text("prompt\n", encoding="utf-8")
    (out / "seo.json").write_text(
        '{"titles": ["Title A", "Title B"], "description": "D",'
        ' "tags": ["a"], "hashtags": ["#x"],'
        ' "pinned_comment": "P"}', encoding="utf-8")
    video = out / "final_short.mp4"
    if FFMPEG:
        make_dummy_mp4(video, duration=1.0)
    else:                                  # pragma: no cover
        video.write_bytes(b"x" * 2000)
    db.ensure_day_slots("2026-12-20", ["12:00", "15:00", "18:00"])
    job_id = db.create_job(1, "owner/repo")
    db.set_stage(job_id, "READY", video_path=str(video),
                 output_dir=str(out))
    job = db.get_job(job_id)
    job["slot_date"] = "2026-12-20"
    job["slot_no"] = 0
    return job


def ok_transport():
    t = ScriptedTransport()

    def default(method, data):
        if method == "getMe":
            return ok({"id": 1, "username": "b"})
        if method == "getChat":
            return ok({"id": data.get("chat_id"), "type": "channel",
                       "title": "T"})
        if method == "getChatMember":
            return ok({"status": "administrator", "can_post": True,
                       "user": {"id": 1}})
        if method in ("sendVideo", "sendMessage", "sendDocument"):
            return ok({"message_id": 777})
        raise AssertionError(method)

    t.default = default
    return t


def test_delivery_sends_all_four_messages_and_tracks(env):
    cfg, db, tmp_path = env
    job = seeded_job(cfg, db, tmp_path)
    t = ok_transport()
    client = TelegramClient(cfg, transport=t, sleep=lambda s: None)
    mgr = DeliveryManager(cfg, db, client)

    results = mgr.deliver(job)
    assert results == {k: "sent" for k in DELIVERY_KINDS}
    for kind in DELIVERY_KINDS:
        rec = db.get_delivery(job["id"], kind)
        assert rec["state"] == "sent"
        assert rec["telegram_message_id"]
    # daily cap counting point reached exactly once
    assert db.confirmed_uploads_today("2026-12-20") == 1
    # slot marked delivered
    assert db.get_slot("2026-12-20", 0)["state"] == "delivered"


def test_restart_never_duplicates_sent_messages(env):
    cfg, db, tmp_path = env
    job = seeded_job(cfg, db, tmp_path)
    t = ok_transport()
    client = TelegramClient(cfg, transport=t, sleep=lambda s: None)
    mgr = DeliveryManager(cfg, db, client)
    mgr.deliver(job)

    sent_before = len([m for m, _ in t.calls
                       if m in ("sendVideo", "sendMessage",
                                "sendDocument")])
    mgr.deliver(job)          # simulated restart re-runs delivery
    sent_after = len([m for m, _ in t.calls
                      if m in ("sendVideo", "sendMessage",
                               "sendDocument")])
    assert sent_after == sent_before, "no duplicate uploads after restart"
    assert db.confirmed_uploads_today("2026-12-20") == 1


def test_extra_failure_keeps_video_sent_and_retryable(env):
    cfg, db, tmp_path = env
    job = seeded_job(cfg, db, tmp_path)
    t = ScriptedTransport()

    def default(method, data):
        if method == "getMe":
            return ok({"id": 1, "username": "b"})
        if method == "getChat":
            return ok({"id": "-1", "type": "channel", "title": "T"})
        if method == "getChatMember":
            return ok({"status": "administrator", "can_post": True,
                       "user": {"id": 1}})
        if method == "sendVideo":
            return ok({"message_id": 10})
        if method == "sendMessage":
            return err(400, "Bad Request: message is too long")
        if method == "sendDocument":
            return ok({"message_id": 11})
        raise AssertionError(method)

    t.default = default
    client = TelegramClient(cfg, transport=t, sleep=lambda s: None)
    mgr = DeliveryManager(cfg, db, client)
    results = mgr.deliver(job)

    assert results["video"] == "sent"
    assert results["meta"] == "failed"
    assert results["thumbnail"] == "sent" or results["zip"] in (
        "sent", "failed")
    assert db.confirmed_uploads_today("2026-12-20") == 1

    # retry_missing only re-sends the failed extra
    t2 = ok_transport()
    client._transport = t2
    results2 = mgr.retry_missing(job)
    methods = [m for m, _ in t2.calls]
    assert "sendVideo" not in methods, "video never re-uploaded"
    assert results2["video"] == "sent", "already-sent video stays sent"
    assert results2["meta"] == "sent"


def test_uncertain_video_blocks_and_never_automatic_resend(env):
    cfg, db, tmp_path = env
    job = seeded_job(cfg, db, tmp_path)
    import requests as rq

    t = ScriptedTransport()
    t.default = None
    t.push("getMe", ok({"id": 1, "username": "b"}))
    t.push("getChat", ok({"id": "-1", "type": "channel", "title": "T"}))
    t.push("getChatMember", ok({"status": "administrator",
                                "can_post": True, "user": {"id": 1}}))
    for _ in range(5):
        t.push("sendVideo", rq.exceptions.ConnectionError("drop"))
    client = TelegramClient(cfg, transport=t, sleep=lambda s: None)
    mgr = DeliveryManager(cfg, db, client)

    with pytest.raises(TelegramError) as exc:
        mgr.deliver(job)
    assert exc.value.uncertain
    rec = db.get_delivery(job["id"], "video")
    assert rec["state"] == "uncertain"
    slot = db.get_slot(job["slot_date"], job["slot_no"])
    assert slot["state"] == "blocked"

    # automatic retry refuses the uncertain video
    t2 = ok_transport()
    client._transport = t2
    results = mgr.retry_missing(job)
    assert results["video"] == "uncertain"
    assert "sendVideo" not in [m for m, _ in t2.calls]

    # operator reconciliation (resend path) re-sends
    results = mgr.retry_missing(job, reconcile_uncertain=True)
    assert results["video"] == "sent"
    assert "sendVideo" in [m for m, _ in t2.calls]


# ---------------------------------------------------------------------------
# credential hygiene
# ---------------------------------------------------------------------------
def test_errors_never_contain_the_token(env):
    cfg = env[0]
    t = ScriptedTransport()
    t.push("getMe", err(401, f"Unauthorized token={cfg.telegram_bot_token}"))
    client = TelegramClient(cfg, transport=t)
    with pytest.raises(TelegramError) as exc:
        client.validate_setup()
    assert cfg.telegram_bot_token not in str(exc.value)


def test_redact_strips_token_shapes():
    from shortforge.config import redact
    sample = "err for bot 987654321:AAExxxxxxxxxxxxxxxxxxxxxxxxxxxx123 ghp_abcdefghijklmn1234567890abcd"
    out = redact(sample)
    assert "AAExxxxxxxxxxxxxxxxxxxxxxxxxxxx123" not in out
    assert "ghp_abcdefghijklmn1234567890abcd" not in out
