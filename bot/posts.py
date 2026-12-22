"""Сообщения бота «от себя»: послания владельца и объявление о сбое MAX с таймером.

Всё отправленное хранится в БД: послание можно исправить и удалить сразу во всех чатах, а таймер
сбоя продолжает идти после перезапуска бота.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.types import Message

from .catchup import MAX_ONLINE
from .config import Config
from .db import POST_OUTAGE, POST_OWNER, Database, Post, PostRef, now
from .formatting import CAPTION_LIMIT, TEXT_LIMIT, duration, esc, visible_len
from .settings import Settings
from .tg_send import not_modified, tg_call

logger = logging.getLogger(__name__)

TICK = 60
PRECISE_FOR = 3600  # первый час таймер точен до минуты, дальше — до пяти: меньше правок в чатах
_QUOTE_RE = re.compile(r"</?blockquote[^>]*>")


@dataclass
class Draft:
    """Послание, которое владелец ещё не отправил."""

    id: int
    chats: set[int]
    text: str = ""  # HTML
    media_kind: str | None = None  # photo / video / document
    file_id: str | None = None
    pin: bool = False
    edit_post_id: int | None = None


@dataclass
class Delivery:
    post_id: int
    done: int = 0
    total: int = 0
    failed: list[str] = field(default_factory=list)
    unpinned: list[str] = field(default_factory=list)


def render_owner_post(text: str) -> str:
    """Плашка послания. Цитаты внутри цитаты Telegram не допускает — разворачиваем их."""
    parts = ["📣 <b>СООБЩЕНИЕ ОТ ВЛАДЕЛЬЦА БОТА</b>"]
    text = _QUOTE_RE.sub("", text).strip()
    if text:
        parts.append(f"<blockquote>{text}</blockquote>")
    parts.append("<i>Это сообщение не из MAX</i>")
    return "\n\n".join(parts)


def excess(html: str, has_media: bool) -> int:
    """На сколько символов послание длиннее, чем позволяет Telegram."""
    return max(0, visible_len(html) - (CAPTION_LIMIT if has_media else TEXT_LIMIT))


class Posts:
    def __init__(self, bot: Bot, db: Database, settings: Settings, cfg: Config) -> None:
        self.bot = bot
        self.db = db
        self.settings = settings
        self.cfg = cfg
        # Правка таймера и удаление того же объявления не должны пересекаться.
        self._lock = asyncio.Lock()

    # --- отправка и правка ----------------------------------------------------------------------

    async def deliver(self, chat_id: int, html: str, kind: str | None = None, file_id: str | None = None) -> Message:
        migrate = self.db.migrate_tg_chat
        if kind is None:
            return await tg_call(self.bot.send_message, chat_id=chat_id, text=html, on_migrate=migrate)
        send = {"photo": self.bot.send_photo, "video": self.bot.send_video, "document": self.bot.send_document}[kind]
        return await tg_call(send, chat_id=chat_id, caption=html, on_migrate=migrate, **{kind: file_id})

    async def _titles(self) -> dict[int, str]:
        return {tg_id: title or str(tg_id) for tg_id, title, _ in await self.db.list_tg_chats()}

    async def _broadcast(
        self, post_id: int, chats: Iterable[int], html: str, kind: str | None = None, file_id: str | None = None
    ) -> tuple[Delivery, list[Message]]:
        titles = await self._titles()
        targets = [c for c in chats if c in titles]
        result, sent = Delivery(post_id, total=len(targets)), []
        for chat_id in targets:
            try:
                message = await self.deliver(chat_id, html, kind, file_id)
            except TelegramAPIError as e:
                logger.warning("Послание не дошло в %s: %s", chat_id, e)
                result.failed.append(titles[chat_id])
                continue
            await self.db.add_post_message(post_id, message.chat.id, message.message_id)
            sent.append(message)
            result.done += 1
        return result, sent

    async def send_owner_post(self, draft: Draft) -> Delivery:
        html = render_owner_post(draft.text)
        post_id = await self.db.add_post(POST_OWNER, html, draft.media_kind is not None)
        result, sent = await self._broadcast(post_id, sorted(draft.chats), html, draft.media_kind, draft.file_id)
        if draft.pin:
            titles = await self._titles()
            for message in sent:
                try:
                    await self.bot.pin_chat_message(
                        chat_id=message.chat.id, message_id=message.message_id, disable_notification=True
                    )
                except TelegramAPIError:
                    result.unpinned.append(titles.get(message.chat.id, str(message.chat.id)))
        return result

    async def _edit_one(self, post: Post, ref: PostRef, html: str) -> bool:
        """False — исправить не вышло. Если сообщения больше нет, копия забывается."""
        try:
            if post.has_media:
                await tg_call(
                    self.bot.edit_message_caption, chat_id=ref.tg_chat_id, message_id=ref.tg_msg_id, caption=html
                )
            else:
                await tg_call(self.bot.edit_message_text, chat_id=ref.tg_chat_id, message_id=ref.tg_msg_id, text=html)
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            if isinstance(e, TelegramBadRequest) and not_modified(e):
                return True
            logger.info("Сообщение %s/%s не исправить: %s", ref.tg_chat_id, ref.tg_msg_id, e)
            reason = str(e).lower()
            if isinstance(e, TelegramForbiddenError) or "not found" in reason or "can't be edited" in reason:
                await self.db.drop_post_message(ref)
            return False
        except TelegramAPIError:
            logger.warning("Не удалось исправить %s/%s", ref.tg_chat_id, ref.tg_msg_id, exc_info=True)
            return False
        return True

    async def _edit_all(self, post: Post, html: str) -> Delivery:
        titles = await self._titles()
        refs = await self.db.post_messages(post.id)
        result = Delivery(post.id, total=len(refs))
        for ref in refs:
            if await self._edit_one(post, ref, html):
                result.done += 1
            else:
                result.failed.append(titles.get(ref.tg_chat_id, str(ref.tg_chat_id)))
        await self.db.update_post_html(post.id, html)
        return result

    async def edit_owner_post(self, post_id: int, text: str) -> Delivery | None:
        async with self._lock:
            post = await self.db.get_post(post_id)
            if post is None:
                return None
            return await self._edit_all(post, render_owner_post(text))

    async def delete_post(self, post_id: int) -> Delivery | None:
        async with self._lock:
            post = await self.db.get_post(post_id)
            if post is None:
                return None
            titles = await self._titles()
            refs = await self.db.post_messages(post_id)
            result = Delivery(post_id, total=len(refs))
            for ref in refs:
                try:
                    await tg_call(self.bot.delete_message, chat_id=ref.tg_chat_id, message_id=ref.tg_msg_id)
                    result.done += 1
                except TelegramAPIError as e:
                    if "message to delete not found" in str(e).lower():
                        result.done += 1  # уже удалили в самом чате
                    else:
                        result.failed.append(titles.get(ref.tg_chat_id, str(ref.tg_chat_id)))
            await self.db.delete_post(post_id)
            return result

    # --- объявление о сбое MAX ------------------------------------------------------------------

    async def _outage_html(self, started_at: int) -> str:
        elapsed = now() - started_at
        if elapsed >= PRECISE_FOR:
            elapsed -= elapsed % 300
        return (
            f"⚠️ <b>{esc(await self.settings.outage_text())}</b>\n\n"
            f"⏱ Не работает уже {duration(elapsed)} (с {self._time(started_at)})"
        )

    def _time(self, ts: int) -> str:
        moment, today = datetime.fromtimestamp(ts, self.cfg.tz), datetime.fromtimestamp(now(), self.cfg.tz)
        return f"{moment:%H:%M}" if moment.date() == today.date() else f"{moment:%d.%m %H:%M}"

    async def announce_outage(self) -> Delivery | None:
        """Объявляет о сбое во всех чатах с пересылкой. None — уже объявлено."""
        async with self._lock:
            if await self.db.active_outage() is not None:
                return None
            started_at = await self.db.get_setting(MAX_ONLINE) or now()
            chats = await self.db.chats_with_routes()
            html = await self._outage_html(started_at)
            # Запись раньше отправки: если бот упадёт посередине, таймер подхватит уже отправленное.
            post_id = await self.db.add_post(POST_OUTAGE, html, False, started_at)
            result, _ = await self._broadcast(post_id, chats, html)
            if not result.done:
                await self.db.delete_post(post_id)
            return result

    async def tick(self) -> None:
        async with self._lock:
            post = await self.db.active_outage()
            if post is None:
                return
            html = await self._outage_html(post.started_at)
            if html != post.html:
                await self._edit_all(post, html)

    async def resolve_outage(self) -> None:
        """MAX снова на связи: таймер останавливается, объявление превращается в отчёт."""
        async with self._lock:
            post = await self.db.active_outage()
            if post is None:
                return
            html = (
                "✅ <b>Пересылка из MAX снова работает</b>\n\n"
                f"Не работала {duration(now() - post.started_at)}: "
                f"с {self._time(post.started_at)} до {self._time(now())}"
            )
            await self._edit_all(post, html)
            await self.db.close_post(post.id)

    async def timer_loop(self) -> None:
        while True:
            await asyncio.sleep(TICK)
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                logger.exception("Не удалось обновить таймер сбоя")
