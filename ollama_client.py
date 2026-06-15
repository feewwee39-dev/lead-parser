"""
Local LLM pain-point analysis via any OpenAI-compatible server (LM Studio, Ollama, etc.)

POST /v1/chat/completions
Env vars (with defaults):
  LLM_HOST  = http://localhost:1234  (LM Studio default)
  LLM_MODEL = local-model
"""

import json
import logging
import os

import httpx

logger = logging.getLogger(__name__)

_DEFAULT_HOST = "http://localhost:1234"
_DEFAULT_MODEL = "local-model"


def filter_reviews(
    problem_desc: str,
    review_texts: list[str],
    host: str = "",
    model: str = "",
) -> list[dict]:
    """
    Ask LM Studio which reviews match the described problem.

    Returns list of {index: int (0-based), reason: str} for matching reviews.
    On any error returns [] and logs warning.
    """
    host = (host or os.environ.get("LLM_HOST", _DEFAULT_HOST)).rstrip("/")
    model = model or os.environ.get("LLM_MODEL", _DEFAULT_MODEL)

    if not review_texts:
        return []

    numbered = "\n".join(f"{i+1}. {t.strip()}" for i, t in enumerate(review_texts))
    prompt = (
        f"Ты аналитик отзывов. Пользователь ищет компании с такой проблемой:\n"
        f"«{problem_desc}»\n\n"
        f"Вот отзывы клиентов:\n{numbered}\n\n"
        f"Вернии ТОЛЬКО JSON-массив отзывов, которые подтверждают описанную проблему.\n"
        f"Формат: [{{'index': 1, 'reason': 'краткое объяснение почему подходит'}}, ...]\n"
        f"Если ни один не подходит — верни пустой массив: []\n"
        f"Индексы — как в списке выше (с 1). Только JSON, никаких пояснений."
    )

    try:
        r = httpx.post(
            f"{host}/v1/chat/completions",
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 512,
                "temperature": 0.1,
            },
            timeout=60,
        )
        r.raise_for_status()
        raw = r.json()["choices"][0]["message"]["content"].strip()
        if raw.startswith("```"):
            raw = "\n".join(l for l in raw.splitlines() if not l.startswith("```")).strip()
        data = json.loads(raw)
        if not isinstance(data, list):
            return []
        # convert 1-based index to 0-based
        return [{"index": int(item["index"]) - 1, "reason": str(item.get("reason", ""))} for item in data]
    except httpx.ConnectError:
        logger.warning("LM Studio недоступна (%s)", host)
        return []
    except Exception as e:
        logger.warning("filter_reviews ошибка: %s", e)
        return []


def ask_pain_point(
    problem_desc: str,
    review_texts: list[str],
    host: str = "",
    model: str = "",
) -> tuple[bool, str]:
    """
    Ask the local LLM whether the negative reviews confirm the described problem.

    Returns (match: bool, evidence: str).
    On any error returns (False, "") and logs a warning — never raises.
    """
    host = (host or os.environ.get("LLM_HOST", _DEFAULT_HOST)).rstrip("/")
    model = model or os.environ.get("LLM_MODEL", _DEFAULT_MODEL)

    if not review_texts:
        return False, ""

    numbered = "\n".join(f"{i+1}. {t.strip()}" for i, t in enumerate(review_texts))
    prompt = (
        f"Ты аналитик отзывов. Клиент ищет компании с такой проблемой:\n"
        f"«{problem_desc}»\n\n"
        f"Вот негативные отзывы клиентов компании:\n{numbered}\n\n"
        f"Отвечай ТОЛЬКО JSON без пояснений:\n"
        f'{{"match": true/false, "evidence": "цитата из отзыва или пустая строка"}}'
    )

    try:
        r = httpx.post(
            f"{host}/v1/chat/completions",
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 256,
                "temperature": 0.1,
            },
            timeout=60,
        )
        r.raise_for_status()
        raw = r.json()["choices"][0]["message"]["content"].strip()
        # strip markdown fences if present
        if raw.startswith("```"):
            raw = "\n".join(l for l in raw.splitlines() if not l.startswith("```")).strip()
        data = json.loads(raw)
        return bool(data.get("match", False)), str(data.get("evidence", "")).strip()
    except httpx.ConnectError:
        logger.warning("Ollama недоступна (%s) — пропуск анализа болевой точки", host)
        return False, ""
    except Exception as e:
        logger.warning("Ollama ошибка: %s", e)
        return False, ""
