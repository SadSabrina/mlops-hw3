"""Переключение активной конфигурации агента: правка AGENT_CONFIG в .env + пересоздание контейнера app.
Диалоги и память живут в PostgreSQL/Qdrant и переживают переключение; каждый запрос пишет свою
config_version, поэтому видно, какая версия ответила."""

import re
import subprocess
import sys
import time
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from evalkit.client import request

# проверяем, что конфигурация есть, и выходим, если она уже активна
name = sys.argv[1]
if not (root / "configs" / f"{name}.yaml").exists():
    sys.exit(f"нет configs/{name}.yaml")
try:
    cur = request("GET", "/health?llm=false", timeout=5)
    if cur["config"] == name:
        print(f"активна {cur['config_version']} — перезапуск не нужен")
        sys.exit(0)
except Exception:
    cur = None
# прописываем новую конфигурацию в .env
env = root / ".env"
text = env.read_text()
text = (
    re.sub(r"^AGENT_CONFIG=.*$", f"AGENT_CONFIG={name}", text, flags=re.MULTILINE)
    if "AGENT_CONFIG=" in text
    else text + f"\nAGENT_CONFIG={name}\n"
)
env.write_text(text)
print(f"переключаю {cur and cur['config_version']} -> {name}")
# пересоздаём только контейнер приложения
compose = (
    ["docker", "compose"]
    if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode
    == 0
    else ["docker-compose"]
)
r = subprocess.run(
    [*compose, "up", "-d", "--no-deps", "app"],
    cwd=root,
    capture_output=True,
    text=True,
    env={**__import__("os").environ, "AGENT_CONFIG": name},
)
if r.returncode:
    sys.exit(r.stdout[-2000:] + r.stderr[-2000:])
# ждём, пока приложение поднимется с нужной конфигурацией
for _ in range(90):
    try:
        h = request("GET", "/health?llm=false", timeout=5)
        if h["config"] == name:
            print(f"активна {h['config_version']}")
            sys.exit(0)
    except Exception:
        pass
    time.sleep(2)
sys.exit("приложение не поднялось с новой конфигурацией")
