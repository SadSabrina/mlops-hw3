"""Ждёт, пока приложение ответит на /health (без проверки LLM)."""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evalkit.client import ApiError, request

deadline = time.time() + float(sys.argv[1] if len(sys.argv) > 1 else 180)
while time.time() < deadline:
    try:
        h = request("GET", "/health?llm=false", timeout=5)
        print(
            f"app up: config={h['config_version']} index={h['index_version']} deps={h['dependencies']}"
        )
        sys.exit(0)
    except (ApiError, OSError):
        time.sleep(2)
print("app не поднялся", file=sys.stderr)
sys.exit(1)
