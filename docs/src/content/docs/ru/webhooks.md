---
title: "Приём подписанных вебхуков"
description: "Настройте ключ подписи на персональном или командном HTTPS-сервере, отправьте запрос Standard Webhooks и проверьте повторную доставку."
sidebar: { label: "Подписанные вебхуки" }
---

Подписанный запрос запускает текущую версию `classify_support` по умолчанию. Передайте отправителю ключ подписи для одной привязки. Он не даёт доступа к результатам, событиям или схемам. Запросы на запуск не должны содержать пользовательские токены или cookie. Выберите один из двух способов настройки.

## Настройка командного сервера

1. Включите OIDC на [`kora serve-team`](./team-setup.md). Задайте в `KORA_TEAM_WEBHOOK_SECRETS` абсолютный путь к каталогу вне Git. Каталог должен принадлежать пользователю сервера и иметь права `0700`. В Compose через файл переопределения подключите каталог только к `serve-team` в режиме чтения и передайте этому сервису путь внутри контейнера. Перезапустите сервер.
2. Опубликуйте граф и попросите администратора включить его аккаунт. Подключитесь с [CLI-токеном команды](./team.md). Для управления привязками нужно право **Operator**, для просмотра ID — **Viewer**. В `KORA_URL` укажите пользовательский HTTPS-адрес. В примере используется `KORA_NAMESPACE=default`. Для собственного центра сертификации задайте `KORA_CA_BUNDLE`.
3. Пропустите настройку персонального сервиса и перейдите к разделу **Создание привязки и ключа подписи**. Отправляйте запросы на основной HTTPS-порт. При каждой доставке Kora проверяет текущие права владельца привязки и аккаунт графа, даже если токен для настройки уже истёк.

## Настройка персонального HTTPS-сервера

Для локальных вебхуков нужны HTTPS на `127.0.0.1` с фиксированным ненулевым `--port`, TLS-сертификат и незашифрованный ключ для `127.0.0.1`, приватная папка (`0700`) вне Git для `KORA_API_WEBHOOK_SECRETS` и Python 3.9 или новее в `PATH` для скриптов ниже. Если порт `8000` занят `kora up`, сначала остановите его командой `kora down`.

Для локальной проверки создайте краткосрочный сертификат с помощью OpenSSL с поддержкой `-addext`. IP-адрес должен входить в SAN. Используйте новый каталог вне Git. Доверьте `cert.pem` только тестовому клиенту через `KORA_CA_BUNDLE`. Храните `key.pem` в тайне.

```sh
(
  set -eu
  umask 077
  mkdir "$HOME/kora-local-tls"
  cd "$HOME/kora-local-tls"
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
    -subj '/CN=127.0.0.1' -addext 'subjectAltName=IP:127.0.0.1' \
    -keyout key.pem -out cert.pem
)
```

В Терминале 1 выполните этот блок в скобках в интерактивной оболочке с управлением заданиями, чтобы `exec` сделал `kora api` лидером группы процессов (`PID = PGID`). Подставьте свои пути в `cert_file` и `key_file`. В блоке указаны путь к бинарнику из сборки из исходников (`"$base/app/bin/kora"`) и расположение Codex после `kora install-agent codex` (`"$base/codex/0.179.0/codex"`). При установке из пакета замените `"$base/app/bin/kora"` на `kora` или абсолютный путь к установленной `kora`.

```sh
cert_file="$HOME/kora-local-tls/cert.pem"
key_file="$HOME/kora-local-tls/key.pem"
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

Во втором терминале подключитесь к персональному серверу и опубликуйте `$HOME/kora-tutorial/graph.py`. Если сертификат выдал ваш центр сертификации, задайте `KORA_CA_BUNDLE`.

```sh
base="$HOME/.local/share/kora"
export KORA_URL=https://127.0.0.1:8000 KORA_NAMESPACE=default
export KORA_TOKEN="$(sed -n 's/^KORA_TOKEN=//p' "$base/manual/credentials")"
export KORA_CA_BUNDLE=$HOME/kora-local-tls/cert.pem
kora deploy "$HOME/kora-tutorial/graph.py" --json
```

## Создание привязки и ключа подписи

На любом из серверов создайте привязку `inbox_events` через CLI. Имена графа и триггера начинаются со строчной латинской буквы и содержат до 64 символов из строчных латинских букв, цифр и подчёркиваний.

```sh
kora webhook set classify_support inbox_events --json
```

Скопируйте `binding_id` из ответа.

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

Создайте ключ на хосте от имени пользователя сервера. Для команды задайте в `key_dir` путь на хосте к каталогу, подключённому по адресу `KORA_TEAM_WEBHOOK_SECRETS`. В персональном режиме используйте `key_dir="$base/webhook-keys"`. Подставьте свой `binding`. Скрипт создаёт приватный файл `WEBHOOK_<binding_id>` с правами `0600` и не перезаписывает существующий ключ. Передайте доверенному отправителю копию по защищённому каналу.

```sh
binding="01J00000000000000000000001"
key="${key_dir:?Set key_dir to the private signing key directory}/WEBHOOK_$binding"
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

На стороне отправителя укажите в `key` путь к файлу ключа. Экспортируйте `KORA_URL` с HTTPS-адресом сервера и, для собственного центра сертификации, `KORA_CA_BUNDLE`. Пример использует пространство имён `default`. В Standard Webhooks подпись HMAC-SHA256 охватывает ID доставки, время и точные байты тела запроса. Время должно отличаться от серверного не более чем на пять минут. При запуске возможны расходы на модель.

```sh
python3 - "$key" <<'PY'
import base64, hmac, http.client, os, ssl, sys, time
from pathlib import Path
from urllib.parse import urlsplit

key = base64.b64decode(Path(sys.argv[1]).read_bytes().removeprefix(b"whsec_"))
body = b'{"message":"My parcel arrived three days late."}'
delivery = "inbox-001"
stamp = str(int(time.time()))
signed = f"{delivery}.{stamp}.".encode() + body
signature = base64.b64encode(hmac.digest(key, signed, "sha256")).decode()
tls = ssl.create_default_context(cafile=os.getenv("KORA_CA_BUNDLE"))
origin = urlsplit(os.environ["KORA_URL"])
if origin.scheme != "https" or not origin.hostname:
    raise ValueError("Set KORA_URL to the HTTPS origin")
client = http.client.HTTPSConnection(origin.hostname, origin.port, context=tls, timeout=10)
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

Управляйте привязкой из авторизованной сессии CLI. Пауза отклоняет доставки и повторы кодом `403`, а уже принятые запуски завершаются.

```sh
kora webhook show classify_support inbox_events
kora webhook pause classify_support inbox_events
kora webhook resume classify_support inbox_events
```

В персональном примере завершите `kora api` в первом терминале сочетанием Ctrl-C.

## Запрос исправления по метке kora-fix

Администратор Team может разрешить одному инженеру запросить исправление, добавив метку к конкретной задаче GitHub. Отправитель проверяет указанную неудачную попытку GitHub Actions и передаёт параметры из локального примера checkout. Текст задачи и журналы CI не попадают на вход модели. Принятый запрос может расходовать квоту.

**Проверьте установку.** Понадобятся сервер с OIDC, отдельная доступная для записи bare-копия Git, доверенная программа проверки, включённый аккаунт графа и зарегистрированный исполнитель Docker с Codex. Основной HTTPS-адрес должен использовать `127.0.0.1`. При управлении привязками и доставке сервер должен видеть тот же адрес клиента. Одной публикации порта контейнера для этого недостаточно.

1. Следуйте [инструкции по настройке адаптера](https://github.com/realkarych/kora/blob/master/examples/ci-intake/github-label.md) из доверенной копии исходного кода той же версии, что и сервер. Отдельному приложению GitHub выдайте только чтение Metadata, Actions и Issues для одного репозитория. Ограничьте доступ к ключу приложения и секрету вебхука.
2. Пока приём событий выключен, будущий владелец с правами Operator и Viewer создаёт новую привязку `checkout_issue` для `default/review_checkout_repair` и ставит её на паузу. Получите значение `owner` командой `kora session --json`. Убедитесь, что аккаунтом владеет назначенный инженер. Повторный `set` может сменить владельца.
3. Передайте серверу и адаптеру одинаковые JSON-объекты `KORA_TEAM_REPAIR` и `KORA_TEAM_REPAIR_LABEL`. Настройки метки связывают `binding_id` и `owner_id` с полями `repository_id`, `issue_id`, `issue_number`, `sender_id`, `run_id` и `attempt`. Независимо проверьте эти связи. Перезапустите Team, проверьте закреплённую версию, затем возобновите доставку и включите приём событий.

Проверить привязку или остановить доставку можно на хосте Team.

```sh
kora webhook show review_checkout_repair checkout_issue --namespace default --json
kora webhook pause review_checkout_repair checkout_issue --namespace default --json
```

В режиме метки Team использует закреплённую версию графа даже после смены версии по умолчанию и отклоняет ручные запуски этой версии. Повтор доставки или новая метка при тех же настройках возвращает исходную квитанцию после повторных проверок. Пауза блокирует новые запросы и повторы. Уже принятые запуски продолжают работу.

Другой участник команды с правом согласования открывает **Commit reviews** и сверяет ID инженера, задачу, запуск CI и номер попытки с локальными изменениями и отчётами. Если настроена публикация, проверьте репозиторий назначения и режим. Согласование может разрешить создание настоящего черновика PR или локальную имитацию. Сама метка такого разрешения не даёт.
