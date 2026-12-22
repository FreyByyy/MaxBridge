"""Досылка пропущенного во время обрыва и отчёт о простое бота."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from pymax.protocol import InboundFrame
from pymax.types.domain.message import Message
from test_forwarder import MAX_CHAT, OWNER, TG_CHAT, env, incoming  # noqa: F401 — env — фикстура

from bot import catchup as catchup_module
from bot import pymax_compat
from bot.catchup import BOT_ALIVE, MAX_ONLINE, PENDING_SINCE, WINDOW, CatchUp
from bot.formatting import duration
from bot.max_client import MaxService

NOW = int(time.time())


class FakeMax:
    """История MAX: список «сырых» сообщений вместо сервера."""

    is_edited = staticmethod(MaxService.is_edited)

    def __init__(self) -> None:
        self.connected = True
        self.raw: list[SimpleNamespace] = []
        self.asked: list[int] = []
        self.fail = False

    def add(self, msg_id: int, text: str, ago: int = 600, status: str | None = None) -> None:
        self.raw.append(SimpleNamespace(id=msg_id, chat_id=MAX_CHAT, text=text, time=NOW - ago, status=status))

    async def history(self, chat_id: int, since: int, limit: int):  # noqa: ANN201
        self.asked.append(since)
        if self.fail:
            raise ConnectionError("нет связи")
        items = sorted((m for m in self.raw if m.time >= since), key=lambda m: m.time)
        return items[-limit:], len(items) > limit

    async def convert(self, raw: SimpleNamespace):  # noqa: ANN201
        msg = incoming(raw.id, raw.text)
        msg.time = raw.time
        return msg

    async def surnames(self, chat_id: int) -> set[str]:
        return set()


@pytest.fixture
async def ctx(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(catchup_module, "PAUSE_BETWEEN_CHATS", 0)
    await env.db.db.execute("UPDATE max_groups SET enabled_at = ?", (NOW - 3 * WINDOW,))
    env.max = FakeMax()
    env.fw.attach(env.max)
    env.catchup = CatchUp(env.db, env.fw, env.fw.cfg)
    return env


def to_chat(ctx) -> list[dict]:  # noqa: ANN001
    return [c for c in ctx.bot.of("send_message") if c["chat_id"] == TG_CHAT]


def to_owner(ctx) -> list[str]:  # noqa: ANN001
    return [c["text"] for c in ctx.bot.of("send_message") if c["chat_id"] == OWNER]


async def test_missed_are_sent_once_in_order_and_silently(ctx):
    await ctx.fw.on_new(incoming(1, "уже видели"))
    ctx.max.add(1, "уже видели", ago=900)
    ctx.max.add(3, "второе", ago=300)
    ctx.max.add(2, "первое", ago=600)
    await ctx.catchup.on_connected()
    sent = to_chat(ctx)
    assert [("первое" in c["text"], "второе" in c["text"]) for c in sent[1:]] == [(True, False), (False, True)]
    assert all(c["disable_notification"] is True for c in sent[1:])
    assert "Переслано: 2" in to_owner(ctx)[-1]

    # Ещё одно подключение — ни повторов, ни отчёта.
    before = len(ctx.bot.calls)
    await ctx.catchup.on_connected()
    assert len(ctx.bot.calls) == before


async def test_window_and_enabled_at(ctx):
    ctx.max.add(1, "позавчера", ago=WINDOW + 3600)
    ctx.max.add(2, "до включения", ago=7200)
    ctx.max.add(3, "после включения", ago=600)
    await ctx.db.db.execute("UPDATE max_groups SET enabled_at = ?", (NOW - 3600,))
    await ctx.catchup.on_connected()
    assert len(to_chat(ctx)) == 1 and "после включения" in to_chat(ctx)[0]["text"]


async def test_limit_counts_only_unseen(ctx, monkeypatch):
    monkeypatch.setattr(catchup_module, "LIMIT", 2)
    for i in range(1, 6):
        await ctx.fw.on_new(incoming(i, f"видели {i}"))
        ctx.max.add(i, f"видели {i}", ago=1000 - i)
    ctx.max.add(6, "новое", ago=10)
    await ctx.catchup.on_connected()
    assert "Переслано: 1" in to_owner(ctx)[-1] and "больше" not in to_owner(ctx)[-1]

    for i in range(7, 11):
        ctx.max.add(i, f"новое {i}", ago=11 - i)
    await ctx.catchup.on_connected()
    texts = " ".join(c["text"] for c in to_chat(ctx)[6:])
    assert "новое 9" in texts and "новое 10" in texts and "новое 8" not in texts
    assert "Пропущено больше" in to_owner(ctx)[-1]


async def test_rules_apply_to_missed(ctx):
    await ctx.rules.add_keyword("stop", "реклам")
    ctx.max.add(1, "реклама")
    await ctx.catchup.on_connected()
    assert ctx.bot.calls == []

    await ctx.db.set_group_flag(MAX_CHAT, "full_moderation", True)
    ctx.max.add(2, "на проверку", ago=60)
    await ctx.catchup.on_connected()
    assert to_chat(ctx) == []
    assert "На модерации" in to_owner(ctx)[0] and "на модерацию: 1" in to_owner(ctx)[-1]


async def test_edited_while_down(ctx):
    await ctx.fw.on_new(incoming(1, "сбор в 9:00"))
    # Время в шапке — из сообщения, поэтому совпадать должно и оно.
    ctx.max.raw.append(
        SimpleNamespace(id=1, chat_id=MAX_CHAT, text="сбор в 10:00", time=int(time.time()), status="EDITED")
    )
    await ctx.catchup.on_connected()
    await ctx.catchup.on_connected()
    edits = ctx.bot.of("edit_message_text")
    assert len(edits) == 1 and "10:00" in edits[0]["text"]
    assert len(to_chat(ctx)) == 1


async def test_short_gap_looks_only_at_the_gap(ctx):
    await ctx.catchup.on_connected()
    assert ctx.max.asked[-1] <= NOW - WINDOW + 5
    await ctx.db.set_setting(MAX_ONLINE, int(time.time()) - 60)
    await ctx.catchup.on_connected()
    assert ctx.max.asked[-1] >= NOW - 60 - catchup_module.MARGIN - 5


async def test_interrupted_catch_up_is_resumed(ctx):
    ctx.max.add(1, "важное", ago=5 * 3600)
    ctx.max.fail = True
    await ctx.catchup.on_connected()
    assert await ctx.db.get_setting(PENDING_SINCE) is not None
    # Следующее подключение — почти сразу, но начало обрыва не забыто.
    ctx.max.fail = False
    await ctx.catchup.on_connected()
    assert "важное" in to_chat(ctx)[0]["text"]
    assert await ctx.db.get_setting(PENDING_SINCE) is None


async def test_online_mark_is_not_moved_while_down(ctx):
    await ctx.catchup.on_connected()
    ctx.max.connected = False
    await ctx.catchup.heartbeat()
    await ctx.db.set_setting(MAX_ONLINE, 111)
    ctx.max.connected = True  # подключились, но on_connected ещё не успел прочитать отметку
    await ctx.catchup.heartbeat()
    assert await ctx.db.get_setting(MAX_ONLINE) == 111


async def test_downtime_report(ctx):
    await ctx.catchup.report_downtime()  # первый запуск
    assert ctx.bot.calls == []
    await ctx.db.set_setting(BOT_ALIVE, int(time.time()) - 60)
    await ctx.catchup.report_downtime()  # обычное обновление
    assert ctx.bot.calls == []
    await ctx.db.set_setting(BOT_ALIVE, int(time.time()) - 12000)
    await ctx.catchup.report_downtime()
    assert "Бот не работал 3 ч 20 мин" in to_owner(ctx)[0]


def test_duration():
    assert [duration(s) for s in (5, 300, 3600, 12000, 86400, 100000)] == [
        "меньше минуты",
        "5 мин",
        "1 ч",
        "3 ч 20 мин",
        "1 дн",
        "1 дн 3 ч",
    ]


# --- чтение истории из PyMax ----------------------------------------------------------------------


class PagedClient:
    def __init__(self, messages: list[Message]) -> None:
        self.messages, self.calls = messages, 0

    async def fetch_history(self, chat_id: int, from_time: int | None, backward: int) -> list[Message]:
        self.calls += 1
        before = [m for m in self.messages if from_time is None or m.time <= from_time]
        return before[-backward:]


def raw_message(i: int, **extra: object) -> Message:
    return Message.model_validate({"id": i, "time": (NOW - 1000 + i) * 1000, "sender": 1, "type": "USER", **extra})


async def nothing(*_: object, **__: object) -> None:
    return None


def service(tmp_path, client: PagedClient) -> MaxService:  # noqa: ANN001
    svc = MaxService(tmp_path, nothing, nothing, nothing, nothing)
    svc.client, svc.connected = client, True  # type: ignore[assignment]
    return svc


async def test_history_pages(tmp_path):
    client = PagedClient([raw_message(i) for i in range(1, 131)])
    items, more = await service(tmp_path, client).history(MAX_CHAT, NOW - 1000 + 11, 500)
    assert [m.id for m in items] == list(range(11, 131)) and more is False
    assert all(m.chat_id == MAX_CHAT for m in items)
    assert client.calls == 3


async def test_history_limit_removed_and_end(tmp_path):
    client = PagedClient([raw_message(i) for i in range(1, 131)])
    items, more = await service(tmp_path, client).history(MAX_CHAT, 0, 60)
    assert [m.id for m in items] == list(range(71, 131)) and more is True

    client = PagedClient([raw_message(1), raw_message(2, status="REMOVED")])
    items, more = await service(tmp_path, client).history(MAX_CHAT, 0, 60)
    assert [m.id for m in items] == [1] and more is False


def test_unreadable_message_does_not_hide_history():
    good = {"id": 1, "time": 1, "sender": 1, "type": "USER", "text": "ок"}
    frame = InboundFrame(opcode=49, payload={"messages": [good, {"text": "сломано"}, {**good, "id": 2}]})
    parsed = pymax_compat.messages_service.parse_payload_list(frame, "messages", Message)
    assert [m.id for m in parsed] == [1, 2]
