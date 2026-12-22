"""ИИ для спорных сообщений: чат-модели и decision-модели на поддельном HTTP."""

from __future__ import annotations

import json

import pytest
from test_forwarder import MAX_CHAT, OWNER, TG_CHAT, classified, env, incoming  # noqa: F401 — фикстуры

from bot import ai
from bot.ai import AiAnswer, AiError, AiSettings, classify_with_ai
from bot.classifier import ANNOUNCEMENT, DIALOG
from bot.rules import Example

OPENROUTER = "https://openrouter.ai/api/v1"


@pytest.fixture
def http(monkeypatch):
    """Очередь ответов (статус, тело) и журнал запросов."""
    log: list[tuple[str, str, dict]] = []
    replies: list[tuple[int, object]] = []

    async def request(method, url, timeout, **kw):  # noqa: ANN001, ANN003, ANN202
        log.append((method, url, kw))
        status, body = replies.pop(0)
        return status, body if isinstance(body, str) else json.dumps(body)

    monkeypatch.setattr(ai, "_request", request)
    monkeypatch.setattr(ai, "_openrouter_api", {})
    request.log, request.replies = log, replies  # type: ignore[attr-defined]
    return request


def kind(*outputs: str) -> tuple[int, dict]:
    return 200, {"data": {"architecture": {"output_modalities": list(outputs)}}}


def decision(label: str, probability: float) -> tuple[int, dict]:
    # Форма ответа — из официальной схемы OpenRouter /systemone.
    answer = {"type": "choice", "choice": label, "confidence": 0.5, "probabilities": {label: probability}}
    return 200, {"id": "gen", "model": "m", "answers": {"label": answer}, "usage": {"input_tokens": 1}}


async def test_openrouter_decision_model(http):
    http.replies += [kind("decisions"), decision(ANNOUNCEMENT, 0.93), decision(DIALOG, 0.55)]
    settings = AiSettings(OPENROUTER + "/", "sk-or", "~perplexity/pplx-decider-latest:free")
    examples = [Example("сбор в 9", ANNOUNCEMENT), Example("я" * 500, DIALOG)]
    answer = await classify_with_ai(settings, "Всем прибыть", "Работа", examples)
    assert answer == AiAnswer(ANNOUNCEMENT, 0.93) and answer.sure and str(answer) == "📢 Объявление (93%)"

    assert http.log[0][1] == f"{OPENROUTER}/models/~perplexity/pplx-decider-latest:free/endpoints"
    method, url, kw = http.log[1]
    assert (method, url) == ("POST", f"{OPENROUTER}/systemone")
    assert kw["headers"]["Authorization"] == "Bearer sk-or"
    question = kw["json"]["questions"]["label"]
    assert question["type"] == "choice" and set(question["criteria"]) == {ANNOUNCEMENT, DIALOG}
    assert "сбор в 9" in question["instructions"] and "я" * 201 not in question["instructions"]
    assert "Всем прибыть" in kw["json"]["state"] and "Всем прибыть" not in question["instructions"]

    # Вид модели уже известен — каталог второй раз не спрашиваем.
    assert not (await classify_with_ai(settings, "ну да", "Работа", [])).sure
    assert len(http.log) == 3


async def test_openrouter_chat_model_with_decision_like_name(http):
    http.replies += [kind("text"), (200, {"choices": [{"message": {"content": '{"label": "dialog"}'}}]})]
    answer = await classify_with_ai(AiSettings(OPENROUTER, "k", "typesafe/jev-router"), "ок", "Р", [])
    assert answer == AiAnswer(DIALOG) and answer.sure and str(answer) == "💬 Диалог"
    assert http.log[1][1] == f"{OPENROUTER}/chat/completions"


@pytest.mark.parametrize(
    ("base", "model", "url", "field", "header"),
    [
        ("https://api.typesafe.ai/v1", "jev-latest", "https://api.typesafe.ai/v1/systemone", "state", "Authorization"),
        ("http://localhost:8000/v1/systemone", "kev", "http://localhost:8000/v1/systemone", "state", "Authorization"),
        (
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "gemini-decision-2",
            "https://generativelanguage.googleapis.com/v1beta/decisions",
            "input",
            "x-goog-api-key",
        ),
    ],
)
async def test_direct_decision_apis(http, base, model, url, field, header):
    http.replies.append(decision(DIALOG, 0.9))
    assert (await classify_with_ai(AiSettings(base, "key", model), "ок", "Р", [])).label == DIALOG
    ((_, called, kw),) = http.log
    assert called == url and field in kw["json"] and header in kw["headers"]


async def test_other_providers_stay_chat_without_catalogue(http):
    for base in ("https://api.openai.com/v1", "http://localhost:11434/v1", OPENROUTER + "/chat/completions"):
        assert await ai.detect_api(AiSettings(base, "k", "m")) == ai.CHAT
    assert http.log == []


@pytest.mark.parametrize(
    "replies",
    [
        [(404, {"error": {}})],
        [(502, "<html>")],
        [kind("decisions"), (429, "rate limited")],
        [kind("decisions"), (200, {"answers": {"label": {"type": "refusal"}}})],
        [kind("decisions"), (200, {"answers": {}})],
        [kind("decisions"), (200, "[]")],
        [kind("decisions"), decision("other", 1.0)],
    ],
)
async def test_failures_are_reported_as_ai_errors(http, replies):
    http.replies += replies
    with pytest.raises(AiError):
        await classify_with_ai(AiSettings(OPENROUTER, "k", "x/y"), "т", "Р", [])


async def test_unsure_model_leaves_it_to_owner(http, classified):  # noqa: F811
    fw, bot = classified.fw, classified.bot
    await classified.settings.set_ai(AiSettings(OPENROUTER, "k", "x/y"))
    http.replies += [kind("decisions"), decision(ANNOUNCEMENT, 0.58), decision(ANNOUNCEMENT, 0.97)]
    await fw.on_new(incoming(1, "Завтра собрание"))  # по правилам — спорное
    (card,) = bot.of("send_message")
    assert card["chat_id"] == OWNER and "ИИ не уверен: 📢 Объявление (58%)" in card["text"]
    await fw.on_new(incoming(2, "Завтра собрание"))
    assert bot.of("send_message")[-1]["chat_id"] == TG_CHAT
    assert (await classified.db.get_decision(MAX_CHAT, 2))[1] == "ai"
