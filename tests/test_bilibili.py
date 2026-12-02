"""Tests for Bilibili Service matching, URL canonicalization, and shortlink resolution."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from helper import load_bot

BV_ID = "BV1oHLh6pEwZ"
CANONICAL = f"https://www.bilibili.com/video/{BV_ID}/"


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


def test_bilibili_service_matches_desktop_mobile_and_short_urls():
    bot = load_bot(ENABLE_ALLIN=1)
    urls = (
        f"https://www.bilibili.com/en/video/{BV_ID}/",
        f"https://www.bilibili.com/zh-cn/video/{BV_ID}/?p=2",
        f"https://m.bilibili.com/video/{BV_ID}",
        f"https://m.bilibili.com/en/video/{BV_ID}/",
        "https://b23.tv/abc123",
        "https://www.bilibili.tv/en/video/4790123456",
    )
    for url in urls:
        assert bot._platform(url) == "bilibili"
        assert bot.extract_urls(f"check {url} now") == [url]


def test_bilibili_canonical_url_and_ytdlp_extractor_suitability():
    from yt_dlp.extractor.bilibili import BiliBiliIE

    bot = load_bot(ENABLE_ALLIN=1)
    raw = f"https://www.bilibili.com/en/video/{BV_ID}/"
    assert BiliBiliIE.suitable(raw) is False

    canon = bot._canonical_bilibili_url(raw)
    assert canon == CANONICAL
    assert BiliBiliIE.suitable(canon) is True

    assert (
        bot._canonical_bilibili_url("https://www.bilibili.com/en/video/BV1jdHC6gEzf/?spm_id_from=333&p=2")
        == "https://www.bilibili.com/video/BV1jdHC6gEzf/?spm_id_from=333&p=2"
    )
    assert bot._canonical_bilibili_url(f"https://www.bilibili.com/zh-cn/video/{BV_ID}") == CANONICAL
    assert bot._canonical_bilibili_url(f"https://m.bilibili.com/video/{BV_ID}") == CANONICAL
    assert (
        bot._canonical_bilibili_url("https://m.bilibili.com/en/video/av170001/?p=3")
        == "https://www.bilibili.com/video/av170001/?p=3"
    )
    assert bot._canonical_bilibili_url("https://www.bilibili.tv/en/video/4790123456") is None
    assert bot._canonical_bilibili_url("https://www.bilibili.com/bangumi/play/ep12345") is None
    assert bot._canonical_bilibili_url("https://b23.tv/abc123") is None


@pytest.mark.asyncio
async def test_bilibili_locale_and_mobile_urls_canonicalize_in_do_process(monkeypatch):
    with _bot_with_db(ENABLE_ALLIN=1, TITLES_MODE="all") as bot:
        resolve_mock = AsyncMock(side_effect=AssertionError("should not resolve redirect"))
        monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
        monkeypatch.setattr(bot, "resolve_redirect", resolve_mock)

        for url in (
            f"https://www.bilibili.com/en/video/{BV_ID}/",
            f"https://m.bilibili.com/en/video/{BV_ID}/",
        ):
            msg, fake_bot = _make_message(bot, bot.ChatType.PRIVATE)
            title_mock = AsyncMock(return_value="Bilibili Title")
            video_mock = AsyncMock(return_value="sent")
            monkeypatch.setattr(bot, "fetch_title", title_mock)
            monkeypatch.setattr(bot, "_video_with_cache", video_mock)
            bot._TITLE.set(None)

            status, _ = await bot._do_process(
                fake_bot, msg, url, True, False, "bilibili", "bilibili"
            )
            assert status == "sent"
            title_mock.assert_awaited_once_with(CANONICAL)
            assert video_mock.await_args.args[2] == CANONICAL
            assert video_mock.await_args.args[3] == CANONICAL

            audio_msg, audio_bot = _make_message(bot, bot.ChatType.PRIVATE)
            audio_mock = AsyncMock(return_value=("sent", None))
            monkeypatch.setattr(bot, "try_ytdlp_audio", audio_mock)

            status, _ = await bot._do_process(
                audio_bot, audio_msg, url, True, True, "bilibili", "bilibili"
            )
            assert status == "sent"
            assert audio_mock.await_args.args[2] == CANONICAL


@pytest.mark.asyncio
async def test_bilibili_shortlink_resolves_and_canonicalizes(monkeypatch):
    with _bot_with_db(ENABLE_ALLIN=1) as bot:
        monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
        monkeypatch.setattr(bot, "fetch_title", AsyncMock(return_value=None))

        resolved_url = f"https://www.bilibili.com/en/video/{BV_ID}/?p=2"
        expected_canon = f"https://www.bilibili.com/video/{BV_ID}/?p=2"

        msg, fake_bot = _make_message(bot, bot.ChatType.PRIVATE)
        resolve_mock = AsyncMock(return_value=resolved_url)
        safe_mock = AsyncMock(return_value=True)
        video_mock = AsyncMock(return_value="sent")
        monkeypatch.setattr(bot, "resolve_redirect", resolve_mock)
        monkeypatch.setattr(bot, "url_is_safe", safe_mock)
        monkeypatch.setattr(bot, "_video_with_cache", video_mock)

        status, _ = await bot._do_process(
            fake_bot, msg, "https://b23.tv/abc123", True, False, "bilibili", "bilibili"
        )
        assert status == "sent"
        resolve_mock.assert_awaited_once_with("https://b23.tv/abc123")
        safe_mock.assert_awaited_once_with(resolved_url)
        assert video_mock.await_args.args[2] == expected_canon
        assert video_mock.await_args.args[3] == expected_canon

        bad_msg, bad_bot = _make_message(bot, bot.ChatType.PRIVATE)
        monkeypatch.setattr(bot, "resolve_redirect", AsyncMock(return_value="http://127.0.0.1/secret"))
        monkeypatch.setattr(bot, "url_is_safe", AsyncMock(return_value=False))
        notice_mock = AsyncMock()
        monkeypatch.setattr(bot, "reply_notice", notice_mock)
        bad_video_mock = AsyncMock()
        monkeypatch.setattr(bot, "_video_with_cache", bad_video_mock)

        status, _ = await bot._do_process(
            bad_bot, bad_msg, "https://b23.tv/abc123", True, False, "bilibili", "bilibili"
        )
        assert status == "fail"
        notice_mock.assert_awaited_once()
        assert notice_mock.await_args.args[1] == bot.t("cant_link")
        bad_video_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_bilibili_tv_passes_through_without_redirect(monkeypatch):
    with _bot_with_db(ENABLE_ALLIN=1) as bot:
        tv_url = "https://www.bilibili.tv/en/video/4790123456"
        resolve_mock = AsyncMock(side_effect=AssertionError("should not resolve redirect"))
        video_mock = AsyncMock(return_value="sent")
        monkeypatch.setattr(bot, "ChatActionSender", _NoopCtx)
        monkeypatch.setattr(bot, "resolve_redirect", resolve_mock)
        monkeypatch.setattr(bot, "fetch_title", AsyncMock(return_value=None))
        monkeypatch.setattr(bot, "_video_with_cache", video_mock)

        msg, fake_bot = _make_message(bot, bot.ChatType.PRIVATE)
        status, _ = await bot._do_process(
            fake_bot, msg, tv_url, True, False, "bilibili", "bilibili"
        )
        assert status == "sent"
        assert video_mock.await_args.args[2] == tv_url
        assert video_mock.await_args.args[3] == tv_url
