"""Минимальный CLI-клиент агента NimbusDesk (стандартная библиотека).

    python3 client/nimbus_cli.py --user alice            # интерактивно
    python3 client/nimbus_cli.py --user alice -m "Какой у нас тариф?"   # один вопрос

Команды в интерактивном режиме:
    /new                       новый диалог
    /confirm [ключ]            подтвердить ПОСЛЕДНЕЕ предложение обращения (отдельный запрос API)
    /remember ключ значение    сохранить факт в память
    /update ключ значение      изменить факт
    /forget ключ               удалить факт
    /memory                    список фактов
    /history                   реплики текущего диалога
    /quit
"""
from __future__ import annotations

import argparse
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evalkit import client as C  # noqa: E402


def show(ev, data):
    """Печать события потока."""
    if ev == "delta":
        print(data["text"], end="", flush=True)
    elif ev == "status":
        print(f"\033[2m[{data.get('stage')}{' ' + data['tool'] if data.get('tool') else ''}]\033[0m", file=sys.stderr)
    elif ev == "retract":
        print("\n\033[33m[ответ отозван, генерация заново]\033[0m")
    elif ev == "proposal":
        print(f"\n\033[36m[предложение {data['proposal_id']}] {data['content']}\n"
              f"  подтвердить: /confirm\033[0m")
    elif ev == "done":
        src = ", ".join(f"{s['document_id']} v{s['version']}" for s in data.get("sources") or [])
        u = data.get("usage", {})
        print(f"\n\033[2m[готово; источники: {src or '—'}; LLM {u.get('llm_calls')} выз., "
              f"{u.get('input_tokens')}/{u.get('output_tokens')} ток., ${u.get('cost_usd')}]\033[0m")
    elif ev == "error":
        print(f"\n\033[31m[{data.get('state')}: {data.get('code')}] {data.get('message')}\033[0m")


def main():
    """Интерактивный или одиночный режим клиента."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="alice", choices=sorted(C.TOKENS))
    ap.add_argument("--ns", default="main")
    ap.add_argument("-m", "--message")
    a = ap.parse_args()
    conv, last_prop = None, None
    # одиночный режим: задаём один вопрос и выходим
    if a.message:
        r = C.chat(a.user, a.message, ns=a.ns, on_event=show)
        print()
        return
    # интерактивный цикл: читаем строку и разбираем команду
    print(f"NimbusDesk CLI — пользователь {a.user}. /quit для выхода.")
    while True:
        try:
            line = input("\n> ").strip()
        except EOFError:
            break
        if not line:
            continue
        cmd, *rest = line.split(maxsplit=2)
        try:
            if cmd == "/quit":
                break
            elif cmd == "/new":
                conv = None
                print("новый диалог")
            elif cmd == "/confirm":
                if not last_prop:
                    print("нет предложения для подтверждения")
                    continue
                key = rest[0] if rest else f"cli-{uuid.uuid4()}"
                print(C.confirm(a.user, last_prop, key, ns=a.ns), f"(idempotency_key={key})")
            # команды работы с памятью и историей диалога
            elif cmd == "/remember" and len(rest) == 2:
                print(C.request("POST", "/v1/memory", user=a.user, ns=a.ns, body={"key": rest[0], "value": rest[1]}))
            elif cmd == "/update" and len(rest) == 2:
                print(C.request("PUT", f"/v1/memory/{rest[0]}", user=a.user, ns=a.ns, body={"value": rest[1]}))
            elif cmd == "/forget" and rest:
                print(C.request("DELETE", f"/v1/memory/{rest[0]}", user=a.user, ns=a.ns))
            elif cmd == "/memory":
                for m in C.request("GET", "/v1/memory", user=a.user, ns=a.ns):
                    print(f"  {m['key']} = {m['value']} (v{m['version']})")
            elif cmd == "/history" and conv:
                for m in C.request("GET", f"/v1/conversations/{conv}/messages", user=a.user, ns=a.ns):
                    print(f"  {m['role']}: {m['content'][:200]}")
            elif cmd.startswith("/"):
                print(__doc__)
            else:
                # обычный текст отправляем агенту, запоминаем диалог и последнее предложение
                r = C.chat(a.user, line, ns=a.ns, conversation_id=conv, on_event=show)
                conv = r.conversation_id or conv
                if r.proposals:
                    last_prop = r.proposals[-1]
                if r.status != 200:
                    print(f"HTTP {r.status}: {r.error}")
        except C.ApiError as e:
            print(f"ошибка {e.status}: {e.body}")


if __name__ == "__main__":
    main()
