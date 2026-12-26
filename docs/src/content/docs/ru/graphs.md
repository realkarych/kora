---
title: "Соберите многошаговый граф"
description: "Создайте, скомпилируйте, запустите и разберите пятишаговый граф route_ticket в локальном сервисе Kora."
sidebar:
  label: "Многошаговые графы"
---

Когда приходит новое обращение клиента, его нужно сравнить с открытыми тикетами и решить, привязать к одному из них или отправить на проверку. В пятишаговом графе `route_ticket` агент читает тикеты и предлагает подходящие ID, а Kora проверяет их количество, пропускает лишнюю ветку и собирает итоговое решение.

Граф сохраняет рекомендацию (`link` или `review`) только внутри Kora и не меняет внешние тикеты.

## Создайте файл графа

Создайте каталог для проекта и сохраните `graph.py`.

```sh
mkdir -p route-ticket && cd route-ticket
```

```python title="graph.py"
from kora.dsl import (
    PARAMS,
    Coalesce,
    Constant,
    Harness,
    Input,
    Project,
    Runtime,
    StructuredOutput,
    TriggerRule,
    branch,
    graph,
    node,
    optional,
    select,
)
from pydantic import BaseModel


class Matches(BaseModel):
    ids: list[str]


class Decision(BaseModel):
    action: str


@graph(namespace="default", runtime=Runtime.LOCAL)
def route_ticket() -> None:
    search = node.agent(
        "search",
        harness=Harness.CODEX,
        prompt="Find all matching ticket IDs.",
        inputs=[Input("tickets", select(PARAMS, "tickets"))],
        outputs=[StructuredOutput("matches")],
        output_schema=Matches,
    )
    link = node.transform(
        "link",
        op=Project([Constant("action", "link")]),
        inputs=[Input("matches", search.port)],
        output_schema=Decision,
    )
    review = node.transform(
        "review",
        op=Project([Constant("action", "review")]),
        inputs=[Input("matches", search.port)],
        output_schema=Decision,
    )
    branch(
        "choose",
        inputs=[Input("candidate", search.port)],
        when="size(inputs.candidate.ids) == 1",
        then=link,
        otherwise=review,
    )
    _audit = node.transform(
        "audit",
        op=Project([Coalesce("action", ["a.action", "b.action"])]),
        trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS,
        inputs=[Input("a", optional(link.output)), Input("b", optional(review.output))],
        output_schema=Decision,
    )
```

Если локальный сервис запущен с Pi (`kora setup --pi`), замените `harness=Harness.CODEX` на `harness=Harness.PI`. Поле `harness` у всех агентов графа должно совпадать с агентом, запущенным на сервисе (Codex или Pi).

### Как связаны пять шагов

- `search` — единственный агент. Через `Input("tickets", select(PARAMS, "tickets"))` он получает только поле `tickets`. `StructuredOutput("matches")` задаёт имя выхода. Дальше к списку совпадений `{"ids": [...]}` можно обратиться через `search.port`.
- `choose` — ветвление CEL, которое без вызова модели проверяет `size(inputs.candidate.ids) == 1` на выходе `search.port`.
- `link` и `review` задают значение `action` с помощью `Project` и `Constant`. Kora выполняет выбранный шаг, а второй переводит в `skipped` без попыток и расхода токенов.
- `audit` объединяет ветки с помощью `trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS` и входов `optional(...)`. `Coalesce` берёт `action` из единственной выполненной ветки. Если данных нет или пришли оба входа, шаг завершится ошибкой.

Подробный справочник по операциям и ветвлениям смотрите в [Узлах](./nodes.md) и [Потоке данных](./data-flow.md).

## Скомпилируйте локально

Скомпилируйте `graph.py` до запуска. Kora разбирает Python статически, не выполняет код и не обращается к модели.

```sh
kora compile graph.py --format json >graph.json
```

Код возврата `0` подтверждает корректность импортов, схем, портов, синтаксиса CEL, целей ветвления и слияния. Откройте `graph.nodes` в `graph.json`, чтобы увидеть `search`, `choose`, `link`, `review` и `audit`.

## Запустите на синтетических тикетах

Каждый новый `kora run` обращается к Codex или Pi и расходует квоту вашей подписки. Сначала выполните `kora setup` (или `kora setup --pi` для Pi). Если сервис уже запущен с тем же агентом (Codex или Pi), `kora setup` оставляет его работать без перезапуска. Чтобы переключиться между Codex и Pi, сначала остановите его командой `kora down` или выделите отдельные `--state-dir` и порт.

```sh
kora run graph.py --json \
  --idempotency-key route-single-001 \
  --param 'tickets={
    "incoming": "My parcel never arrived",
    "open": [
      {"id": "T-101", "summary": "Missing parcel delivery"},
      {"id": "T-102", "summary": "Duplicate invoice charge"}
    ]
  }'
```

Когда `search` возвращает `{"ids": ["T-101"]}`, узел `choose` выбирает `link`, пропускает `review`, а `audit` выдаёт итоговый ответ.

```json
{"action": "link"}
```

![Запуск route_ticket, где choose выбрал link, пропустил review и завершился на audit.](../../../../public/screens/nodes-light.png)

Теперь передайте неоднозначное обращение, подходящее к двум открытым тикетам, указав новый ключ идемпотентности.

```sh
kora run graph.py --json \
  --idempotency-key route-multi-001 \
  --param 'tickets={
    "incoming": "Charged twice on my invoice",
    "open": [
      {"id": "T-201", "summary": "Duplicate card charge"},
      {"id": "T-202", "summary": "Invoice billed twice"}
    ]
  }'
```

Когда `search` возвращает два ID (`["T-201", "T-202"]`) или пустой список (`[]`), узел `choose` выбирает `review`, пропускает `link`, а `audit` возвращает `{"action": "review"}`.

Успешный статус подтверждает только соблюдение схем и правил маршрутизации. Модель всё равно может пропустить дубликат или добавить лишний ID, и `choose` пойдёт по полученному от `search` списку. При неверном решении проверяйте сохранённый ответ `search`.

## Проверьте запуск

Скопируйте `run_id` из вывода `kora run --json` и просмотрите события, результат и расход. Чтение сохранённых запусков подписку не расходует.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora events run_ID
kora result run_ID --json
kora cost run_ID
kora open run_ID
```

В `kora events run_ID` найдите событие `branch.selected` для `choose`, чтобы проверить выбранный путь и убедиться в отсутствии попыток на пропущенном шаге. Финальный шаг `audit` — встроенная трансформация без вызова модели, поэтому для просмотра промпта передайте `att_...` шага `search` из `kora events run_ID` в команду `kora trace run_ID --attempt att_ID --view prompt`.

Дополнительные команды разбора описаны в [Запусках, стоимости и трассировках](./runs.md) и [Веб-консоли](./console.md), разбор `artifact_invalid` и `cel_bound_exceeded` — в [Устранении неполадок](./troubleshoot.md), а полная спецификация языка — в [Python DSL](./dsl.md).
