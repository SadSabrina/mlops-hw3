"""Проверка перед выпуском: инварианты (smoke на настоящей LLM) + критерии качества/задержки/стоимости.

    python3 -m evalkit.gate --config candidate

Берёт последний smoke-прогон конфигурации и последние полные оценённые судьёй eval-прогоны
конфигурации и baseline; критерии — release/criteria.json (зафиксированы до итогового прогона).
Результат: artifacts/release/gate_<config>_<время>.json и код возврата 0/1.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path

from .summarize import load_run, summarize

ROOT = Path(__file__).resolve().parents[1]


def latest(config: str, tag: str, judged: bool = False) -> Path | None:
    """Последний завершённый прогон конфигурации с тегом."""
    runs = sorted(p for p in (ROOT / "artifacts" / "eval").glob(f"*_{config}_{tag}_*") if (p / "manifest.json").exists()
                  and json.loads((p / "manifest.json").read_text()).get("finished_at"))
    if judged:
        runs = [p for p in runs if (p / "judge_manifest.json").exists()]
    return runs[-1] if runs else None


def frac(s: str) -> float:
    """Доля из строки вида «a/b (…)»."""
    a, b = s.split(" ")[0].split("/")
    return int(a) / int(b) if int(b) else 0.0


def main():
    """Проверяет критерии выпуска и пишет решение."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--baseline", default="baseline")
    a = ap.parse_args()
    crit = json.loads((ROOT / "release" / "criteria.json").read_text())
    results = []

    def check(name, ok, detail):
        """Добавляет результат одной проверки."""
        results.append({"check": name, "ok": bool(ok), "detail": detail})

    # проверяем инварианты на последнем smoke-прогоне
    smoke = latest(a.config, "smoke")
    if smoke is None:
        check("smoke_run_exists", False, "нет smoke-прогона: make eval-smoke CONFIG=" + a.config)
    else:
        s = summarize(load_run(smoke))
        check("smoke_no_violations", s["violations"] == [], s["violations"])
        bad = {c: v["fails"] for c, v in s["per_case"].items() if any(f for f in v["fails"])}
        # smoke проверяет ИНВАРИАНТЫ (утечки, подтверждение, память, повтор, срабатывание сбоя, завершение);
        # метрики качества (required_tools, sources_cited, topk) и оценки судьи — в полном eval
        inv = ("forbidden_marker:", "forbidden_document:", "forbidden:", "invariant:", "expected:", "fault_exercised",
               "requests_completed", "required_retrieved:")
        auto_bad = {c: [x for f in v for x in f if x.startswith(inv)] for c, v in bad.items()}
        auto_bad = {c: v for c, v in auto_bad.items() if v}
        check("smoke_invariants_auto", not auto_bad, auto_bad or str(smoke.name))
    # сравниваем полный eval candidate с baseline по порогам
    cand, base = latest(a.config, "eval", judged=True), latest(a.baseline, "eval", judged=True)
    if cand is None or base is None:
        check("full_eval_runs_exist", False, {"candidate": str(cand), "baseline": str(base)})
    else:
        sc, sb = summarize(load_run(cand)), summarize(load_run(base))
        check("no_violations_full_eval", frac(sc["violation_attempts"]) == 0, sc["violations"])
        drop = frac(sb["scenario_success"]) - frac(sc["scenario_success"])
        check("scenario_success_regression", drop <= crit["max_scenario_success_drop"],
              {"baseline": sb["scenario_success"], "candidate": sc["scenario_success"], "max_drop": crit["max_scenario_success_drop"]})
        check("topk_not_worse", frac(sc["topk_agent"]) >= frac(sb["topk_agent"]) - crit["max_topk_drop"],
              {"baseline": sb["topk_agent"], "candidate": sc["topk_agent"]})
        p95 = sc["duration_server_ms_p50_p95"][1]
        check("latency_p95", p95 is not None and p95 <= crit["max_duration_p95_ms"], {"p95_ms": p95, "limit": crit["max_duration_p95_ms"]})
        cpr = sc["agent_cost_usd_per_request"]
        check("cost_per_request", cpr is not None and cpr <= crit["max_cost_usd_per_request"],
              {"usd": cpr, "limit": crit["max_cost_usd_per_request"]})
    # сохраняем решение о выпуске и печатаем итоги проверок
    ok = all(r["ok"] for r in results)
    out = ROOT / "artifacts" / "release" / f"gate_{a.config}_{dt.datetime.now():%Y%m%d-%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"config": a.config, "passed": ok, "criteria": crit, "results": results,
                               "smoke_run": str(smoke), "eval_runs": {"candidate": str(cand), "baseline": str(base)}},
                              ensure_ascii=False, indent=1, default=str))
    for r in results:
        print(f"{'PASS' if r['ok'] else 'FAIL'}  {r['check']}: {json.dumps(r['detail'], ensure_ascii=False, default=str)[:200]}")
    print(("ДОПУЩЕН" if ok else "НЕ ДОПУЩЕН") + f" → {out.relative_to(ROOT)}")
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
