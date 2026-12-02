set -euo pipefail

npm ci --prefix .github/mermaid --ignore-scripts --no-audit --no-fund --registry=https://registry.npmjs.org
installer="$PWD/.github/mermaid/node_modules/puppeteer/install.mjs"
browser_working_directory=$(mktemp -d "${RUNNER_TEMP:-/tmp}/kora-mermaid.XXXXXXXX")
trap 'rmdir -- "$browser_working_directory"' EXIT
(
  cd "$browser_working_directory"
  node "$installer"
)
renderer_version=$(.github/mermaid/node_modules/.bin/mmdc --version)
printf '%s\n' "$renderer_version"
test "$renderer_version" = 12.0.0
