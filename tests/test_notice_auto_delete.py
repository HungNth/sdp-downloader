"""Tests for silent Download Notices and group auto-deletion behavior."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from helper import load_bot


@pytest.fixture
def bot():
    mod = load_bot()
    mod.db_init()
    mod.settings_load_sync()
    mod.WORK_DIR = mod._test_tmp
    yield mod
    con = getattr(mod._db_local, "con", None)
    if con:
        con.close()


def _make_fake_message(mod, chat_type, chat_id=-10012345, user_id=42, message_id=10, text=""):
    fake_bot = SimpleNamespace(delete_message=AsyncMock(), send_chat_action=AsyncMock())
    chat = SimpleNamespace(id=chat_id, type=chat_type)
    sent_counter = iter(range(900, 1000))

    async def reply(body, **kwargs):
        return SimpleNamespace(
            chat=chat,
            message_id=next(sent_counter),
            bot=fake_bot,
            text=body,
            reply_kwargs=kwargs,
        )

    msg = SimpleNamespace(
        chat=chat,
        from_user=SimpleNamespace(id=user_id, username="tester"),
        message_id=message_id,
        text=text,
        caption=None,
        bot=fake_bot,
        reply=AsyncMock(side_effect=reply),
        reply_video=AsyncMock(return_value=SimpleNamespace(chat=chat, message_id=801, video=None)),
        reply_photo=AsyncMock(return_value=SimpleNamespace(chat=chat, message_id=802)),
        reply_audio=AsyncMock(return_value=SimpleNamespace(chat=chat, message_id=803, audio=None)),
        reply_media_group=AsyncMock(return_value=[]),
    )
    return msg, fake_bot


async def _drain_notice_tasks(mod):
    tasks = list(getattr(mod, "_notice_delete_tasks", ()))
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _patch_sleep(monkeypatch, mod):
    """Fast-forward async sleeps >= 10s (and record 30s notice delays)."""
    delays = []
    real_sleep = asyncio.sleep

    async def fast_sleep(sec):
        if sec >= 10:
            delays.append(sec)
            await real_sleep(0)
            return
        await real_sleep(sec)

    monkeypatch.setattr(mod.asyncio, "sleep", fast_sleep)
    return delays


@pytest.mark.asyncio
async def test_group_and_supergroup_notices_send_silently_and_auto_delete(bot, monkeypatch):
    delays = _patch_sleep(monkeypatch, bot)

    for chat_type in (bot.ChatType.GROUP, bot.ChatType.SUPERGROUP):
        msg, fake_bot = _make_fake_message(bot, chat_type, chat_id=-100555, message_id=77)
        bot._restoring = True
        status, _ = await bot.process_url(fake_bot, msg, "https://youtu.be/test", True, False)
        assert status == "fail"
        await _drain_notice_tasks(bot)

        msg.reply.assert_awaited_once()
        assert msg.reply.await_args.args[0] == bot.t("queue_full")
        assert msg.reply.await_args.kwargs.get("disable_notification") is True
        fake_bot.delete_message.assert_awaited_once_with(-100555, 900)
        assert all(call.args[1] != 77 for call in fake_bot.delete_message.await_args_list)

    assert delays == [30, 30]


@pytest.mark.asyncio
async def test_no_access_and_download_failure_and_long_job_notices_auto_delete_in_group(
    bot, monkeypatch
):
    delays = _patch_sleep(monkeypatch, bot)

    class _NoopCtx:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
    monkeypatch.setattr(bot, "url_is_safe", AsyncMock(return_value=True))
    monkeypatch.setattr(bot, "free_space", lambda: None)

    # 1) Access denied notice via TelegramHandlers.handle_message
    bot.set_setting_sync("notify_no_access", "1")
    bot.set_setting_sync("whitelist", "1")
    bot.settings_load_sync()
    msg_na, bot_na = _make_fake_message(
        bot, bot.ChatType.GROUP, chat_id=-100201, text="https://youtu.be/dQw4w9WgXcQ"
    )
    await bot.handle_message(msg_na, bot_na)
    await _drain_notice_tasks(bot)
    assert msg_na.reply.await_args.kwargs.get("disable_notification") is True
    assert msg_na.reply.await_args.args[0] == bot.t("no_access")
    bot_na.delete_message.assert_awaited_once_with(-100201, 900)

    # 2) Failing enabled-service link (e.g., text-only x.com with allin enabled)
    bot.set_setting_sync("whitelist", "0")
    bot.set_setting_sync("svc:allin", "1")
    bot.settings_load_sync()

    async def fail_all_engines(*args, **kwargs):
        bot._FAIL_REASON.set("err_download")
        return ("fail", None)

    monkeypatch.setattr(bot, "handle_cobalt", AsyncMock(return_value=False))
    monkeypatch.setattr(bot, "try_ytdlp_send", AsyncMock(side_effect=fail_all_engines))
    monkeypatch.setattr(bot, "ytdlp_photos", AsyncMock(return_value=[]))
    monkeypatch.setattr(bot, "fetch_title", AsyncMock(return_value=None))

    msg_fail, bot_fail = _make_fake_message(
        bot, bot.ChatType.SUPERGROUP, chat_id=-100202, text="https://x.com/user/status/123"
    )
    await bot.handle_message(msg_fail, bot_fail)
    await _drain_notice_tasks(bot)
    assert msg_fail.reply.await_args.kwargs.get("disable_notification") is True
    assert msg_fail.reply.await_args.args[0] == bot.t("err_download")
    bot_fail.delete_message.assert_awaited_once_with(-100202, 900)

    # 3) Long-job completion notice
    bot.set_setting_sync("long_job_notify", 5)
    bot.settings_load_sync()
    monkeypatch.setattr(bot, "_do_process", AsyncMock(return_value=("sent", "youtube_video")))
    msg_long, bot_long = _make_fake_message(bot, bot.ChatType.GROUP, chat_id=-100203)
    job = bot._new_job(msg_long, "youtube_video", "video")
    job["ts"] -= 120
    job["url"] = "https://youtu.be/dQw4w9WgXcQ"
    await bot._execute_job(bot_long, msg_long, job["url"], True, False, "chat", None, None, None, job)
    await _drain_notice_tasks(bot)
    assert msg_long.reply.await_args.kwargs.get("disable_notification") is True
    assert msg_long.reply.await_args.args[0].startswith(bot.t("done_long", s=120)[:10])
    bot_long.delete_message.assert_awaited_once_with(-100203, 900)
    assert [d for d in delays if d == 30] == [30, 30, 30]


@pytest.mark.asyncio
async def test_downloader_size_limit_notices_auto_delete_in_group(bot, monkeypatch):
    _patch_sleep(monkeypatch, bot)
    monkeypatch.setattr(bot, "MAX_FILE_SIZE", 10)

    oversized = Path(bot._test_tmp) / "huge.bin"
    oversized.write_bytes(b"0" * 100)

    # too_big_media via send_media
    msg_m, bot_m = _make_fake_message(bot, bot.ChatType.GROUP, chat_id=-100301)

    async def fake_download(_url, dest):
        dest.write_bytes(b"0" * 100)
        return True

    monkeypatch.setattr(bot, "download_file", fake_download)
    ok = await bot.send_media(bot_m, msg_m, [("photo", "https://cdn/pic.jpg")], "test")
    await _drain_notice_tasks(bot)
    assert ok is True
    assert msg_m.reply.await_args.kwargs.get("disable_notification") is True
    bot_m.delete_message.assert_awaited_once_with(-100301, 900)

    # too_big_video via try_ytdlp_send
    msg_v, bot_v = _make_fake_message(bot, bot.ChatType.GROUP, chat_id=-100302)
    monkeypatch.setattr(bot, "ytdlp_download", AsyncMock(return_value=(oversized, None)))
    status, _ = await bot.try_ytdlp_send(bot_v, msg_v, "https://youtu.be/x", [720], False)
    await _drain_notice_tasks(bot)
    assert status == "toobig"
    assert msg_v.reply.await_args.kwargs.get("disable_notification") is True
    bot_v.delete_message.assert_awaited_once_with(-100302, 900)

    # too_big_audio via try_ytdlp_audio
    oversized.write_bytes(b"0" * 100)
    msg_a, bot_a = _make_fake_message(bot, bot.ChatType.GROUP, chat_id=-100303)
    monkeypatch.setattr(bot, "ytdlp_audio", AsyncMock(return_value=(oversized, None)))
    status, _ = await bot.try_ytdlp_audio(bot_a, msg_a, "https://youtu.be/x")
    await _drain_notice_tasks(bot)
    assert status == "toobig"
    assert msg_a.reply.await_args.kwargs.get("disable_notification") is True
    bot_a.delete_message.assert_awaited_once_with(-100303, 900)


@pytest.mark.asyncio
async def test_multiple_failing_links_in_one_group_message_delete_independently(bot, monkeypatch):
    _patch_sleep(monkeypatch, bot)
    bot.access_add_sync("group", "-100401", "full", "Test group")
    bot.settings_load_sync()
    bot._restoring = True
    msg, fake_bot = _make_fake_message(
        bot,
        bot.ChatType.GROUP,
        chat_id=-100401,
        text="https://youtu.be/a1 https://youtu.be/b2",
    )
    await bot.handle_message(msg, fake_bot)
    await _drain_notice_tasks(bot)

    assert msg.reply.await_count == 2
    assert all(c.kwargs.get("disable_notification") is True for c in msg.reply.await_args_list)
    assert sorted(c.args for c in fake_bot.delete_message.await_args_list) == [
        (-100401, 900),
        (-100401, 901),
    ]


@pytest.mark.asyncio
async def test_private_chat_and_miniapp_target_never_auto_delete(bot, monkeypatch):
    sleep_calls = _patch_sleep(monkeypatch, bot)
    bot._restoring = True

    msg, fake_bot = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=42, user_id=42)
    await bot.process_url(fake_bot, msg, "https://youtu.be/test", True, False)
    await _drain_notice_tasks(bot)
    assert msg.reply.await_args.kwargs.get("disable_notification") is True
    fake_bot.delete_message.assert_not_awaited()
    assert sleep_calls == []

    # Mini App synthetic private target
    sent_counter = iter(range(950, 960))
    mini_bot = SimpleNamespace(
        send_message=AsyncMock(
            side_effect=lambda cid, text, **kw: SimpleNamespace(
                chat=SimpleNamespace(id=cid, type=bot.ChatType.PRIVATE),
                message_id=next(sent_counter),
            )
        ),
        delete_message=AsyncMock(),
    )
    target = bot.ChatTarget(mini_bot, 42)
    await bot.process_url(mini_bot, target, "https://youtu.be/test", True, False, via="webapp")
    await _drain_notice_tasks(bot)
    assert mini_bot.send_message.await_args.kwargs.get("disable_notification") is True
    mini_bot.delete_message.assert_not_awaited()
    assert sleep_calls == []


@pytest.mark.asyncio
async def test_zero_delay_disables_auto_deletion_in_groups(bot, monkeypatch):
    sleep_calls = _patch_sleep(monkeypatch, bot)
    bot.set_setting_sync("group_notice_delete_sec", 0)
    bot.settings_load_sync()
    bot._restoring = True

    msg, fake_bot = _make_fake_message(bot, bot.ChatType.GROUP, chat_id=-100501)
    await bot.process_url(fake_bot, msg, "https://youtu.be/test", True, False)
    await _drain_notice_tasks(bot)
    assert msg.reply.await_args.kwargs.get("disable_notification") is True
    fake_bot.delete_message.assert_not_awaited()
    assert sleep_calls == []


@pytest.mark.asyncio
async def test_media_delivery_and_command_replies_are_never_deleted(bot, monkeypatch):
    bot.set_setting_sync("group_notice_delete_sec", 5)
    bot.settings_load_sync()

    # Command replies in group
    bot.access_add_sync("group", "-100601", "full", "Test group")
    bot.settings_load_sync()
    msg_cmd, bot_cmd = _make_fake_message(bot, bot.ChatType.GROUP, chat_id=-100601)
    await bot._telegram_handlers.cmd_id(msg_cmd)
    await bot._telegram_handlers.cmd_start(msg_cmd)
    await _drain_notice_tasks(bot)
    assert msg_cmd.reply.await_count == 2
    bot_cmd.delete_message.assert_not_awaited()

    # Media delivery in group
    img = Path(bot._test_tmp) / "pic.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0test")
    msg_med, bot_med = _make_fake_message(bot, bot.ChatType.GROUP, chat_id=-100602)
    await bot.send_album_files(
        msg_med, [bot.InputMediaPhoto(media=bot.FSInputFile(img))]
    )
    await _drain_notice_tasks(bot)
    msg_med.reply_photo.assert_awaited_once()
    bot_med.delete_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_failure_is_swallowed_cleanly(bot, monkeypatch):
    _patch_sleep(monkeypatch, bot)
    bot._restoring = True

    msg, fake_bot = _make_fake_message(bot, bot.ChatType.GROUP, chat_id=-100701)
    fake_bot.delete_message = AsyncMock(side_effect=RuntimeError("message to delete not found"))
    await bot.process_url(fake_bot, msg, "https://youtu.be/test", True, False)
    await _drain_notice_tasks(bot)

    fake_bot.delete_message.assert_awaited_once_with(-100701, 900)
    assert msg.reply.await_count == 1  # No secondary error reply emitted


@pytest.mark.asyncio
async def test_shutdown_cancels_pending_delete_timers_immediately(bot, monkeypatch):
    started = asyncio.Event()
    gate = asyncio.Event()

    async def gated_sleep(_sec):
        started.set()
        await gate.wait()

    monkeypatch.setattr(bot.asyncio, "sleep", gated_sleep)
    monkeypatch.setattr(bot, "SHUTDOWN_GRACE", 5.0)
    monkeypatch.setattr(bot.dp, "stop_polling", AsyncMock())
    bot._restoring = True

    msg, fake_bot = _make_fake_message(bot, bot.ChatType.GROUP, chat_id=-100801)
    fake_bot.session = SimpleNamespace(close=AsyncMock())
    await bot.process_url(fake_bot, msg, "https://youtu.be/test", True, False)
    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert len(bot._notice_delete_tasks) == 1

    await asyncio.wait_for(bot.shutdown(fake_bot), timeout=0.5)
    assert len(bot._notice_delete_tasks) == 0
    fake_bot.delete_message.assert_not_awaited()


@pytest_asyncio.fixture
async def settings_api(bot):
    bot.WEBAPP_ENABLED = True
    bot.verify_webapp_init_data = lambda token, _: {"id": int(token)} if token.isdigit() else None
    bot.resolve_access = lambda *args: "admin" if args[0] == 777 else "extended"
    with patch.object(bot.web, "AppRunner") as runner, patch.object(bot.web, "TCPSite") as site:
        runner.return_value.setup = AsyncMock()
        site.return_value.start = AsyncMock()
        await bot.start_web_server(SimpleNamespace(send_message=AsyncMock()))
        client = TestClient(TestServer(runner.call_args.args[0]))
    await client.start_server()
    yield client
    await client.close()
    pending = list(bot._background)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_settings_api_exposes_and_clamps_group_notice_delete_sec(bot, settings_api):
    headers = {"X-Telegram-Init-Data": "777"}
    resp = await settings_api.get("/api/settings", headers=headers)
    assert resp.status == 200
    body = await resp.json()
    assert body["settings"]["tunables"]["group_notice_delete_sec"] == 30

    resp = await settings_api.post(
        "/api/settings", json={"group_notice_delete_sec": 45}, headers=headers
    )
    assert resp.status == 200
    assert (await resp.json())["settings"]["tunables"]["group_notice_delete_sec"] == 45
    assert bot.tunable("group_notice_delete_sec") == 45

    resp = await settings_api.post(
        "/api/settings", json={"group_notice_delete_sec": 99999}, headers=headers
    )
    assert (await resp.json())["settings"]["tunables"]["group_notice_delete_sec"] == 3600

    resp = await settings_api.post(
        "/api/settings", json={"group_notice_delete_sec": -10}, headers=headers
    )
    assert (await resp.json())["settings"]["tunables"]["group_notice_delete_sec"] == 0
