"""Экспорт трасс из Jaeger в artifacts/traces/<trace_id>.json (+ краткое дерево спанов .txt).

python3 scripts/export_traces.py <trace_id> [<trace_id> ...]
"""

import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JAEGER = "http://127.0.0.1:16686"


def tree(t):
    """Дерево спанов трассы в текстовом виде."""
    # связываем спаны с родителями, сироты становятся корнями
    procs = {k: v["serviceName"] for k, v in t["processes"].items()}
    spans = {s["spanID"]: s for s in t["spans"]}
    kids = {}
    for s in t["spans"]:
        parent = next(
            (
                r["spanID"]
                for r in s.get("references", [])
                if r["refType"] == "CHILD_OF"
            ),
            None,
        )
        kids.setdefault(parent if parent in spans else None, []).append(s)
    # отсчитываем время от начала трассы и печатаем только содержательные теги
    t0 = min(s["startTime"] for s in t["spans"])
    keep = (
        "tool.status",
        "llm.step",
        "gen_ai.usage.input_tokens",
        "gen_ai.usage.output_tokens",
        "llm.cost_usd",
        "llm.retries",
        "llm.first_chunk_ms",
        "llm.first_text_ms",
        "request.state",
        "request.stop_reason",
        "memory.accepted",
        "memory.rejected_stale",
        "confirm.error",
        "ticket.id",
        "http.status_code",
        "fault.injected",
        "config.version",
        "llm.finish_reason",
    )
    lines = []

    def walk(s, d):
        """Обход спана и его потомков."""
        tags = {x["key"]: x["value"] for x in s.get("tags", []) if x["key"] in keep}
        events = [
            ", ".join(f"{f['key']}={f['value']}" for f in l["fields"])
            for l in s.get("logs", [])
        ]
        lines.append(
            f"{'  ' * d}+{(s['startTime'] - t0) / 1000:7.1f}ms {s['duration'] / 1000:7.1f}ms "
            f"[{procs[s['processID']]}] {s['operationName']} {tags if tags else ''}"
            + (f" events={events}" if events else "")
        )
        for k in sorted(kids.get(s["spanID"], []), key=lambda x: x["startTime"]):
            walk(k, d + 1)

    # обходим дерево от корневых спанов по времени начала
    for r in sorted(kids.get(None, []), key=lambda x: x["startTime"]):
        walk(r, 0)
    return "\n".join(lines)


out = ROOT / "artifacts" / "traces"
out.mkdir(parents=True, exist_ok=True)
for tid in sys.argv[1:]:
    data = json.load(urllib.request.urlopen(f"{JAEGER}/api/traces/{tid}"))["data"][0]
    (out / f"{tid}.json").write_text(json.dumps(data, ensure_ascii=False, indent=1))
    (out / f"{tid}.txt").write_text(tree(data) + "\n")
    print(f"{tid}: {len(data['spans'])} спанов -> artifacts/traces/{tid}.json")
    print(tree(data))
