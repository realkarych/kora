# Installing and releasing Kora

The Kora application has its own `X.Y.Z` version. Graph releases, database migrations and pinned agents have separate lifecycles. Check [GitHub Releases](https://github.com/realkarych/kora/releases) for published versions. Before the first release, use the [source installation](../docs/src/content/docs/install.md#install-from-source).

| Operating system | Architecture | Package channels | Personal agents |
| --- | --- | --- | --- |
| macOS | Apple silicon (arm64) | Homebrew, archive | Codex 0.179.0 or Pi 1.10.0 |
| macOS | Intel (amd64) | Homebrew, archive | Unavailable |
| Linux with glibc 2.36 or newer | arm64 or amd64 | Homebrew, APT, archive, direct `.deb` | Unavailable |

All bundles include the CLI, compiler, CPython, native SQLite and console assets. Use the CLI against a remote service on any target. The builds include `serve`, PostgreSQL and S3 support. MCP, team authentication and GitHub App integration require the locked cryptography wheel, which is unavailable on Intel macOS. They ship on the other three targets. Server and worker prerequisites still apply. Packaging does not qualify a new execution environment.

## Homebrew

```sh
brew tap realkarych/tap
brew install realkarych/tap/kora
kora --version
kora demo
```

The [formula](../scripts/release/brew.sh) selects the correct archive by OS and architecture. Homebrew retains the original bytes. On first use the launcher verifies and extracts the archive under `$HOME/.kora-homebrew`, in a private directory named for that build and checksum. This keeps the interpreter, wheel manifest and permissions intact even in a shared Cellar. Keep the home directory private. A version check alone does not extract the application.

## APT

Use Debian 12 or Ubuntu 24.04 on amd64 or arm64. Install `curl`, `ca-certificates` and `gnupg` from the distribution first. Copy the full 40-character **APT signing key** fingerprint from the [GitHub release notes](https://github.com/realkarych/kora/releases) into `expected`. The following checks the primary fingerprint before installing the key. It limits trust to this one source.

```sh
(
  set -eu
  expected='REPLACE_WITH_THE_PUBLISHED_FINGERPRINT'
  key=$(mktemp)
  trap 'rm -f "$key"' EXIT
  curl -qfsS https://realkarych.github.io/kora/apt/kora.asc -o "$key"
  records=$(gpg --batch --show-keys --with-colons "$key")
  actual=$(printf '%s\n' "$records" | awk -F: '$1 == "pub" {p=1} $1 == "fpr" && p {print $10; p=0}')
  test "$actual" = "$expected"
  sudo install -d -m 0755 /etc/apt/keyrings
  sudo install -m 0644 "$key" /etc/apt/keyrings/kora.asc
  sudo tee /etc/apt/sources.list.d/kora.sources >/dev/null <<'SOURCE'
Types: deb
URIs: https://realkarych.github.io/kora/apt/
Suites: stable
Components: main
Architectures: amd64 arm64
Signed-By: /etc/apt/keyrings/kora.asc
SOURCE
  sudo apt update
  sudo apt install kora
  kora --version
)
```

APT verifies the signed index and the selected Debian package. For a one-time install, verify the matching `kora_X.Y.Z_amd64.deb` or `kora_X.Y.Z_arm64.deb` from GitHub Releases against `SHA256SUMS` and use `sudo apt install ./filename.deb`. This does not register an upgrade source.

## Standalone archives

Choose a published version and use `darwin` or `linux` and `arm64` or `amd64`. For example, on an Apple silicon Mac run the following in a fresh shell. A Linux host needs glibc and libstdc++. Use a new, private destination for each version.

```sh
version=0.1.0
target=darwin-arm64
name=kora-$version-$target
base=https://github.com/realkarych/kora/releases/download/v$version
prefix="$HOME/.local/share/kora/releases"
(
  set -eu
  umask 077
  work=$(mktemp -d)
  trap 'rm -r "$work"' EXIT
  cd "$work"
  curl -qfLSs "$base/$name.tar.gz" -o "$name.tar.gz"
  curl -qfLSs "$base/SHA256SUMS" -o SHA256SUMS
  awk -v file="$name.tar.gz" '$2 == file' SHA256SUMS > selected
  if command -v sha256sum >/dev/null; then
    sha256sum -c selected
  else
    shasum -a 256 -c selected
  fi
  mkdir -p "$prefix"
  mkdir "$prefix/$name"
  tar -xzf "$name.tar.gz" -C "$prefix/$name" --strip-components=1
)
export PATH="$prefix/$name/bin:$PATH"
kora --version
kora demo
```

The checksum detects corruption. The archive and its checksum share the GitHub release trust boundary. The macOS package has no Apple notarization. Do not disable operating system protections. For an alternative, build from a trusted checkout.

## Personal setup and upgrades

On Apple silicon, run `kora setup` for Codex or `kora setup --pi` for Pi. Kora looks for the pinned native executable under `$HOME/.local/share/kora/<agent>/<version>/` before searching `PATH`. An explicit `--codex`, `KORA_PERSONAL_CODEX` or `KORA_PERSONAL_PI` selects an absolute native path. Kora refuses wrappers. To install a missing agent, run `kora install-agent codex` or `kora install-agent pi` and follow the printed sign-in instructions. Repeat setup and check `kora doctor --personal`. See the [personal example](../docs/src/content/docs/install.md#set-up-personal-runs-on-apple-silicon) for the difference between preview and execution.

`kora update` checks GitHub on demand and shows upgrade advice. It changes no files. Before upgrading, stop the personal service with `kora down` and [back up the data](data.md#personal-sqlite-backups-and-upgrades). Use `brew upgrade realkarych/tap/kora`, `sudo apt update && sudo apt install --only-upgrade kora` or a new archive directory. Follow the database upgrade procedure when required, then check `kora --version`, `kora setup` and `kora doctor --personal`. A software downgrade cannot reverse a schema change. Removing a package preserves personal data, agent installations and private Homebrew copies. Remove unused version directories only after their processes have stopped.

## Release cycle

Use a clean checkout, the project's [development tools](verification.md#local-checks), Bash, Git, GitHub CLI, `jq`, `shasum`, `curl` and GnuPG with `gpgv`. Authenticate `gh` and Git as an owner with write access to Kora and the existing `realkarych/homebrew-tap`. The [package workflow](../.github/workflows/packages.yml) has read-only repository access. It receives no signing key or tap token. Keep GitHub Pages configured for Actions, with deployment restricted to `master`.

### One-time signing setup

Generate a dedicated signing key outside the checkout. Protect it with a passphrase and keep an offline backup and revocation certificate. Never commit the key or use a personal signing key for APT.

```sh
export GNUPGHOME="$HOME/.local/share/kora-apt-signing"
install -d -m 700 "$GNUPGHOME"
gpg --quick-generate-key 'Kora APT <realkarych@users.noreply.github.com>' ed25519 sign 2y
gpg --fingerprint
```

Record the full primary fingerprint. For each release export `GNUPGHOME` and `KORA_APT_FINGERPRINT` in the publishing shell. The publisher checks the existing Pages key before any release write. Coordinate key renewal or rotation separately.

### Bump the version

From clean, up-to-date `master` run **one** command. The initial `0.1.0` candidate already has a version, so start it at [qualification](#qualify-a-candidate).

```sh
scripts/release.sh bump patch
```

Choose `patch` for a fix, `minor` for new functionality or `major` for a breaking release. This creates a task worktree under `~/src/worktrees/kora`, updates the project and lockfile with `uv version`, synchronizes the console and provider fixture, checks the lockfile, commits and opens a PR. If your `uv` differs, the command fetches a temporary copy of the hash-pinned CI version to avoid lockfile format changes. Pass `--local` to stop before pushing. The checkout running the command stays on its original branch. Follow the [normal review and merge rules](contributing.md). A version PR never tags or publishes.

### Qualify a candidate

After the squash merge, fast-forward a clean `master` and run

```sh
git pull --ff-only origin master
scripts/release.sh prepare
scripts/release.sh status
```

`prepare` dispatches missing manual runs of full CI, storage, conformance lifetime and packages. It never retries an unsuccessful run. Check [rerun rules](contributing.md#ci-reruns) before any recovery. `status` reads the latest manual runs for this exact commit. It fails on missing or unsuccessful jobs and checks the candidate artifact identity and expiry. If master moves, use a clean worktree at the already qualified master commit to inspect or publish it. Never mix evidence across revisions.

Inspect every linked run and its evidence, including the [release measurements](verification.md#measurements-and-qualification). On an Apple silicon Mac, download the qualified candidate to a fresh directory. The command verifies the ZIP digest, revision, six packages, Homebrew formula and APT indexes.

```sh
review="$HOME/kora-review-$(git rev-parse --short HEAD)"
scripts/release.sh status --download "$review"
tar -xzf "$review"/assets/kora-*-darwin-arm64.tar.gz -C "$review"
app="$review/kora-$(uv version --short)-darwin-arm64/bin/kora"
"$app" --version
```

### Check live compatibility

On Apple silicon, use `"$app" install-agent codex` and `"$app" install-agent pi` for first-time setup. Sign in to both using the printed commands. After inspecting the evidence, opt in to the [live Codex](verification.md#codex-with-a-chatgpt-subscription) and [live Pi](verification.md#pi-with-a-chatgpt-subscription) checks outside CI. **This step consumes your ChatGPT subscription.** It runs one native Codex check, then two batches of feedback and two weekly reports per agent, including service restarts.

```sh
scripts/release.sh live --use-subscription
```

This downloads and verifies the qualified candidate again, checks both pinned executables and uses the bundled Python and CLI in a private temporary installation. The native Codex check adds locked test dependencies in a temporary virtual environment. The command stops on the first failure. After all five checks pass, it writes `$HOME/kora-live-<artifact-id>.md` with the review ID, versions, checks and UTC completion times. It records no credentials or conversation content. Inspect the report. Repeating the command can spend more usage and requires moving the previous report first.

### Publish the reviewed bytes

Only an owner who has verified complete successful evidence may publish. Use the command printed by `live` with the actual review ID and report path. The ID binds the commit, workflow runs, attempts and candidate artifact. The live report stays on the owner's machine. The publisher checks the review ID and successful version labels in that file. The owner verifies the results.

```sh
scripts/release.sh publish --reviewed "$review_id" --live-report "$HOME/kora-live-$artifact_id.md"
```

The command verifies the candidate archive, inventory, checksums and regenerated formula. It signs and verifies APT metadata locally, checks the tap and Pages destinations and fills a draft GitHub release with the six packages, `SHA256SUMS` and the public key `kora.asc`. Only after verifying every uploaded digest does it publish `vX.Y.Z`, update `Formula/kora.rb`, push the signed indexes and public key to `gh-pages` and dispatch the documentation workflow on `master`. Release notes include the APT fingerprint.

The [Pages build](../scripts/release/pages.sh) reserves `/apt/` alongside the documentation. Before the first release it leaves the site alone. On every subsequent publication it checks the key against the latest release, verifies both signatures, downloads the two corresponding Debian packages from GitHub Releases and verifies them against the signed indexes. Only metadata lives on `gh-pages`. The publisher checks the public key, signed index, package lists and both served packages against the reviewed files.

Publication across services is sequential. If interrupted, preserve the candidate and run the same publish command again. It accepts matching assets, fills missing draft uploads and resumes incomplete channels. Mismatched tags, modified files and newer versions stop publication. Investigate conflicting drafts or partial failed uploads before correcting them. Never overwrite a published asset. Ship a new patch for a bad public release. Candidates expire after 30 days, so finish publication while the reviewed artifact is still available.
