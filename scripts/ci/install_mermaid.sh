set -euo pipefail

mermaid_directory="$PWD/.github/mermaid"
browser_cache=${PUPPETEER_CACHE_DIR:?}
[[ $browser_cache == /* && ! -L $browser_cache ]]

npm ci --prefix "$mermaid_directory" --ignore-scripts --no-audit --no-fund --registry=https://registry.npmjs.org

attempt_directory=$(mktemp -d "${browser_cache%/*}/.kora-mermaid.XXXXXXXX")
trap 'rm -rf -- "$attempt_directory"' EXIT
(
  cd -- "$attempt_directory"
  if [[ ! -e $browser_cache ]]; then
    export PUPPETEER_CACHE_DIR="$attempt_directory/browser"
    node "$mermaid_directory/node_modules/puppeteer/install.mjs"
  fi

  executable=$(node --input-type=module - "$mermaid_directory/package.json" <<'JS'
import { createRequire } from "node:module";

const puppeteer = createRequire(process.argv[2])("puppeteer");
console.log(await puppeteer.executablePath({ browser: "chrome", headless: "shell" }));
JS
  )
  if [[ $executable != "$PUPPETEER_CACHE_DIR/"* || ! -f $executable || ! -x $executable ]]; then
    printf 'Mermaid Chrome Headless Shell is missing or not executable in its browser cache\n' >&2
    exit 1
  fi
  if [[ $PUPPETEER_CACHE_DIR != "$browser_cache" ]]; then
    mv -- "$PUPPETEER_CACHE_DIR" "$browser_cache"
  fi
)
printf 'Mermaid Chrome Headless Shell is ready\n'
renderer_version=$("$mermaid_directory/node_modules/.bin/mmdc" --version)
printf '%s\n' "$renderer_version"
test "$renderer_version" = 12.0.0
