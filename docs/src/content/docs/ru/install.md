---
title: "Установка Kora"
description: "Установка Kora на Mac с Apple silicon с Codex или Pi, а также офлайн-компилятор графов на macOS и Linux."
sidebar: { label: "Установка" }
---

Выберите нужный вариант под вашу машину.

- **Запускать графы локально на Mac с Apple silicon** (`Darwin arm64`) по подписке ChatGPT через Codex `0.179.0` или Pi `1.10.0`. Следуйте шагам ниже.
- **Компилировать и проверять графы офлайн на macOS или Linux** без Node, `pnpm`, Xcode и аккаунта модели. Переходите сразу к разделу [Офлайн-компилятор на macOS и Linux](#офлайн-компилятор-на-macos-и-linux).

## Что нужно на Mac

Локальный сервис собирается из Git-репозитория на Mac с Apple silicon (`Darwin arm64`). Убедитесь, что в `PATH` доступны эти инструменты.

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

Ожидаются `Darwin arm64`, путь к `clang`, Node `v24.24.0` и `pnpm` `12.29.0`.

## Клонирование и установка CLI

Клонируйте репозиторий в `$HOME/src/kora` и установите Kora в новый каталог `$HOME/.local/share/kora/app` через [`scripts/install_personal.sh`](https://github.com/realkarych/kora/blob/master/scripts/install_personal.sh). Скрипт создаёт каталог с правами `0700` и отказывается перезаписывать существующий, поэтому при обновлении указывайте новое имя каталога.

```sh
mkdir -p "$HOME/src"
git clone https://github.com/realkarych/kora.git "$HOME/src/kora"
cd "$HOME/src/kora"
scripts/install_personal.sh "$HOME/.local/share/kora/app"
export PATH="$HOME/.local/share/kora/app/bin:$PATH"
kora --version
```

Добавьте `export PATH="$HOME/.local/share/kora/app/bin:$PATH"` в профиль оболочки, чтобы `kora` работала в новых терминалах. Для офлайн-сборки из заполненного локального кеша `pnpm` экспортируйте `KORA_BUILD_OFFLINE=1` перед запуском скрипта.

## Установка Codex и вход в аккаунт

Kora фиксирует бинарник `codex-aarch64-apple-darwin` из [релиза Codex 0.179.0](https://github.com/openai/codex/releases/tag/rust-v0.179.0) и сверяет его SHA-256 при старте сервиса и перед каждым ходом агента.

Скачайте архив, проверьте контрольные суммы архива и распакованного бинарника и установите его в новый приватный каталог (`mkdir -m 700` не даст случайно перезаписать существующую установку).

```sh
(
  set -eu
  umask 077
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' EXIT
  cd "$work"
  archive="codex-aarch64-apple-darwin.tar.gz"
  curl -fLO "https://github.com/openai/codex/releases/download/rust-v0.179.0/$archive"
  echo "284f2bc9c57035c21502ccbec64ffee0f3b10f869f84c639b2cfaf636c9bfb60  $archive" | shasum -a 256 -c -
  tar -xzf "$archive"
  echo "dff4bebb18d09865a49a8175b4872cbeebeef752e60cdce0d061fa94ad5ab7bf  codex-aarch64-apple-darwin" | shasum -a 256 -c -
  target="$HOME/.local/share/kora/codex/0.179.0"
  mkdir -p "$(dirname "$target")"
  mkdir -m 700 "$target"
  install -m 500 codex-aarch64-apple-darwin "$target/codex"
)
```

Войдите в аккаунт ChatGPT отдельной командой, чтобы сохранить сессию в `~/.codex`.

```sh
"$HOME/.local/share/kora/codex/0.179.0/codex" login
```

## Запуск локального сервиса

Запустите сервис на loopback-интерфейсе с абсолютным путём к бинарнику Codex.

```sh
kora up --codex "$HOME/.local/share/kora/codex/0.179.0/codex"
```

После запуска Kora выведет локальный адрес и приватный каталог состояния.

```text
Started at http://127.0.0.1:8000 (namespace default)
State directory /Users/you/.local/share/kora/personal
Run a graph with kora run graph.py --param KEY=JSON.
Stop the service with kora down.
```

Оставьте сервис работать и переходите к [Первому графу](./first-graph.md). При ошибке запуска откройте `$HOME/.local/share/kora/personal/service.log` до повторной попытки (следующий старт очистит файл) и сверьтесь с [Устранением неполадок](./troubleshoot.md).

Оставляйте `KORA_URL` и `KORA_TOKEN` незаданными при работе с локальным сервисом. Каталог `$HOME/.local/share/kora/personal` по умолчанию подхватывают только `up`, `run` и `down`, поэтому для команд чтения вроде `kora runs` или `kora cost` экспортируйте `KORA_STATE_DIR="$HOME/.local/share/kora/personal"`. Останавливается сервис командой `kora down`. Про порты, отдельные каталоги состояния, миграции БД и бэкапы читайте в [Настройках и состоянии](./settings.md).

## Дополнительная настройка Pi

Чтобы запускать графы через Pi с подпиской ChatGPT, скачайте `pi-darwin-arm64.tar.gz` из [релиза Pi 1.10.0](https://github.com/earendil-works/pi/releases/tag/v1.10.0), проверьте SHA-256 архива и распакованного бинарника `pi/pi` и установите его в `$HOME/.local/share/kora/pi/1.10.0`.

```sh
(
  set -eu
  umask 077
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' EXIT
  cd "$work"
  archive="pi-darwin-arm64.tar.gz"
  curl -fLO "https://github.com/earendil-works/pi/releases/download/v1.10.0/$archive"
  echo "f62b267c3f5a47b5cf2c560f883b599f530be1729e5a33b4df4769e9b32b1f8f  $archive" | shasum -a 256 -c -
  tar -xzf "$archive"
  echo "853d4f2c3669741e9f801e2ab2946746123df5991ec258e2d4bb3ec65c41dfde  pi/pi" | shasum -a 256 -c -
  target="$HOME/.local/share/kora/pi/1.10.0"
  mkdir -p "$(dirname "$target")"
  mkdir -m 700 "$target"
  install -m 500 pi/pi "$target/pi"
)
```

Войдите в провайдер и проверьте сессию отдельными командами.

```sh
"$HOME/.local/share/kora/pi/1.10.0/pi" auth login openai-codex
"$HOME/.local/share/kora/pi/1.10.0/pi" auth check --provider openai-codex --no-refresh --json
```

Ожидаются `ready` и `authType` равный `oauth`. Запускайте сервис командой `kora up --pi` (если в этом же каталоге состояния работает Codex, сначала остановите его через `kora down`) и задавайте `harness="pi"` на всех агентах графа.

## Офлайн-компилятор на macOS и Linux

Для компиляции и проверки графов нужны только `git` и [`uv`](https://docs.astral.sh/uv/getting-started/installation/). Codex, Pi, Node, `pnpm` и компилятор C не требуются.

Клонируйте репозиторий в `$HOME/src/kora`, установите Python-зависимости без сборки веб-интерфейса и скомпилируйте [`examples/walking-skeleton/graph.py`](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py).

```sh
mkdir -p "$HOME/src"
git clone https://github.com/realkarych/kora.git "$HOME/src/kora"
cd "$HOME/src/kora"
uv sync --locked --no-dev --no-install-project --inexact
PYTHONPATH=src uv run --no-sync python -m kora compile \
  examples/walking-skeleton/graph.py --format json
```

Компилятор разбирает Python статически без запуска файла и выводит JSON IR с узлами `agent`, `gate` и `approve`. Переходите к [Первому графу](./first-graph.md), чтобы написать и скомпилировать свой граф.
