"""Обрывы: досылка того, что пришло в MAX без нас, и отчёт о простое самого бота.

MAX не присылает заново сообщения, пропущенные во время обрыва, — их приходится брать из истории.
Повторов не будет: каждое обработанное сообщение записано в max_messages.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from .config import Config
from .db import Database, now
from .formatting import duration, esc
from .forwarder import Forwarder

logger = logging.getLogger(__name__)

WINDOW = 24 * 3600  # старше — уже мало кому нужно
LIMIT = 100  # сообщений на чат MAX
SHORT_GAP = 5 * 60  # короче — обычное переподключение, смотрим только сам обрыв
MARGIN = 5 * 60  # запас: обрыв замечается не сразу
HEARTBEAT = 60
PAUSE_BETWEEN_CHATS = 1.0
DOWNTIME_NOTICE_AFTER = 5 * 60  # обычное обновление бота укладывается быстрее

BOT_ALIVE = "bot_alive_at"
MAX_ONLINE = "max_online_at"
PENDING_SINCE = "catchup_since"


class CatchUp:
    def __init__(self, db: Database, forwarder: Forwarder, cfg: Config) -> None:
        self.db = db
        self.forwarder = forwarder
        self.cfg = cfg
        self._lock = asyncio.Lock()
        # Пока начало обрыва не прочитано из БД, отметку «MAX на связи» двигать нельзя.
        self._tracking = False

    # --- отметки времени ------------------------------------------------------------------------

    async def report_downtime(self) -> None:
        """При запуске: сколько не работал сам бот."""
        last = await self.db.get_setting(BOT_ALIVE)
        current = now()
        if last and current - last >= DOWNTIME_NOTICE_AFTER:
            start, end = (datetime.fromtimestamp(t, self.cfg.tz) for t in (last, current))
            await self.forwarder.notify_owner(
                f"⏱ Бот не работал {duration(current - last)}: с {start:%d.%m %H:%M} до {end:%d.%m %H:%M}."
            )
        await self.db.set_setting(BOT_ALIVE, current)

    async def heartbeat(self) -> None:
        await self.db.set_setting(BOT_ALIVE, now())
        if self.forwarder.max is None or not self.forwarder.max.connected:
            self._tracking = False
        elif self._tracking:
            await self.db.set_setting(MAX_ONLINE, now())

    async def heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT)
            try:
                await self.heartbeat()
            except Exception:  # noqa: BLE001
                logger.exception("heartbeat failed")

    # --- досылка --------------------------------------------------------------------------------

    async def _since(self) -> int:
        """С какого момента смотреть историю. Незаконченная прошлая досылка продолжается."""
        current = now()
        last = await self.db.get_setting(MAX_ONLINE)
        since = current - WINDOW
        if last and current - last < SHORT_GAP:
            since = last - MARGIN
        pending = await self.db.get_setting(PENDING_SINCE)
        if pending:
            since = min(since, pending)
        return max(since, current - WINDOW)

    async def on_connected(self) -> None:
        self._tracking = False
        async with self._lock:
            since = await self._since()
            await self.db.set_setting(PENDING_SINCE, since)
            await self.db.set_setting(MAX_ONLINE, now())
            self._tracking = True
            if await self._run(since):
                await self.db.delete_setting(PENDING_SINCE)

    async def _run(self, since: int) -> bool:
        """True — просмотрены все источники; False — досмотрим при следующем подключении."""
        complete = True
        sent = moderated = 0
        truncated: list[str] = []
        for group in await self.db.list_groups():
            try:
                result = await self.forwarder.catch_up(group, since, LIMIT)
            except Exception:  # noqa: BLE001 — один недоступный чат не мешает остальным
                logger.warning("Досылка из «%s» не закончена", group.title, exc_info=True)
                complete = False
                if self.forwarder.max is None or not self.forwarder.max.connected:
                    break
                continue
            sent += result.forwarded
            moderated += result.moderated
            if result.truncated:
                truncated.append(group.title)
            await asyncio.sleep(PAUSE_BETWEEN_CHATS)
        await self._report(sent, moderated, truncated)
        return complete

    async def _report(self, sent: int, moderated: int, truncated: list[str]) -> None:
        if not (sent or moderated or truncated):
            return
        parts = [f"📬 Дослал пропущенное из MAX. Переслано: {sent}"]
        if moderated:
            parts[0] += f", вам на модерацию: {moderated}"
        parts[0] += "."
        if truncated:
            names = ", ".join(f"«{esc(t)}»" for t in truncated)
            parts.append(f"Пропущено больше {LIMIT} сообщений, самые старые не досланы: {names}.")
        await self.forwarder.notify_owner("\n".join(parts), disable_notification=True)
