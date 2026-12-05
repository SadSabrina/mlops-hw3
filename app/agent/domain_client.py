"""HTTP-клиент внешнего сервиса NimbusDesk.

Модель никогда не передаёт сюда URL, заголовки или идентичность: путь строится из
провалидированного аргумента, токен — из аутентификации запроса (доверенный код).
Повторы: только для чтений и для записи с Idempotency-Key; число попыток ограничено,
каждая попытка укладывается в общий срок запроса (deadline).
"""
from __future__ import annotations

import asyncio
import time

import httpx
from opentelemetry.propagate import inject


class DomainError(Exception):
    def __init__(self, code: str, status: int | None = None, detail: object = None, outcome_unknown: bool = False):
        super().__init__(code)
        self.code, self.status, self.detail, self.outcome_unknown = code, status, detail, outcome_unknown


class DomainClient:
    def __init__(self, base_url: str, timeout_s: float = 5.0, max_retries: int = 2, admin_token: str = ""):
        self.http = httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(timeout_s, connect=2.0))
        self.max_retries, self.admin_token = max_retries, admin_token

    async def close(self):
        """Закрывает HTTP-клиент."""
        await self.http.aclose()

    async def _call(self, method: str, path: str, token: str, ns: str, deadline: float, *,
                    json: dict | None = None, params: dict | None = None, idem_key: str | None = None,
                    retries: int | None = None) -> dict:
        """Вызов NimbusDesk с ограниченными повторами в пределах срока запроса."""
        # собираем заголовки авторизации, пространства имён и идемпотентности
        headers = {"Authorization": f"Bearer {token}", "X-Namespace": ns}
        if idem_key:
            headers["Idempotency-Key"] = idem_key
        inject(headers)  # traceparent: спаны сервиса NimbusDesk попадают в ту же трассу
        # повторяем запрос, пока остались попытки и время до срока
        is_write = method != "GET"
        attempts = 1 + (self.max_retries if retries is None else retries)
        last: DomainError | None = None
        for i in range(attempts):
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                raise last or DomainError("deadline_exceeded")
            try:
                r = await self.http.request(method, path, headers=headers, json=json, params=params,
                                            timeout=min(remaining, self.http.timeout.read))
            except (httpx.TimeoutException, httpx.TransportError) as e:
                # Для записи это «исход неизвестен»: запись могла пройти. Повтор безопасен
                # только потому, что идёт с тем же Idempotency-Key.
                last = DomainError(f"transport:{type(e).__name__}", None, str(e), outcome_unknown=is_write)
            else:
                if r.status_code < 400:
                    return r.json()
                if r.status_code < 500 and r.status_code != 429:  # 4xx — ответ сервиса NimbusDesk, повтор не поможет
                    body = r.json()
                    raise DomainError(body["error"]["code"], r.status_code, body)
                last = DomainError("upstream_error", r.status_code)
            # пауза с ростом перед следующей попыткой, не выходя за срок
            if i + 1 < attempts:
                await asyncio.sleep(min(0.2 * 2 ** i, max(0.0, deadline - time.monotonic() - 0.1)))
        assert last is not None
        raise last

    async def get_account(self, token, ns, deadline):
        """Учётная запись организации текущего пользователя."""
        return await self._call("GET", "/v1/account", token, ns, deadline)

    async def get_service_status(self, token, ns, deadline, service_id: str, region: str):
        """Состояние сервиса в регионе."""
        return await self._call("GET", f"/v1/services/{service_id}/status", token, ns, deadline,
                                params={"region": region})

    async def get_ticket(self, token, ns, deadline, ticket_id: str):
        """Обращение по идентификатору (права проверяет NimbusDesk)."""
        return await self._call("GET", f"/v1/tickets/{ticket_id}", token, ns, deadline)

    async def create_ticket(self, token, ns, deadline, body: dict, idem_key: str, retries: int):
        """Создание обращения с Idempotency-Key."""
        return await self._call("POST", "/v1/tickets", token, ns, deadline, json=body, idem_key=idem_key,
                                retries=retries)

    async def health(self) -> bool:
        """Доступен ли NimbusDesk."""
        try:
            return (await self.http.get("/health", timeout=2.0)).status_code == 200
        except httpx.HTTPError:
            return False

