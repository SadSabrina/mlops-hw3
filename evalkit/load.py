"""Нагрузочный прогон: фиксированная смесь запросов, отдельно отмеченный прогрев, N завершённых запросов.

    python3 -m evalkit.load --config baseline --concurrency 4 [--requests 30] [--warmup 4]

Границы измерений (клиентские, на хосте):
  ttft_ms  — от отправки POST /v1/chat до первого события `delta` с непустым текстом (служебные
             события не считаются); у запроса без текста (ошибка/лимит) ttft = None и он не входит в p50/p95 TTFT;
  total_ms — от отправки до закрытия потока (done/error). Ошибки входят в total и в долю ошибок.
Серверные first_text_ms/duration_ms, токены и стоимость берутся из БД через /admin/evidence.
Каждый запрос — новый диалог в общем пространстве load-<run>; память/обращения не создаются.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import statistics
import threading
import time
import uuid
from pathlib import Path

from . import client as C
from .summarize import quantile

ROOT = Path(__file__).resolve().parents[1]
MIX = [  # фиксированная смесь: RAG, состояние, несколько инструментов, нет ответа; разные пользователи
    ("alice", "Можно ли загрузить один файл 900 МиБ на Team?"),
    ("boris", "Сколько дней корзина хранит удалённые файлы на Business?"),
    ("alice", "Какой у нашей организации сейчас тариф?"),
    ("boris", "Работает ли сейчас вход в нашей организации?"),
    ("anton", "Сколько версий файла хранится на Team?"),
    ("alice", "В какой стране расположены серверы NimbusDesk?"),
]


def main():
    """Прогрев и измеряемая серия запросов при заданном параллелизме."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--requests", type=int, default=30)
    ap.add_argument("--warmup", type=int, default=4)
    a = ap.parse_args()
    # проверяем активную конфигурацию и готовим пустое пространство прогона
    health = C.request("GET", "/health", timeout=20)
    if health["config"] != a.config:
        raise SystemExit(f"активна {health['config']}, ожидалась {a.config}")
    run_id = f"{dt.datetime.now():%Y%m%d-%H%M%S}_{a.config}_c{a.concurrency}_{uuid.uuid4().hex[:4]}"
    ns = f"load-{run_id[-4:]}-c{a.concurrency}"
    C.admin_domain("POST", f"/admin/namespaces/{ns}/reset")
    out = ROOT / "artifacts" / "load" / run_id
    out.mkdir(parents=True)
    lock, counter = threading.Lock(), {"i": 0}

    def one(phase: str) -> dict:
        """Один запрос из фиксированной смеси."""
        with lock:
            i = counter["i"]
            counter["i"] += 1
        user, q = MIX[i % len(MIX)]
        t_start = time.time()
        r = C.chat(user, q, ns=ns, timeout=180)
        return {"phase": phase, "i": i, "user": user, "query": q, "http_status": r.status, "state": r.state,
                "stop_reason": r.stop_reason, "error": r.error, "request_id": r.request_id,
                "ttft_ms": r.client_ttft_ms, "total_ms": r.client_total_ms, "started_at": t_start,
                "text_chars": len(r.text), "usage": r.usage, "retracted": r.retracted}

    # сначала прогрев, затем измеряемая серия при заданном параллелизме
    print(f"load {run_id}: прогрев {a.warmup}, затем {a.requests} запросов при параллелизме {a.concurrency}")
    rows = []
    with cf.ThreadPoolExecutor(a.concurrency) as ex:
        rows += list(ex.map(lambda _: one("warmup"), range(a.warmup)))
        t0 = time.time()
        rows += list(ex.map(lambda _: one("measured"), range(a.requests)))
        wall = time.time() - t0
    # добавляем к каждому запросу серверные метрики из журнала
    ev = C.admin_app("GET", f"/admin/evidence/{ns}")
    by_id = {r["request_id"]: r for r in ev["requests"]}
    for r in rows:
        s = by_id.get(r["request_id"]) or {}
        r["server"] = {k: s.get(k) for k in ("state", "stop_reason", "first_text_ms", "duration_ms", "llm_calls",
                                             "llm_retries", "tool_calls", "input_tokens", "output_tokens", "cost_usd",
                                             "llm_ms", "tools_ms", "retrieval_ms", "config_version")}
    # считаем сводные метрики по измеренной серии
    llm429 = sum(1 for c in ev["llm_calls"] if c["http_status"] == 429)
    m = [r for r in rows if r["phase"] == "measured"]
    ok = [r for r in m if r["state"] == "completed"]
    own = [(r["server"]["duration_ms"] or 0) - (r["server"]["llm_ms"] or 0) for r in ok]
    summary = {
        "run_id": run_id, "config_version": health["config_version"], "concurrency": a.concurrency,
        "warmup": a.warmup, "measured": len(m), "success": len(ok), "errors": len(m) - len(ok),
        "states": {s: sum(1 for r in m if r["state"] == s) for s in {r["state"] for r in m}},
        "ttft_ms_p50": quantile([r["ttft_ms"] for r in ok], .5), "ttft_ms_p95": quantile([r["ttft_ms"] for r in ok], .95),
        "total_ms_p50": quantile([r["total_ms"] for r in m], .5), "total_ms_p95": quantile([r["total_ms"] for r in m], .95),
        "throughput_rps": len(m) / wall, "wall_s": wall,
        "llm_calls_per_request": statistics.mean([r["server"]["llm_calls"] or 0 for r in m]),
        "llm_429_responses": llm429, "llm_retries_total": sum(r["server"]["llm_retries"] or 0 for r in m),
        "own_overhead_ms_p50": quantile(own, .5), "llm_ms_p50": quantile([r["server"]["llm_ms"] for r in ok], .5),
        "cost_usd_total": sum(r["server"]["cost_usd"] or 0 for r in m),
        "output_chars_mean": statistics.mean([r["text_chars"] for r in m]),
        "p95_note": f"p95 по {len(ok)} значениям — это ~2-е по величине наблюдение; доверительный интервал широкий",
        "max_output_tokens": int(next(l.split(":")[1].split("#")[0] for l in (ROOT / "configs" / f"{a.config}.yaml")
                                  .read_text().splitlines() if l.strip().startswith("max_output_tokens"))),
    }
    # сохраняем запросы и сводку прогона
    (out / "requests.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in rows) + "\n")
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()
