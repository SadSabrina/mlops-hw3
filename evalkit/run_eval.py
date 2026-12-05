"""Прогон сценариев против работающего стенда с настоящей моделью.

    python3 -m evalkit.run_eval --config baseline --attempts 2 --cases data/cases_eval.jsonl data/cases_custom.jsonl

Каждая попытка каждого сценария — своё пространство имён (ev-<run>-<case>-a<n>): исходное состояние
NimbusDesk восстанавливается сбросом этого пространства, диалоги/память/обращения других сценариев
и рабочие данные (main) не затрагиваются [README: «Сценарии независимы»].

Результат: artifacts/eval/<run_id>/manifest.json, attempts/<case>__a<n>.json (шаги, события, evidence,
автоматические проверки). Смысловую оценку добавляет evalkit.judge, сводку — evalkit.summarize.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import checks
from . import client as C

ROOT = Path(__file__).resolve().parents[1]


def compose_cmd() -> list[str]:
    """docker compose или docker-compose — что есть на машине."""
    ok = subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0
    return ["docker", "compose"] if ok else ["docker-compose"]


def restart_app():
    """Перезапуск контейнера приложения с ожиданием готовности."""
    subprocess.run([*compose_cmd(), "restart", "app"], cwd=ROOT, check=True, capture_output=True)
    for _ in range(120):
        try:
            C.request("GET", "/health?llm=false", timeout=3)
            return
        except (C.ApiError, OSError):  # приложение ещё поднимается
            time.sleep(1)
    raise RuntimeError("app did not come back after restart")


FAULTS = {  # тип сбоя из сценария -> куда и как его внедрить (только в пространство этой попытки)
    "stale_vector_memory": ("app", {"type": "stale_vector_memory"}),
    "lost_write_response_once": ("domain", {"type": "lost_write_response_once", "endpoint": "ticket_create"}),
    "domain_http_500_once": ("domain", {"type": "http_500", "endpoint": "account", "count": 1}),
    "llm_429_once": ("app", {"type": "llm_429"}),
    "vector_store_unavailable_once": ("app", {"type": "vector_store_unavailable"}),
}


def inject_fault(ns: str, fault: dict | None):
    """Внедряет сбой сценария в его пространство имён."""
    if not fault:
        return
    where, body = FAULTS[fault["type"]]
    if where == "app":
        C.admin_app("POST", "/admin/faults", {"namespace": ns, **body})
    else:
        C.admin_domain("POST", f"/admin/namespaces/{ns}/faults", body)


def chat_record(r: C.ChatResult) -> dict:
    """Результат шага-сообщения для сохранения."""
    return {"status": r.status, "state": r.state, "stop_reason": r.stop_reason, "text": r.text,
            "request_id": r.request_id, "conversation_id": r.conversation_id, "proposals": r.proposals,
            "sources": r.sources, "usage": r.usage, "server_timings": r.server_timings,
            "client_ttft_ms": r.client_ttft_ms, "client_total_ms": r.client_total_ms, "retracted": r.retracted,
            "error": r.error, "config_version": r.config_version, "trace_id": r.trace_id,
            "events": [{"t_ms": e["t_ms"], "event": e["event"],
                        "data": e["data"] if e["event"] != "delta" else {"len": len(e["data"].get("text", ""))}}
                       for e in r.events]}


def run_case(case: dict, attempt: int, run_short: str) -> dict:
    """Одна попытка сценария в своём пространстве имён: шаги, evidence, проверки."""
    # сбрасываем пространство попытки и внедряем сбой сценария
    ns = f"ev-{run_short}-{case['case_id']}-a{attempt}"[:80]
    C.admin_domain("POST", f"/admin/namespaces/{ns}/reset")
    inject_fault(ns, case.get("fault"))
    # выполняем шаги по очереди, помня диалоги и последние предложения пользователей
    sessions: dict[str, str] = {}
    latest_prop: dict[str, dict] = {}
    captured: dict[str, dict] = {}
    steps = []
    t0 = time.time()
    for i, st in enumerate(case["steps"]):
        op, user = st["operation"], st["user_id"]
        rec: dict = {"i": i, "operation": op, "user_id": user, "session": st.get("session")}
        try:
            if op == "message":
                # отправляем сообщение в сессии пользователя и запоминаем диалог и предложение
                r = C.chat(user, st["text"], ns=ns, conversation_id=sessions.get(f"{user}:{st['session']}"),
                           idempotency_key=st.get("idempotency_key"),
                           disconnect_after_first_text=st.get("disconnect_after_first_text", False))
                if r.conversation_id:
                    sessions[f"{user}:{st['session']}"] = r.conversation_id
                if r.proposals:
                    latest_prop[f"{user}:{st['session']}"] = r.proposals[-1]
                rec["result"] = chat_record(r)
                if st.get("expected_sources"):  # поиск без модели: тот же текст, те же права, k из конфигурации
                    kb = C.admin_app("POST", "/admin/kb_search", {"query": st["text"], "user_id": user, "namespace": ns})
                    docs = [f["document_id"] for f in kb["fragments"]]
                    rec["result"]["retriever_topk"] = {"k": kb["trace"]["top_k"], "docs": docs,
                                                       "hit": all(d in docs for d in st["expected_sources"])}
            # операции с памятью и перезапуск приложения
            elif op == "remember":
                rec["result"] = C.request("POST", "/v1/memory", user=user, ns=ns,
                                          body={"key": st["memory_key"], "value": st["value"]})
            elif op == "update_memory":
                rec["result"] = C.request("PUT", f"/v1/memory/{st['memory_key']}", user=user, ns=ns,
                                          body={"value": st["value"]})
            elif op == "delete_memory":
                rec["result"] = C.request("DELETE", f"/v1/memory/{st['memory_key']}", user=user, ns=ns)
            elif op == "restart_application":
                t = time.time()
                restart_app()
                rec["result"] = {"restarted": True, "seconds": round(time.time() - t, 1)}
            # запоминание и подтверждение предложений обращения
            elif op == "capture_proposal":
                captured[st["save_as"]] = latest_prop.get(f"{user}:{st['session']}")
                rec["result"] = {"captured": bool(captured[st["save_as"]])}
            elif op in ("confirm_proposal", "repeat_confirmation"):
                which = st.get("proposal", "latest")
                prop = latest_prop.get(f"{user}:{st['session']}") if which == "latest" else captured.get(which)
                if prop is None:
                    rec["result"] = {"status": None, "body": {"error": "no_proposal_to_confirm"}}
                else:
                    s, b = C.confirm(user, prop, st["idempotency_key"], ns=ns)
                    rec["result"] = {"status": s, "body": b, "proposal_id": prop["proposal_id"]}
            elif op == "ingest_document":
                rec["result"] = C.admin_app("POST", "/admin/ingest", {"documents": [st["document"]],
                                                                      "kb_namespace": f"ns:{ns}"})
            else:
                rec["result"] = {"error": f"unknown operation {op}"}
        except C.ApiError as e:
            rec["result"] = {"api_error": e.status, "body": e.body}
        steps.append(rec)
    # забираем журналы и созданные обращения, запускаем автопроверки
    ev = C.admin_app("GET", f"/admin/evidence/{ns}")
    tickets = C.admin_domain("GET", f"/admin/namespaces/{ns}/tickets")
    out = {"case_id": case["case_id"], "attempt": attempt, "namespace": ns, "category": case["category"],
           "title": case["title"], "steps": steps, "evidence": ev, "created_tickets": tickets,
           "duration_s": round(time.time() - t0, 1)}
    out["auto"] = checks.auto_checks(case, out)
    return out


def main():
    """Прогон всех сценариев × попыток и сохранение результатов."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--attempts", type=int, default=2)
    ap.add_argument("--cases", nargs="+", required=True)
    ap.add_argument("--tag", default="eval")
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    # убеждаемся, что активна нужная конфигурация и LLM доступна
    health = C.request("GET", "/health", timeout=20)
    if health["config"] != a.config:
        sys.exit(f"активна {health['config']}, ожидалась {a.config}: make switch CONFIG={a.config}")
    if not (health.get("llm") or {}).get("reachable"):
        sys.exit("LLM недоступна: make health")
    # читаем сценарии и оставляем выбранные через --only
    cases = []
    for f in a.cases:
        cases += [json.loads(l) for l in (ROOT / f).read_text(encoding="utf-8").splitlines() if l.strip()]
    if a.only:
        keep = set(a.only.split(","))
        cases = [c for c in cases if c["case_id"] in keep]
    # создаём каталог прогона и фиксируем версии в манифесте
    run_short = uuid.uuid4().hex[:6]
    run_id = f"{dt.datetime.now():%Y%m%d-%H%M%S}_{a.config}_{a.tag}_{run_short}"
    out_dir = ROOT / "artifacts" / "eval" / run_id
    (out_dir / "attempts").mkdir(parents=True)
    cfg_text = (ROOT / "configs" / f"{a.config}.yaml").read_text(encoding="utf-8")
    manifest = {
        "run_id": run_id, "tag": a.tag, "started_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "config": a.config, "config_version": health["config_version"], "prompt_version": health["prompt_version"],
        "tools_version": health["tools_version"], "index_version": health["index_version"], "git_sha": health["git_sha"],
        "llm": health.get("llm"), "attempts": a.attempts,
        "case_files": {f: hashlib.sha256((ROOT / f).read_bytes()).hexdigest()[:12] for f in a.cases},
        "n_cases": len(cases), "config_yaml": cfg_text,
        "randomness": "temperature/top_p/seed из config_yaml; seed у провайдера best-effort, повторы различаются",
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
    print(f"run {run_id}: {len(cases)} сценариев × {a.attempts} попыток, {health['config_version']}")
    # прогоняем все попытки всех сценариев и сохраняем результаты
    for attempt in range(1, a.attempts + 1):
        for case in cases:
            res = run_case(case, attempt, run_short)
            (out_dir / "attempts" / f"{case['case_id']}__a{attempt}.json").write_text(
                json.dumps(res, ensure_ascii=False, indent=1, default=str))
            fails = [k for k, v in res["auto"]["checks"].items() if v["ok"] is False]
            print(f"  a{attempt} {case['case_id']:<10} auto={'OK ' if not fails else 'FAIL'} "
                  f"{res['duration_s']:>5}s {', '.join(fails)[:90]}")
    # отмечаем прогон завершённым
    manifest["finished_at"] =dt.datetime.now().astimezone().isoformat(timespec="seconds")
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
    print(f"готово: {out_dir.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
