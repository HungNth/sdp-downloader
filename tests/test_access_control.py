# -*- coding: utf-8 -*-
"""Access control: restricted defaults, .env Allowlist, chat commands, Mini App parity."""
import asyncio
import hashlib
import hmac
import json
import logging
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from helper import load_bot
from sdp.access import AccessPolicy, norm_ident, parse_access_ident, parse_env_ids


def _make_fake_message(bot, chat_type, *, chat_id=100, user_id=999, full_name="Stranger",
                       username="stranger", text="", title="Test Group", reply_to=None):
    chat = SimpleNamespace(id=chat_id, type=chat_type, title=title if chat_type != bot.ChatType.PRIVATE else None)
    user = SimpleNamespace(id=user_id, full_name=full_name, username=username)
    msg = SimpleNamespace(
        chat=chat,
        from_user=user,
        text=text,
        caption=None,
        message_id=10,
        reply_to_message=reply_to,
        reply=AsyncMock(),
    )
    fake_bot = SimpleNamespace(delete_message=AsyncMock())
    return msg, fake_bot


def test_parse_access_ident_and_env_ids():
    assert parse_access_ident("12345") == ("user", "12345")
    assert parse_access_ident(" -100987654 ") == ("group", "-100987654")
    for bad in ("", "0", "-0", "+123", "@alice", "abc", "12.3"):
        assert parse_access_ident(bad) is None
    assert norm_ident("user", "123") == "123"
    assert norm_ident("user", "-1001") == ""
    assert norm_ident("group", "-1001") == "-1001"
    assert norm_ident("group", "123") == ""

    users, bad_u = parse_env_ids("101; 202, @bob, -1005, 0", "user")
    assert users == frozenset({"101", "202"})
    assert bad_u == ["@bob", "-1005", "0"]

    groups, bad_g = parse_env_ids("-1001, -1002; 555, nope", "group")
    assert groups == frozenset({"-1001", "-1002"})
    assert bad_g == ["555", "nope"]


def test_access_policy_user_group_scoping_and_fail_closed():
    policy = AccessPolicy(
        lite=False,
        admin_id=777,
        database_healthy=True,
        whitelist=True,
        static_groups=frozenset({"-1001"}),
        listed_groups=frozenset({"-1002"}),
        static_users=frozenset({"101"}),
        listed_users=frozenset({"102"}),
    )
    assert policy.resolve(777, 777, False) == "admin"
    assert policy.resolve(777, -9999, True) == "admin"
    # Allowed Users can use private chat / Mini App, not unlisted groups.
    assert policy.resolve(101, 101, False) == "extended"
    assert policy.resolve(102, 102, False) == "extended"
    assert policy.resolve(101, -9999, True) == "none"
    # Members of Allowed Groups work inside those groups, not in private chat.
    assert policy.resolve(555, -1001, True) == "extended"
    assert policy.resolve(555, -1002, True) == "extended"
    assert policy.resolve(555, 555, False) == "none"
    # Zero admin_id grants no admin bypass.
    no_admin = AccessPolicy(
        lite=False, admin_id=0, database_healthy=True, whitelist=True,
        static_users=frozenset({"101"}),
    )
    assert no_admin.resolve(0, 0, False) == "none"
    assert no_admin.resolve(101, 101, False) == "extended"


def test_fresh_deploy_defaults_restricted_without_db_seed():
    bot = load_bot()
    bot.db_init()
    bot.settings_load_sync()

    assert bot.whitelist_on() is True
    assert bot.setting("whitelist") is None
    assert bot.resolve_access(777, "admin", 777, False) == "admin"
    assert bot.resolve_access(1234, "stranger", 1234, False) == "none"
    assert bot.resolve_access(1234, "stranger", -100555, True) == "none"


def test_whitelist_env_zero_opens_fresh_deploy_and_db_overrides():
    bot = load_bot(WHITELIST="0")
    bot.db_init()
    bot.settings_load_sync()
    assert bot.whitelist_on() is False
    assert bot.resolve_access(1234, "stranger", 1234, False) == "extended"

    bot.set_setting_sync("whitelist", "1")
    bot.settings_load_sync()
    assert bot.whitelist_on() is True
    assert bot.resolve_access(1234, "stranger", 1234, False) == "none"


def test_admin_zero_fail_closed_and_emits_startup_warning(caplog):
    bot = load_bot(ADMIN_ID="0", ALLOWED_USERS="101,bad_user", ALLOWED_GROUPS="-1001,999")
    bot.db_init()
    bot.settings_load_sync()

    assert bot.whitelist_on() is True
    assert bot.resolve_access(0, "zero", 0, False) == "none"
    assert bot.resolve_access(101, "allowed", 101, False) == "extended"
    assert bot.resolve_access(555, "stranger", -1001, True) == "extended"

    with caplog.at_level(logging.WARNING):
        bot.log_access_startup_warnings()
    joined = "\n".join(rec.message for rec in caplog.records)
    assert "ADMIN_ID" in joined
    assert "/id" in joined
    assert "bad_user" in joined
    assert "999" in joined


def test_migration_converts_chat_rows_to_group_and_drops_non_numeric():
    bot = load_bot()
    con = sqlite3.connect(bot.STATS_DB)
    con.execute("CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, "
                "user_id INTEGER, chat_id INTEGER, chat_type TEXT, chat_title TEXT, "
                "platform TEXT, source TEXT, url TEXT, status TEXT, via TEXT)")
    con.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)")
    con.execute("CREATE TABLE access(kind TEXT, ident TEXT, level TEXT, label TEXT, PRIMARY KEY(kind, ident))")
    con.executemany("INSERT INTO access VALUES(?,?,?,?)", [
        ("chat", "-100123", "full", "Group One"),
        ("chat", "@legacy_chat", "full", "Bad"),
        ("user", "2001", "full", "Alice"),
        ("user", "@alice", "full", "Bad User"),
    ])
    con.commit()
    con.close()

    bot.db_init()
    bot.settings_load_sync()
    rows = bot.access_list_sync()
    assert [(r["kind"], r["ident"]) for r in rows] == [("group", "-100123"), ("user", "2001")]
    assert bot.whitelist_on() is True
    assert bot.resolve_access(2001, "alice", 2001, False) == "extended"
    assert bot.resolve_access(9999, "member", -100123, True) == "extended"


@pytest.mark.asyncio
async def test_unauthorized_start_help_and_links_behavior():
    bot = load_bot()
    bot.db_init()
    bot.settings_load_sync()

    msg, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=5001, user_id=5001, text="/start")
    await bot.cmd_start(msg)
    msg.reply.assert_not_awaited()

    bot.set_setting_sync("notify_no_access", "1")
    bot.settings_load_sync()
    await bot.cmd_start(msg)
    msg.reply.assert_awaited_once()
    assert msg.reply.call_args.args[0] == bot.t("no_access")

    bot.access_add_sync("user", "5001", "full", "Authorized")
    bot.settings_load_sync()
    msg_ok, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=5001, user_id=5001, text="/start")
    await bot.cmd_start(msg_ok)
    msg_ok.reply.assert_awaited_once()
    assert msg_ok.reply.call_args.args[0] == bot.t("start_private")


@pytest.mark.asyncio
async def test_cmd_id_private_and_group_for_everyone():
    bot = load_bot()
    bot.db_init()
    bot.settings_load_sync()

    priv, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=4321, user_id=4321, text="/id")
    await bot._telegram_handlers.cmd_id(priv)
    priv.reply.assert_awaited_once()
    assert "4321" in priv.reply.call_args.args[0]

    grp, _ = _make_fake_message(bot, bot.ChatType.SUPERGROUP, chat_id=-100888, user_id=4321, text="/id")
    await bot._telegram_handlers.cmd_id(grp)
    grp.reply.assert_awaited_once()
    reply_text = grp.reply.call_args.args[0]
    assert "-100888" in reply_text
    assert "4321" in reply_text


@pytest.mark.asyncio
async def test_access_allow_deny_ignore_non_admin():
    bot = load_bot()
    bot.db_init()
    bot.settings_load_sync()

    for cmd in ("/access", "/access off", "/allow 2001 Alice", "/deny 2001"):
        m, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=999, user_id=999, text=cmd)
        if cmd.startswith("/access"):
            await bot._telegram_handlers.cmd_access(m)
        elif cmd.startswith("/allow"):
            await bot._telegram_handlers.cmd_allow(m)
        else:
            await bot._telegram_handlers.cmd_deny(m)
        m.reply.assert_not_awaited()
    assert bot.whitelist_on() is True
    assert bot.access_list_sync() == []


@pytest.mark.asyncio
async def test_admin_access_allow_deny_workflow():
    bot = load_bot(ALLOWED_USERS="101", ALLOWED_GROUPS="-1001")
    bot.db_init()
    bot.settings_load_sync()

    # 1. Explicit /allow user and group
    m_user, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=777, user_id=777, text="/allow 2001 Alice")
    await bot._telegram_handlers.cmd_allow(m_user)
    assert "2001" in m_user.reply.call_args.args[0]
    assert bot.resolve_access(2001, "alice", 2001, False) == "extended"

    m_grp, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=777, user_id=777, text="/allow -100222 Team Chat")
    await bot._telegram_handlers.cmd_allow(m_grp)
    assert "-100222" in m_grp.reply.call_args.args[0]
    assert bot.resolve_access(555, "stranger", -100222, True) == "extended"

    # 2. /access lists restricted status, users, groups, and sources
    m_list, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=777, user_id=777, text="/access")
    await bot._telegram_handlers.cmd_access(m_list)
    txt = m_list.reply.call_args.args[0]
    assert "101" in txt and "env" in txt
    assert "2001" in txt and "Alice" in txt and "db" in txt
    assert "-1001" in txt and "-100222" in txt and "Team Chat" in txt

    # 3. /access off & on live toggle
    m_off, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=777, user_id=777, text="/access off")
    await bot._telegram_handlers.cmd_access(m_off)
    assert bot.whitelist_on() is False
    assert bot.resolve_access(8888, "x", 8888, False) == "extended"

    m_on, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=777, user_id=777, text="/access on")
    await bot._telegram_handlers.cmd_access(m_on)
    assert bot.whitelist_on() is True
    assert bot.resolve_access(8888, "x", 8888, False) == "none"

    m_bad, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=777, user_id=777, text="/access maybe")
    await bot._telegram_handlers.cmd_access(m_bad)
    assert "/access" in m_bad.reply.call_args.args[0]

    # 4. Reject @username and invalid IDs
    for bad in ("/allow @alice", "/allow 0", "/allow abc"):
        m_b, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=777, user_id=777, text=bad)
        await bot._telegram_handlers.cmd_allow(m_b)
        assert "/id" in m_b.reply.call_args.args[0] or "ID" in m_b.reply.call_args.args[0]

    # 5. Shortcut: /allow inside a group with no args adds the group with its title
    m_in_grp, _ = _make_fake_message(
        bot, bot.ChatType.SUPERGROUP, chat_id=-100333, user_id=777, text="/allow", title="VIP Room"
    )
    await bot._telegram_handlers.cmd_allow(m_in_grp)
    assert "-100333" in m_in_grp.reply.call_args.args[0]
    assert bot.resolve_access(444, "u", -100333, True) == "extended"
    assert any(r["ident"] == "-100333" and r["label"] == "VIP Room" for r in bot.access_list_sync())

    # 6. Shortcut: /allow replying to a group member
    target_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=3003, full_name="Bob Builder", username="bob"),
        forward_origin=None,
    )
    m_rep, _ = _make_fake_message(
        bot, bot.ChatType.GROUP, chat_id=-100333, user_id=777, text="/allow", reply_to=target_msg
    )
    await bot._telegram_handlers.cmd_allow(m_rep)
    assert "3003" in m_rep.reply.call_args.args[0]
    assert bot.resolve_access(3003, "bob", 3003, False) == "extended"

    # 7. Shortcut: /allow replying to visible forward vs hidden forward in private chat
    fwd_visible = SimpleNamespace(
        from_user=SimpleNamespace(id=777, full_name="Admin", username="admin"),
        forward_origin=SimpleNamespace(sender_user=SimpleNamespace(id=4004, full_name="Carol", username="carol")),
    )
    m_fwd, _ = _make_fake_message(
        bot, bot.ChatType.PRIVATE, chat_id=777, user_id=777, text="/allow", reply_to=fwd_visible
    )
    await bot._telegram_handlers.cmd_allow(m_fwd)
    assert bot.resolve_access(4004, "carol", 4004, False) == "extended"

    fwd_hidden = SimpleNamespace(
        from_user=SimpleNamespace(id=777, full_name="Admin", username="admin"),
        forward_origin=SimpleNamespace(sender_user=None, sender_user_name="Hidden"),
    )
    m_hid, _ = _make_fake_message(
        bot, bot.ChatType.PRIVATE, chat_id=777, user_id=777, text="/allow", reply_to=fwd_hidden
    )
    await bot._telegram_handlers.cmd_allow(m_hid)
    assert "/id" in m_hid.reply.call_args.args[0]

    # 8. /allow noting when ID is already in .env, and /deny behavior
    m_env, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=777, user_id=777, text="/allow 101 Duplicate")
    await bot._telegram_handlers.cmd_allow(m_env)
    assert ".env" in m_env.reply.call_args.args[0]

    m_deny_db, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=777, user_id=777, text="/deny 2001")
    await bot._telegram_handlers.cmd_deny(m_deny_db)
    assert bot.resolve_access(2001, "alice", 2001, False) == "none"

    m_deny_grp, _ = _make_fake_message(
        bot, bot.ChatType.SUPERGROUP, chat_id=-100333, user_id=777, text="/deny", title="VIP Room"
    )
    await bot._telegram_handlers.cmd_deny(m_deny_grp)
    assert bot.resolve_access(444, "u", -100333, True) == "none"

    m_deny_env, _ = _make_fake_message(bot, bot.ChatType.PRIVATE, chat_id=777, user_id=777, text="/deny 101")
    await bot._telegram_handlers.cmd_deny(m_deny_env)
    assert ".env" in m_deny_env.reply.call_args.args[0]
    assert bot.resolve_access(101, "x", 101, False) == "extended"
    assert not any(r["ident"] == "101" for r in bot.access_list_sync())


def _signed_init_data(bot_token, uid, username="user"):
    values = {"auth_date": str(int(time.time())), "user": json.dumps({"id": uid, "username": username})}
    check = "\n".join(f"{k}={values[k]}" for k in sorted(values))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    values["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(values)


@pytest_asyncio.fixture
async def web_client():
    bot = load_bot(WEBAPP_ENABLED=1, ALLOWED_USERS="101", ALLOWED_GROUPS="-1001")
    bot.db_init()
    bot.settings_load_sync()
    bot.access_add_sync("user", "2001", "full", "Allowed Friend")
    bot.settings_load_sync()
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
        con = getattr(bot._db_local, "con", None)
        if con:
            con.close()


@pytest.mark.asyncio
async def test_http_api_access_sync_and_env_immutability(web_client):
    bot, client = web_client
    admin_hdr = {"X-Telegram-Init-Data": _signed_init_data(bot.BOT_TOKEN, 777, "admin")}
    user_hdr = {"X-Telegram-Init-Data": _signed_init_data(bot.BOT_TOKEN, 2001, "alice")}
    stranger_hdr = {"X-Telegram-Init-Data": _signed_init_data(bot.BOT_TOKEN, 9999, "stranger")}

    # GET /api/access: only admin allowed, returns unified user/group entries with source
    assert (await client.get("/api/access", headers=user_hdr)).status == 403
    assert (await client.get("/api/access", headers=stranger_hdr)).status == 403
    resp = await client.get("/api/access", headers=admin_hdr)
    assert resp.status == 200
    items = {(e["kind"], e["ident"]): e for e in (await resp.json())["access"]}
    assert items[("user", "101")]["source"] == "env"
    assert items[("group", "-1001")]["source"] == "env"
    assert items[("user", "2001")]["source"] == "db"
    assert items[("user", "2001")]["label"] == "Allowed Friend"

    # POST /api/access: add user/group, reject invalid ident, refuse deleting .env entry
    bad_resp = await client.post("/api/access", headers=admin_hdr, json={"ident": "@alice"})
    assert bad_resp.status == 400
    assert (await bad_resp.json())["error"] == "bad_ident"

    mismatch_resp = await client.post(
        "/api/access", headers=admin_hdr, json={"ident": "123", "kind": "group"}
    )
    assert mismatch_resp.status == 400
    assert (await mismatch_resp.json())["error"] == "bad_ident"

    # Adding an .env-managed ID via HTTP succeeds without writing a shadowed DB row.
    add_env = await client.post("/api/access", headers=admin_hdr, json={"ident": "101", "label": "Dup"})
    assert add_env.status == 200
    assert not any(r["ident"] == "101" for r in bot.access_list_sync())

    add_grp = await client.post(
        "/api/access", headers=admin_hdr, json={"ident": "-100777", "label": "Dev Group"}
    )
    assert add_grp.status == 200
    assert bot.resolve_access(9999, "member", -100777, True) == "extended"

    rm_db = await client.post(
        "/api/access", headers=admin_hdr, json={"ident": "-100777", "action": "remove"}
    )
    assert rm_db.status == 200
    assert bot.resolve_access(9999, "member", -100777, True) == "none"

    bot.access_add_sync("user", "101", "full", "Shadowed")
    rm_env = await client.post(
        "/api/access", headers=admin_hdr, json={"ident": "101", "action": "remove"}
    )
    assert rm_env.status == 409
    assert (await rm_env.json())["error"] == "env_managed"
    assert bot.resolve_access(101, "static", 101, False) == "extended"
    assert not any(r["ident"] == "101" for r in bot.access_list_sync())

    # POST /api/settings toggles Access Mode and syncs with resolve_access
    await client.post("/api/settings", headers=admin_hdr, json={"whitelist": "0"})
    assert bot.whitelist_on() is False
    assert bot.resolve_access(9999, "stranger", 9999, False) == "extended"
    await client.post("/api/settings", headers=admin_hdr, json={"whitelist": "1"})
    assert bot.whitelist_on() is True
    assert bot.resolve_access(9999, "stranger", 9999, False) == "none"


@pytest.mark.asyncio
async def test_http_api_allowed_user_vs_admin_and_stranger_boundaries(web_client, monkeypatch):
    bot, client = web_client
    monkeypatch.setattr(bot, "url_is_safe", AsyncMock(return_value=True))
    monkeypatch.setattr(
        bot,
        "capture_process",
        AsyncMock(
            return_value=(
                json.dumps({"title": "Demo Clip", "duration": 15, "filesize": 123456}).encode(),
                b"",
            )
        ),
    )

    admin_hdr = {"X-Telegram-Init-Data": _signed_init_data(bot.BOT_TOKEN, 777, "admin")}
    user_init = _signed_init_data(bot.BOT_TOKEN, 2001, "alice")
    user_hdr = {"X-Telegram-Init-Data": user_init}
    stranger_init = _signed_init_data(bot.BOT_TOKEN, 9999, "stranger")
    stranger_hdr = {"X-Telegram-Init-Data": stranger_init}

    # Allowed User gets /api/preview, /api/lang, /api/progress, /api/history, /api/download
    assert (await client.get("/api/preview?url=https://youtu.be/abc", headers=admin_hdr)).status == 200
    prev_user = await client.get("/api/preview?url=https://youtu.be/abc", headers=user_hdr)
    assert prev_user.status == 200
    assert (await prev_user.json())["info"]["title"] == "Demo Clip"
    assert (await client.get("/api/preview?url=https://youtu.be/abc", headers=stranger_hdr)).status == 403

    assert (await client.get("/api/lang", headers=user_hdr)).status == 200
    assert (await client.get("/api/lang", headers=stranger_hdr)).status == 403

    prog_user = await client.get("/api/progress", headers=user_hdr)
    assert prog_user.status == 200
    assert (await prog_user.json())["admin"] is False
    assert (await client.get("/api/progress", headers=stranger_hdr)).status == 403

    assert (await client.get("/api/history", headers=user_hdr)).status == 200
    assert (await client.get("/api/history", headers=stranger_hdr)).status == 403

    assert (await client.get("/api/thumb", headers=user_hdr)).status == 404
    assert (await client.get("/api/thumb", headers=stranger_hdr)).status == 403
    assert (await client.post("/api/jobs/missing/cancel", headers=user_hdr)).status == 404
    assert (await client.post("/api/jobs/missing/cancel", headers=stranger_hdr)).status == 403
    assert (await client.post("/api/jobs/missing/retry", headers=user_hdr)).status == 404
    assert (await client.post("/api/jobs/missing/retry", headers=stranger_hdr)).status == 403

    monkeypatch.setattr(bot, "expand_targets", AsyncMock(return_value=["https://youtu.be/abc"]))
    monkeypatch.setattr(bot, "process_url", AsyncMock())
    dl_ok = await client.post("/api/download", json={"initData": user_init, "url": "https://youtu.be/abc"})
    assert dl_ok.status == 200
    dl_deny = await client.post("/api/download", json={"initData": stranger_init, "url": "https://youtu.be/abc"})
    assert dl_deny.status == 403

    # Allowed User gets 403 on every admin endpoint
    for method, path, kwargs in (
        ("GET", "/api/settings", {}),
        ("POST", "/api/settings", {"json": {"whitelist": "0"}}),
        ("GET", "/api/access", {}),
        ("POST", "/api/access", {"json": {"ident": "1234"}}),
        ("GET", "/api/stats", {}),
        ("GET", "/api/events", {}),
        ("GET", "/api/services", {}),
        ("POST", "/api/backup", {"json": {}}),
        ("POST", "/api/cache/clear", {"json": {}}),
    ):
        r = await client.request(method, path, headers=user_hdr, **kwargs)
        assert r.status == 403, f"expected 403 for Allowed User on {method} {path}, got {r.status}"


@pytest.mark.asyncio
async def test_sync_bot_commands_registers_default_group_admin_and_admin_scopes():
    from aiogram.types import (
        BotCommandScopeAllChatAdministrators,
        BotCommandScopeChat,
        BotCommandScopeDefault,
    )

    bot = load_bot(ADMIN_ID="777")
    fake_bot = SimpleNamespace(set_my_commands=AsyncMock())
    await bot.sync_bot_commands(fake_bot)

    calls = {type(c.kwargs["scope"]): c for c in fake_bot.set_my_commands.await_args_list}
    assert set(calls) == {
        BotCommandScopeDefault,
        BotCommandScopeAllChatAdministrators,
        BotCommandScopeChat,
    }

    default_cmds = calls[BotCommandScopeDefault].args[0]
    assert [c.command for c in default_cmds] == ["start", "help", "id"]

    grp_admin_cmds = calls[BotCommandScopeAllChatAdministrators].args[0]
    assert [c.command for c in grp_admin_cmds] == ["start", "help", "id", "access", "allow", "deny"]

    admin_call = calls[BotCommandScopeChat]
    assert admin_call.kwargs["scope"].chat_id == 777
    admin_cmds = admin_call.args[0]
    assert [c.command for c in admin_cmds] == [
        "start", "help", "id", "access", "allow", "deny", "cookies", "backup", "version"
    ]

    for call in fake_bot.set_my_commands.await_args_list:
        for cmd in call.args[0]:
            assert 1 <= len(cmd.description) <= 256


@pytest.mark.asyncio
async def test_sync_bot_commands_lite_omits_full_only_commands():
    bot = load_bot(LITE=1, ADMIN_ID="777")
    fake_bot = SimpleNamespace(set_my_commands=AsyncMock())
    await bot.sync_bot_commands(fake_bot)

    for call in fake_bot.set_my_commands.await_args_list:
        names = [c.command for c in call.args[0]]
        for forbidden in ("access", "allow", "deny", "backup", "cookies"):
            assert forbidden not in names

    last_cmds = [c.command for c in fake_bot.set_my_commands.await_args_list[-1].args[0]]
    assert last_cmds == ["start", "help", "id", "version"]


@pytest.mark.asyncio
async def test_sync_bot_commands_swallows_scope_errors_gracefully(caplog):
    from aiogram.types import BotCommandScopeChat

    bot = load_bot(ADMIN_ID="777")

    async def fail_admin_chat(_commands, scope=None):
        if isinstance(scope, BotCommandScopeChat):
            raise RuntimeError("chat not found")

    fake_bot = SimpleNamespace(set_my_commands=AsyncMock(side_effect=fail_admin_chat))
    with caplog.at_level(logging.WARNING):
        await bot.sync_bot_commands(fake_bot)
    assert fake_bot.set_my_commands.await_count == 3
    assert any("commands" in r.message.lower() for r in caplog.records)


def test_main_calls_sync_bot_commands():
    import ast
    from helper import read

    tree = ast.parse(read("bot.py"))
    main_fn = next(
        n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "main"
    )
    called = [
        node.func.id
        for node in ast.walk(main_fn)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    assert "sync_bot_commands" in called
