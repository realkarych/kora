---
title: "Публикация, закрепление версий и откат"
description: "Публикация версий без запуска, закрепление версии в trigger, откат версии по умолчанию и публикация из коммита Git."
sidebar: { label: "Релизы и откат" }
---

Допустим, вы поправили промпт в `$HOME/kora-tutorial/graph.py`, опубликовали версию `2` и заметили снижение качества. Разделение `deploy`, `trigger` и `set-default` позволяет сначала проверить схему новой версии, привязать запуски к точному `gv_` ID и сразу вернуть версию по умолчанию на `1`.

## Проверка до публикации

Запустите проверку в той установке, где планируете работать. Она не публикует версию, не меняет версию по умолчанию и не вызывает модель. В Team потребуется роль Editor.

```sh
cd "$HOME/kora-tutorial"
kora preflight graph.py --json
```

Проверьте `installation.valid`. Для совместимого графа код выхода равен 0. При несовместимости оба режима вывода возвращают 1 и показывают причины. Например, в `installation.errors` может быть указано, что нужный графу Codex недоступен.

Дальше посмотрите на `operator` (ваше право запускать графы), `account` (учётная запись графа) и `executor` (что известно об исполнителе). Для нового командного графа `requires_publication` означает, что учётную запись можно проверить после публикации. Статус `registration_only` подтверждает только регистрацию исполнителя. В личной установке `personal_unverified` означает, что проверка не запускала агента. При запуске сервер заново проверяет права.

## Публикация и проверка версии по умолчанию

Из каталога `$HOME/kora-tutorial` при работающем персональном сервисе (или с заданными `KORA_URL`, `KORA_TOKEN` и `KORA_NAMESPACE`) опубликуйте `graph.py` и прочитайте активную схему. Публикация компилирует Python статически и не обращается к модели.

```sh
cd "$HOME/kora-tutorial"
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora deploy graph.py --json
kora launchable-graphs classify_support --json
```

`kora deploy` также принимает скомпилированные `.json`, `.yaml` и `.yml`. Проверьте поля `graph_version_id`, `number` и `reused` в ответе. Новое определение графа или контракт исполнения создаёт следующую версию и делает её основной. Для уже известной пары ответ содержит `"reused": true`, а основная версия остаётся прежней.

Перед вычислением `ir_digest` Kora сортирует ключи всех объектов, включая вложенные. Перестановка полей JSON сохраняет версию. Порядок элементов массивов, значения и переданный `meta.source_digest` по-прежнему важны. Правка исходника Python может изменить этот хеш. Старые версии остаются доступны. После обновления повторная публикация ранее неотсортированного определения может один раз создать новую версию.

В выводе `kora launchable-graphs classify_support --json` проверьте `graph_version_id`, `number` и `params_schema` перед запуском.

## Закрепление версии при запуске

Сохраните проверенный `graph_version_id` в `gv_v1` и передайте его в `--graph-version`. Так параллельная публикация не подменит версию вашего запуска. Принятый запуск обращается к модели и тратит лимит подписки.

```sh
gv_v1="gv_01J00000000000000000000001"
kora trigger classify_support \
  --graph-version "$gv_v1" \
  --param 'message="My parcel arrived three days late."' \
  --wait --json
```

Без `--wait` команда сразу вернёт квитанцию принятия (`"outcome": "accepted"`, `"status": "pending"`), а результат можно проверить позже через `kora events` и `kora result`.

## Откат версии по умолчанию

Если вы опубликовали вторую версию (`gv_v2`) и хотите вернуть будущие незакреплённые запуски на `gv_v1`, укажите и целевую версию, и текущую ожидаемую версию по умолчанию.

```sh
gv_v1="gv_01J00000000000000000000001"
gv_v2="gv_01J00000000000000000000002"
kora set-default classify_support \
  --graph-version "$gv_v1" \
  --expected-graph-version "$gv_v2" \
  --json
kora launchable-graphs classify_support
```

Убедитесь, что `kora launchable-graphs classify_support` снова показывает версию `1` (`gv_v1`). Если кто-то уже успел сменить версию по умолчанию, Kora вернёт `409 API002`.

Откат меняет только будущие незакреплённые запуски (`kora trigger` без `--graph-version`, новые запуски по умолчанию из консоли и локальные вебхуки). Всё уже закреплённое не меняется.

- Ожидающие и активные запуски завершаются на версии `gv_`, записанной при принятии.
- [Повтор запроса с тем же ключом и параметрами](./runs.md#повтор-запроса-из-скрипта) возвращает квитанцию исходной версии.
- Явный вызов `--graph-version "$gv_v2"` продолжит запускать `gv_v2`, пока версия активна.
- Существующие [еженедельные расписания](./automation.md) сохраняют версию, указанную в `kora schedule set`.

## Публикация из проверенного коммита Git

Чтобы опубликовать файл строго из проверенного коммита без локальных правок, используйте [`examples/graph-from-git.sh`](https://github.com/realkarych/kora/blob/master/examples/graph-from-git.sh) из корня репозитория `kora`. Задайте в `REVIEWED_COMMIT` полный 40-символьный SHA в нижнем регистре. Скрипт читает файл напрямую из коммита, проверяет лимит 64 KiB, компилирует граф локально и сохраняет квитанцию рядом с SHA коммита.

```sh
cd "$HOME/src/kora"
REVIEWED_COMMIT="your-40-char-lowercase-sha"
(
  set -eu
  release="$(mktemp -d)"
  printf 'Private release files in %s\n' "$release"
  examples/graph-from-git.sh "$REVIEWED_COMMIT" \
    examples/support-topic/graph.py >"$release/graph.py"
  kora compile "$release/graph.py" --format json >"$release/graph.json"
  kora deploy "$release/graph.json" --json >"$release/$REVIEWED_COMMIT.json"
  cat "$release/$REVIEWED_COMMIT.json"
)
```

Kora записывает SHA-256 исходного файла в `meta.source_digest`, а сам коммит Git не хранит. Сохраните `$release` приватно, если нужна связка коммита и `graph_version_id`.

## Командные роли и защищённые графы

На командном сервере (см. [Работа в команде](./team.md)) **Editor** выполняет `kora deploy` и `kora set-default`, **Viewer** читает `kora launchable-graphs`, а **Operator** вызывает `kora trigger` после того, как **Admin** включит сервисный аккаунт графа.

Если владелец сервера защитил граф переменной `KORA_TEAM_GRAPH_PROTECTION`, прямой `deploy` изменённого промпта и прямой `set-default` вернут `403`. **Editor** проверяет текущую ревизию и регистрирует неизменяемого кандидата без смены рабочей версии.

```sh
kora candidates support_topic --namespace default --json
kora stage-candidate candidate.json --expected-revision 1 --json
```

Сверьте `mode` и `revision` в `kora candidates` до отправки, затем проверьте выданный `rc_` ID кандидата.
