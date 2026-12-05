"""Версионируемая конфигурация агента.

[ASSIGNMENT §1] «Настройки модели, поиска, подсказок, таймаутов и бюджетов вынесите в
версионируемую конфигурацию». [ASSIGNMENT §8] «Из сохранённого результата должно быть понятно,
какой набор версий его произвёл».

config_version = <name>@<sha256(yaml + текст подсказки + схема инструментов)[:12]>: любое
изменение файла конфигурации, подсказки или схемы инструментов меняет версию.
index_version считается отдельно (корпус + модель эмбеддингов + параметры разбиения).
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(os.environ.get("NIMBUS_ROOT", Path(__file__).resolve().parents[2]))


@dataclass(frozen=True)
class LLMConfig:
    base_url: str
    model: str
    api_key_env: str
    temperature: float
    top_p: float
    seed: int | None
    max_output_tokens: int
    connect_timeout_s: float
    first_chunk_timeout_s: float   # ожидание первого фрагмента одного вызова
    call_timeout_s: float          # полный срок одного вызова
    max_retries: int               # повторы одного вызова (429/5xx/таймаут)
    backoff_base_s: float
    max_concurrency: int           # глобальный предел одновременных вызовов LLM на процесс
    queue_timeout_s: float         # сколько запрос ждёт свободный слот
    extra_body: dict[str, Any] = field(default_factory=dict)
    price_input_per_mtok: float = 0.0
    price_output_per_mtok: float = 0.0
    price_source: str = ""


@dataclass(frozen=True)
class RetrievalConfig:
    mode: str                 # dense | hybrid
    top_k: int
    pre_retrieval: bool       # искать до первого вызова LLM (candidate) или только инструментом
    min_score: float
    embed_model: str
    chunk_max_chars: int
    chunk_overlap_sentences: int


@dataclass(frozen=True)
class MemoryConfig:
    top_k: int
    min_score: float


@dataclass(frozen=True)
class Budgets:
    max_llm_calls: int
    max_tool_calls: int
    max_identical_tool_calls: int
    max_input_tokens: int       # оценка до отправки каждого вызова
    request_deadline_s: float
    max_cost_usd: float         # мягкий: проверяется между шагами по уже известной стоимости
    history_max_messages: int
    tool_result_max_chars: int


@dataclass(frozen=True)
class AgentConfig:
    name: str
    description: str
    llm: LLMConfig
    retrieval: RetrievalConfig
    memory: MemoryConfig
    budgets: Budgets
    prompt_file: str
    prompt_version: str
    system_prompt: str
    config_version: str
    raw: dict

    def public(self) -> dict:
        """Снимок без секретов: пишется в каждый результат eval/load."""
        return {"name": self.name, "config_version": self.config_version,
                "prompt_version": self.prompt_version, "raw": self.raw}


def load_config(name_or_path: str, tools_schema_version: str = "") -> AgentConfig:
    """Читает YAML конфигурации и подсказку; считает config_version."""
    # находим файл конфигурации и читаем его вместе с подсказкой
    p = Path(name_or_path)
    if not p.suffix:
        p = ROOT / "configs" / f"{name_or_path}.yaml"
    text = p.read_text(encoding="utf-8")
    raw = yaml.safe_load(text)
    prompt_path = ROOT / raw["prompt"]["file"]
    prompt = prompt_path.read_text(encoding="utf-8")
    # версия конфигурации — хэш YAML, подсказки и схемы инструментов
    digest = hashlib.sha256((text + "\n--prompt--\n" + prompt + "\n--tools--\n" + tools_schema_version)
                            .encode()).hexdigest()[:12]
    # раскладываем секции YAML по типизированным настройкам
    l, r, m, b =raw["llm"], raw["retrieval"], raw["memory"], raw["budgets"]
    pricing = raw.get("pricing", {})
    return AgentConfig(
        name=raw["name"], description=raw.get("description", ""),
        llm=LLMConfig(
            base_url=os.environ.get("LLM_BASE_URL_OVERRIDE") or l["base_url"],
            model=l["model"], api_key_env=l["api_key_env"], temperature=l["temperature"],
            top_p=l.get("top_p", 1.0), seed=l.get("seed"), max_output_tokens=l["max_output_tokens"],
            connect_timeout_s=l["connect_timeout_s"], first_chunk_timeout_s=l["first_chunk_timeout_s"],
            call_timeout_s=l["call_timeout_s"], max_retries=l["max_retries"],
            backoff_base_s=l["backoff_base_s"], max_concurrency=l["max_concurrency"],
            queue_timeout_s=l["queue_timeout_s"], extra_body=l.get("extra_body") or {},
            price_input_per_mtok=pricing.get("input_per_mtok", 0.0),
            price_output_per_mtok=pricing.get("output_per_mtok", 0.0),
            price_source=pricing.get("source", "")),
        retrieval=RetrievalConfig(
            mode=r["mode"], top_k=r["top_k"], pre_retrieval=r["pre_retrieval"], min_score=r["min_score"],
            embed_model=r["embed_model"], chunk_max_chars=r["chunk_max_chars"],
            chunk_overlap_sentences=r["chunk_overlap_sentences"]),
        memory=MemoryConfig(top_k=m["top_k"], min_score=m["min_score"]),
        budgets=Budgets(**b),
        prompt_file=raw["prompt"]["file"], prompt_version=raw["prompt"]["version"], system_prompt=prompt,
        config_version=f"{raw['name']}@{digest}", raw=raw)


def git_sha() -> str:
    """Git SHA сборки (передаётся в образ через GIT_SHA)."""
    return os.environ.get("GIT_SHA", "unknown")


def canonical_json(obj: Any) -> str:
    """Детерминированный JSON (сортировка ключей) — для хэшей и сигнатур."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
