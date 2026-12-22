"""Команды владельца не должны слушаться посторонних — проверка через настоящий диспетчер aiogram."""

from __future__ import annotations

import inspect
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from aiogram import Bot
from aiogram.types import Chat, Message, User

from bot.tg import private

OWNER, STRANGER = 1000, 2000
# Доступны не только владельцу: /start и /help сами отвечают каждому по-своему, /chats — доверенным.
PUBLIC = {"start", "help", "chats"}
OWNER_COMMANDS = sorted(
    {c for group in re.findall(r"Command\(([^*)]*)\)", inspect.getsource(private)) for c in re.findall(r'"(\w+)"', group)}
    | set(private.KW_COMMANDS)
)


async def passes(text: str, uid: int) -> bool:
    """Дошло ли сообщение хотя бы до одного обработчика (сам обработчик не запускается)."""
    app = SimpleNamespace(
        is_owner=lambda u: u == OWNER, cfg=SimpleNamespace(owner_id=OWNER), waiting={}, draft=None
    )
    message = Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(id=uid, type="private"),
        from_user=User(id=uid, is_bot=False, first_name="U"),
        text=text,
    )
    bot = Bot("1:" + "x" * 35)
    bot._me = User(id=1, is_bot=True, first_name="b", username="b")
    for handler in private.router.message.handlers:
        ok, _ = await handler.check(message, app=app, bot=bot)
        if ok:
            return True
    return False


@pytest.mark.parametrize("command", [c for c in OWNER_COMMANDS if c not in PUBLIC])
async def test_owner_commands_ignore_strangers(command):
    assert await passes(f"/{command} 1", OWNER)
    assert not await passes(f"/{command} 1", STRANGER)


async def test_free_text_from_stranger_is_ignored():
    # Иначе посторонний мог бы подсунуть свой код, пока бот ждёт код MAX от владельца.
    assert await passes("123456", OWNER)
    assert not await passes("123456", STRANGER)


def test_command_list_is_complete():
    assert {"login", "logout", "ai", "trust", "untrust", "stop_add"} <= set(OWNER_COMMANDS)
