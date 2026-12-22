"""Устойчивость к данным MAX, которых не ждёт PyMax.

MAX время от времени присылает вложения без полей, которые PyMax 2.5.0 считает обязательными:
кнопку без intent (PyMax #118), стикер без time (#116, #119). Последствия непропорциональны:
одно такое сообщение, оказавшись последним в ЛЮБОМ чате аккаунта, роняет весь вход, а пришедшее
вживую PyMax молча выбрасывает целиком — вместе с текстом.

Здесь данные правятся до того, как их увидит PyMax:
- вложения: известные пропуски заполняются, прочее непонятное помечается UNSUPPORTED_<тип>;
- ответ на вход: если разобрать не удалось, убирается только сломанный кусок (сообщение, чат, контакт).
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import TypeAdapter, ValidationError
from pymax.api.auth import service as auth_service
from pymax.api.messages import service as messages_service
from pymax.protocol import InboundFrame, Opcode
from pymax.protocol.tcp.protocol import TcpProtocol
from pymax.types.domain.attachments.unknown import KNOWN_ATTACHMENT_TYPES
from pymax.types.domain.login import Login2Response, LoginResponse
from pymax.types.domain.message import KnownAttachment, Message

logger = logging.getLogger(__name__)

UNSUPPORTED_PREFIX = "UNSUPPORTED_"
MESSAGE_OPCODES = {int(Opcode.NOTIF_MESSAGE), int(Opcode.MSG_EDIT)}
MAX_PRUNE_PASSES = 5

_known_attachment: TypeAdapter[Any] = TypeAdapter(KnownAttachment)


def describe(error: ValidationError) -> str:
    """Что не так — без самих данных: в них текст чужих сообщений."""
    found = {f"{'.'.join(map(str, e['loc'][-3:]))} ({e['type']})" for e in error.errors(include_input=False)}
    return ", ".join(sorted(found))


# --- вложения -----------------------------------------------------------------------------------


def _fill_known_gaps(attach: dict[Any, Any]) -> None:
    kind = attach.get("_type")
    if kind == "STICKER":
        attach.setdefault("time", 0)
    elif kind == "INLINE_KEYBOARD":
        keyboard = attach.get("keyboard")
        rows = keyboard.get("buttons") if isinstance(keyboard, dict) else None
        for row in rows if isinstance(rows, list) else []:
            for button in row if isinstance(row, list) else []:
                if isinstance(button, dict) and button.get("type") == "CALLBACK":
                    button.setdefault("intent", "DEFAULT")


def _fix_attachment(attach: dict[Any, Any]) -> None:
    _fill_known_gaps(attach)
    try:
        _known_attachment.validate_python(attach)
    except ValidationError as e:
        kind = attach.get("_type")
        # Незнакомый тип PyMax переживёт сам (UnknownAttachment), знакомый с ошибкой — нет.
        if isinstance(kind, str) and kind not in KNOWN_ATTACHMENT_TYPES:
            return
        logger.warning("Вложение MAX %s не разобрать: %s", kind, describe(e))
        attach["_type"] = f"{UNSUPPORTED_PREFIX}{kind or 'UNKNOWN'}"


def fix_attachments(node: Any) -> None:
    """Правит все списки attaches в ответе MAX на любой глубине (в т.ч. в пересланных и ответах)."""
    if isinstance(node, dict):
        attaches = node.get("attaches")
        if isinstance(attaches, list):
            attaches[:] = [a for a in attaches if isinstance(a, dict)]
            for attach in attaches:
                _fix_attachment(attach)
        for value in node.values():
            fix_attachments(value)
    elif isinstance(node, list):
        for value in node:
            fix_attachments(value)


# --- ответ на вход ------------------------------------------------------------------------------


def _prune(payload: dict[Any, Any], error: ValidationError) -> bool:
    """Убирает из ответа на вход то, на чём споткнулся разбор. False — убирать нечего."""
    bad_chats: set[int] = set()
    changed = False
    for err in error.errors(include_input=False):
        loc = err["loc"]
        section = loc[0] if loc else None
        index = loc[1] if len(loc) > 1 else None
        items = payload.get(section)
        if section == "chats" and isinstance(index, int) and isinstance(items, list):
            field = loc[2] if len(loc) > 2 else None
            if field in ("lastMessage", "pinnedMessage"):
                changed |= items[index].pop(field, None) is not None
            else:
                bad_chats.add(index)
        elif section in ("contacts", "contactInfos") and isinstance(index, int) and isinstance(items, list):
            items[index] = None
            changed = True
        elif section == "messages" and items:
            payload[section] = {}
            changed = True
    if bad_chats:
        payload["chats"] = [c for i, c in enumerate(payload["chats"]) if i not in bad_chats]
        changed = True
    return changed


_original_require = auth_service.require_payload_model


def require_login_model(response: InboundFrame, model: type[Any]) -> Any:
    if model not in (LoginResponse, Login2Response) or not isinstance(response.payload, dict):
        return _original_require(response, model)
    for _ in range(MAX_PRUNE_PASSES):
        try:
            return _original_require(response, model)
        except ValidationError as e:
            if not _prune(response.payload, e):
                raise
            logger.warning("Ответ MAX на вход разобран не полностью, пропущено: %s", describe(e))
    return _original_require(response, model)


# --- списки сообщений (история) -----------------------------------------------------------------

_original_parse_list = messages_service.parse_payload_list


def parse_message_list(response: InboundFrame, key: Any, model: type[Any]) -> list[Any]:
    """Как в PyMax, но одно нечитаемое сообщение не лишает нас всей истории чата."""
    if model is not Message:
        return _original_parse_list(response, key, model)
    result = []
    for item in (response.payload or {}).get(getattr(key, "value", key)) or []:
        try:
            result.append(Message.model_validate(item))
        except ValidationError as e:
            logger.warning("Сообщение из истории MAX пропущено: %s", describe(e))
    return result


# --- установка ----------------------------------------------------------------------------------

_installed = False


def install() -> None:
    global _installed
    if _installed:
        return
    original_decode = TcpProtocol.decode

    def decode(self: TcpProtocol, raw: bytes | str) -> InboundFrame:
        frame = original_decode(self, raw)
        if frame.payload:
            try:
                fix_attachments(frame.payload)
            except Exception:  # noqa: BLE001 — защита не должна сама ронять соединение
                logger.exception("Не удалось проверить вложения в ответе MAX")
            if frame.opcode in MESSAGE_OPCODES:
                _warn_if_unreadable(frame)
        return frame

    TcpProtocol.decode = decode  # type: ignore[method-assign]
    auth_service.require_payload_model = require_login_model
    messages_service.parse_payload_list = parse_message_list
    _installed = True


def _warn_if_unreadable(frame: InboundFrame) -> None:
    # PyMax пишет о таком только на уровне DEBUG, и сообщение пропадает бесследно.
    try:
        Message.model_validate(frame.payload)
    except ValidationError as e:
        logger.warning("Сообщение MAX не разобрать, оно не будет переслано: %s", describe(e))
