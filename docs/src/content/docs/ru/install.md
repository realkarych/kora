---
title: "Установка Kora"
description: "Выбор пакета или сборки из исходников для локальных запусков на Apple silicon, удалённого CLI и офлайн-компиляции графов."
sidebar: { label: "Установка" }
---

На странице [GitHub Releases](https://github.com/realkarych/kora/releases) ищите версию с отметкой **Latest**. У предварительного релиза ещё может не быть пакетов. До первого стабильного релиза на Mac с Apple silicon переходите к [Установке из исходников](#установка-из-исходников), а на Intel Mac или Linux — к разделу [Офлайн-компилятор на macOS и Linux](#офлайн-компилятор-на-macos-и-linux).

| Платформа | Каналы установки | Локальные агенты | Дополнительные интеграции |
| --- | --- | --- | --- |
| Mac с Apple silicon (`Darwin arm64`) | Homebrew, архив, исходники | Claude Code `2.1.302`, Codex `0.179.0` или Pi `1.10.0` | MCP, командная аутентификация, GitHub App |
| Mac на Intel (`x86_64`, метка архива `amd64`) | Homebrew, архив | Недоступны (только удалённый CLI и офлайн-компилятор) | Базовый CLI, `serve`, PostgreSQL и S3 |
| Linux (`arm64` или `amd64`, glibc `2.36`+) | Homebrew, APT, архив, `.deb` | Недоступны (только удалённый CLI и офлайн-компилятор) | MCP, командная аутентификация, GitHub App |

Все релизные сборки включают CLI, статический компилятор, CPython, встроенный SQLite, файлы веб-консоли, а также поддержку `serve`, PostgreSQL и S3. На Mac с Intel недоступны MCP, командная аутентификация и интеграция с GitHub App, потому что для этой архитектуры нет закреплённого пакета `cryptography`.

## Установка готового пакета

Если релиз уже опубликован, выберите подходящий способ установки. После установки пакета на Mac с Apple silicon переходите сразу к [Настройке локальных запусков на Apple silicon](#настройка-локальных-запусков-на-apple-silicon).

### Homebrew на macOS или Linux

```sh
brew tap realkarych/tap
brew install realkarych/tap/kora
kora --version
```

Homebrew хранит исходный архив релиза и при первом запуске проверяет и распаковывает приватную копию в `$HOME/.kora-homebrew`. Не открывайте домашний каталог для других пользователей. Вызов `kora --version` сам по себе среду не распаковывает.

### APT на Debian или Ubuntu

На Debian 12 или Ubuntu 24.04 (`amd64` или `arm64`) следуйте [инструкции по APT в руководстве по релизам Kora](https://github.com/realkarych/kora/blob/master/design/releases.md#apt), чтобы сверить 40-символьный отпечаток ключа подписи, добавить `kora.sources` и выполнить `sudo apt install kora`. Для разовой установки без подключения источника обновлений проверьте нужный `.deb` по `SHA256SUMS`, как описано в том же разделе.

### Отдельные архивы

На macOS или Linux (`arm64` или `amd64`) следуйте [инструкции по архивам в руководстве по релизам Kora](https://github.com/realkarych/kora/blob/master/design/releases.md#standalone-archives), чтобы проверить `SHA256SUMS` и распаковать каждую версию в новый приватный каталог. Архивы для macOS не проходят нотаризацию Apple. Не отключайте системную защиту, а при необходимости соберите Kora из исходников.

### Проверка обновлений

Команда `kora update` по запросу проверяет GitHub Releases и выводит инструкцию обновления для вашего способа установки. Она не меняет файлы. Перед обновлением остановите локальный сервис командой `kora down` и сделайте резервную копию, как описано в разделе [Настройки и состояние](./settings.md#резервная-копия-и-обновление-sqlite).

## Установка из исходников

Этот способ работает до выхода первого опубликованного релиза и собирает полную локальную установку для Apple silicon из Git-репозитория. Сначала установите закреплённые инструменты в `PATH`.

- `git` и Xcode Command Line Tools (`xcode-select --install`, устанавливает `clang` и `/usr/bin/patch`).
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/) для зависимостей и Python `3.11.18` из [`.python-version`](https://github.com/realkarych/kora/blob/master/.python-version).
- [Node.js](https://nodejs.org/) точной версии `24.24.0` из [`web/.node-version`](https://github.com/realkarych/kora/blob/master/web/.node-version) (`>=24.24.0 <25` в [`web/package.json`](https://github.com/realkarych/kora/blob/master/web/package.json)).
- [`pnpm`](https://pnpm.io/installation) `12.29.0` из [`web/package.json`](https://github.com/realkarych/kora/blob/master/web/package.json).

Проверьте окружение.

```sh
uname -sm
git --version
xcrun --sdk macosx --find clang
uv --version
node --version
pnpm --version
```

Проверьте, что команды вывели `Darwin arm64`, путь к `clang`, Node `v24.24.0` и `pnpm` `12.29.0`.

Клонируйте репозиторий в `$HOME/src/kora` и установите Kora в новый каталог `$HOME/.local/share/kora/app` через [`scripts/install_personal.sh`](https://github.com/realkarych/kora/blob/master/scripts/install_personal.sh). Скрипт создаёт каталог с правами `0700` и отказывается перезаписывать существующий, поэтому при обновлении указывайте новое имя каталога.

```sh
mkdir -p "$HOME/src"
git clone https://github.com/realkarych/kora.git "$HOME/src/kora"
cd "$HOME/src/kora"
scripts/install_personal.sh "$HOME/.local/share/kora/app"
export PATH="$HOME/.local/share/kora/app/bin:$PATH"
kora --version
```

Добавьте `export PATH="$HOME/.local/share/kora/app/bin:$PATH"` в профиль оболочки, чтобы `kora` работала в новых терминалах. Для офлайн-сборки из заполненного локального кеша `pnpm` экспортируйте `KORA_BUILD_OFFLINE=1` перед запуском скрипта. Когда команда `kora --version` сработает, переходите к настройке локальных запусков ниже.

## Настройка локальных запусков на Apple silicon

Начните с офлайн-предпросмотра. Команда `kora demo` не требует входа и ничего не отправляет модели. Следующие команды по умолчанию используют Codex. Для [Claude Code](#настройка-claude-code) и [Pi](#дополнительная-настройка-pi) есть отдельные инструкции.

```sh
kora demo
kora setup
kora doctor --personal
```

По умолчанию `kora setup` ищет нативный Codex `0.179.0` сначала в `$HOME/.local/share/kora/codex/0.179.0/`, затем в `PATH`. Команда запускает локальный сервис на свободном порту (по умолчанию `--port 0`) или подключается к уже работающему.

При автоматическом поиске в `PATH` Kora раскрывает симлинки через `realpath`. Если вы используете `--codex`, `KORA_PERSONAL_CLAUDE`, `KORA_PERSONAL_CODEX` или `KORA_PERSONAL_PI`, укажите абсолютный путь к самому исполняемому файлу. Kora отклоняет симлинки в явно заданных путях, скрипты-обёртки и неподтверждённые сборки.

Если Codex `0.179.0` ещё не установлен, скачайте и проверьте его командой `kora install-agent codex`, войдите в аккаунт ChatGPT отдельной командой и повторите `kora setup` и `kora doctor --personal`.

```sh
kora install-agent codex
"$HOME/.local/share/kora/codex/0.179.0/codex" login
```

Команда `kora install-agent codex` устанавливает `codex` и `codex-code-mode-host` вместе в `$HOME/.local/share/kora/codex/0.179.0/` с правами `0500` и не перезаписывает существующие файлы. Она проверяет SHA-256 обоих скачанных архивов и обоих распакованных файлов. Если вы установили `codex` раньше, повторите `kora install-agent codex`, чтобы добавить недостающий `codex-code-mode-host` для всех [персональных агентов](./coding.md) Codex.

`kora doctor --personal` проверяет платформу, среду, бинарник и сервис, не запуская агента и не проверяя вход в Claude или ChatGPT.

После входа можно сделать пробный запуск встроенного графа `feedback`. Команда `kora demo --run` отправляет четыре тестовых сообщения через подписку Claude или ChatGPT, которую использует запущенный сервис, и публикует `feedback` как версию по умолчанию. При повторе команды `kora demo --run` вы получите тот же запуск.

```sh
kora demo --run
kora open
```

Для `M1` и `M4` должна вернуться метка `delivery`, а для `M2` и `M3` — `billing`. Оставьте сервис работать и переходите к [Первому графу](./first-graph.md) либо остановите его командой `kora down` (база данных и токены сохранятся).

В локальном режиме оставляйте `KORA_URL`, `KORA_TOKEN`, `KORA_CA_BUNDLE` и `KORA_MCP_TOKEN` незаданными. Каталог `$HOME/.local/share/kora/personal` подхватывается автоматически в `setup`, `up`, `down`, `demo`, `run`, `preflight`, `deploy`, `runs`, `result`, `open` и `doctor --personal`. Для остальных команд вроде `kora events`, `kora trace` или `kora cost` экспортируйте `KORA_STATE_DIR="$HOME/.local/share/kora/personal"`. При ошибке запуска откройте `$HOME/.local/share/kora/personal/service.log` до повторной попытки (следующий старт очистит файл) и сверьтесь с [Устранением неполадок](./troubleshoot.md). Про фиксированные порты (`kora up` по умолчанию использует `8000`), отдельные каталоги состояния и обновление SQLite читайте в [Настройках и состоянии](./settings.md).

## Настройка Claude Code

Перед установкой Kora проверяет размер и SHA-256 исполняемого файла Claude Code `2.1.302` для Apple silicon. Отдельно войдите в аккаунт с подпиской Claude. Если в этом каталоге состояния уже работает сервис с другим клиентом, сначала остановите его командой `kora down`.

```sh
kora install-agent claude
"$HOME/.local/share/kora/claude/2.1.302/claude" auth login
kora setup --claude
kora doctor --personal --claude
```

Kora сначала проверяет каталог установленной версии, затем ищет `claude` в `PATH`. Чтобы выбрать конкретный файл, укажите `--claude /absolute/path/to/claude` или задайте в `KORA_PERSONAL_CLAUDE` абсолютный путь без симлинков. Для запуска на стандартном порту 8000 используйте `kora up --claude` вместо `kora setup --claude`. Выбор порта и каталога состояния описан в [настройках](./settings.md).

Укажите `harness=Harness.CLAUDE` у каждого агента графа. Чтобы запустить встроенный пример с вашей подпиской, выполните `kora demo --run --claude`. Для этой команды нужен запущенный сервис с Claude Code. О доступе к локальным инструментам и подключении MCP-серверов читайте в [руководстве по работе с кодом](./coding.md).

## Дополнительная настройка Pi

Чтобы запускать графы через Pi `1.10.0` с подпиской ChatGPT на Apple silicon, установите проверенный бинарник, войдите в аккаунт, убедитесь в готовности сессии и выполните настройку с `--pi`. Если в этом же каталоге состояния уже работает сервис с другим клиентом, сначала остановите его командой `kora down`.

```sh
kora install-agent pi
"$HOME/.local/share/kora/pi/1.10.0/pi" auth login openai-codex
"$HOME/.local/share/kora/pi/1.10.0/pi" auth check \
  --provider openai-codex --no-refresh --json
kora setup --pi
```

В ответе `auth check` должны быть статус `ready` и поле `authType` со значением `oauth`. Проверьте сервис командой `kora doctor --personal --pi` и указывайте `harness=Harness.PI` на всех агентах в своих графах. `kora demo --run` автоматически подстраивается под активный локальный сервис.

## Офлайн-компилятор на macOS и Linux

Если вы уже поставили пакет Kora на macOS или Linux, вызывайте `kora compile` напрямую без клонирования репозитория.

До первого опубликованного релиза, или если нужен только офлайн-компилятор из исходников, потребуются лишь `git` и [`uv`](https://docs.astral.sh/uv/getting-started/installation/). Claude Code, Codex, Pi, Node, `pnpm` и компилятор C не требуются.

Клонируйте репозиторий в `$HOME/src/kora`, установите Python-зависимости без сборки веб-интерфейса и скомпилируйте [`examples/walking-skeleton/graph.py`](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py).

```sh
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

Переходите к [Первому графу](./first-graph.md), чтобы написать и скомпилировать свой граф.
