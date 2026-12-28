---
title: "Пять расширений в Personal"
description: "Отправьте событие опроса, ограничьте доступ к секрету, возобновите запуск, оцените результат и проверьте имитацию публикации."
sidebar: { label: "Расширения Personal" }
---

Запустите [Personal](./install.md) командой `kora up`. Выполняйте команды из корня репозитория с Python 3 и тем же каталогом состояния, что у сервиса. Для первого запуска используйте новую версию графа. Для [примера](https://github.com/realkarych/kora/tree/master/examples/personal-extensions) не нужны учётные данные внешних сервисов. Устанавливайте только доверенный код. Модули выполняются с правами локального пользователя сервиса.

## Установите три шага и модуль оценки

Компилятор статически читает граф. Каждый узел `node.step` и `node.evaluate` фиксирует SHA-256 одного файла Python. Сверьте напечатанные хеши с `graph.py`. Перед запуском исполнитель проверит содержимое установленного файла. При изменении модуля обновите хеш и опубликуйте новую версию графа.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
example=examples/personal-extensions
version=$(kora deploy "$example/graph.py" --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["graph_version_id"])')
for node in read write append check; do
  kora extensions install "$version" "$node" "$example/$node.py" --json
done
printf '%s' 'demo-only-token' | kora secrets set "$version" write token --json
```

Реальные значения передавайте из стандартного вывода менеджера секретов. Для ротации повторите установку под тем же именем. Personal хранит закрытые файлы в каталоге состояния. Значение под объявленным именем получает через stdin только выбранный узел указанной версии. Не помещайте секреты в код, параметры, аргументы команд, результаты или события. Область действия ограничивает передачу секрета. У локальной программы Python остаётся доступ к файлам пользователя сервиса.

Модули используют стандартную библиотеку, читают один JSON-запрос с полями `input`, `step_idempotency_key` и `secrets` и печатают один JSON-объект по схеме `output_schema`. Начальное значение в примере равно 40. Шаг `read_only` читает вход. Шаг `idempotent_write` проверяет токен и стабильный ключ и прибавляет единицу. В реальной интеграции нужно исключать повторные записи по этому ключу. Шаг `non_idempotent_write` прибавляет ещё единицу и запрещает автоматические повторы. Обе записи имитируются.

## Передайте событие триггера и возобновите тот же запуск

Для внешнего отправителя настройте [подписанные вебхуки](./webhooks.md) для графа `personal_extensions` с параметрами `{"value":40}`. Сначала выберите установленную версию по умолчанию. При локальном опросе доверенным процессом передайте один `kora.extensions.PollItem`, как показано ниже. Вызывающий процесс ведёт опрос и сохраняет курсор после приёма. Повтор с тем же отправителем, ключом доставки и данными возвращает исходную квитанцию. Для следующего запуска смените ключ доставки.

```sh
run_id=$(kora poll personal_extensions "$version" demo --json < "$example/item.json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["run_id"])')
kora events "$run_id" --json
```

Повторяйте команду просмотра событий, пока для `release` не появится `node.waiting`. Подписка `node.wait` сохраняется после `kora down` и `kora up`. Отсчёт 600 секунд продолжается и при остановленном сервисе. Отправьте событие до истечения срока. Его данные станут выходом узла. При неверном имени события или ошибке в данных ожидание продолжится. По тайм-ауту узел завершится с ошибкой. Для отмены выполните `kora cancel "$run_id"`.

```sh
printf '%s' '{"value":42}' | kora runs signal "$run_id" release confirmed --json
kora result "$run_id" --wait --json
kora actions "$run_id" --receipt
```

При `command_failed` проверьте события того же шага в `kora events`. Событие `wait.timed_out` означает, что срок истёк. Поздний сигнал вернёт `API006` и не возобновит ожидание.

Оператор также может вызвать `POST /api/v1/namespaces/default/runs/{run}/signal` с телом `{"node":"release","event":"confirmed","payload":{"value":42}}` или использовать `kora_signal_run` на MCP-сервере operating с теми же полями и дополнительными `namespace` и `run_id`.

## Проверьте оценку и пробную публикацию

Модуль оценки возвращает в `outcome` значение `pass` для 42 и `fail` для остальных чисел. Допустимы также `incomplete` и `error`. Это выходные данные. В примере публикуется любой вердикт.

Узел `node.publish` имитирует публикацию локально. Попробуйте адреса `github:reports`, `gitlab:reports`, `confluence:reports` или `telegram:reports` и повторите развёртывание и установку. Telegram возвращает `created`. Остальные адаптеры имитируют чтение результата и возвращают `reconciled`. Квитанция содержит `dry_run=true`. Внешних запросов нет. Скопируйте полученный `intent_digest` в команду поиска. Удаляйте локальные привязки только после завершения всех запусков, которые их используют.

```sh
kora actions "$run_id" --lookup "$intent_digest" --receipt
kora secrets remove "$version" write token
for node in read write append check; do
  kora extensions remove "$version" "$node"
done
```
