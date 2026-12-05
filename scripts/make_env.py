"""Создаёт .env из .env.example со случайными токенами (не перезаписывает существующий .env)."""

import secrets
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
env = root / ".env"
if env.exists():
    print(".env уже есть — не трогаю")
    sys.exit(0)
# подставляем в шаблон случайные токены пользователей и администраторов
text = (root / ".env.example").read_text()
for user in ("alice", "anton", "olga", "boris"):
    text = text.replace(f"tok_{user}_CHANGE", f"tok_{user}_{secrets.token_urlsafe(12)}")
text = text.replace("adm_app_CHANGE", "adm_" + secrets.token_urlsafe(16))
text = text.replace("adm_dom_CHANGE", "adm_" + secrets.token_urlsafe(16))
env.write_text(text)
print("создан .env; впишите OPENROUTER_API_KEY для прогонов с настоящей моделью")
