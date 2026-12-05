"""make seed: состояние NimbusDesk (namespace main) + индекс базы знаний. Идемпотентно."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evalkit.client import admin_app, admin_domain

d = admin_domain("POST", "/admin/seed?ns=main")
print(
    f"domain: вставлено исходных обращений {d['seed_tickets_inserted']}, всего обращений {d['tickets_total']}"
)
k = admin_app("POST", "/admin/seed", timeout=300)
print(f"knowledge: {k['kb']}  corpus_version={k['corpus_version']}")
