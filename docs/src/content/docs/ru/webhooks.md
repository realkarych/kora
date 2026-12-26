---
title: "Приём подписанных локальных вебхуков"
description: "Запуск локального HTTPS-сервера Kora с ключами вебхуков, отправка подписанного запроса Standard Webhooks и управление привязкой."
sidebar: { label: "Локальные вебхуки" }
---

Чтобы локальный скрипт запускал текущую версию по умолчанию `classify_support` по HTTPS без передачи ему bearer-токена, включите вебхуки на ручном `kora api`. Ключ вебхука даёт право только на запуск одной привязки и не открывает результаты, события или детали схемы.

## Запуск kora api с HTTPS и папкой ключей

Для локальных вебхуков нужны HTTPS на `127.0.0.1` с фиксированным ненулевым `--port`, TLS-сертификат и незашифрованный ключ для `127.0.0.1`, приватная папка (`0700`) вне Git для `KORA_API_WEBHOOK_SECRETS` и Python 3.9 или новее в `PATH` для скриптов ниже. Если порт `8000` занят `kora up`, сначала остановите его командой `kora down`.

В Терминале 1 выполните этот блок в скобках в интерактивной оболочке с управлением заданиями, чтобы `exec` сделал `kora api` лидером группы процессов (`PID = PGID`). Подставьте свои пути в `cert_file` и `key_file`. В блоке указаны путь к бинарнику из сборки из исходников (`"$base/app/bin/kora"`) и расположение Codex после `kora install-agent codex` (`"$base/codex/0.179.0/codex"`). При установке из пакета замените `"$base/app/bin/kora"` на `kora` или абсолютный путь к установленной `kora`.

```sh
cert_file="/path/to/cert.pem"
key_file="/path/to/key.pem"
(
  set -eu
  umask 077
  base="$HOME/.local/share/kora"
  mkdir -p -m 700 "$base/manual" "$base/webhook-keys"
  cd "$base/manual"
  if [ -s credentials ]; then
    output="$(mktemp ./startup.XXXXXX)"
  else
    output="credentials"
  fi
  KORA_PERSONAL_CODEX="$base/codex/0.179.0/codex" \
    KORA_API_CONSOLE=1 \
    KORA_API_HTTPS_ORIGIN=https://127.0.0.1:8000 \
    KORA_API_TLS_CERT_FILE="$cert_file" \
    KORA_API_TLS_KEY_FILE="$key_file" \
    KORA_API_WEBHOOK_SECRETS="$base/webhook-keys" \
    exec "$base/app/bin/kora" api --port 8000 >"$output"
)
```

Дождитесь записи `api.serving_bound` в stderr. Если первый запуск сорвался до записи токенов, пустой `credentials` пересоздастся при следующей попытке. Когда `credentials` уже непустой, повторные старты пишут в новый `startup.*` и не трогают `credentials`.

## Создание привязки и ключа подписи

В Терминале 2 подключитесь к HTTPS-серверу (укажите `KORA_CA_BUNDLE`, если сертификат выдан собственным CA), опубликуйте `$HOME/kora-tutorial/graph.py` в каталог `$base/manual` и создайте привязку `inbox_events`. Имена графа и триггера содержат от 1 до 64 строчных ASCII-букв, цифр или подчёркиваний и начинаются с буквы.

```sh
base="$HOME/.local/share/kora"
export KORA_URL=https://127.0.0.1:8000 KORA_NAMESPACE=default
export KORA_TOKEN="$(sed -n 's/^KORA_TOKEN=//p' "$base/manual/credentials")"
export KORA_CA_BUNDLE=/path/to/ca.pem
kora deploy "$HOME/kora-tutorial/graph.py" --json
kora webhook set classify_support inbox_events --json
```

Команда `kora webhook set --json` возвращает запись привязки.

```json
{
  "items": [
    {
      "name": "inbox_events",
      "binding_id": "01J00000000000000000000001",
      "paused": false
    }
  ]
}
```

Подставьте свой `binding_id` в `binding` и один раз создайте ключ `WEBHOOK_<binding_id>` внутри `$base/webhook-keys` (вне Git) с правами `0600`. Режим `"xb"` не даст перезаписать существующий ключ. Храните файл вне Git и логов.

```sh
binding="01J00000000000000000000001"
key="$base/webhook-keys/WEBHOOK_$binding"
(
  umask 077
  python3 - "$key" <<'PY'
import base64, secrets, sys

with open(sys.argv[1], "xb") as file:
    file.write(b"whsec_" + base64.b64encode(secrets.token_bytes(32)))
PY
)
```

## Отправка подписанного запроса и проверка повтора

Из Терминала 2 подпишите и отправьте JSON-параметры на `/api/v1/hooks/default/classify_support/inbox_events` с заголовками Standard Webhooks (`webhook-id`, `webhook-timestamp` в окне 5 минут и `webhook-signature`). Первая принятая доставка запускает граф и тратит лимит подписки.

```sh
python3 - "$key" <<'PY'
import base64, hmac, http.client, os, ssl, sys, time
from pathlib import Path

key = base64.b64decode(Path(sys.argv[1]).read_bytes().removeprefix(b"whsec_"))
body = b'{"message":"My parcel arrived three days late."}'
delivery = "inbox-001"
stamp = str(int(time.time()))
signed = f"{delivery}.{stamp}.".encode() + body
signature = base64.b64encode(hmac.digest(key, signed, "sha256")).decode()
tls = ssl.create_default_context(cafile=os.getenv("KORA_CA_BUNDLE"))
client = http.client.HTTPSConnection("127.0.0.1", 8000, context=tls, timeout=10)
url = "/api/v1/hooks/default/classify_support/inbox_events"
client.request("POST", url, body, {
    "Content-Type": "application/json",
    "webhook-id": delivery,
    "webhook-timestamp": stamp,
    "webhook-signature": "v1," + signature,
})
response = client.getresponse()
print(response.status, response.read().decode())
client.close()
PY
```

Проверьте три ответа.

- Первая отправка возвращает HTTP `201` с `run_id` и активной версией `graph_version_id`.
- Повтор скрипта с `delivery = "inbox-001"` и тем же `body` возвращает HTTP `200` с исходной квитанцией (`"status": "pending"` даже после завершения) и не создаёт второй запуск. Изменение `body` с тем же `delivery` вернёт `409 API004`.
- Статус и результат смотрите в авторизованной CLI-сессии (`kora events "$run_id"` и `kora result "$run_id"`). При ошибке параметров отправитель вебхука получает `422 API003` без деталей по полям.

## Пауза, возобновление и остановка

Управляйте привязкой из Терминала 2. Пауза отклоняет доставки и повторы кодом `403`, а уже принятые запуски завершаются.

```sh
kora webhook show classify_support inbox_events
kora webhook pause classify_support inbox_events
kora webhook resume classify_support inbox_events
```

Остановите `kora api` в Терминале 1 сочетанием Ctrl-C.
