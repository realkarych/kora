---
title: "Еженедельное расписание запусков"
description: "Создание, проверка, пауза и возобновление еженедельного расписания для закреплённой версии графа в Kora."
sidebar: { label: "Расписания" }
---

Чтобы проверенная версия `classify_support` сама запускалась каждую пятницу утром с фиксированными параметрами, привяжите еженедельное расписание к её `gv_` ID. Персональный сервис (`kora setup`, `kora up` или `kora api`) должен оставаться запущенным, чтобы планировщик сработал вовремя. Для запусков по HTTP-запросам смотрите [Локальные вебхуки](./webhooks.md).

## Создание расписания

В персональном режиме `schedule set`, `pause` и `resume` требуют CLI-токен оператора (`KORA_STATE_DIR` или пару `KORA_URL` и `KORA_TOKEN`). Первичный `KORA_MCP_TOKEN` умеет только читать расписание через `show`. Каждое срабатывание создаёт новый запуск и тратит лимит подписки, поэтому сначала проверьте граф вручную.

В любом терминале узнайте активный `graph_version_id`, сохраните его в `gv_id` и создайте расписание. Нужны все четыре обязательных флага (`--graph-version`, `--day` от `mon` до `sun`, 24-часовое `--time` и часовой пояс IANA в `--timezone`) плюс фиксированные `--param`.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora launchable-graphs classify_support --json
gv_id="gv_01J00000000000000000000001"
kora schedule set classify_support \
  --graph-version "$gv_id" \
  --day fri --time 09:00 --timezone Europe/Moscow \
  --param 'message="Weekly synthetic parcel delivery check."' \
  --json
```

Передавайте в `--param` данные без секретов, так как аргументы команды видны в списке процессов. Каждую пятницу в `09:00` по `Europe/Moscow` Kora отправит эти параметры в `$gv_id`.

Проверьте три поля в ответе JSON.

- `items[0].graph_version` совпадает с `$gv_id`.
- `items[0].paused` равно `false`.
- `items[0].next_fire_at` показывает ближайшее время запуска в UTC (`06:00:00.000000Z` для `09:00` по `Europe/Moscow`), а `items[0].last` равно `null` до первого запуска.

Публикация новой версии или смена версии по умолчанию не меняют `$gv_id` в расписании, пока вы не вызовете `kora schedule set` заново.

## Проверка последнего срабатывания

После наступления времени запуска посмотрите последний результат.

```sh
kora schedule show classify_support --json
```

В `items[0].last` проверьте `"outcome": "accepted"`, закреплённую `graph_version` и новый `run_id`. Если запуск заблокирован перекрытием или очередью, в `outcome` будет `"skipped"` или `"rejected"` с полем `reason`. Ход и ответ принятого запуска проверяйте через `kora events "$run_id"` и `kora result "$run_id" --json`.

## Пауза, обновление и возобновление

Поставьте расписание на паузу, чтобы остановить будущие запуски без удаления настроек. Уже принятые запуски завершатся как обычно.

```sh
kora schedule pause classify_support --json
```

Убедитесь, что `"paused": true` и `"next_fire_at": null`. Вызов `kora schedule set` на приостановленном расписании сохраняет новую версию, время или параметры и оставляет `"paused": true` до явного возобновления.

```sh
kora schedule resume classify_support --json
```

Убедитесь, что `"paused": false` и в `next_fire_at` появилась новая дата в UTC. Полный пример пятничного отчёта с CLI и MCP разобран в [`examples/friday-report/README.md`](https://github.com/realkarych/kora/blob/master/examples/friday-report/README.md).
