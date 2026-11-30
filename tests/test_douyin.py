"""Tests for dedicated Douyin Service, URL canonicalization, and fast-fail cookie handling."""
import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from helper import load_bot

DOUYIN_ID = "7713540647089840037"
CANONICAL = f"https://www.douyin.com/video/{DOUYIN_ID}"
DOUYIN_URLS = (
    "https://v.douyin.com/afnr95gV9kM/",
    f"https://www.iesdouyin.com/share/video/{DOUYIN_ID}/?region=VN&app=aweme",
    CANONICAL,
    f"https://www.douyin.com/user/MS4wLjABAAAA?modal_id={DOUYIN_ID}",
)


@contextmanager
def _bot_with_db(**env):
    mod = load_bot(**env)
    mod.db_init()
    mod.settings_load_sync()
    try:
        yield mod
    finally:
        con = getattr(mod._db_local, "con", None)
        if con:
            con.close()


def _make_message(mod, chat_type=None):
    ct = chat_type or mod.ChatType.GROUP
    fake_bot = SimpleNamespace(delete_message=AsyncMock(), send_chat_action=AsyncMock())
    chat = SimpleNamespace(id=-1001234, type=ct)
    return (
        SimpleNamespace(
            chat=chat,
            from_user=SimpleNamespace(id=42, username="tester"),
            message_id=11,
            bot=fake_bot,
            reply=AsyncMock(return_value=SimpleNamespace(chat=chat, message_id=99, bot=fake_bot)),
            reply_audio=AsyncMock(return_value=SimpleNamespace(chat=chat, message_id=100, audio=None)),
        ),
        fake_bot,
    )


class _NoopCtx:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def test_douyin_service_detection_and_isolation():
    enabled = load_bot(ENABLE_DOUYIN=1, ENABLE_TIKTOK=1)
    assert enabled.SERVICES["douyin"]["default"] is False
    assert enabled.SERVICES["douyin"]["tier"] == "basic"
    assert enabled.SERVICES["douyin"]["engines"] == ("ytdlp",)
    assert list(enabled.SERVICES)[-1] == "allin"

    for url in DOUYIN_URLS:
        assert enabled._platform(url) == "douyin"
        assert enabled.extract_urls(f"check {url} now") == [url]
        assert enabled._needs_extended(url) is False

    assert enabled._platform("https://vm.tiktok.com/ZMabcdef/") == "tiktok"

    disabled_with_allin = load_bot(ENABLE_DOUYIN=0, ENABLE_TIKTOK=1, ENABLE_ALLIN=1)
    for url in DOUYIN_URLS:
        assert disabled_with_allin.extract_urls(url) == []


@pytest_asyncio.fixture
async def services_api():
    with _bot_with_db(ENABLE_DOUYIN=1) as bot:
        bot.WEBAPP_ENABLED = True
        bot.verify_webapp_init_data = lambda token, _: {"id": int(token)} if token.isdigit() else None
        bot.resolve_access = lambda *args: "admin" if args[0] == 777 else "extended"
        with patch.object(bot.web, "AppRunner") as runner, patch.object(bot.web, "TCPSite") as site:
            runner.return_value.setup = AsyncMock()
            site.return_value.start = AsyncMock()
            await bot.start_web_server(SimpleNamespace(send_message=AsyncMock()))
            client = TestClient(TestServer(runner.call_args.args[0]))
        await client.start_server()
        try:
            yield bot, client
        finally:
            await client.close()
            for task in list(bot._background):
                task.cancel()
            await asyncio.gather(*list(bot._background), return_exceptions=True)


@pytest.mark.asyncio
async def test_services_api_exposes_douyin_and_toggles_live(services_api):
    bot, client = services_api
    headers = {"X-Telegram-Init-Data": "777"}
    resp = await client.get("/api/services", headers=headers)
    assert resp.status == 200
    svcs = {s["id"]: s for s in (await resp.json())["services"]}
    assert "douyin" in svcs
    assert svcs["douyin"]["label"] == "Douyin"
    assert svcs["douyin"]["tier"] == "basic"
    assert svcs["douyin"]["enabled"] is False

    resp = await client.post("/api/settings", json={"svc:douyin": "1"}, headers=headers)
    assert resp.status == 200
    assert bot.extract_urls(DOUYIN_URLS[0]) == [DOUYIN_URLS[0]]

    resp = await client.post("/api/settings", json={"svc:douyin": "0"}, headers=headers)
    assert resp.status == 200
    assert bot.extract_urls(DOUYIN_URLS[0]) == []


@pytest.mark.asyncio
async def test_douyin_shortlink_resolves_canonicalizes_and_skips_cobalt(monkeypatch):
    with _bot_with_db(ENABLE_DOUYIN=1, TITLES_MODE="all") as bot:
        msg, fake_bot = _make_message(bot, bot.ChatType.PRIVATE)
        resolve_mock = AsyncMock(return_value=f"{CANONICAL}?previous_page=app_code_link")
        safe_mock = AsyncMock(return_value=True)
        title_mock = AsyncMock(return_value="Douyin Title")
        video_mock = AsyncMock(return_value="sent")
        cobalt_mock = AsyncMock(return_value=True)

        monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
        monkeypatch.setattr(bot, "resolve_redirect", resolve_mock)
        monkeypatch.setattr(bot, "url_is_safe", safe_mock)
        monkeypatch.setattr(bot, "fetch_title", title_mock)
        monkeypatch.setattr(bot, "_video_with_cache", video_mock)
        monkeypatch.setattr(bot, "handle_cobalt", cobalt_mock)

        status, _ = await bot._do_process(
            fake_bot, msg, DOUYIN_URLS[0], True, False, "douyin", "douyin"
        )
        assert status == "sent"
        resolve_mock.assert_awaited_once_with(DOUYIN_URLS[0])
        safe_mock.assert_awaited_once_with(f"{CANONICAL}?previous_page=app_code_link")
        title_mock.assert_awaited_once_with(CANONICAL)
        video_mock.assert_awaited_once()
        assert video_mock.await_args.args[2] == CANONICAL
        assert video_mock.await_args.args[3] == CANONICAL
        cobalt_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_douyin_direct_forms_canonicalize_without_redirect_for_video_and_audio(monkeypatch):
    with _bot_with_db(ENABLE_DOUYIN=1) as bot:
        resolve_mock = AsyncMock(side_effect=AssertionError("should not resolve redirect"))
        monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
        monkeypatch.setattr(bot, "resolve_redirect", resolve_mock)
        monkeypatch.setattr(bot, "fetch_title", AsyncMock(return_value=None))

        for direct_url in DOUYIN_URLS[1:]:
            msg, fake_bot = _make_message(bot, bot.ChatType.PRIVATE)
            video_mock = AsyncMock(return_value="sent")
            monkeypatch.setattr(bot, "_video_with_cache", video_mock)
            status, _ = await bot._do_process(
                fake_bot, msg, direct_url, True, False, "douyin", "douyin"
            )
            assert status == "sent"
            assert video_mock.await_args.args[2] == CANONICAL
            assert video_mock.await_args.args[3] == CANONICAL

        # Audio mode on shortlink resolves + checks canonical cache key + calls try_ytdlp_audio
        audio_msg, audio_bot = _make_message(bot, bot.ChatType.PRIVATE)
        cache_calls = []
        monkeypatch.setattr(
            bot,
            "resolve_redirect",
            AsyncMock(return_value=f"https://www.iesdouyin.com/share/video/{DOUYIN_ID}/?a=1"),
        )
        monkeypatch.setattr(bot, "url_is_safe", AsyncMock(return_value=True))
        monkeypatch.setattr(
            bot,
            "cache_get",
            lambda u, aud: cache_calls.append((u, aud)) or None,
        )
        audio_mock = AsyncMock(return_value=("sent", None))
        monkeypatch.setattr(bot, "try_ytdlp_audio", audio_mock)

        status, _ = await bot._do_process(
            audio_bot, audio_msg, DOUYIN_URLS[0], True, True, "douyin", "douyin"
        )
        assert status == "sent"
        assert cache_calls == [(CANONICAL, True)]
        assert audio_mock.await_args.args[2] == CANONICAL


@pytest.mark.asyncio
async def test_douyin_unsafe_redirect_rejected_and_non_video_note_skips_secondary_cobalt(monkeypatch):
    with _bot_with_db(ENABLE_DOUYIN=1, COBALT_FALLBACK_URL="https://cobalt.fallback") as bot:
        monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
        title_mock = AsyncMock()
        video_mock = AsyncMock()
        cobalt_mock = AsyncMock(return_value=True)
        monkeypatch.setattr(bot, "fetch_title", title_mock)
        monkeypatch.setattr(bot, "_video_with_cache", video_mock)
        monkeypatch.setattr(bot, "handle_cobalt", cobalt_mock)

        # Unsafe redirect target -> cant_link notice, never touches yt-dlp
        unsafe_msg, unsafe_bot = _make_message(bot, bot.ChatType.PRIVATE)
        monkeypatch.setattr(bot, "resolve_redirect", AsyncMock(return_value="http://127.0.0.1/secret"))
        monkeypatch.setattr(bot, "url_is_safe", AsyncMock(return_value=False))
        status, _ = await bot._do_process(
            unsafe_bot, unsafe_msg, DOUYIN_URLS[0], True, False, "douyin", "douyin"
        )
        assert status == "fail"
        unsafe_msg.reply.assert_awaited_once_with(bot.t("cant_link"), disable_notification=True)
        title_mock.assert_not_awaited()
        video_mock.assert_not_awaited()

        # Safe redirect to non-video /note/<id> -> skips secondary Cobalt and fails cleanly
        note_msg, note_bot = _make_message(bot, bot.ChatType.PRIVATE)
        note_url = "https://www.douyin.com/note/7713540647089840037"
        monkeypatch.setattr(bot, "resolve_redirect", AsyncMock(return_value=note_url))
        monkeypatch.setattr(bot, "url_is_safe", AsyncMock(return_value=True))
        monkeypatch.setattr(bot, "_video_with_cache", AsyncMock(return_value="fail"))
        monkeypatch.setattr(bot, "ytdlp_photos", AsyncMock(return_value=[]))
        status, _ = await bot._do_process(
            note_bot, note_msg, DOUYIN_URLS[0], True, False, "douyin", "douyin"
        )
        assert status == "fail"
        cobalt_mock.assert_not_awaited()
        note_msg.reply.assert_awaited_once_with(bot.t("cant_video"), disable_notification=True)


@pytest.mark.asyncio
async def test_douyin_failures_do_not_trip_tiktok_circuit_breaker(monkeypatch):
    with _bot_with_db(ENABLE_DOUYIN=1, ENABLE_TIKTOK=1, ENGINE_TRIP_AFTER=2) as bot:
        monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
        monkeypatch.setattr(bot, "fetch_title", AsyncMock(return_value=None))
        monkeypatch.setattr(bot, "_video_with_cache", AsyncMock(return_value="fail"))
        monkeypatch.setattr(bot, "ytdlp_photos", AsyncMock(return_value=[]))

        for _ in range(2):
            msg, fake_bot = _make_message(bot, bot.ChatType.PRIVATE)
            await bot._do_process(fake_bot, msg, CANONICAL, True, False, "douyin", "douyin")

        assert bot.engine_available("douyin", "ytdlp") is False
        assert bot.engine_available("tiktok", "ytdlp") is True


@pytest.mark.asyncio
async def test_douyin_missing_fresh_cookies_fast_fails_without_breaker(monkeypatch):
    with _bot_with_db(ENABLE_DOUYIN=1, ENGINE_TRIP_AFTER=1) as bot:
        async def fail_fresh(*args, **kwargs):
            bot.note_failure(
                "ERROR: [Douyin] 7713540647089840037: Fresh cookies (not necessarily logged in) are needed"
            )
            return None, "Fresh cookies (not necessarily logged in) are needed"

        dl_mock = AsyncMock(side_effect=fail_fresh)
        monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
        monkeypatch.setattr(bot, "fetch_title", AsyncMock(return_value=None))
        monkeypatch.setattr(bot, "ytdlp_download", dl_mock)

        msg, fake_bot = _make_message(bot, bot.ChatType.PRIVATE)
        status, _ = await bot._do_process(
            fake_bot, msg, CANONICAL, True, False, "douyin", "douyin"
        )
        assert status == "fail"
        assert dl_mock.await_count == 1
        assert bot.engine_available("douyin", "ytdlp") is True
        msg.reply.assert_awaited_once_with(bot.t("err_private"), disable_notification=True)
