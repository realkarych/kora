---
title: "Интеграции через HTTP, Python и MCP"
description: "Чтение результатов через HTTP API, асинхронный Python-клиент KoraClient и локальные stdio MCP-серверы Kora."
sidebar: { label: "Интеграции" }
---

Чтобы получить сохранённый результат завершённого запуска `classify_support` из скрипта, приложения или агента с поддержкой MCP, используйте HTTP API (`/api/v1`), установленный асинхронный клиент `KoraClient` или локальные stdio MCP-серверы (`kora mcp`). Все три способа работают по bearer-токену с одинаковой проверкой прав на сервере.

## Чтение результата по HTTP

По умолчанию `kora setup` выбирает свободный локальный порт, поэтому берите рабочий URL из `kora setup --json` вместо фиксированного порта `8000`. Токены лежат в `$HOME/.local/share/kora/personal/credentials`.

Откройте новый терминал со стандартным каталогом состояния (понадобится `jq`, а переменные удалённого подключения не должны быть заданы) и подставьте в `run_id` ID прошлого успешного запуска. Команда `kora setup --json` запустит сервис Codex или оставит работать уже запущенный (для Pi добавьте `--pi`). При ошибке на любом шаге цепочка остановится до отправки запроса и не закроет терминал, а токен уйдёт в `curl` через stdin, не попадая в аргументы процесса.

```sh
base="$HOME/.local/share/kora"
run_id="run_01J00000000000000000000001"
setup_json="$(kora setup --json)" &&
  KORA_URL="$(printf '%s\n' "$setup_json" | jq -er '.url')" &&
  KORA_TOKEN="$(sed -n 's/^KORA_TOKEN=//p' "$base/personal/credentials")" &&
  test -n "$KORA_TOKEN" &&
  export KORA_URL KORA_TOKEN &&
  printf 'Authorization: Bearer %s\n' "$KORA_TOKEN" | \
    curl -fsS -H @- "$KORA_URL/api/v1/namespaces/default/runs/$run_id/result"
```

В ответ должен прийти HTTP `200` с полями `run_id`, `graph_version_id`, `node_path`, `attempt_id`, `status`, `output`, `usage` и `usage_coverage`. Незавершённый или упавший запуск вернёт HTTP `409` (`API002`), а отсутствие права `transcripts` вернёт HTTP `403` (`API005`).

Список всех маршрутов и схем вашего работающего сервера можно получить из OpenAPI тем же способом через stdin.

```sh
printf 'Authorization: Bearer %s\n' "$KORA_TOKEN" | \
  curl -fsS -H @- "$KORA_URL/api/v1/openapi.json" | jq '.paths | keys'
```

Проверка `/healthz` и подписанные вебхуки `/api/v1/hooks/...` работают без bearer-токена. Для браузерной автоматизации без передачи токена в браузер отправьте `POST /api/v1/auth/login-links` с телом `{"destination":"session"}` или `{"namespace":"default","run_id":"run_..."}`, чтобы получить одноразовую ссылку `url` на 60 секунд.

## Асинхронный Python-клиент

`kora compile` разбирает объявления графа статически. CLI из Homebrew или APT использует собственный Python. Добавление CLI в `PATH` не устанавливает SDK в системный Python.

Чтобы работал `import kora`, установите официальный Python SDK в проект с Python 3.11 или новее командой `uv add kora-ai` или выполните `pip install kora-ai` в активном виртуальном окружении. Выберите этот же интерпретатор в IDE.

Если вы [установили Kora из исходников](./install.md), проверьте все четыре публичных имени корневого модуля интерпретатором этой установки. Успешная проверка ничего не выводит.

```sh
"$HOME/.local/share/kora/app/bin/python" -c 'from kora import Client, Graph, KoraClient, compile_graph'
```

Имя `kora.Client` указывает на асинхронный класс `KoraClient`. Ниже используется `uv run python`. Если вы установили SDK через pip, замените эту команду на `python` в активном окружении. Для приватного HTTPS CA передайте `ca_bundle=Path(os.environ["KORA_CA_BUNDLE"])`.

В том же терминале с заданными `KORA_URL`, `KORA_TOKEN` и `run_id` прочитайте сохранённый результат и обзор трассировки попытки.

```sh
uv run python - "$run_id" <<'PY'
import asyncio
import os
import sys

from kora import Client
from kora.client import TraceViews


async def main() -> None:
    namespace = os.environ.get("KORA_NAMESPACE", "default")
    async with Client(os.environ["KORA_URL"], os.environ["KORA_TOKEN"]) as client:
        saved = await client.get_run_result(namespace, sys.argv[1])
        trace = await client.attempt_trace(
            namespace, saved.response.run_id, saved.response.attempt_id
        )
        print(saved.response.status, saved.response.output)
        if trace.response.view == TraceViews.OUTLINE:
            print(trace.response.node_path, trace.response.request_state)


asyncio.run(main())
PY
```

В первой строке выведутся `succeeded` и словарь `output`, во второй — `classify` и `request_state`. Методы клиента возвращают типизированную модель Pydantic в `.response` и исходный проверенный словарь JSON в `.document`. Полный список методов клиента смотрите в [`src/kora/client/transport.py`](https://github.com/realkarych/kora/blob/master/src/kora/client/transport.py).

В VS Code наберите `client.`, чтобы увидеть доступные операции. Наведите курсор на метод, чтобы прочитать про его аргументы и ограничения. Импортируйте нужные имена из `kora.client` и поставьте точку после имени, чтобы выбрать значение из списка.

| Метод | Пример аргумента |
| --- | --- |
| `list_runs` | `status=RunStatuses.RUNNING` |
| `attempt_trace` | `view=TraceViews.OUTLINE` |
| `list_bound_inbox` | `status=BoundApprovalFilters.PENDING` |
| `get_artifact_lineage` | `direction=LineageDirections.UPSTREAM` |

Если при записи возникла ошибка `ClientError` и `error.outcome == Outcome.UNKNOWN`, проверьте состояние на сервере перед повтором. Запись могла пройти успешно. Импортируйте `ClientError` из `kora.errors`, а `Outcome` из `kora.client`.

Когда закончите работу с HTTP и Python в этом терминале, выполните `unset KORA_URL KORA_TOKEN` (или откройте новый терминал), прежде чем возвращаться к локальным командам CLI вроде `kora setup`, `kora up` или `kora demo --run`.

## Локальные stdio MCP-серверы

Скрипт `scripts/install_personal.sh` ставит `kora[mcp]` сразу, а релизные пакеты включают MCP на Apple silicon macOS и Linux (на Intel macOS пакет собирается без MCP, так как для этой архитектуры нет закреплённого `cryptography`). Настройте свой MCP-хост на запуск двух stdio-команд по абсолютному пути вашей установки (ниже показан путь сборки из исходников).

Возьмите `KORA_URL` из поля `url` команды `kora setup --json`. Из файла `credentials` того же профиля возьмите только `KORA_MCP_TOKEN` и передайте его каждому серверу через защищённое окружение.

```sh
"$HOME/.local/share/kora/app/bin/kora" mcp --server authoring
"$HOME/.local/share/kora/app/bin/kora" mcp --server operating
```

Держите `KORA_TOKEN`, каталог состояния и файл `credentials` вне рабочей папки и контекста агента. Первичный `KORA_MCP_TOKEN` позволяет только читать расписание через `kora_schedule` (`action="show"`), но не менять его.

- `authoring` компилирует, проверяет и публикует графы. Скомпилируйте `.py` через `kora_compile` и сохраните полученный JSON. Передайте его локальный путь в `kora_preflight` для [проверки до публикации](./releases.md). Для публикации используйте `kora_deploy`, для пробной версии — `kora_stage_candidate`. Эти три инструмента принимают также готовый YAML. Путь к файлу остаётся на машине автора. Версию по умолчанию меняет `kora_set_default`.
- `operating` отвечает за обнаружение и работу с запусками. Сначала вызовите `kora_session`, чтобы увидеть доступные `namespace`, затем используйте `kora_launchable_graphs`, `kora_trigger` и `kora_result`. Полный перечень инструментов и их схем ваш MCP-хост получает при подключении.

Оба MCP-сервера локально отклоняют дублирующиеся ключи JSON. В персональной установке вызов командных инструментов вроде `kora_inbox` вернёт `API001`.

На сервере `operating` оператор может передать событие в [ожидающий узел](./extensions.md) через `kora_signal_run`, найти квитанцию через `kora_actions` с полем `lookup` и [закрыть прерванную попытку](./runs.md) через `kora_resolve_run`. Для последнего вызова передайте `namespace`, `run_id`, `decision` (`retry` или `fail`) и `revision` из `kora_cancel` с `preview=true`. При необходимости укажите `attempt_id`.
