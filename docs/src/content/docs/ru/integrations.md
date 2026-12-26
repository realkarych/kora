---
title: "Интеграции через HTTP, Python и MCP"
description: "Чтение результатов через HTTP API, асинхронный Python-клиент KoraClient и локальные stdio MCP-серверы Kora."
sidebar: { label: "Интеграции" }
---

Чтобы получить сохранённый результат завершённого запуска `classify_support` из скрипта, приложения или агента с поддержкой MCP, используйте HTTP API (`/api/v1`), установленный асинхронный клиент `KoraClient` или локальные stdio MCP-серверы (`kora mcp`). Все три способа работают по bearer-токену с одинаковой проверкой прав на сервере.

## Чтение результата по HTTP

Персональный сервис `kora up` по умолчанию слушает `http://127.0.0.1:8000` (при `--port 0` посмотрите порт в `$HOME/.local/share/kora/personal/runtime.json`). Токены лежат в `$HOME/.local/share/kora/personal/credentials`.

Сохраните ID успешного запуска в `run_id` и передайте заголовок `Authorization` в `curl` через stdin, чтобы токен не попал в список аргументов процесса.

```sh
base="$HOME/.local/share/kora"
run_id="run_01J00000000000000000000001"
export KORA_URL="http://127.0.0.1:8000"
export KORA_TOKEN="$(sed -n 's/^KORA_TOKEN=//p' "$base/personal/credentials")"
printf 'Authorization: Bearer %s\n' "$KORA_TOKEN" | \
  curl -fsS -H @- "$KORA_URL/api/v1/namespaces/default/runs/$run_id/result"
```

Ожидается HTTP `200` с полями `run_id`, `graph_version_id`, `node_path`, `attempt_id`, `status`, `output`, `usage` и `usage_coverage`. Незавершённый или упавший запуск вернёт HTTP `409` (`API002`), а отсутствие права `transcripts` вернёт HTTP `403` (`API005`).

Список всех маршрутов и схем вашего работающего сервера можно получить из OpenAPI тем же способом через stdin.

```sh
printf 'Authorization: Bearer %s\n' "$KORA_TOKEN" | \
  curl -fsS -H @- "$KORA_URL/api/v1/openapi.json" | jq '.paths | keys'
```

Проверка `/healthz` и подписанные вебхуки `/api/v1/hooks/...` работают без bearer-токена. Для браузерной автоматизации без передачи токена в браузер отправьте `POST /api/v1/auth/login-links` с телом `{"destination":"session"}` или `{"namespace":"default","run_id":"run_..."}`, чтобы получить одноразовую ссылку `url` на 60 секунд.

## Асинхронный Python-клиент

Клиент `kora.client.KoraClient` входит в установленный Python Kora (`$HOME/.local/share/kora/app/bin/python`). Для приватного HTTPS CA передайте `ca_bundle=Path(os.environ["KORA_CA_BUNDLE"])`.

В том же терминале с заданными `KORA_URL`, `KORA_TOKEN` и `run_id` прочитайте сохранённый результат и обзор трассировки попытки.

```sh
"$HOME/.local/share/kora/app/bin/python" - "$run_id" <<'PY'
import asyncio
import os
import sys

from kora.client import KoraClient


async def main() -> None:
    namespace = os.environ.get("KORA_NAMESPACE", "default")
    async with KoraClient(os.environ["KORA_URL"], os.environ["KORA_TOKEN"]) as client:
        saved = await client.get_run_result(namespace, sys.argv[1])
        trace = await client.attempt_trace(
            namespace, saved.response.run_id, saved.response.attempt_id
        )
        print(saved.response.status, saved.response.output)
        if trace.response.view == "outline":
            print(trace.response.node_path, trace.response.request_state)


asyncio.run(main())
PY
```

В первой строке выведутся `succeeded` и словарь `output`, во второй — `classify` и `request_state`. Методы клиента возвращают типизированную модель Pydantic в `.response` и исходный проверенный словарь JSON в `.document`. Полный список методов клиента смотрите в [`src/kora/client/transport.py`](https://github.com/realkarych/kora/blob/master/src/kora/client/transport.py).

## Локальные stdio MCP-серверы

Скрипт `scripts/install_personal.sh` ставит `kora[mcp]` сразу. Настройте свой MCP-хост на запуск двух stdio-команд по абсолютному пути, передав в окружение только `KORA_URL` и `KORA_MCP_TOKEN` из `$HOME/.local/share/kora/personal/credentials`.

```sh
"$HOME/.local/share/kora/app/bin/kora" mcp --server authoring
"$HOME/.local/share/kora/app/bin/kora" mcp --server operating
```

Держите `KORA_TOKEN`, каталог состояния и файл `credentials` вне рабочей папки и контекста агента. Первичный `KORA_MCP_TOKEN` позволяет только читать расписание через `kora_schedule` (`action="show"`), но не менять его.

- `authoring` отвечает за локальную компиляцию и релизы (`kora_compile`, `kora_deploy`, `kora_set_default`, `kora_stage_candidate`). Локальные пути файлов остаются на клиентской машине.
- `operating` отвечает за обнаружение и работу с запусками. Сначала вызовите `kora_session`, чтобы увидеть доступные `namespace`, затем используйте `kora_launchable_graphs`, `kora_trigger` и `kora_result`. Полный перечень инструментов и их схем ваш MCP-хост получает при подключении.

Оба MCP-сервера локально отклоняют дублирующиеся ключи JSON. В персональной установке вызов командных инструментов вроде `kora_inbox` вернёт `API001`.
