"""Нестандартные вложения MAX не должны ни ронять вход, ни терять сообщения."""

import copy
import logging

import pytest
from pydantic import ValidationError
from pymax.protocol import InboundFrame, Opcode
from pymax.protocol.tcp.protocol import TcpProtocol
from pymax.types.domain.login import LoginResponse
from pymax.types.domain.message import Message

from bot import max_client, pymax_compat
from bot.max_client import MaxService

# Ровно то, на чём упал вход 22.12.2026: кнопка CALLBACK без intent.
BUTTONS = {
    "_type": "INLINE_KEYBOARD",
    "callbackId": "1",
    "keyboard": {"buttons": [[{"type": "CALLBACK", "text": "Подтвердить", "payload": "{}"}]]},
}
STICKER = {
    "_type": "STICKER",
    "stickerId": 1,
    "url": "http://x/s.webp",
    "width": 10,
    "height": 10,
    "stickerType": "STATIC",
    "audio": False,
}
BROKEN_PHOTO = {"_type": "PHOTO", "photoId": 7}
NEW_BUTTON = {
    "_type": "INLINE_KEYBOARD",
    "callbackId": "1",
    "keyboard": {"buttons": [[{"type": "HOLOGRAM", "text": "?"}]]},
}


def message(*attaches: object, **extra: object) -> dict:
    return {"id": 1, "time": 1, "sender": 2, "text": "Секрет", "type": "USER", "attaches": list(attaches), **extra}


def chat(chat_id: int, last: dict | None = None, **extra: object) -> dict:
    return {"id": chat_id, "type": "CHAT", "status": "ACTIVE", "owner": 1, "lastMessage": last, **extra}


def login(payload: dict) -> LoginResponse:
    """Как в жизни: кадр проходит decode, затем разбор ответа на вход."""
    protocol = TcpProtocol()
    raw = protocol.framer.pack(
        ver=10, cmd=1, seq=1, opcode=int(Opcode.LOGIN), flags=0, payload_bytes=protocol.serializer.encode(payload)
    )
    return pymax_compat.auth_service.require_payload_model(protocol.decode(raw), LoginResponse)


@pytest.mark.parametrize("attach", [BUTTONS, STICKER, BROKEN_PHOTO, NEW_BUTTON])
def test_login_survives_what_pymax_rejects(attach):
    payload = {"chats": [chat(5, message(copy.deepcopy(attach)))]}
    with pytest.raises(ValidationError):  # без защиты PyMax падает; если перестал — её можно убрать
        LoginResponse.model_validate(copy.deepcopy(payload))
    response = login(payload)
    assert [c.id for c in response.chats] == [5]
    assert response.chats[0].last_message.text == "Секрет"


def test_login_drops_only_broken_parts():
    broken_message = {"id": 1, "text": "без времени"}
    no_owner = chat(7)
    del no_owner["owner"]
    response = login({"chats": [chat(5, broken_message), chat(6), no_owner, chat(8)], "contacts": [{"names": 1}]})
    assert [c.id for c in response.chats] == [5, 6, 8]
    assert response.chats[0].last_message is None
    assert response.contacts == [None]


def test_unfixable_login_still_fails():
    with pytest.raises(ValidationError):
        login({"token": {"не": "строка"}})


def test_nested_and_normal_attachments():
    photo = {"_type": "PHOTO", "baseUrl": "http://x", "height": 1, "width": 1, "photoId": 1, "photoToken": "t"}
    forwarded = {"type": "FORWARD", "chatId": 9, "message": message(copy.deepcopy(BUTTONS))}
    payload = message(copy.deepcopy(photo), {"_type": "BRAND_NEW", "x": 1}, link=forwarded)
    pymax_compat.fix_attachments(payload)
    assert payload["attaches"] == [photo, {"_type": "BRAND_NEW", "x": 1}]
    assert Message.model_validate(payload).link.message.attaches[0].type == "INLINE_KEYBOARD"


def test_live_message_is_forwardable():
    payload = message(copy.deepcopy(STICKER), copy.deepcopy(BUTTONS), copy.deepcopy(BROKEN_PHOTO))
    pymax_compat.fix_attachments(payload)
    media, extras = MaxService._attachments(Message.model_validate(payload).attaches)
    assert [(m.kind, m.url) for m in media] == [("sticker", "http://x/s.webp")]
    assert extras == ["[вложение не распознано: photo]"]


def test_broken_service_message_is_still_service():
    payload = message({"_type": "CONTROL"})
    pymax_compat.fix_attachments(payload)
    assert max_client.attach_kind(Message.model_validate(payload).attaches[0]) == "CONTROL"


def test_logs_and_notices_do_not_leak_text(caplog):
    with pytest.raises(ValidationError) as err:
        Message.model_validate({"text": "Секрет", "attaches": [BUTTONS]})
    assert "Секрет" not in max_client.error_text(err.value) and "Подтвердить" not in max_client.error_text(err.value)
    with caplog.at_level(logging.WARNING):
        pymax_compat._warn_if_unreadable(InboundFrame(opcode=int(Opcode.NOTIF_MESSAGE), payload={"text": "Секрет"}))
    assert "не разобрать" in caplog.text and "Секрет" not in caplog.text
