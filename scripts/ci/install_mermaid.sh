set -euo pipefail

npm ci --prefix .github/mermaid --ignore-scripts --no-audit --no-fund --registry=https://registry.npmjs.org
node .github/mermaid/node_modules/puppeteer/install.mjs
renderer_version=$(.github/mermaid/node_modules/.bin/mmdc --version)
printf '%s\n' "$renderer_version"
test "$renderer_version" = 12.0.0
