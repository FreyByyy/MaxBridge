"""Классификация спорных сообщений ИИ. Поддерживаются два вида моделей:

- обычные чат-модели через OpenAI-совместимый API: OpenAI, Anthropic (Claude), DeepSeek, OpenRouter,
  Groq, Mistral, локальные Ollama / LM Studio и др.;
- decision-модели (Jev, Perplexity Decider, Gemini Decision…): текста не пишут, а возвращают
  вероятность каждого варианта. У них свой API; через OpenRouter он одинаков для всех.

Вид модели определяется сам по адресу и каталогу OpenRouter — нужны только адрес, ключ и имя модели.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp

from .classifier import ANNOUNCEMENT, CATEGORY_NAMES, DIALOG
from .rules import Example

logger = logging.getLogger(__name__)

CHAT = "chat"
SYSTEM_ONE = "systemone"  # формат Jev; его же OpenRouter принимает для всех decision-моделей
GEMINI = "gemini"  # собственный API Google: то же самое, но с другими именами полей

# Ниже этой уверенности ответу decision-модели не верим — решает владелец.
MIN_PROBABILITY = 0.7
# У части decision-моделей маленький контекст, поэтому примеров меньше и они короче, чем для чата.
DECISION_EXAMPLES = 10
DECISION_EXAMPLE_LEN = 200

SYSTEM_PROMPT = (
    "Ты сортируешь сообщения из рабочих групповых чатов. "
    "«announcement» — объявление: информация или указание для всех или для перечисленных людей "
    "(сбор, время, дежурство, задание, ссылка, которую надо пройти, изменения расписания). "
    "«dialog» — обычная переписка: вопросы, ответы, благодарности, обсуждение, шутки. "
    'Ответь строго JSON без пояснений: {"label": "announcement"} или {"label": "dialog"}.'
)

DECISION_QUESTION = "Что это за сообщение из рабочего группового чата?"
DECISION_CRITERIA = {
    ANNOUNCEMENT: "Объявление: информация или указание для всех или для перечисленных людей — сбор, время, "
    "дежурство, задание, ссылка, которую надо пройти, изменения расписания.",
    DIALOG: "Обычная переписка: вопросы, ответы, благодарности, обсуждение, шутки.",
}


@dataclass
class AiSettings:
    base_url: str
    api_key: str
    model: str


@dataclass
class AiAnswer:
    label: str
    probability: float | None = None  # только у decision-моделей

    @property
    def sure(self) -> bool:
        return self.probability is None or self.probability >= MIN_PROBABILITY

    def __str__(self) -> str:
        name = CATEGORY_NAMES[self.label]
        return name if self.probability is None else f"{name} ({self.probability:.0%})"


class AiError(Exception):
    pass


def build_messages(text: str, chat_title: str, examples: list[Example]) -> list[dict[str, str]]:
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    for ex in examples[-20:]:
        messages.append({"role": "user", "content": ex.text})
        messages.append({"role": "assistant", "content": json.dumps({"label": ex.label})})
    messages.append({"role": "user", "content": f"[Группа: {chat_title}]\n{text}"})
    return messages


def parse_label(content: str) -> str:
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if match:
        try:
            label = json.loads(match.group(0)).get("label")
            if label in {ANNOUNCEMENT, DIALOG}:
                return label
        except (json.JSONDecodeError, AttributeError):
            pass
    lowered = content.lower()
    if ANNOUNCEMENT in lowered and DIALOG not in lowered:
        return ANNOUNCEMENT
    if DIALOG in lowered and ANNOUNCEMENT not in lowered:
        return DIALOG
    raise AiError(f"непонятный ответ модели: {content[:200]!r}")


def build_decision(settings: AiSettings, api: str, text: str, chat_title: str, examples: list[Example]) -> dict:
    """Один вопрос с двумя вариантами. Текст сообщения идёт отдельно от инструкций."""
    instructions = DECISION_QUESTION
    if examples:
        shown = (f"{e.label}: «{e.text[:DECISION_EXAMPLE_LEN]}»" for e in examples[-DECISION_EXAMPLES:])
        instructions += "\nТак похожие сообщения разметил владелец:\n" + "\n".join(shown)
    return {
        "model": settings.model,
        "input" if api == GEMINI else "state": f"Группа: {chat_title}\nСообщение:\n{text}",
        "questions": {"label": {"type": "choice", "instructions": instructions, "criteria": DECISION_CRITERIA}},
    }


def parse_decision(data: Any) -> AiAnswer:
    try:
        answer = data["answers"]["label"]
        if answer["type"] == "refusal":
            raise AiError("модель отказалась отвечать")
        label = answer["choice"]
        probability = (answer.get("probabilities") or {}).get(label, answer.get("confidence"))
        if label in {ANNOUNCEMENT, DIALOG}:
            return AiAnswer(label, None if probability is None else float(probability))
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise AiError(f"неожиданный формат ответа: {str(data)[:200]}") from e
    raise AiError(f"непонятный ответ модели: {str(label)[:100]!r}")


async def _request(method: str, url: str, timeout: float, **kwargs: Any) -> tuple[int, str]:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.request(method, url, **kwargs) as resp:
                return resp.status, await resp.text()
    except aiohttp.ClientError as e:
        raise AiError(f"сеть: {e}") from e
    except asyncio.TimeoutError as e:
        raise AiError("таймаут") from e


# Модель OpenRouter -> её вид. Он не меняется, спрашивать каталог перед каждым сообщением незачем.
_openrouter_api: dict[str, str] = {}


async def detect_api(settings: AiSettings, timeout: float = 15) -> str:
    """Каким API пользоваться: чат, System One или Gemini Decisions."""
    url = settings.base_url.rstrip("/")
    host = urlsplit(url).hostname or ""
    if host == "generativelanguage.googleapis.com" and settings.model.startswith("gemini-decision"):
        return GEMINI
    if url.endswith(("/systemone", "/decisions")) or host == "api.typesafe.ai":
        return SYSTEM_ONE
    if host != "openrouter.ai" or url.endswith("/chat/completions"):
        return CHAT
    if settings.model not in _openrouter_api:
        # По имени не понять: typesafe/jev-latest — decision-модель, а typesafe/jev-router — чат.
        info = f"https://openrouter.ai/api/v1/models/{quote(settings.model, safe='/:~')}/endpoints"
        status, body = await _request("GET", info, timeout)
        if status == 404:
            raise AiError(f"на OpenRouter нет модели {settings.model}")
        try:
            outputs = json.loads(body)["data"]["architecture"]["output_modalities"]
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            raise AiError(f"каталог OpenRouter не ответил (HTTP {status})") from e
        _openrouter_api[settings.model] = SYSTEM_ONE if "decisions" in outputs else CHAT
    return _openrouter_api[settings.model]


def _endpoint(settings: AiSettings, api: str) -> str:
    url = settings.base_url.rstrip("/")
    if api == GEMINI:
        return url.removesuffix("/decisions").removesuffix("/openai") + "/decisions"
    if api == SYSTEM_ONE:
        return url if url.endswith(("/systemone", "/decisions")) else url + "/systemone"
    return url if url.endswith("/chat/completions") else url + "/chat/completions"


async def classify_with_ai(
    settings: AiSettings, text: str, chat_title: str, examples: list[Example], timeout: float = 30
) -> AiAnswer:
    api = await detect_api(settings)
    if api == CHAT:
        payload: dict[str, Any] = {
            "model": settings.model,
            "messages": build_messages(text, chat_title, examples),
            "temperature": 0,
            "max_tokens": 20,
        }
    else:
        payload = build_decision(settings, api, text, chat_title, examples)
    auth = {"x-goog-api-key": settings.api_key} if api == GEMINI else {"Authorization": f"Bearer {settings.api_key}"}
    status, body = await _request("POST", _endpoint(settings, api), timeout, json=payload, headers=auth)
    if status != 200:
        raise AiError(f"HTTP {status}: {body[:200]}")
    try:
        data = json.loads(body)
        if api != CHAT:
            return parse_decision(data)
        content = data["choices"][0]["message"]["content"] or ""
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
        raise AiError(f"неожиданный формат ответа: {body[:200]}") from e
    return AiAnswer(parse_label(content))
