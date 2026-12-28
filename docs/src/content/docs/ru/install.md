---
title: "Установите и проверьте Kora"
description: "Установите CLI через Homebrew, APT или из архива. Проверьте установку офлайн и начните учебник по CI без клонирования репозитория."
sidebar: { label: "Установка и проверка" }
hero:
  tagline: "Проверьте CLI без сети на macOS или Linux. До установки можно посмотреть готовые примеры в браузере."
---

## Установка готового пакета

[Проверьте установленный CLI](#проверка-cli) или выберите [APT](#apt-на-debian-или-ubuntu) либо [отдельный архив](#отдельные-архивы). Python и веб-консоль уже в комплекте.

### Homebrew на macOS или Linux

```sh frame="none"
brew install realkarych/tap/kora
```

При первом запуске Homebrew проверяет и распаковывает приватную копию в `$HOME/.kora-homebrew`. Не открывайте домашний каталог для других пользователей. Вызов `kora --version` сам по себе среду не распаковывает.

## Проверка CLI

<div class="modes" data-choices="Как проходить урок">
<div data-option="Самостоятельно">

Откройте новый терминал и выполните обе команды.

```sh frame="none"
kora --version
kora demo
```

</div>
<div data-option="С агентом">

<pre data-copy data-task>Проверь установку Kora командами kora --version и kora demo. Покажи версию и объясни, что демонстрирует пример. Если команды нет, помоги выбрать пакет по https://realkarych.github.io/kora/ru/install/. Спроси перед установкой. Не запускай сервис и не вызывай модель.</pre>

</div>
</div>

Команда `kora --version` показывает установленную версию. [Последний релиз CLI](https://github.com/realkarych/kora/releases/latest) может быть новее. Сверьте первые строки `kora demo` с образцом. Пример проверен с Kora CLI v0.1.3.

```text
Feedback preview. No deployment or agent run.
  M1  My parcel is missing.
  M2  I was charged twice.
  M3  Where is my invoice?
  M4  My shipment is late.
Expect delivery for M1 and M4 and billing for M2 and M3.
```

Четыре учебных сообщения и ожидаемые категории уже есть в Kora. Предпросмотр работает без сети и входа в аккаунт. Чтобы остаться в этом режиме, оставьте команду без `--run`.

**[Начните учебник по CI](./ci-tutorial.md)**, чтобы разобрать лог с помощью `ci_decision`. Для [примера в браузере на странице обзора](./index.md) CLI не нужен. Если у команды уже есть сервер, [войдите в Team](./team.md).

## Python SDK для проекта и IDE

Homebrew, APT и архивы запускают CLI в изолированной среде Python. Для автодополнения в редакторе, компиляции графов и [работы с клиентом](./integrations.md) установите SDK в проект с Python 3.11 или новее. В каталоге проекта выполните `uv add kora-ai` или в активном виртуальном окружении выполните `pip install kora-ai`.

Выберите в IDE интерпретатор этого окружения (для uv обычно `.venv/bin/python`). Проверьте импорт из `kora` в консоли IDE. SDK не устанавливает CLI и сервер.

```python
from kora import Client, Graph, compile_graph
from kora.graph import graph, node
```

## Другие пакеты и обновления

### APT на Debian или Ubuntu

На Debian 12 или Ubuntu 24.04 (`amd64` или `arm64`) следуйте [инструкции по APT в руководстве по релизам Kora](https://github.com/realkarych/kora/blob/master/design/releases.md#apt), чтобы сверить 40-символьный отпечаток ключа подписи, добавить `kora.sources` и выполнить `sudo apt install kora`. Для разовой установки скачайте подходящий файл `.deb` и `SHA256SUMS` со [страницы релиза](https://github.com/realkarych/kora/releases/latest) и проверьте пакет по той же инструкции.

### Отдельные архивы

На [странице релиза](https://github.com/realkarych/kora/releases/latest) выберите архив для вашей системы (`darwin` для macOS, `linux` для Linux) и процессора (`arm64` или `amd64`). Следуйте [инструкции по архивам в руководстве по релизам Kora](https://github.com/realkarych/kora/blob/master/design/releases.md#standalone-archives), чтобы проверить `SHA256SUMS` и распаковать каждую версию в новый приватный каталог. Архивы для macOS не проходят нотаризацию Apple. Не отключайте системную защиту, а при необходимости соберите Kora из исходников.

### Проверка обновлений

Команда `kora update` по запросу проверяет GitHub Releases и выводит инструкцию обновления для вашего способа установки. Она не меняет файлы. Перед обновлением остановите локальный сервис командой `kora down` и сделайте резервную копию, как описано в разделе [Настройки и состояние](./settings.md#резервная-копия-и-обновление-sqlite).

## Возможности по платформам

| Платформа | Каналы установки | Локальные агенты | Дополнительные интеграции |
| --- | --- | --- | --- |
| Mac с Apple silicon (`Darwin arm64`) | Homebrew, архив, исходники | Claude Code, Codex или Pi | MCP, командная аутентификация, GitHub App |
| Mac на Intel (`x86_64`, метка архива `amd64`) | Homebrew, архив | Claude Code, Codex или Pi | Базовый CLI, `serve`, PostgreSQL и S3 |
| Linux (`arm64` или `amd64`, glibc `2.36`+) | Homebrew, APT, архив, `.deb` | Claude Code, Codex или Pi | MCP, командная аутентификация, GitHub App |

Все релизные сборки включают CLI, статический компилятор, CPython, встроенный SQLite, файлы веб-консоли, а также поддержку `serve`, PostgreSQL и S3. На Mac с Intel недоступны MCP, командная аутентификация и интеграция с GitHub App, потому что для этой архитектуры нет закреплённого пакета `cryptography`.

## <span id="настройка-локальных-запусков-на-apple-silicon"></span>Настройка локальных запусков на macOS и Linux

<span id="client"></span>Для [учебника по CI](./ci-tutorial.md) войдите в аккаунт выбранного клиента, настройте сервис и сверьте `harness` в своей копии `graph.py`. Настройка сервиса сама по себе не меняет граф.

| Клиент | Запуск Personal | Значение в графе |
| --- | --- | --- |
| Codex | `kora setup` с Codex в `PATH` | `Harness.CODEX` (скачанный файл) |
| [Claude Code](#настройка-claude-code) | `kora setup --claude` | `Harness.CLAUDE` |
| [Pi](#дополнительная-настройка-pi) | `kora setup --pi` | `Harness.PI` |

На macOS или Linux подойдёт установленный совместимый клиент. Только встроенная загрузка через `install-agent` требует Apple silicon. Перед сменой основного клиента остановите работающий сервис командой `kora down`. Для Codex выполните следующие команды.

```sh frame="none"
kora setup
kora doctor --personal
```

Команда `kora setup` запускает сервис на свободном порту или подключается к уже работающему. Для нового сервиса Kora ищет в `PATH` по очереди `codex`, `claude` и `pi`, затем проверяет каталоги встроенного установщика.

Выбирайте доверенные программы, включая симлинки и обёртки. Путь можно задать флагом `--codex PATH`, `--claude PATH`, `--pi PATH` или переменной `KORA_PERSONAL_CODEX`, `KORA_PERSONAL_CLAUDE`, `KORA_PERSONAL_PI`. Подходят совместимые версии CLI. Если граф не указывает модель, используется выбор клиента.

Версии `install-agent` относятся к проверяемым загрузкам. [Воркерам Team](./team-setup.md) нужны закреплённые исполняемые файлы и отдельные ключи провайдеров.

На Apple silicon можно установить Codex командами ниже. После входа в аккаунт повторите `kora setup` и `kora doctor --personal`.

```sh frame="none"
kora install-agent codex
"$HOME/.local/share/kora/codex/0.179.0/codex" login
```

Команда `kora install-agent codex` проверяет оба архива и устанавливает Codex вместе с `codex-code-mode-host`. Для личного запуска подходит и отдельный исполняемый файл Codex.

`kora doctor --personal` проверяет платформу, среду, бинарник и сервис, не запуская агента и не проверяя вход в Claude или ChatGPT.

Повторите `kora compile graph.py --format json` для копии. На нужном сервисе [проверьте совместимость](./releases.md#проверка-до-публикации) через `kora preflight graph.py --json`. Найдите `installation.valid=true` и сверьте права. Команда не публикует граф и не проверяет вход в аккаунт модели.

Личные агенты могут выполнять команды и обращаться к сети с вашими правами. После входа [вернитесь к учебнику по CI](./ci-run.md). При желании запустите встроенный граф `feedback`. Команда `kora demo --run` при необходимости запустит сервис, опубликует граф как версию по умолчанию и отправит четыре учебных сообщения через вашу подписку. Повторная команда по умолчанию покажет тот же запуск.

```sh frame="none"
kora demo --run
kora open
```

Для `M1` и `M4` должна вернуться метка `delivery`, а для `M2` и `M3` — `billing`. Оставьте сервис работать и переходите к [разметке обращений](./first-graph.md) либо остановите его командой `kora down` (база данных и токены сохранятся).

В локальном режиме оставляйте `KORA_URL`, `KORA_TOKEN`, `KORA_CA_BUNDLE` и `KORA_MCP_TOKEN` незаданными. Каталог `$HOME/.local/share/kora/personal` подхватывается автоматически в `setup`, `up`, `down`, `demo`, `run`, `preflight`, `deploy`, `runs`, `result`, `open` и `doctor --personal`.

Для остальных команд вроде `kora events`, `kora trace` или `kora cost` экспортируйте `KORA_STATE_DIR="$HOME/.local/share/kora/personal"`.

При ошибке запуска откройте `$HOME/.local/share/kora/personal/service.log` до повторной попытки (следующий старт очистит файл) и сверьтесь с [Устранением неполадок](./troubleshoot.md). Про фиксированные порты (`kora up` по умолчанию использует `8000`), отдельные каталоги состояния и обновление SQLite читайте в [Настройках и состоянии](./settings.md).

## Настройка Claude Code

Перед установкой Kora проверяет размер и SHA-256 исполняемого файла Claude Code `2.1.302` для Apple silicon. Отдельно войдите в аккаунт с подпиской Claude. Если в этом каталоге состояния уже работает сервис с другим клиентом, сначала остановите его командой `kora down`.

```sh frame="none"
kora install-agent claude
"$HOME/.local/share/kora/claude/2.1.302/claude" auth login
kora setup --claude
kora doctor --personal --claude
```

Выберите файл через `--claude /absolute/path/to/claude` или `KORA_PERSONAL_CLAUDE`. Команда `kora up --claude` по умолчанию использует порт 8000. См. [настройки](./settings.md).

Укажите `harness=Harness.CLAUDE` у тех узлов, которые должен выполнить Claude Code. Чтобы запустить встроенный пример с вашей подпиской, выполните `kora demo --run --claude`. Команда запустит сервис при необходимости. О доступе к локальным инструментам и подключении MCP-серверов читайте в [руководстве по работе с кодом](./coding.md).

## Дополнительная настройка Pi

Чтобы запускать графы через Pi `1.10.0` с подпиской ChatGPT на Apple silicon, установите проверенный бинарник, войдите в аккаунт, убедитесь в готовности сессии и выполните настройку с `--pi`. Если в этом же каталоге состояния уже работает сервис с другим клиентом, сначала остановите его командой `kora down`.

```sh frame="none"
kora install-agent pi
"$HOME/.local/share/kora/pi/1.10.0/pi" auth login openai-codex
"$HOME/.local/share/kora/pi/1.10.0/pi" auth check \
  --provider openai-codex --no-refresh --json
kora setup --pi
```

В ответе `auth check` должны быть статус `ready` и поле `authType` со значением `oauth`. Проверьте сервис командой `kora doctor --personal --pi`. Укажите `harness=Harness.PI` у тех узлов, которые должен выполнить Pi. Команда `kora demo --run` использует основной клиент.

## Установка из исходников

На macOS и Linux также можно установить wheel Kora с дополнительными зависимостями `serve` через `uv tool install` или `pipx`. В репозитории с инструментами для сборки выполните `uv run --extra serve kora setup`. В editable-окружении без собранной консоли запустится только API.

Если вы разрабатываете Kora, можно собрать полную локальную установку для Apple silicon из исходников. Сначала установите закреплённые инструменты в `PATH`.

- `git` и Xcode Command Line Tools (`xcode-select --install`, устанавливает `clang` и `/usr/bin/patch`).
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/) для зависимостей и Python `3.11.18` из [`.python-version`](https://github.com/realkarych/kora/blob/master/.python-version).
- [Node.js](https://nodejs.org/) точной версии `24.24.0` из [`web/.node-version`](https://github.com/realkarych/kora/blob/master/web/.node-version) (`>=24.24.0 <25` в [`web/package.json`](https://github.com/realkarych/kora/blob/master/web/package.json)).
- [`pnpm`](https://pnpm.io/installation) `12.29.0` из [`web/package.json`](https://github.com/realkarych/kora/blob/master/web/package.json).

Проверьте окружение.

```sh frame="none"
uname -sm
git --version
xcrun --sdk macosx --find clang
uv --version
node --version
pnpm --version
```

Проверьте, что команды вывели `Darwin arm64`, путь к `clang`, Node `v24.24.0` и `pnpm` `12.29.0`.

Клонируйте репозиторий в `$HOME/src/kora` и установите Kora в новый каталог `$HOME/.local/share/kora/app` через [`scripts/install_personal.sh`](https://github.com/realkarych/kora/blob/master/scripts/install_personal.sh). Скрипт создаёт каталог с правами `0700` и отказывается перезаписывать существующий, поэтому при обновлении указывайте новое имя каталога.

```sh frame="none"
mkdir -p "$HOME/src"
git clone https://github.com/realkarych/kora.git "$HOME/src/kora"
cd "$HOME/src/kora"
scripts/install_personal.sh "$HOME/.local/share/kora/app"
export PATH="$HOME/.local/share/kora/app/bin:$PATH"
kora --version
```

Добавьте `export PATH="$HOME/.local/share/kora/app/bin:$PATH"` в профиль оболочки, чтобы `kora` работала в новых терминалах. Для офлайн-сборки из заполненного локального кеша `pnpm` экспортируйте `KORA_BUILD_OFFLINE=1` перед запуском скрипта. Когда команда `kora --version` сработает, переходите к [настройке локальных запусков](#настройка-локальных-запусков-на-macos-и-linux).

## Офлайн-компилятор на macOS и Linux

Если вы уже поставили пакет Kora на macOS или Linux, вызывайте `kora compile` напрямую без клонирования репозитория.

Для сборки офлайн-компилятора из исходников потребуются лишь `git` и [`uv`](https://docs.astral.sh/uv/getting-started/installation/). Claude Code, Codex, Pi, Node, `pnpm` и компилятор C не требуются.

Клонируйте репозиторий в `$HOME/src/kora`, установите Python-зависимости без сборки веб-интерфейса и скомпилируйте [`examples/walking-skeleton/graph.py`](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py).

```sh frame="none"
mkdir -p "$HOME/src"
git clone https://github.com/realkarych/kora.git "$HOME/src/kora"
cd "$HOME/src/kora"
uv sync --locked --no-dev --no-install-project --inexact
PYTHONPATH=src uv run --no-sync python -m kora compile \
  examples/walking-skeleton/graph.py --format json
```

Компилятор разбирает Python без запуска файла и выводит JSON IR с узлами `agent`, `gate` и `approve`.

В VS Code с Pylance откройте папку с графом и выполните команду **Python: Select Interpreter**.

- Если вы установили Kora из wheel-пакета, выберите интерпретатор этого окружения. Для персональной установки из исходников это `$HOME/.local/share/kora/app/bin/python`. Дополнительные пути не нужны.
- Для офлайн-компилятора из примера выше выберите `$HOME/src/kora/.venv/bin/python`. С флагом `--no-install-project` uv устанавливает только зависимости. `PYTHONPATH=src` действует лишь для команды компиляции.

Во втором случае, если граф находится вне репозитория, добавьте абсолютный путь к каталогу `src` в файл `.vscode/settings.json` рабочей области графа. Замените `/Users/alex` на путь к своему домашнему каталогу.

```json
{
  "python.analysis.extraPaths": ["/Users/alex/src/kora/src"]
}
```

Переходите к [разметке обращений](./first-graph.md), чтобы написать и скомпилировать свой граф.
