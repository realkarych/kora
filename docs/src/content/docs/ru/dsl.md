---
title: "Спецификация Python DSL"
description: "Найдите нужные имена в kora.graph, воспользуйтесь подсказками VS Code и проверьте импорты, лимиты, доступные виды графов и ошибки компиляции."
sidebar:
  label: "Python DSL"
---

Опишите граф в `graph.py` с помощью имён из `kora.graph`. Kora понимает ограниченный набор инструкций Python и компилирует их в JSON без импорта и запуска файла. Сервер проверяет полученный JSON — промежуточное представление графа (IR). Присланный код Python на сервере не выполняется.

Начните с [примера разметки обращений](./first-graph.md) или выберите задачу.

- [Схемы и модели Pydantic](./schemas.md) — как задать `params` и `output_schema` с помощью `BaseModel` или `Schema`
- [Узлы и встроенные операции](./nodes.md) — `node.agent`, `node.transform`, `node.command` и фиксированный `feedback_report`
- [Поток данных и ветвления](./data-flow.md) — как передавать данные через `Input`, выбирать ветку и объединять результаты
- [Повторы и подграфы](./retries.md) — как повторить один шаг через `Retry` или несколько через `@subgraph`

## Структура файла и статические ограничения

Исходный файл графа должен быть обычным файлом `.py` в кодировке UTF-8 без BOM, без нулевых байтов и без заголовка `# coding:`.

| Ограничение | Предел | Примечание |
| --- | --- | --- |
| Размер файла | 64 KiB (65 536 байт) | Проверяется до разбора |
| Токены Python | 1 024 токена | Имена, литералы, пунктуация, отступы и концы логических строк, без комментариев и пустых строк |
| Вложенность скобок | 16 уровней | Суммарная глубина `()`, `[]` и `{}` |
| Узлы персонального графа | 32 узла | Обёртка и все узлы тела подграфа, умноженные на `max_attempts` |
| Входные порты узла | От 1 до 32 портов | Обязательны для каждого узла в персональных графах |
| Настройки агента или операции | 64 KiB | Размер в каноническом JSON |

Инструкции верхнего уровня идут в строгом порядке.

1. Импорты вида `from ... import ...` без псевдонимов.
2. Необязательные классы `BaseModel`, а при импорте `subgraph` — необязательные функции `@subgraph`.
3. Одна синхронная функция без параметров с декоратором `@Graph(...)`, без аннотации возвращаемого типа или с `-> None`.

Парсер отклоняет управляющие конструкции Python (`if`, `for`, `while`, `try`), произвольные вызовы функций, строки с префиксами (`f"..."`, `r"..."`, `b"..."`) и обратные слеши экранирования в строковых литералах. Шаблонные маркеры вроде `{{` и `}}` в литералах запрещены. Используйте обычные строки в одинарных, двойных или тройных кавычках.

## <span id="разрешенные-импорты"></span>Разрешённые импорты

Импортируйте каждое имя из своего модуля. В [графе разметки обращений](./first-graph.md) нужны такие импорты Kora.

```python
from kora import Graph
from kora.graph import PARAMS, Input, Runtime, StructuredOutput, node
from kora.harness import Harness
```

Если вы используете офлайн-компилятор из исходников, [настройте Pylance](./install.md#офлайн-компилятор-на-macos-и-linux). В остальных случаях выполните в VS Code команду **Python: Select Interpreter** и выберите окружение с установленным пакетом `kora`. Наберите `from kora.graph import`, поставьте пробел и откройте подсказки со списком доступных имён. Для выбора шага наберите `node.`. Наберите `Input(`, и редактор покажет аргументы `name` и `source`. Наведите курсор на `Input` или `node.agent`, чтобы прочитать встроенную документацию (docstring).

У некоторых настроек есть фиксированный набор значений — перечисление. Наберите `Harness.`, чтобы увидеть варианты. Для персонального сервиса укажите `harness=Harness.CLAUDE`, `harness=Harness.CODEX` или `harness=Harness.PI`. Для параметров запуска используйте константу `PARAMS`. Свои имена, пути, промпты и условия пишите в кавычках. Проверьте весь граф командой `kora compile graph.py --format json`.

Компилятор принимает только имена из таблицы. На каждый модуль допускается одна инструкция `from` с полным именем модуля. Длинный список можно заключить в скобки. Псевдонимы, повторяющиеся имена и импорт через `*` запрещены. Указывайте настройки прямо в вызове, которому они нужны.

| Модуль | Разрешённые имена | Когда требуются |
| --- | --- | --- |
| `kora` | `Graph` | Для декоратора функции графа `@Graph(...)` |
| `kora` | `harness` | Для вызовов с именем модуля, например `harness.Codex(...)` |
| `kora.graph` | `Graph`, `graph` | Тот же декоратор. Используйте импортированное имя, например `@graph(...)` в [примере с CI](./ci-tutorial.md). |
| `kora.graph` | `node`, `Runtime` | В каждом графе |
| `kora.graph` | `Input`, `PARAMS`, `StructuredOutput` | Для передачи данных и именования выходов. Если опустить `outputs`, агенты в персональных графах и в графах с Inbox используют выход `.summary`. |
| `kora.graph` | `select`, `optional`, `branch`, `Case` | Для выбора полей и ветвления |
| `kora.graph` | `Project`, `Copy`, `Constant`, `Coalesce`, `Merge`, `MergeMode`, `CompareSets`, `PickWinner` | Для подготовки, объединения и сравнения результатов |
| `kora.graph` | `subgraph`, `FAIL_ATTEMPT`, `Export` | Для повтора подграфа и возврата результата |
| `kora.graph` | `Schema`, `Property`, `Dependency`, `JsonType` | Для явного описания схемы JSON |
| `kora.graph` | `CheckRule` | Для проверки цитаты перед отправкой в Inbox |
| `kora.graph` | `Vcs`, `VcsRef`, `approval`, `ApprovalChannel`, `OnExpiry`, `ApprovalTarget`, `ApprovalBindings` | Для подтверждения изменений в Git и отбора кандидатов |
| `kora.graph` | `Harness` | Также доступно из `kora.harness` |
| `kora.harness` | `Harness`, `Codex`, `Claude`, `Pi` | Для выбора и настройки агента |
| `kora.harness` | `GPT_5_4`, `GPT_6_SOL`, `CLAUDE_SONNET_5_5`, `LOW`, `MEDIUM`, `HIGH`, `XHIGH` | Необязательные константы модели и уровня усилий |
| `kora.policy` | `Retry`, `RetryOn`, `TriggerRule` | Для повтора шага или слияния веток |
| `pydantic` | `BaseModel`, `Field`, `ConfigDict` | По необходимости, импортируйте только используемое |
| `typing` | `Literal`, `Optional` | По необходимости, импортируйте только используемое |

## Декоратор графа и идентификаторы

Декоратор `@Graph(...)` принимает только явные именованные аргументы.

| Профиль или форма | Обязательные аргументы | Необязательные аргументы |
| --- | --- | --- |
| Персональные графы и командные графы без инструментов | `namespace`, `runtime=Runtime.LOCAL` | `params` |
| Цепочка с CLI-подтверждением (`walking-skeleton`, локальный Git) | `namespace`, `repo`, `rev`, `runtime=Runtime.LOCAL`, `vcs=Vcs.GIT` | Нет |
| Отбор кандидатов (`sql_orders`) | `namespace`, `repo`, `rev`, `runtime=Runtime.LOCAL`, `vcs=Vcs.GIT` | `params` |

Имя функции графа, `namespace`, идентификаторы узлов, имена портов и имена `@subgraph` подчиняются правилу `NodeId` `^[a-z][a-z0-9_]{0,63}$`. Идентификаторы узлов и локальные переменные должны быть уникальны в своей области видимости. Зарезервированные имена (`approval`, `graph`, `node`, `__debug__`, импортированные символы и имена объявленных моделей или подграфов) нельзя повторно использовать для переменных, классов или функции графа.

## <span id="поддерживаемые-формы-по-профилям-развертывания"></span>Поддерживаемые формы по профилям развёртывания

`kora compile` статически проверяет объявление. Сверьте поддержку через `kora preflight` на нужной установке. Столбец Team относится к `kora worker --runtime local`. Для Docker предусмотрен отдельный профиль с одним агентом.

| Форма | Личный | Командный | Пример |
| --- | --- | --- | --- |
| [Агент с зарегистрированным проектом](./coding.md) | Да | Да | [`local-coding`](https://github.com/realkarych/kora/blob/master/examples/local-coding/graph.py) |
| Один агент без проекта | Claude Code, Codex или Pi | Claude Code, Codex или Pi | [`feedback`](https://github.com/realkarych/kora/blob/master/examples/feedback/graph.py), [`support-topic`](https://github.com/realkarych/kora/blob/master/examples/support-topic/graph.py) |
| Общий DAG (`agent`, `transform`, `branch`, `retry`, `@subgraph`) | Да | Да | [Руководство по многошаговому графу](./graphs.md) |
| Фиксированные формы `feedback_report` (рейтинг, ветвление, сравнение двух агентов) | Да | Да | [`weekly-report`](https://github.com/realkarych/kora/blob/master/examples/weekly-report/graph.py), [`match-request`](https://github.com/realkarych/kora/blob/master/examples/match-request/graph.py), [`compare-matches`](https://github.com/realkarych/kora/blob/master/examples/compare-matches/graph.py) |
| Последовательная цепочка из двух агентов | Да | Да | [`ci-triage`](https://github.com/realkarych/kora/blob/master/examples/ci-triage/graph.py) |
| Двухшаговая проверка в Inbox (`node.human_input`) | Нет | Да | [`review`](https://github.com/realkarych/kora/blob/master/examples/review/graph.py) |
| Детерминированные шаги, ожидание события, оценка и пробная публикация | Да | Нет | [Расширения Personal](./extensions.md) |
| Проверка цитаты перед Inbox (`node.check` + `node.human_input`) | Нет | Только стенд с записанными ответами Codex | [`checked-review`](https://github.com/realkarych/kora/blob/master/examples/checked-review/graph.py) |
| Цепочка с CLI-подтверждением (`approval(channel=ApprovalChannel.CLI)` + `check.after(prepare)`) | Нет | Нет в базовом `serve-team` | [`walking-skeleton`](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py), [`live-claude-local-git`](https://github.com/realkarych/kora/blob/master/examples/live-claude-local-git/graph.py) |
| Отбор кандидатов с VCS-подтверждением черновика PR | Нет | Нет (только проверка авторского IR) | [`sql_orders`](https://github.com/realkarych/kora/blob/master/examples/sql_orders/graph.py) |

### Ручной ввод, подтверждение и отбор кандидатов

В графах с проверкой в Inbox агент использует выход по умолчанию `.summary`. В графах с подтверждением изменений Git выходы нужно объявлять явно. Если агент возвращает только сводку, как в `walking-skeleton`, укажите `outputs=[StructuredOutput("summary")]`. Если он создаёт коммит, укажите в выходах `VcsRef("change")`.

- `node.human_input("review", result=agent_var, question="...")` завершает двухшаговый командный граф с очередью Inbox. Задайте непустой вопрос длиной до 512 печатных символов. Если за час никто не ответит, шаг завершится ошибкой. В графе `support_topic` на тестовом стенде с записанными ответами Codex есть дополнительный шаг `node.check` с аргументами `rule=CheckRule.QUOTE_IN_INPUT`, `source="data.message"` и `quote="answer.quote"`. Результат проверки передаётся в Inbox через `evidence=proof.report`. См. [командные развёртывания](./team.md).
- Для подтверждения изменений Git укажите `repo`, `rev` и `vcs=Vcs.GIT` в `@Graph`. В примерах с CLI агенту задают `harness=Harness.CLAUDE`. Вызов `check.after(prepare)` запускает проверку после агента. В `approval(...)` указывают `channel=ApprovalChannel.CLI` и `on_expiry=OnExpiry.FAIL`. В `live-claude-local-git` агент объявляет `outputs=[VcsRef("change")]`. Подтверждение получает `inputs=[Input("change", prepare.change), Input("gate", check)]`. Аргумент `binds=ApprovalBindings(vcs_ref=ApprovalTarget.CHANGE, gate_digests=["inputs.gate"])` связывает решение с конкретным коммитом и результатом проверки.
- В `examples/sql_orders/graph.py` агенты Claude работают параллельно. Каждый объявляет `outputs=[VcsRef("change"), StructuredOutput("summary")]`. Отдельная команда измеряет производительность каждого варианта, затем ещё одна выбирает победителя. Для подтверждения черновика укажите `channel=ApprovalChannel.VCS`, `draft=True` и `ApprovalBindings` с `vcs_ref=ApprovalTarget.WINNER_CHANGE` для выбранного изменения и ссылками на все три проверки. См. [примеры](./examples.md).

## Команда компиляции и структура IR

Для компиляции графа в JSON IR обязательно передайте флаг `--format json`.

```sh
kora compile graph.py --format json
```

Код возврата `0` выводит канонический JSON IR в stdout. Код `1` печатает структурированные ошибки валидации в stderr. Код `2` означает ошибку аргументов CLI. Команды `kora deploy graph.py` и `kora run graph.py` вызывают тот же локальный компилятор перед отправкой JSON IR на сервер.

В отдельном скрипте Python импортируйте `compile_graph` из `kora` и передайте путь к графу в виде `Path`. Функция возвращает `CompiledGraph` при успехе или `CompileFindings` при ошибках в графе. Оба типа доступны из `kora.graph`. Если проверку не удалось завершить, функция вызывает исключение `CompileIncomplete` из `kora.errors`.

Для импорта в Python [проверьте SDK в выбранном интерпретаторе](./integrations.md). CLI компилирует граф и без пакета `kora` в среде редактора.

Собранный документ IR имеет фиксированные пути верхнего уровня.

- Поле `ir_version` равно `"1.0"`, а `meta.source_digest` хранит SHA-256 исходных байтов файла `.py`.
- Раздел `type_contracts` перечисляет встроенные контракты артефактов графа (`AgentSession`, `StructuredOutput`, `CommandResult`, `VcsRef`).
- Поля `graph.id`, `graph.namespace`, `graph.params` и `graph.triggers` (`[{"kind": "manual"}]`) описывают метаданные графа.
- В `graph.nodes.<node_id>` хранятся `kind`, `source`, `inputs`, `outputs`, `config`, а при наличии также `depends_on`, `trigger_rule`, `retry` и `attempt_invariant`.
- В `graph.subgraphs.<body_id>` попадают скомпилированные тела `@subgraph`.
- Раздел `runtime` содержит `{"runtime": "local", "vcs": "git"}` и блок `approval_channels` для графов отбора кандидатов.

В скомпилированном IR поле `source.file` всегда равно `"<source>"` с сохранением исходных номеров строк, поэтому одинаковый исходный код дает одинаковый хеш IR независимо от имени файла. Локальная диагностика `kora compile` подставляет безопасное имя файла `.py` без пути к каталогу (до 128 символов из ASCII-букв, цифр, точек, подчеркиваний и дефисов без `..`).

## Частые коды диагностики

Обе команды `kora compile` и `kora deploy` возвращают структурированные коды с номером строки или путем в IR.

| Код | Причина | Как исправить |
| --- | --- | --- |
| `DSL002` | Повторяющийся ID узла в фиксированных формах или формах с подтверждением | Задайте каждому узлу уникальный ID в нижнем регистре |
| `DSL003` | Неверный вход, порт, путь, настройка повтора, связь подграфа, цикл или недопустимое сочетание с `tools=False` | Проверьте `inputs=[Input("data", PARAMS)]` или `Input("draft", first.summary)`, устраните циклы и используйте `tools=False` только на временных шагах Codex или Pi (для Pi с именем `model` без префикса) |
| `DSL011` | Неподдерживаемый именованный аргумент в узле | Сверьте имя с подсказкой и уберите `retry` у фиксированного `feedback_report` |
| `DSL016` | Неизвестный аргумент декоратора графа.  Превышен лимит размера файла, 1 024 токенов или вложенности, ошибка синтаксиса, импорта или Pydantic | Проверьте импорты, сократите схемы с помощью `BaseModel`, уберите экранирование и неподдерживаемые типы |
| `IR018` | Сервис не поддерживает указанный у агента `harness` | В Personal добавьте указанный клиент в `PATH` или задайте путь к нему и перезапустите сервис. В Team проверьте закреплённый клиент. |
| `IR022` | Ошибка во встроенной JSON Schema или неразрешённая ссылка `$ref` | Исправьте ключевые слова схемы и оставьте только локальные ссылки |
| `IR028` | Несовместимый профиль развёртывания, несовпадение типов или запрещённая политика | Уберите политики инструментов у персональных агентов, задавайте `tools` только для Codex или Pi в Personal, а `tools=False` только в шагах с временным каталогом, ограничьте темы `feedback_report` или выберите подходящий профиль |
