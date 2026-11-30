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
    assert enabled.SERVICES["douyin"]["engines"] == ("douyin_share", "ytdlp")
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


DOUYIN_COOKIE_TXT = (
    "# Netscape HTTP Cookie File\n"
    ".douyin.com\tTRUE\t/\tTRUE\t9999999999\ts_v_web_id\tguest_token\n"
)


def test_douyin_share_helpers_parsing_and_cookies(tmp_path):
    import json
    from sdp.douyin_share import (
        extract_media_info,
        extract_video_id,
        load_douyin_cookies,
        parse_router_data,
    )

    assert extract_video_id(CANONICAL) == DOUYIN_ID
    assert extract_video_id(DOUYIN_URLS[1]) == DOUYIN_ID
    assert extract_video_id(DOUYIN_URLS[3]) == DOUYIN_ID
    assert extract_video_id("https://www.douyin.com/note/7713540647089840037") is None
    assert extract_video_id("https://www.tiktok.com/@a/video/7713540647089840037") is None

    payload = {
        "loaderData": {
            "video_(id)/page": {
                "videoInfoRes": {
                    "item_list": [{
                        "desc": "  Demo title  ",
                        "video": {
                            "play_addr": {
                                "url_list": [
                                    "https://aweme.snssdk.com/aweme/v1/playwm/?video_id=abc",
                                    "https://aweme.snssdk.com/aweme/v1/play/?video_id=abc",
                                ]
                            },
                            "bit_rate": [
                                {"bit_rate": 500, "play_addr": {"url_list": ["https://cdn.example/low.mp4"]}},
                                {"bit_rate": 2000, "play_addr": {"url_list": ["https://cdn.example/hd.mp4"]}},
                            ],
                        },
                    }]
                }
            }
        }
    }
    html = f"<html><script>window._ROUTER_DATA = {json.dumps(payload)}</script></html>"
    item = parse_router_data(html)
    assert item is not None
    info = extract_media_info(item)
    assert info == {
        "title": "Demo title",
        "video_urls": [
            "https://aweme.snssdk.com/aweme/v1/play/?video_id=abc",
            "https://cdn.example/hd.mp4",
            "https://cdn.example/low.mp4",
        ],
    }
    assert all("/playwm/" not in u for u in info["video_urls"])
    assert extract_media_info({}) is None
    assert parse_router_data("<html></html>") is None

    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(
        "\n".join([
            "# Netscape HTTP Cookie File",
            ".douyin.com\tTRUE\t/\tTRUE\t0\ts_v_web_id\tguest_token",
            "#HttpOnly_.douyin.com\tTRUE\t/\tTRUE\t9999999999\tttwid\tlive_ttwid",
            ".douyin.com\tTRUE\t/\tTRUE\t1\texpired_key\told",
            ".tiktok.com\tTRUE\t/\tTRUE\t9999999999\tsessionid\ttk_only",
        ]) + "\n",
        encoding="utf-8",
    )
    assert load_douyin_cookies(str(cookie_file)) == {
        "s_v_web_id": "guest_token",
        "ttwid": "live_ttwid",
    }


def test_douyin_share_http_fetch_and_download_step(monkeypatch, tmp_path):
    import json
    from sdp import douyin_share

    calls = []

    class _FakeResp:
        def __init__(self, status_code, text="", headers=None, chunks=()):
            self.status_code = status_code
            self.text = text
            self.headers = headers or {}
            self._chunks = list(chunks)
            self.closed = False

        def iter_content(self, chunk_size=None):
            return iter(self._chunks)

        def close(self):
            self.closed = True

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if "m.douyin.com" in url:
            payload = {
                "loaderData": {
                    "video_(id)/page": {
                        "videoInfoRes": {
                            "item_list": [{
                                "desc": "OK",
                                "video": {"play_addr": {"url_list": ["https://aweme.snssdk.com/aweme/v1/playwm/?video_id=1"]}},
                            }]
                        }
                    }
                }
            }
            return _FakeResp(200, text=f"<script>window._ROUTER_DATA = {json.dumps(payload)}</script>")
        if "redir" in url:
            return _FakeResp(302, headers={"location": "/next.mp4"})
        if "err500" in url:
            return _FakeResp(500)
        if "headbig" in url:
            return _FakeResp(200, headers={"content-length": "999"})
        if "streambig" in url:
            return _FakeResp(200, chunks=[b"1234", b"567890"])
        if "trunc" in url:
            return _FakeResp(200, headers={"content-length": "10"}, chunks=[b"1234"])
        return _FakeResp(200, headers={"content-length": "4"}, chunks=[b"mp4!"])

    monkeypatch.setattr(douyin_share, "_curl_requests", lambda: SimpleNamespace(get=fake_get))

    # Missing Douyin cookies -> returns None without network call
    ig_only = tmp_path / "ig.txt"
    ig_only.write_text("# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t9999999999\tsessionid\tx\n", encoding="utf-8")
    assert douyin_share.fetch_share_info_sync(DOUYIN_ID, str(ig_only)) is None
    assert calls == []

    # Valid cookies -> uses safari_ios + allow_redirects=False
    dy_cookies = tmp_path / "dy.txt"
    dy_cookies.write_text(DOUYIN_COOKIE_TXT, encoding="utf-8")
    info = douyin_share.fetch_share_info_sync(DOUYIN_ID, str(dy_cookies), proxy="http://proxy:8080")
    assert info == {"title": "OK", "video_urls": ["https://aweme.snssdk.com/aweme/v1/play/?video_id=1"]}
    assert calls[-1][1]["impersonate"] == "safari_ios"
    assert calls[-1][1]["allow_redirects"] is False
    assert calls[-1][1]["proxies"] == {"http": "http://proxy:8080", "https": "http://proxy:8080"}

    # Download steps: redirect, HTTP 500, Content-Length > max, mid-stream > max, truncated, success
    dest = tmp_path / "video.mp4"
    assert douyin_share.download_step_sync("https://cdn.example/redir", dest, 100) == ("redirect", "https://cdn.example/next.mp4")
    assert douyin_share.download_step_sync("https://cdn.example/err500", dest, 100) == ("fail", None)
    assert douyin_share.download_step_sync("https://cdn.example/headbig", dest, 100) == ("toobig", None)
    assert douyin_share.download_step_sync("https://cdn.example/streambig", dest, 6) == ("toobig", None)
    assert douyin_share.download_step_sync("https://cdn.example/trunc", dest, 100) == ("fail", None)
    assert douyin_share.download_step_sync("https://cdn.example/ok", dest, 100) == ("ok", None)
    assert dest.read_bytes() == b"mp4!"


@pytest.mark.asyncio
async def test_douyin_share_primary_success_and_cache(monkeypatch):
    from pathlib import Path
    import sdp.downloaders as dl_mod

    with _bot_with_db(ENABLE_DOUYIN=1, TITLES_MODE="all", ENABLE_CACHE=1) as bot:
        Path(bot.COOKIES_FILE).write_text(DOUYIN_COOKIE_TXT, encoding="utf-8")
        ytdlp_mock = AsyncMock(side_effect=AssertionError("ytdlp should not run"))
        monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
        monkeypatch.setattr(bot, "fetch_title", AsyncMock(return_value=None))
        monkeypatch.setattr(bot, "_video_with_cache", ytdlp_mock)
        monkeypatch.setattr(bot, "url_is_safe", AsyncMock(return_value=True))
        monkeypatch.setattr(bot, "validate_media", AsyncMock(return_value="ok"))

        seen_title = []
        sent_msg = SimpleNamespace(video=SimpleNamespace(file_id="cached_dy_1"))

        async def fake_send_video(message, path):
            seen_title.append(bot._TITLE.get())
            assert path.exists()
            return sent_msg

        monkeypatch.setattr(bot, "send_video_with_meta", AsyncMock(side_effect=fake_send_video))
        monkeypatch.setattr(
            dl_mod,
            "fetch_share_info_sync",
            lambda vid, *args: {
                "title": "Share Page Title",
                "video_urls": ["https://aweme.snssdk.com/aweme/v1/play/?video_id=1"],
            },
        )

        def fake_download_step(url, dest, max_bytes, proxy=""):
            Path(dest).write_bytes(b"mp4bytes")
            return ("ok", None)

        monkeypatch.setattr(dl_mod, "download_step_sync", fake_download_step)

        msg, fake_bot = _make_message(bot, bot.ChatType.PRIVATE)
        bot._TITLE.set(None)
        status, _ = await bot._do_process(
            fake_bot, msg, CANONICAL, True, False, "douyin", "douyin"
        )
        assert status == "sent"
        assert seen_title == ["Share Page Title"]
        assert bot.cache_get(CANONICAL, False)["file_id"] == "cached_dy_1"
        ytdlp_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_douyin_share_fallback_breaker_and_validation(monkeypatch):
    from pathlib import Path
    import sdp.downloaders as dl_mod

    with _bot_with_db(ENABLE_DOUYIN=1, ENGINE_TRIP_AFTER=1) as bot:
        Path(bot.COOKIES_FILE).write_text(DOUYIN_COOKIE_TXT, encoding="utf-8")
        ytdlp_mock = AsyncMock(return_value="sent")
        monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
        monkeypatch.setattr(bot, "fetch_title", AsyncMock(return_value=None))
        monkeypatch.setattr(bot, "_video_with_cache", ytdlp_mock)
        monkeypatch.setattr(dl_mod, "fetch_share_info_sync", lambda *args: None)

        msg, fake_bot = _make_message(bot, bot.ChatType.PRIVATE)
        status, _ = await bot._do_process(
            fake_bot, msg, CANONICAL, True, False, "douyin", "douyin"
        )
        assert status == "sent"
        ytdlp_mock.assert_awaited_once()
        # Repeated douyin_share failure trips its circuit breaker cleanly
        assert bot.engine_available("douyin", "douyin_share") is False

    with _bot_with_db(ENABLE_DOUYIN=1) as bot:
        Path(bot.COOKIES_FILE).write_text(DOUYIN_COOKIE_TXT, encoding="utf-8")
        monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
        monkeypatch.setattr(bot, "fetch_title", AsyncMock(return_value=None))
        monkeypatch.setattr(bot, "url_is_safe", AsyncMock(return_value=True))
        monkeypatch.setattr(
            dl_mod,
            "fetch_share_info_sync",
            lambda *args: {"title": "", "video_urls": ["https://cdn.example/bad.mp4", "https://cdn.example/silent.mp4"]},
        )

        def fake_dl(url, dest, max_bytes, proxy=""):
            Path(dest).write_bytes(url.encode())
            return ("ok", None)

        monkeypatch.setattr(dl_mod, "download_step_sync", fake_dl)
        monkeypatch.setattr(bot, "_video_with_cache", AsyncMock(return_value="fail"))
        monkeypatch.setattr(
            bot,
            "validate_media",
            AsyncMock(side_effect=["bad", "no_audio", "bad", "no_audio"]),
        )
        monkeypatch.setattr(
            bot,
            "send_video_with_meta",
            AsyncMock(return_value=SimpleNamespace(video=SimpleNamespace(file_id="silent_1"))),
        )
        msg2, bot2 = _make_message(bot, bot.ChatType.PRIVATE)
        st2, _ = await bot._do_process(bot2, msg2, CANONICAL, True, False, "douyin", "douyin")
        assert st2 == "sent_silent"


@pytest.mark.asyncio
async def test_douyin_share_unsafe_redirect_and_toobig_and_missing_cookies(monkeypatch):
    from pathlib import Path
    import sdp.downloaders as dl_mod

    with _bot_with_db(ENABLE_DOUYIN=1, ENGINE_TRIP_AFTER=1) as bot:
        monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
        monkeypatch.setattr(bot, "fetch_title", AsyncMock(return_value=None))

        # 1. Missing or non-Douyin cookies -> douyin_share unavailable (no breaker trip), falls through to ytdlp
        Path(bot.COOKIES_FILE).write_text(
            "# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t9999999999\tsessionid\tig\n",
            encoding="utf-8",
        )
        ytdlp_mock = AsyncMock(return_value="sent")
        monkeypatch.setattr(bot, "_video_with_cache", ytdlp_mock)
        msg1, bot1 = _make_message(bot, bot.ChatType.PRIVATE)
        st1, _ = await bot._do_process(bot1, msg1, CANONICAL, True, False, "douyin", "douyin")
        assert st1 == "sent"
        assert bot.engine_available("douyin", "douyin_share") is True
        ytdlp_mock.assert_awaited_once()

        # 2. Unsafe redirect hop is rejected without calling download_step_sync for unsafe URL
        Path(bot.COOKIES_FILE).write_text(DOUYIN_COOKIE_TXT, encoding="utf-8")
        monkeypatch.setattr(
            dl_mod,
            "fetch_share_info_sync",
            lambda *args: {"title": "", "video_urls": ["https://cdn.example/a"]},
        )
        visited = []

        def redirect_step(url, dest, max_bytes, proxy=""):
            visited.append(url)
            return ("redirect", "http://127.0.0.1/evil")

        monkeypatch.setattr(dl_mod, "download_step_sync", redirect_step)
        monkeypatch.setattr(bot, "url_is_safe", AsyncMock(side_effect=lambda u: u.startswith("https://cdn.example")))
        monkeypatch.setattr(bot, "_video_with_cache", AsyncMock(return_value="fail"))
        monkeypatch.setattr(bot, "ytdlp_photos", AsyncMock(return_value=[]))
        msg2, bot2 = _make_message(bot, bot.ChatType.PRIVATE)
        st2, _ = await bot._do_process(bot2, msg2, CANONICAL, True, False, "douyin", "douyin")
        assert st2 == "fail"
        assert visited == ["https://cdn.example/a"]

        # 3. Oversized video returns toobig cleanly and skips ytdlp fallback
        bot._engine_state.clear()
        ytdlp_never = AsyncMock(side_effect=AssertionError("ytdlp should not run on toobig"))
        monkeypatch.setattr(bot, "_video_with_cache", ytdlp_never)
        monkeypatch.setattr(bot, "url_is_safe", AsyncMock(return_value=True))
        monkeypatch.setattr(dl_mod, "download_step_sync", lambda *args: ("toobig", None))
        msg3, bot3 = _make_message(bot, bot.ChatType.PRIVATE)
        st3, _ = await bot._do_process(bot3, msg3, CANONICAL, True, False, "douyin", "douyin")
        assert st3 == "toobig"
        ytdlp_never.assert_not_awaited()
        msg3.reply.assert_awaited_once()
