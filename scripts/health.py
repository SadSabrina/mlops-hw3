"""make health: приложение и обязательные зависимости; доступность LLM — отдельно."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evalkit.client import ApiError, request

# запрашиваем health; ответ с ошибкой тоже печатаем, недоступность — сразу выход
try:
    h = request("GET", "/health", timeout=15)
    code = 0
except ApiError as e:
    h, code = e.body, 1
except OSError as e:
    print(f"app: DOWN ({e})")
    sys.exit(1)
# печатаем версии приложения и состояние зависимостей
print(
    f"app:        {h.get('app')}  config={h.get('config_version')} prompt={h.get('prompt_version')} "
    f"index={h.get('index_version')} git={h.get('git_sha')}"
)
for k, v in (h.get("dependencies") or {}).items():
    print(f"{k + ':':11} {v}")
# доступность LLM оцениваем отдельно: нужен ключ или mock-адрес
llm = h.get("llm") or {}
ok = llm.get("reachable") and (
    llm.get("key_present") or "mock" in str(llm.get("base_url"))
)
print(
    f"LLM:        {'ok' if ok else 'НЕДОСТУПНА'}  model={llm.get('model')} base_url={llm.get('base_url')} "
    f"key_present={llm.get('key_present')} key_valid={llm.get('key_valid', llm.get('model_listed'))} "
    f"latency_ms={llm.get('latency_ms')}"
)
sys.exit(code)
