#!/usr/bin/env bash
set -euo pipefail
umask 077

root=$(sudo -n mktemp -d /var/lib/kora-console-qualification.XXXXXXXX)
[[ $root =~ ^/var/lib/kora-console-qualification\.[a-zA-Z0-9]{8}$ ]]
code="$root.code"
source_dir=.github/console-package-qualification
proof=measurements/console-qualification
mkdir -p "$proof"
state=$(cat /proc/sys/kernel/random/uuid)
producer="kora-browser-packages-${state//-/}.service"
state=$(cat /proc/sys/kernel/random/uuid)
consumer="kora-browser-packages-${state//-/}.service"
phase_pending=

cleanup() {
    local result=$?
    trap - EXIT

    if [[ -n $phase_pending && ! -f $proof/.$phase_pending-settled && ! -f $proof/.$phase_pending-undispatched ]]; then
        printf 'cleanup_refused_original_service_unverified=%s\n' "$phase_pending" >> "$proof/result.txt"
        exit 1
    fi
    if [[ $phase_pending == consume && ! -f $proof/.consume-clean && ! -f $proof/.consume-undispatched ]]; then
        printf 'consumer_cleanup_unverified=1\n' >> "$proof/result.txt"
        exit 1
    fi
    local service
    for service in "$producer" "$consumer"; do
        local owner_group="/sys/fs/cgroup/system.slice/$service"
        if [[ -f "$owner_group/cgroup.events" ]] &&
            ! sudo -n grep -Fxq 'populated 0' "$owner_group/cgroup.events"; then
            printf 'cleanup_refused_service_live=%s\n' "$service" >> "$proof/result.txt"
            exit 1
        fi
        if systemctl --system is-active --quiet "$service"; then
            printf 'cleanup_refused_service_active=%s\n' "$service" >> "$proof/result.txt"
            exit 1
        fi
    done
    local scratch
    for scratch in "$root" "$root.apt" "$code"; do
        if sudo -n test -d "$scratch"; then
            if ! sudo -n du -sb "$scratch" |
                awk '{print "scratch_residual_bytes=" $1}' >> "$proof/result.txt"; then
                result=1
            fi
        fi
    done
    sudo -n rm -rf -- "$root" "$root.apt" "$code" || result=1
    if sudo -n test -e "$root" || sudo -n test -e "$root.apt" || sudo -n test -e "$code"; then
        result=1
    fi
    printf 'prototype_status=%d\n' "$result" >> "$proof/result.txt"
    exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

[[ $RUNNER_ENVIRONMENT == github-hosted && $(uname -m) == x86_64 ]]
grep -Fx VERSION_CODENAME=noble /etc/os-release
{
    printf 'revision=%s image_os=%s image_version=%s architecture=%s run=%s attempt=%s\n' \
        "$(git rev-parse HEAD)" "${ImageOS:?}" "${ImageVersion:?}" "$(dpkg --print-architecture)" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT"
    apt-get --version | sed -n '1p'
    dpkg-query -W apt dpkg
    for package in libnss3-tools xdg-utils; do
        if version=$(dpkg-query -W -f='${db:Status-Abbrev}	${Version}' "$package" 2>/dev/null); then
            printf 'console_predecessor=%s	%s\n' "$package" "$version"
        else
            status=$?
            [[ $status == 1 ]]
            printf 'console_predecessor=%s	absent\n' "$package"
        fi
    done
    dpkg-query -W -f='${binary:Package}\t${Version}\t${db:Status-Abbrev}\n' | LC_ALL=C sort | sha256sum
    sha256sum /var/lib/dpkg/status /var/lib/apt/extended_states
    apt-mark showhold | LC_ALL=C sort | sha256sum
    apt-mark showauto | LC_ALL=C sort | sha256sum
    apt-config dump | sha256sum
    printf 'native_predecessor_state_captured=1\n'
} > "$proof/runner.txt"

sudo -n install -d -m 0755 "$code" "$code/node_modules"
sudo -n install -m 0755 "$(readlink -f "$(command -v node)")" "$code/node"
for pkg in playwright playwright-core; do
    path=$(realpath "web/node_modules/.pnpm/$pkg@1.64.1/node_modules/$pkg")
    [[ -d $path && $path == "$PWD/web/node_modules/.pnpm/"* ]]
    sudo -n cp -R --no-dereference "$path" "$code/node_modules/$pkg"
done
for name in prepare.py consume.py admit.py worker.py; do
    if [[ -f $source_dir/$name ]]; then
        sudo -n install -m 0644 "$source_dir/$name" "$code/$name"
    fi
done
[[ -z $(sudo -n find "$code" ! -type f ! -type d -print -quit) ]]
sudo -n find "$code" -type d -exec chmod go-w {} +
sudo -n find "$code" -type f -exec chmod go-w {} +
[[ $("$code/node" --version) == v24.22.0 ]]
[[ $("$code/node" "$code/node_modules/playwright/cli.js" --version) == 'Version 1.64.1' ]]

phase_start=$SECONDS
phase_pending=prepare
if PYTHONPATH="$PWD" python3 "$source_dir/supervise.py" prepare "$root" "$producer" "$proof/consumer.json" 2>&1 |
    tee "$proof/producer.txt"; then
    phase_pending=
    printf 'producer_seconds=%d\n' "$((SECONDS - phase_start))" >> "$proof/result.txt"
else
    printf 'producer_seconds=%d producer_failed=1\n' "$((SECONDS - phase_start))" >> "$proof/result.txt"
    exit 1
fi

sudo -n python3 -I - "$root/manifest.json" "$root/discovery.json" <<'PY' | tee "$proof/manifest-summary.json" >/dev/null
from pathlib import Path
import json
import sys

manifest = json.loads(Path(sys.argv[1]).read_text())
discovery = json.loads(Path(sys.argv[2]).read_text())
selected = {
    "discovery": {name: discovery[name] for name in ("tools", "initial_state", "timings")},
    "archive": manifest["archive"],
    "indexes": manifest["indexes"],
    "releases": manifest["releases"],
    "packages": manifest["packages"],
    "requests": manifest["requests"],
    "candidates": manifest["candidates"],
}
print(json.dumps(selected, sort_keys=True))
PY

phase_start=$SECONDS
phase_pending=consume
if PYTHONPATH="$PWD" python3 "$source_dir/supervise.py" consume "$root" "$consumer" "$proof/consumer.json" 2>&1 |
    tee "$proof/consumer.txt"; then
    phase_pending=
    printf 'consumer_seconds=%d\n' "$((SECONDS - phase_start))" >> "$proof/result.txt"
else
    printf 'consumer_seconds=%d consumer_failed=1\n' "$((SECONDS - phase_start))" >> "$proof/result.txt"
    exit 1
fi
