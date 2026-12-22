"""Тихие уведомления о связи с MAX."""

import asyncio
from pathlib import Path

import pytest
from pymax.exceptions import ApiError
from pymax.protocol import Opcode

from bot import max_client
from bot.max_client import MaxService


async def nothing(*_, **__):  # noqa: ANN002, ANN003, ANN201
    return None


def service(tmp_path: Path, notes: list[str]) -> MaxService:
    async def notify(text: str, **_) -> None:  # noqa: ANN003
        notes.append(text)

    return MaxService(tmp_path, notify, nothing, nothing, nothing)


async def test_first_connect_announced_short_drops_silent(tmp_path):
    notes: list[str] = []
    svc = service(tmp_path, notes)
    await svc._connected("Я")
    assert notes == ["✅ MAX подключён: Я"]
    svc._disconnected()
    await svc._connected("Я")  # обрыв на пару секунд
    assert len(notes) == 1


async def test_long_outage_alert_and_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(max_client, "OUTAGE_ALERT_AFTER", 0.05)
    notes: list[str] = []
    svc = service(tmp_path, notes)
    await svc._connected("Я")
    svc._disconnected()
    await asyncio.sleep(0.15)
    assert "недоступен" in notes[-1]
    await svc._connected("Я")
    assert "снова на связи" in notes[-1]


async def test_reconnect_after_five_minutes_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(max_client, "RECONNECT_NOTICE_AFTER", 0)
    monkeypatch.setattr(max_client, "OUTAGE_ALERT_AFTER", 60)
    notes: list[str] = []
    svc = service(tmp_path, notes)
    await svc._connected("Я")
    svc._disconnected()
    await svc._connected("Я")
    assert "снова на связи" in notes[-1]


# --- клиент MAX остановился из-за ошибки ----------------------------------------------------------


class FakeClient:
    """Клиент, который на каждый запуск выдаёт следующий исход: исключение или «подключился»."""

    def __init__(self, svc: MaxService, outcomes: list) -> None:
        self.svc, self.outcomes = svc, outcomes

    async def start(self) -> None:
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        await self.svc._connected("Я")
        await asyncio.Event().wait()

    async def stop(self) -> None:
        return None


def restarting(tmp_path: Path, monkeypatch, outcomes: list) -> tuple[MaxService, list[str]]:
    monkeypatch.setattr(max_client, "RESTART_DELAYS", (0.01,))
    notes: list[str] = []
    svc = service(tmp_path, notes)
    (tmp_path / max_client.SESSION_NAME).touch()
    monkeypatch.setattr(svc, "_new_client", lambda phone: FakeClient(svc, outcomes))
    return svc, notes


async def test_client_restarts_itself_and_reports_once(tmp_path, monkeypatch):
    svc, notes = restarting(tmp_path, monkeypatch, [ValueError("<сбой>"), ValueError("ещё"), "ok"])
    svc._announced = True
    svc._task = asyncio.create_task(svc._run("+7"))
    await asyncio.sleep(0.2)
    assert svc.connected
    assert len(notes) == 2, notes
    assert "Сбой подключения" in notes[0] and "&lt;сбой&gt;" in notes[0]
    assert "снова на связи" in notes[1]
    await svc.stop()


async def test_revoked_session_waits_for_owner(tmp_path, monkeypatch):
    revoked = ApiError(opcode=int(Opcode.LOGIN), error="FAIL_LOGIN_TOKEN")
    svc, notes = restarting(tmp_path, monkeypatch, [revoked, "ok"])
    monkeypatch.setattr(max_client, "OUTAGE_ALERT_AFTER", 0.05)
    svc._disconnected()
    await svc._run("+7")
    await asyncio.sleep(0.15)
    # Одно сообщение с /login и никаких обещаний «продолжаю переподключаться».
    assert len(notes) == 1 and "/login" in notes[0]


@pytest.mark.parametrize("opcode", [Opcode.AUTH_REQUEST, Opcode.AUTH])
def test_failed_code_login_is_not_retried(opcode):
    assert max_client.needs_login(ApiError(opcode=int(opcode), error="x"))
    assert not max_client.needs_login(ApiError(opcode=int(Opcode.LOGIN), error="temporary"))


async def test_asked_for_code_is_not_retried(tmp_path, monkeypatch):
    svc, notes = restarting(tmp_path, monkeypatch, [])

    class Asking(FakeClient):
        async def start(self) -> None:
            self.svc.prompter.asked = True
            raise ValueError("не вышло")

    monkeypatch.setattr(svc, "_new_client", lambda phone: Asking(svc, []))
    await svc._run("+7")
    assert "/login" in notes[-1]


async def test_retry_now_button(tmp_path, monkeypatch):
    outcomes = [ValueError("раз"), ValueError("два"), "ok"]
    svc, notes = restarting(tmp_path, monkeypatch, outcomes)
    monkeypatch.setattr(max_client, "RESTART_DELAYS", (3600,))
    assert "/login" in svc.retry_now()  # клиент не запущен
    svc._task = asyncio.create_task(svc._run("+7"))
    await asyncio.sleep(0.05)
    assert "Слишком часто" in svc.retry_now() and len(outcomes) == 2

    monkeypatch.setattr(max_client, "MANUAL_RETRY_COOLDOWN", 0)
    assert svc.retry_now() == "Подключаюсь…"
    await asyncio.sleep(0.05)
    assert len(notes) == 2 and "два" in notes[1]  # на нажатие отвечаем, даже если снова сбой
    svc.retry_now()
    await asyncio.sleep(0.05)
    assert svc.connected and svc.retry_now() == "MAX уже подключён"
    await svc.stop()


async def test_after_connect_hook_runs_and_cannot_break_client(tmp_path):
    calls: list[int] = []

    async def hook() -> None:
        calls.append(1)
        raise RuntimeError("досылка сломалась")

    svc = MaxService(tmp_path, nothing, nothing, nothing, nothing, on_connected=hook)
    await svc._connected("Я")
    await asyncio.sleep(0.01)
    assert calls == [1] and svc.connected
