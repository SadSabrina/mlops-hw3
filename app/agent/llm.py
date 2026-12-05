"""OpenAI-совместимый потоковый клиент (OpenRouter / мок) с повторами, сроками и учётом стоимости.

[ASSIGNMENT §5] 429 / 5xx / таймаут модели: ограниченные повторы с экспоненциальной задержкой
(Retry-After учитывается), каждый повтор укладывается в общий срок запроса.
Повтор возможен, только пока пользователю не ушло ни одного фрагмента ЭТОГО вызова. Если поток
оборвался после выдачи текста, бросается PartialStreamError: цикл агента отправит клиенту событие
`retract` и начнёт ответ заново — начало старой генерации не склеивается с новой.

[ASSIGNMENT §6] На каждый вызов: время до первого фрагмента (любого) и до первого текста,
полная длительность, токены (от провайдера или локальная оценка tiktoken с пометкой),
стоимость (usage.cost провайдера или оценка по таблице цен с пометкой).
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import httpx
import tiktoken

from .config import LLMConfig

_ENC = tiktoken.get_encoding(
    "o200k_base"
)  # словарь BPE лежит в образе (TIKTOKEN_CACHE_DIR)


def count_tokens(text: str) -> int:
    """Число токенов текста (tiktoken o200k_base)."""
    return len(_ENC.encode(text, disallowed_special=()))


def estimate_messages_tokens(
    messages: list[dict], tools: list[dict] | None = None
) -> int:
    """Оценка входных токенов вызова до отправки."""
    n = 3
    for m in messages:
        n += 4 + count_tokens(m.get("content") or "")
        for tc in m.get("tool_calls") or []:
            n += count_tokens(tc["function"]["name"]) + count_tokens(
                tc["function"]["arguments"]
            )
    if tools:
        n += count_tokens(json.dumps(tools, ensure_ascii=False))
    return n


class LLMError(Exception):
    def __init__(
        self,
        code: str,
        retryable: bool,
        http_status: int | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(code)
        self.code, self.retryable, self.http_status, self.retry_after = (
            code,
            retryable,
            http_status,
            retry_after,
        )


class PartialStreamError(LLMError):
    """Поток оборвался после того, как текст уже ушёл пользователю."""


@dataclass
class CallResult:
    text: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    finish_reason: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    tokens_source: str = "provider"
    cost_usd: float | None = None
    cost_source: str = "unavailable"
    provider_model: str | None = None
    first_chunk_ms: float | None = None
    first_text_ms: float | None = None
    duration_ms: float = 0.0


@dataclass
class AttemptLog:
    attempt: int
    status: str
    error: str | None
    http_status: int | None
    result: CallResult | None
    started_at: float


class LLMClient:
    def __init__(self, cfg: LLMConfig):
        self.cfg = cfg
        self.api_key = os.environ.get(cfg.api_key_env, "")
        self.sem = asyncio.Semaphore(cfg.max_concurrency)
        self.http = httpx.AsyncClient(
            base_url=cfg.base_url,
            timeout=httpx.Timeout(cfg.call_timeout_s, connect=cfg.connect_timeout_s),
        )

    async def close(self):
        """Закрывает HTTP-клиент."""
        await self.http.aclose()

    async def health(self) -> dict:
        """Доступность LLM без платного вызова: список моделей / ключ (OpenRouter: /key)."""
        t0 = time.perf_counter()
        try:
            if "openrouter.ai" in self.cfg.base_url:
                # /key: проверка ключа и остатка лимита без генерации (бесплатно, быстро)
                r = await self.http.get("/key", headers=self._headers(), timeout=5.0)
                info = r.json().get("data", {}) if r.status_code == 200 else {}
                return {
                    "reachable": r.status_code == 200,
                    "status": r.status_code,
                    "key_present": bool(self.api_key),
                    "key_valid": r.status_code == 200,
                    "rate_limit": info.get("rate_limit"),
                    "limit_remaining": info.get("limit_remaining"),
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                }
            # другие провайдеры: проверяем, что модель есть в списке
            r = await self.http.get("/models", headers=self._headers(), timeout=5.0)
            ok = r.status_code == 200
            models = [m.get("id") for m in r.json().get("data", [])] if ok else []
            return {
                "reachable": ok,
                "status": r.status_code,
                "key_present": bool(self.api_key),
                "model_listed": self.cfg.model in models if models else None,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        except httpx.HTTPError as e:
            return {
                "reachable": False,
                "error": type(e).__name__,
                "key_present": bool(self.api_key),
            }

    def _headers(self) -> dict:
        """Заголовки запроса к провайдеру."""
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def params(self) -> dict:
        """Параметры генерации из конфигурации."""
        p = {
            "model": self.cfg.model,
            "temperature": self.cfg.temperature,
            "top_p": self.cfg.top_p,
            "max_tokens": self.cfg.max_output_tokens,
        }
        if self.cfg.seed is not None:
            p["seed"] = self.cfg.seed
        return p

    def estimate_cost(self, tin: int, tout: int) -> float:
        """Стоимость по таблице цен (если провайдер не вернул usage.cost)."""
        return (
            tin * self.cfg.price_input_per_mtok + tout * self.cfg.price_output_per_mtok
        ) / 1e6

    async def stream_call(
        self,
        messages: list[dict],
        tools: list[dict] | None,
        *,
        deadline: float,
        on_text: Callable[[str], Awaitable[None]],
        injected_fault: str | None = None,
        on_attempt: Callable[[AttemptLog], Awaitable[None]] | None = None,
    ) -> tuple[CallResult, int]:
        """Возвращает (результат, число повторов). Повторяет только до первого выданного текста."""
        attempt, retries = 0, 0
        while True:
            attempt += 1
            started = time.time()
            emitted = {"n": 0}

            async def _on_text(s: str):
                """Считает выданные символы и передаёт фрагмент дальше."""
                emitted["n"] += len(s)
                await on_text(s)

            # одна попытка; успех пишем в журнал и сразу возвращаем
            try:
                res = await self._one_call(
                    messages,
                    tools,
                    deadline,
                    _on_text,
                    injected_fault if attempt == 1 else None,
                )
                if on_attempt:
                    await on_attempt(AttemptLog(attempt, "ok", None, 200, res, started))
                return res, retries
            except asyncio.CancelledError:
                # Отмена/обрыв: поток к провайдеру закрыт (async with), но провайдер мог успеть
                # сгенерировать и выставить счёт за токены — фиксируем попытку без usage.
                if on_attempt:
                    await asyncio.shield(
                        on_attempt(
                            AttemptLog(
                                attempt,
                                "cancelled",
                                f"cancelled_after_{emitted['n']}_chars",
                                None,
                                None,
                                started,
                            )
                        )
                    )
                raise
            except LLMError as e:
                # если текст уже ушёл пользователю, повтор нельзя — отдаём на отзыв
                partial = emitted["n"] > 0
                if on_attempt:
                    await on_attempt(
                        AttemptLog(
                            attempt,
                            "partial_stream_error"
                            if partial
                            else ("retryable_error" if e.retryable else "error"),
                            e.code,
                            e.http_status,
                            None,
                            started,
                        )
                    )
                if partial:
                    raise PartialStreamError(e.code, True, e.http_status) from e
                # считаем паузу и повторяем, только если хватает попыток и срока
                remaining = deadline - time.monotonic()
                delay = (
                    e.retry_after
                    if e.retry_after is not None
                    else self.cfg.backoff_base_s
                    * (2 ** (attempt - 1))
                    * (0.5 + random.random())
                )
                if (
                    not e.retryable
                    or retries >= self.cfg.max_retries
                    or delay >= remaining - 1.0
                ):
                    raise
                retries += 1
                await asyncio.sleep(delay)

    async def _one_call(
        self, messages, tools, deadline, on_text, injected_fault
    ) -> CallResult:
        """Одна попытка вызова: слот параллелизма и таймаут."""
        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            raise LLMError("request_deadline_exceeded", False)
        try:
            await asyncio.wait_for(
                self.sem.acquire(), timeout=min(self.cfg.queue_timeout_s, remaining)
            )
        except TimeoutError:
            raise LLMError("llm_concurrency_queue_timeout", True) from None
        try:
            return await asyncio.wait_for(
                self._stream(messages, tools, on_text, injected_fault),
                timeout=min(self.cfg.call_timeout_s, deadline - time.monotonic()),
            )
        except TimeoutError:
            raise LLMError("llm_timeout", True) from None
        finally:
            self.sem.release()

    async def _stream(self, messages, tools, on_text, injected_fault) -> CallResult:
        # Управляемые сбои приложения (только тестовые пространства имён): имитируют провайдера
        # без платного вызова — 429/5xx/таймаут случаются ДО отправки запроса.
        """Потоковый вызов: собирает текст, вызовы инструментов, usage и время."""
        if injected_fault == "llm_429":
            raise LLMError("http_429", True, 429, retry_after=0.2)
        if injected_fault == "llm_500":
            raise LLMError("http_500", True, 500)
        if injected_fault == "llm_timeout":
            raise LLMError("llm_timeout", True)
        # собираем тело запроса с инструментами
        body = {
            **self.params(),
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            **self.cfg.extra_body,
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
            body["parallel_tool_calls"] = True
        t0 = time.perf_counter()
        res = CallResult()
        tool_acc: dict[int, dict] = {}
        # открываем поток; ошибки сети и разбора превращаем в повторяемые LLMError
        try:
            async with self.http.stream(
                "POST",
                "/chat/completions",
                headers=self._headers(),
                json=body,
                timeout=httpx.Timeout(
                    self.cfg.call_timeout_s,
                    connect=self.cfg.connect_timeout_s,
                    read=self.cfg.first_chunk_timeout_s,
                ),
            ) as r:
                if r.status_code != 200:
                    await r.aread()
                    ra = r.headers.get("retry-after")
                    raise LLMError(
                        f"http_{r.status_code}",
                        r.status_code == 429 or r.status_code >= 500,
                        r.status_code,
                        float(ra) if ra and ra.replace(".", "").isdigit() else None,
                    )
                # читаем SSE-строки провайдера до [DONE]
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    chunk = json.loads(data)
                    # OpenRouter сообщает ошибку провайдера внутри потока
                    if "error" in chunk:
                        code = chunk["error"].get("code")
                        raise LLMError(
                            f"stream_error_{code}",
                            code in (429, 500, 502, 503, 504, None),
                            code if isinstance(code, int) else None,
                        )
                    # модель и usage провайдера (обычно в последнем чанке)
                    res.provider_model = chunk.get("model") or res.provider_model
                    if chunk.get("usage"):
                        u = chunk["usage"]
                        res.input_tokens, res.output_tokens = (
                            u.get("prompt_tokens"),
                            u.get("completion_tokens"),
                        )
                        if u.get("cost") is not None:
                            res.cost_usd, res.cost_source = (
                                float(u["cost"]),
                                "provider_reported",
                            )
                    # текст сразу отдаём клиенту, вызовы инструментов склеиваем по индексу
                    for ch in chunk.get("choices") or []:
                        delta = ch.get("delta") or {}
                        if res.first_chunk_ms is None and (
                            delta.get("content") or delta.get("tool_calls")
                        ):
                            res.first_chunk_ms = (time.perf_counter() - t0) * 1000
                        if delta.get("content"):
                            if res.first_text_ms is None:
                                res.first_text_ms = (time.perf_counter() - t0) * 1000
                            res.text += delta["content"]
                            await on_text(delta["content"])
                        for tc in delta.get("tool_calls") or []:
                            slot = tool_acc.setdefault(
                                tc.get("index", 0),
                                {"id": None, "name": "", "arguments": ""},
                            )
                            slot["id"] = tc.get("id") or slot["id"]
                            fn = tc.get("function") or {}
                            slot["name"] += fn.get("name") or ""
                            slot["arguments"] += fn.get("arguments") or ""
                        if ch.get("finish_reason"):
                            res.finish_reason = ch["finish_reason"]
        except httpx.TimeoutException as e:
            raise LLMError(f"llm_timeout:{type(e).__name__}", True) from e
        except httpx.TransportError as e:
            raise LLMError(f"transport:{type(e).__name__}", True) from e
        except json.JSONDecodeError as e:
            raise LLMError("bad_stream_chunk", True) from e
        # собираем вызовы инструментов и отсекаем пустой поток
        res.tool_calls = [
            {
                "id": v["id"] or f"call_{i}",
                "type": "function",
                "function": {"name": v["name"], "arguments": v["arguments"]},
            }
            for i, v in sorted(tool_acc.items())
        ]
        res.duration_ms = (time.perf_counter() - t0) * 1000
        if res.finish_reason is None and not res.text and not res.tool_calls:
            raise LLMError("empty_stream", True)
        # провайдер не дал usage — оцениваем токены локально
        if res.input_tokens is None:
            res.input_tokens = estimate_messages_tokens(messages, tools)
            res.output_tokens = count_tokens(res.text) + sum(
                count_tokens(t["function"]["arguments"]) for t in res.tool_calls
            )
            res.tokens_source = "estimated_local_tiktoken_o200k"
        # стоимости нет — считаем по таблице цен или ставим ноль для мока
        if res.cost_usd is None:
            if self.cfg.price_input_per_mtok or self.cfg.price_output_per_mtok:
                res.cost_usd = self.estimate_cost(
                    res.input_tokens or 0, res.output_tokens or 0
                )
                res.cost_source = f"price_table_estimate ({self.cfg.price_source})"
            else:
                res.cost_usd, res.cost_source = 0.0, "mock_or_local_no_price"
        return res
