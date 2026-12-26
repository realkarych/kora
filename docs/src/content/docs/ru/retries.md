---
title: "Повторы шагов и ограниченные подграфы"
description: "Настройка политики retry для отдельных шагов и ограниченных циклов @subgraph в персональных графах Kora."
sidebar:
  label: "Повторы и подграфы"
---

В персональных графах Kora есть два ограниченных механизма повторения. Политика `retry` на узле повторяет один упавший шаг с исходными входами. Тело `@subgraph` повторяет связку из нескольких шагов (например, черновик и проверку) до трех итераций, выполняя инвариантные шаги подготовки только на первой итерации.

## Повторы отдельных шагов

По умолчанию каждый персональный узел `node.agent`, `node.transform` и `node.command(..., op=...)` выполняется один раз. Передайте литеральный словарь `retry`, чтобы разрешить до трех попыток.

```python
triage = node.agent(
    "triage",
    harness="codex",
    prompt="Classify the support messages.",
    inputs={"data": "$params"},
    output_schema=Report,
    retry={"max_attempts": 2, "retry_on": ["artifact_invalid"]},
)
```

| Поле | Обязательно | Допустимые значения | По умолчанию |
| --- | --- | --- | --- |
| `max_attempts` | Да | Целое число `1`, `2` или `3` (включая первую попытку) | `1`, если `retry` не задан |
| `retry_on` | Нет | Список уникальных классов из `attempt_failed`, `artifact_invalid`, `timeout`, `harness_error`, `command_failed` | `["attempt_failed", "artifact_invalid", "timeout", "harness_error"]` |

Основные правила для повторов шага.

- Выбирать можно только из этих пяти классов ошибок. Неповторяемые классы вроде `provider_limited`, `cancelled` и `config_error` отклоняются компилятором (`DSL003`) и сразу останавливают шаг при выполнении.
- Дополнительные ключи вроде `predicate` или `strategy` отклоняются с кодом `DSL003`.
- При подходящем сбое Kora дожидается завершения процесса предыдущей попытки и перезапускает только этот шаг с исходными входами. Последующие узлы ждут успешного результата.
- Ошибка `artifact_invalid` возникает только при нарушении `output_schema`. Валидный JSON с неверной меткой считается успешным и повтор не запускает.
- Повторная отправка запроса с тем же `--idempotency-key` возвращает тот же запуск даже после исчерпания попыток.
- Узлы `branch` не поддерживают `retry`. Фиксированная команда `cmd=["python", "-m", "kora.standalone.feedback_report"]` тоже отклоняет любой `retry`, даже `max_attempts=1` (`DSL011` при компиляции, `IR028` при развертывании готового IR), а агенты в `compare_matches` должны оставаться на одной попытке.

## Ограниченные подграфы

Используйте `@subgraph` вместе с `node.subgraph(...)`, когда один шаг готовит черновик, а следующий решает, принять его или повторить связку заново. В примере ниже `seed` выполняется один раз на первой итерации, а `draft` и `check` повторяются до двух раз, пока `check.ok` не станет `true`.

```python title="graph.py"
from kora import branch, graph, node, subgraph
from pydantic import BaseModel


class Note(BaseModel):
    text: str


class Decision(BaseModel):
    ok: bool


@subgraph
def refine_body():
    seed = node.agent(
        "seed",
        harness="codex",
        prompt="Extract the key facts from the input.",
        inputs={"data": "$params"},
        output_schema=Note,
        attempt_invariant=True,
    )
    draft = node.agent(
        "draft",
        harness="codex",
        prompt="Write a concise summary from the extracted facts.",
        inputs={"facts": seed.summary},
        output_schema=Note,
    )
    check = node.agent(
        "check",
        harness="codex",
        prompt="Return ok=true only when the draft covers every extracted fact.",
        inputs={"draft": draft.summary},
        output_schema=Decision,
    )
    branch(
        "gate",
        inputs={"check": check.summary},
        when="inputs.check.ok",
        then=accept,
        otherwise="$fail_attempt",
    )
    accept = node.transform(
        "accept",
        op="project",
        inputs={"note": draft.summary},
        spec={"text": "note.text"},
        output_schema=Note,
    )
    return {"result": accept.output}


@graph(namespace="default", runtime="local")
def refine_workflow():
    refined = node.subgraph("refine", body=refine_body, max_attempts=2)
    publish = node.agent(
        "publish",
        harness="codex",
        prompt="Format the approved summary for publication.",
        inputs={"note": refined.result},
        output_schema=Note,
    )
```

### Синтаксис и ограничения подграфа

- Импортируйте `subgraph` из `kora`. Объявляйте `@subgraph` на функции без параметров и без аннотации возвращаемого типа выше `@graph(...)`.
- Вызывайте каждое объявленное тело `@subgraph` ровно один раз через `var = node.subgraph("node_id", body=body_fn, max_attempts=N)` с целым `max_attempts` от `1` до `3`. Вложенные подграфы, рекурсия и циклы запрещены.
- Во внешнем графе не должно быть вызовов `branch(...)`, если используется `@subgraph`.
- Внутри тела объявите ровно одно бинарное ветвление `branch(...)` с одним полным входом `StructuredOutput` (без `select(...)`). Одна ветка должна вести в `"$fail_attempt"`, вторая — в локальный узел на пути к возвращаемому результату.
- Завершите тело инструкцией `return {"<port>": producer.port}`, возвращающей один полный структурированный выход финального узла успешной ветки (без `select(...)` и `optional(...)`). Снаружи обращайтесь к нему как `refined.<port>`.
- Флаг `attempt_invariant=True` допускается только на агентах и трансформациях внутри `@subgraph`. Инвариантный шаг может зависеть только от `"$params"` и других инвариантов и должен завершаться до ветвления. Kora запускает его один раз на первой итерации и переиспользует сохраненный артефакт на следующих.
- Каждая следующая итерация начинается заново. Вторая итерация `draft` не получает неявной копии отклоненного черновика или результата `check`. При этом `retry` на отдельном узле внутри тела можно сочетать с `max_attempts` обертки.

## Лимиты развертывания и расход

- **Только персональный профиль.** Политики `retry` и циклы `@subgraph` работают в персональных сервисах Codex и Pi и отклоняются в командных установках (`IR028`).
- **Лимит развернутых узлов.** Сумма узлов внешнего графа и количества узлов каждого тела подграфа, умноженного на его `max_attempts`, не должна превышать `32`. В примере `refine_workflow` выше `2` внешних узла и `5 * 2` слотов тела дают `12` узлов.
- **Учет токенов и бюджет.** Каждая неудачная, повторная или отброшенная попытка расходует лимит подписки и попадает в `kora cost run_ID --json`. Команда `kora result run_ID --json` показывает расход успешных попыток. Персональный сервис отклоняет `runtime.limits.budget_usd` (`API003` и `IR028`), поэтому `max_attempts` ограничивает только число повторов без денежного порога.

## События, пути узлов и происхождение артефактов

Просматривайте повторы и итерации через [команды истории запусков](./runs.md).

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora events run_ID --json
kora cost run_ID --json
kora artifacts run_ID
```

- **Повторы шагов** видны в `kora events run_ID --json` как цепочка `node.queued`, `attempt.failed` (с причиной вроде `artifact_invalid`) и новый `node.queued` с новым идентификатором `att_...`. В `kora cost run_ID --json` каждая попытка отображается с номером и статусом. При слиянии веток Kora указывает успешную попытку как источник артефакта.
- **Пути узлов подграфа** записываются в формате `<обертка>@<итерация>.<шаг>`, например `refine@1.seed`, `refine@1.draft`, `refine@1.check`, `refine@2.draft` и `refine@2.accept`. Шаг с `attempt_invariant=True` выполняется только под путем `@1.<шаг>`.
- **Неудачные итерации** пишут `branch.selected` со значением `"$fail_attempt"`, переводят невыполненный шаг принятия в этой итерации в статус `cancelled` и запускают следующую итерацию. Если исчерпаны все итерации, Kora записывает `subgraph.exhausted` для `refine`, завершает запуск с причиной `attempt_failed` и помечает `publish` как `upstream_failed`.
- **Lineage и трассировка.** Команда `kora lineage art_ID --direction upstream` для выхода `refine@2.draft` показывает связь `reused_invariant`, указывающую на артефакт `refine@1.seed`. Команда `kora trace run_ID --attempt att_ID --view prompt` включает поле `subgraph_attempt` и разрешенные входы конкретной итерации.
