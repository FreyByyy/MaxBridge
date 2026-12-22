"""Кнопки «📣 Написать в чаты» и «📢 Сообщить в чаты» (о сбое MAX). Только для владельца."""

from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject, Filter
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ..app import App
from ..formatting import esc
from ..posts import Delivery, Draft, excess, render_owner_post
from .private import owner

logger = logging.getLogger(__name__)
router = Router(name="posts")
router.message.filter(F.chat.type == "private")

WAITING = "post"
PROMPT = (
    "📣 Пришлите послание одним сообщением: текст или одно фото, видео, файл с подписью. "
    "Форматирование сохранится.\n\nСначала покажу, как оно будет выглядеть. Передумали — напишите «отмена»."
)


class Composing(Filter):
    """Владелец сейчас пишет послание (а не код для входа в MAX и не команду)."""

    async def __call__(self, message: Message, app: App) -> bool:
        if not await owner(message, app) or app.waiting.get(app.cfg.owner_id) != WAITING:
            return False
        if app.max.prompter.waiting is not None or message.users_shared is not None:
            return False
        text = (message.text or "").strip().lower()
        return not text.startswith("/") and text != "отмена"


# --- карточка черновика -------------------------------------------------------------------------


async def draft_card(app: App, draft: Draft) -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardBuilder()
    p = f"p:{draft.id}"
    if draft.edit_post_id is not None:
        kb.button(text="💾 Сохранить во всех чатах", callback_data=f"{p}:send")
        kb.button(text="✏️ Заново", callback_data=f"{p}:again")
        kb.button(text="Отмена", callback_data=f"{p}:cancel")
        kb.adjust(1, 2)
        return f"⬆️ Так будет выглядеть исправленное послание №{draft.edit_post_id}.", kb.as_markup()

    chats = await app.db.list_tg_chats()
    draft.chats &= {tg_id for tg_id, _, _ in chats}
    for tg_id, title, _ in chats:
        mark = "✅" if tg_id in draft.chats else "▫️"
        kb.button(text=f"{mark} {(title or str(tg_id))[:40]}", callback_data=f"{p}:chat:{tg_id}")
    layout = [1] * len(chats)
    if len(chats) > 1:
        everyone = len(draft.chats) == len(chats)
        kb.button(text="Снять все" if everyone else "Выбрать все", callback_data=f"{p}:all")
        layout.append(1)
    kb.button(text=f"📌 Закрепить: {'да' if draft.pin else 'нет'}", callback_data=f"{p}:pin")
    layout.append(1)
    if draft.chats:
        kb.button(text=f"✅ Отправить ({len(draft.chats)})", callback_data=f"{p}:send")
        layout.append(1)
    kb.button(text="✏️ Заново", callback_data=f"{p}:again")
    kb.button(text="Отмена", callback_data=f"{p}:cancel")
    kb.adjust(*layout, 2)
    text = "⬆️ Так послание увидят в чатах. Куда отправить?"
    if draft.pin:
        text += "\n<i>Закрепится там, где у бота есть права админа.</i>"
    return text, kb.as_markup()


def report(title: str, d: Delivery) -> str:
    lines = [f"{title}: {d.done} из {d.total}."]
    if d.failed:
        lines.append("Не вышло: " + ", ".join(f"«{esc(t)}»" for t in d.failed) + ".")
    if d.unpinned:
        lines.append("Не закрепил (нет прав): " + ", ".join(f"«{esc(t)}»" for t in d.unpinned) + ".")
    return "\n".join(lines)


def post_keyboard(post_id: int, editable: bool = True) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if editable:
        kb.button(text="✏️ Исправить", callback_data=f"post:edit:{post_id}")
    kb.button(text="🗑 Удалить в чатах", callback_data=f"post:del:{post_id}")
    return kb.as_markup()


async def begin(app: App, answer: Message, edit_post_id: int | None = None) -> None:
    chats = await app.db.list_tg_chats()
    if not chats:
        await answer.answer("Бот пока не добавлен ни в один чат Telegram.")
        return
    app.draft_seq += 1
    app.draft = Draft(id=app.draft_seq, chats={c[0] for c in chats}, edit_post_id=edit_post_id)
    app.waiting[app.cfg.owner_id] = WAITING
    if edit_post_id is None:
        await answer.answer(PROMPT)
    else:
        await answer.answer(f"Пришлите новый текст послания №{edit_post_id}. Передумали — напишите «отмена».")


# --- сообщения ----------------------------------------------------------------------------------


@router.message(Command("post"), owner)
async def post_command(message: Message, app: App) -> None:
    await begin(app, message)


@router.message(Command("outage_text"), owner)
async def outage_text(message: Message, command: CommandObject, app: App) -> None:
    text = (command.args or "").strip()
    if not text:
        await message.answer(
            f"Сейчас при сбое MAX чаты увидят:\n<blockquote>{esc(await app.settings.outage_text())}</blockquote>\n"
            "Изменить: <code>/outage_text новый текст</code>"
        )
        return
    if len(text) > 1000:
        await message.answer("Слишком длинно, нужно до 1000 символов.")
        return
    await app.settings.set_outage_text(text)
    await message.answer("Сохранено.")


@router.message(Composing())
async def compose(message: Message, app: App) -> None:
    draft = app.draft
    if draft is None:
        app.waiting.pop(app.cfg.owner_id, None)
        await message.answer("Черновик потерялся, начните заново: /post")
        return
    kind, file_id = None, None
    if message.photo:
        kind, file_id = "photo", message.photo[-1].file_id
    elif message.video:
        kind, file_id = "video", message.video.file_id
    elif message.document:
        kind, file_id = "document", message.document.file_id
    elif not message.text:
        await message.answer("Можно только текст, фото, видео или файл. Пришлите ещё раз.")
        return

    text = message.html_text if (message.text or message.caption) else ""
    notes = []
    if draft.edit_post_id is not None:
        post = await app.db.get_post(draft.edit_post_id)
        if post is None:
            app.waiting.pop(app.cfg.owner_id, None)
            await message.answer("Этого послания уже нет.")
            return
        if not text:
            await message.answer("Исправить можно только текст. Пришлите его.")
            return
        if kind:
            notes.append("Вложение заменить нельзя, взял только текст.")
        has_media, kind, file_id = post.has_media, None, None
    else:
        has_media = kind is not None
        if message.media_group_id:
            notes.append("Из альбома взял только первое вложение.")

    html = render_owner_post(text)
    extra = excess(html, has_media)
    if extra:
        await message.answer(f"Слишком длинно: сократите на {extra} символов и пришлите ещё раз.")
        return
    draft.text, draft.media_kind, draft.file_id = text, kind, file_id
    try:
        await app.posts.deliver(message.chat.id, html, kind, file_id)
    except TelegramBadRequest as e:
        await message.answer(f"Telegram не принял это сообщение ({esc(str(e))}). Пришлите проще.")
        return
    app.waiting.pop(app.cfg.owner_id, None)
    card, kb = await draft_card(app, draft)
    await message.answer("\n".join([*notes, card]), reply_markup=kb)


# --- кнопки -------------------------------------------------------------------------------------


async def _denied(call: CallbackQuery, app: App) -> bool:
    if app.is_owner(call.from_user.id):
        return False
    await call.answer("Нет доступа", show_alert=True)
    return True


async def _replace(call: CallbackQuery, text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramAPIError:
        await call.message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "p:new")
async def new_post(call: CallbackQuery, app: App) -> None:
    if await _denied(call, app):
        return
    await call.answer()
    await begin(app, call.message)


@router.callback_query(F.data.startswith("p:"))
async def draft_action(call: CallbackQuery, app: App) -> None:
    if await _denied(call, app):
        return
    parts = call.data.split(":")
    draft = app.draft
    if draft is None or str(draft.id) != parts[1]:
        await call.answer("Этот черновик уже отправлен или устарел", show_alert=True)
        return
    action = parts[2]
    if action == "send":
        # Черновик забираем до отправки: второе нажатие не отправит послание ещё раз.
        app.draft = None
        app.waiting.pop(app.cfg.owner_id, None)
        await call.answer("Отправляю…")
        await _send(call, app, draft)
        return
    if action == "cancel":
        app.draft = None
        app.waiting.pop(app.cfg.owner_id, None)
        await call.answer()
        await _replace(call, "Отменено, ничего не отправлено.")
        return
    if action == "again":
        app.waiting[app.cfg.owner_id] = WAITING
        await call.answer()
        await _replace(call, "Пришлите послание ещё раз.")
        return
    if action == "chat":
        draft.chats ^= {int(parts[3])}
    elif action == "all":
        every = {c[0] for c in await app.db.list_tg_chats()}
        draft.chats = set() if draft.chats == every else every
    elif action == "pin":
        draft.pin = not draft.pin
    await call.answer()
    await _replace(call, *await draft_card(app, draft))


async def _send(call: CallbackQuery, app: App, draft: Draft) -> None:
    if draft.edit_post_id is None:
        result = await app.posts.send_owner_post(draft)
        title = f"📣 Послание №{result.post_id} отправлено"
    else:
        edited = await app.posts.edit_owner_post(draft.edit_post_id, draft.text)
        if edited is None:
            await _replace(call, "Этого послания уже нет.")
            return
        result, title = edited, f"✏️ Послание №{edited.post_id} исправлено"
    await _replace(call, report(title, result), post_keyboard(result.post_id) if result.done else None)


@router.callback_query(F.data.startswith("post:"))
async def sent_action(call: CallbackQuery, app: App) -> None:
    if await _denied(call, app):
        return
    _, action, raw_id = call.data.split(":")
    post_id = int(raw_id)
    post = await app.db.get_post(post_id)
    if post is None:
        await call.answer("Этого сообщения уже нет", show_alert=True)
        return
    await call.answer()
    if action == "edit":
        await begin(app, call.message, post_id)
    elif action == "del":
        kb = InlineKeyboardBuilder()
        kb.button(text="🗑 Да, удалить", callback_data=f"post:delok:{post_id}")
        kb.button(text="Оставить", callback_data=f"post:keep:{post_id}")
        await call.message.edit_reply_markup(reply_markup=kb.as_markup())
    elif action == "keep":
        await call.message.edit_reply_markup(reply_markup=post_keyboard(post_id, post.is_owner_post))
    elif action == "delok":
        result = await app.posts.delete_post(post_id)
        if result is not None:
            text = report("🗑 Удалено", result)
            if result.failed:
                text += "\nTelegram не даёт боту удалять сообщения старше 48 часов."
            await _replace(call, text)


# --- сбой MAX -----------------------------------------------------------------------------------


@router.callback_query(F.data == "out:announce")
async def announce(call: CallbackQuery, app: App) -> None:
    if await _denied(call, app):
        return
    if app.max.connected:
        await call.answer("MAX уже работает, объявлять нечего", show_alert=True)
        return
    if not await app.db.chats_with_routes():
        await call.answer("Нет чатов, куда настроена пересылка", show_alert=True)
        return
    await call.answer("Отправляю…")
    result = await app.posts.announce_outage()
    if result is None:
        await call.message.answer("Чаты уже знают о сбое, таймер идёт.")
        return
    text = report("📢 Объявление о сбое отправлено", result)
    if result.done:
        text += "\nТаймер обновляется сам. Когда MAX заработает, объявление сменится на «снова работает»."
    await call.message.answer(text, reply_markup=post_keyboard(result.post_id, editable=False) if result.done else None)
