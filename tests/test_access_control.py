# -*- coding: utf-8 -*-
"""Access control: restricted defaults, .env Allowlist, chat commands, Mini App parity."""
import logging
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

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
