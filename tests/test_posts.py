"""Послания владельца и объявление о сбое — сквозь настоящий диспетчер aiogram и поддельный Telegram."""

from __future__ import annotations

import itertools
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, PhotoSize, Update, User

from bot import posts as posts_module
from bot.app import App
from bot.catchup import MAX_ONLINE
from bot.config import Config
from bot.db import Database
from bot.posts import Posts, excess, render_owner_post
from bot.rules import RulesStore
from bot.settings import Settings
from bot.tg import callbacks, private
from bot.tg import posts as posts_ui

OWNER, STRANGER, TRUSTED = 1000, 2000, 3000
CHAT_A, CHAT_B, CHAT_C = -100501, -100502, -100503

dispatcher = Dispatcher()
dispatcher.include_routers(posts_ui.router, private.router, callbacks.router)


class FakeTelegram(BaseSession):
    """Записывает вызовы Bot API. broken: (метод, чат) -> исключение."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list = []
        self.broken: dict[tuple[str, int], Exception] = {}
        self._ids = itertools.count(500)

    async def make_request(self, bot, method, timeout=None):  # noqa: ANN001, ANN201
        name = type(method).__name__
        self.calls.append(method)
        error = self.broken.get((name, getattr(method, "chat_id", 0)))
        if error is not None:
            raise error
        if name.startswith("Send"):
            chat = Chat(id=method.chat_id, type="private" if method.chat_id > 0 else "supergroup")
            return Message(message_id=next(self._ids), date=datetime.now(timezone.utc), chat=chat).as_(bot)
        return True

    async def close(self) -> None:
        return None

    async def stream_content(self, *_, **__):  # noqa: ANN002, ANN003, ANN201
        yield b""

    def of(self, name: str, chat_id: int | None = None) -> list:
        return [m for m in self.calls if type(m).__name__ == name and chat_id in (None, getattr(m, "chat_id", None))]


@pytest.fixture
async def ctx(tmp_path: Path):
    cfg = Config("1:x", OWNER, tmp_path, ZoneInfo("Europe/Moscow"), None, False, None, None, None, "INFO")
    db = Database(cfg.db_path)
    await db.open()
    tg = FakeTelegram()
    bot = Bot("1:" + "x" * 35, session=tg, default=DefaultBotProperties(parse_mode="HTML"))
    settings = Settings(db, cfg)
    posts = Posts(bot, db, settings, cfg)
    fake_max = SimpleNamespace(connected=False, running=True, prompter=SimpleNamespace(waiting=None))
    app = App(cfg, bot, db, RulesStore(cfg.rules_path), settings, None, fake_max, posts)  # type: ignore[arg-type]
    for chat_id, title in ((CHAT_A, "А"), (CHAT_B, "Б"), (CHAT_C, "В")):
        await db.add_tg_chat(chat_id, title, OWNER)
    await db.enable_group(77, "Работа")
    await db.set_route(CHAT_A, 77, True)
    await db.set_route(CHAT_B, 77, True)
    dispatcher["app"] = app
    updates = itertools.count(1)

    def user(uid: int) -> User:
        return User(id=uid, is_bot=False, first_name="U")

    async def say(text: str | None = None, uid: int = OWNER, **kw) -> None:  # noqa: ANN003
        message = Message(
            message_id=next(updates), date=datetime.now(timezone.utc), chat=Chat(id=uid, type="private"),
            from_user=user(uid), text=text, **kw,
        )
        await dispatcher.feed_update(bot, Update(update_id=next(updates), message=message))

    async def press(data: str, uid: int = OWNER) -> None:
        card = Message(message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=uid, type="private"), text="карточка")
        call = CallbackQuery(id="1", from_user=user(uid), chat_instance="1", message=card, data=data)
        await dispatcher.feed_update(bot, Update(update_id=next(updates), callback_query=call))

    def button(start: str) -> str:
        """callback_data кнопки с таким началом на последней показанной карточке."""
        for m in reversed(tg.calls):
            markup = getattr(m, "reply_markup", None)
            for row in getattr(markup, "inline_keyboard", None) or []:
                for b in row:
                    if b.text.startswith(start):
                        return b.callback_data
        raise AssertionError(f"нет кнопки «{start}»")

    yield SimpleNamespace(app=app, db=db, tg=tg, posts=posts, max=fake_max, say=say, press=press, button=button)
    await db.close()


def bad(text: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=None, message=text)  # type: ignore[arg-type]


# --- послания -------------------------------------------------------------------------------------


async def test_preview_choose_chats_pin_and_send_once(ctx):
    await ctx.press("p:new")
    await ctx.say("Завтра <обновление>", entities=[MessageEntity(type="bold", offset=0, length=6)])
    preview = ctx.tg.of("SendMessage", OWNER)[-2].text
    assert "ОТ ВЛАДЕЛЬЦА БОТА" in preview and "не из MAX" in preview
    assert "<blockquote><b>Завтра</b> &lt;обновление&gt;</blockquote>" in preview
    assert not ctx.tg.of("SendMessage", CHAT_A)  # до «Отправить» в чаты ничего не уходит

    await ctx.press(ctx.button("✅ Б"))
    await ctx.press(ctx.button("📌"))
    ctx.tg.broken[("PinChatMessage", CHAT_C)] = bad("not enough rights")
    send = ctx.button("✅ Отправить (2)")
    await ctx.press(send)
    await ctx.press(send)  # второе нажатие
    assert [len(ctx.tg.of("SendMessage", c)) for c in (CHAT_A, CHAT_B, CHAT_C)] == [1, 0, 1]
    assert ctx.tg.of("SendMessage", CHAT_A)[0].text == preview
    assert len(ctx.tg.of("PinChatMessage")) == 2
    result = ctx.tg.of("EditMessageText", OWNER)[-1].text
    assert "2 из 2" in result and "Не закрепил" in result and "«В»" in result


async def test_edit_and_delete_everywhere(ctx):
    await ctx.say("/post")
    await ctx.say("Опечтака")
    await ctx.press(ctx.button("✅ Отправить"))
    await ctx.press(ctx.button("✏️ Исправить"))
    await ctx.say("Опечатка")
    assert not ctx.tg.of("EditMessageText", CHAT_A)
    ctx.tg.broken[("EditMessageText", CHAT_B)] = bad("message to edit not found")
    await ctx.press(ctx.button("💾"))
    assert "Опечатка" in ctx.tg.of("EditMessageText", CHAT_A)[0].text
    assert "2 из 3" in ctx.tg.of("EditMessageText", OWNER)[-1].text

    await ctx.press(ctx.button("🗑"))
    assert not ctx.tg.of("DeleteMessage")  # сначала переспрашивает
    await ctx.press(ctx.button("🗑 Да"))
    assert {m.chat_id for m in ctx.tg.of("DeleteMessage")} == {CHAT_A, CHAT_C}
    assert await ctx.db.get_post(1) is None


async def test_failed_edit_does_not_forget_copies(ctx):
    post_id = (await ctx.posts.send_owner_post(posts_module.Draft(1, {CHAT_A}, "раз"))).post_id
    ctx.tg.broken[("EditMessageText", CHAT_A)] = bad("can't parse entities")
    result = await ctx.posts.edit_owner_post(post_id, "два")
    assert result.failed == ["А"] and len(await ctx.db.post_messages(post_id)) == 1


async def test_photo_with_caption(ctx):
    await ctx.press("p:new")
    photo = [PhotoSize(file_id=f, file_unique_id=f, width=1, height=1) for f in ("small", "big")]
    await ctx.say(photo=photo, caption="Схема", media_group_id="g")
    assert "первое вложение" in ctx.tg.of("SendMessage", OWNER)[-1].text
    await ctx.press(ctx.button("✅ Отправить"))
    sent = ctx.tg.of("SendPhoto", CHAT_A)[0]
    assert sent.photo == "big" and "Схема" in sent.caption
    await ctx.press(ctx.button("✏️ Исправить"))
    await ctx.say("Новая схема")
    await ctx.press(ctx.button("💾"))
    assert "Новая схема" in ctx.tg.of("EditMessageCaption", CHAT_A)[0].caption


async def test_only_owner(ctx):
    await ctx.db.add_trusted(TRUSTED, "Д")
    for uid in (STRANGER, TRUSTED):
        for data in ("p:new", "p:1:send", "post:delok:1", "out:announce", "out:retry"):
            await ctx.press(data, uid)
        await ctx.say("/post", uid)
        await ctx.say("Привет всем", uid)
    assert not ctx.tg.of("SendMessage") and not ctx.app.waiting
    assert all(a.text == "Нет доступа" for a in ctx.tg.of("AnswerCallbackQuery"))


async def test_cancel_commands_and_login_code_are_not_posts(ctx):
    await ctx.press("p:new")
    await ctx.say("/help")
    assert "Команды владельца" in ctx.tg.of("SendMessage", OWNER)[-1].text
    answers = []
    ctx.max.prompter = SimpleNamespace(waiting="code", answer=answers.append)
    await ctx.say("123456")
    assert answers == ["123456"]
    ctx.max.prompter = SimpleNamespace(waiting=None)
    await ctx.say("Отмена")
    assert ctx.app.draft is None and not ctx.app.waiting
    await ctx.say("это уже не послание")
    assert "Не понял" in ctx.tg.of("SendMessage", OWNER)[-1].text


async def test_too_long_is_refused_before_preview(ctx):
    await ctx.press("p:new")
    await ctx.say("а" * 4090)
    assert "сократите на" in ctx.tg.of("SendMessage", OWNER)[-1].text
    assert ctx.app.waiting  # можно сразу прислать короче
    assert excess("а" * 1030, True) == 6 and excess("а" * 1030, False) == 0


def test_quote_inside_quote_is_flattened():
    html = render_owner_post("<blockquote expandable>цитата</blockquote> текст")
    assert html.count("<blockquote") == 1 and "цитата" in html
    assert "<blockquote" not in render_owner_post("")


# --- объявление о сбое ------------------------------------------------------------------------------


async def test_outage_timer_survives_restart_and_resolves(ctx, monkeypatch):
    start = int(time.time())
    clock = [start]
    monkeypatch.setattr(posts_module, "now", lambda: clock[0])
    await ctx.db.set_setting(MAX_ONLINE, start - 600)
    await ctx.press("out:announce")
    assert [m.chat_id for m in ctx.tg.of("SendMessage") if m.chat_id < 0] == [CHAT_B, CHAT_A]  # без пересылки — нет
    assert "Уже чиним" in ctx.tg.of("SendMessage", CHAT_A)[0].text
    assert "уже 10 мин" in ctx.tg.of("SendMessage", CHAT_A)[0].text
    await ctx.press("out:announce")
    assert len(ctx.tg.of("SendMessage", CHAT_A)) == 1  # второй раз не объявляет

    clock[0] += 60
    after_restart = Posts(ctx.app.bot, ctx.db, ctx.app.settings, ctx.app.cfg)
    await after_restart.tick()
    await after_restart.tick()  # текст не изменился — лишней правки нет
    edits = ctx.tg.of("EditMessageText", CHAT_A)
    assert len(edits) == 1 and "11 мин" in edits[0].text

    clock[0] = start - 600 + 3600 + 7 * 60
    await after_restart.tick()
    assert "1 ч 5 мин" in ctx.tg.of("EditMessageText", CHAT_A)[-1].text  # после часа — шаг 5 минут

    await after_restart.resolve_outage()
    final = ctx.tg.of("EditMessageText", CHAT_A)[-1].text
    assert "снова работает" in final and "Не работала 1 ч 7 мин" in final
    count = len(ctx.tg.calls)
    await after_restart.tick()
    await after_restart.resolve_outage()
    assert len(ctx.tg.calls) == count


async def test_outage_not_announced_when_online_or_undeliverable(ctx):
    ctx.max.connected = True
    await ctx.press("out:announce")
    assert "уже работает" in ctx.tg.of("AnswerCallbackQuery")[-1].text
    ctx.max.connected = False
    for chat in (CHAT_A, CHAT_B):
        ctx.tg.broken[("SendMessage", chat)] = TelegramForbiddenError(method=None, message="bot was kicked")  # type: ignore[arg-type]
    await ctx.press("out:announce")
    assert "0 из 2" in ctx.tg.of("SendMessage", OWNER)[-1].text
    assert await ctx.db.active_outage() is None  # можно попробовать ещё раз


async def test_outage_can_be_removed_and_text_changed(ctx):
    await ctx.say("/outage_text Ушли на <обед>")
    await ctx.press("out:announce")
    assert "Ушли на &lt;обед&gt;" in ctx.tg.of("SendMessage", CHAT_A)[0].text
    await ctx.press(ctx.button("🗑"))
    await ctx.press(ctx.button("🗑 Да"))
    assert len(ctx.tg.of("DeleteMessage")) == 2
    await ctx.posts.tick()
    assert not ctx.tg.of("EditMessageText", CHAT_A)
