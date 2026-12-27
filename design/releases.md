# Installing and releasing Kora

The Kora application has its own `X.Y.Z` version. Graph releases, database migrations and pinned agents have separate lifecycles. Check [GitHub Releases](https://github.com/realkarych/kora/releases) for the version marked **Latest**. Before the first stable release, use the [source installation](../docs/src/content/docs/install.md#install-from-source).

| Operating system | Architecture | Package channels | Personal agents |
| --- | --- | --- | --- |
| macOS | Apple silicon (arm64) | Homebrew, archive | Claude Code 2.1.302, Codex 0.179.0 or Pi 1.10.0 |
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

On Apple silicon, run `kora setup` for Codex, `kora setup --pi` for Pi or `kora setup --claude` for Claude Code. Kora looks for the pinned native executable under `$HOME/.local/share/kora/<agent>/<version>/` before searching `PATH`. An explicit `--codex`, `KORA_PERSONAL_CLAUDE`, `KORA_PERSONAL_CODEX` or `KORA_PERSONAL_PI` selects an absolute native path. Kora refuses wrappers. Install native [Claude Code](verification.md#personal-claude-code) separately. For Codex or Pi, run `kora install-agent codex` or `kora install-agent pi` and follow the printed sign-in instructions. Repeat setup and check `kora doctor --personal`. See the [personal example](../docs/src/content/docs/install.md#set-up-personal-runs-on-apple-silicon) for the difference between preview and execution.

`kora update` checks GitHub on demand and shows upgrade advice. It changes no files. Before upgrading, stop the personal service with `kora down` and [back up the data](data.md#personal-sqlite-backups-and-upgrades). Use `brew upgrade realkarych/tap/kora`, `sudo apt update && sudo apt install --only-upgrade kora` or a new archive directory. Follow the database upgrade procedure when required, then check `kora --version`, `kora setup` and `kora doctor --personal`. A software downgrade cannot reverse a schema change. Removing a package preserves personal data, agent installations and private Homebrew copies. Remove unused version directories only after their processes have stopped.

## Release cycle

Release Kora from GitHub. The tag sets the version. You need no local checkout, version PR, command or subscription.

1. In [Releases](https://github.com/realkarych/kora/releases), choose **Draft a new release**. Create a new tag such as `v0.1.0` on `master`. Add a title and notes, select **This is a pre-release** and click **Publish release**. Leave the asset list empty. The pre-release and source are public immediately.
2. After [Release packages](https://github.com/realkarych/kora/actions/workflows/packages.yml) finishes, open the matching [Publish Kora](https://github.com/realkarych/kora/actions/workflows/publish.yml) run. Choose **Review deployments**, select **kora-release** and click **Approve and deploy**. Either `realkarych` or `klukashka` can start and approve a release.

Use a higher `vX.Y.Z` each time. After `v0.1.0`, choose `v0.1.1` for a patch, `v0.2.0` for a minor release or `v1.0.0` for a major release. Each component has up to nine decimal digits with no leading zeroes. Use the pre-release checkbox on the final version tag. Saving a draft, pushing a tag alone or editing release notes does not start distribution.

### What gets published

The [build](../.github/workflows/packages.yml) runs with read-only access. Each runner applies the tag version to its disposable checkout using the pinned uv. Only Kora's version may change in the lockfile. The Python package, console, fixture, launchers, archives, Debian packages and formula use that version. The source checkout keeps its development version. The build binds the packages to the tag, commit, release ID and workflow attempt.

The [publisher](../.github/workflows/publish.yml) runs from `master`. Its summary links the pre-release, commit, build and candidate digest. Approval authorizes just that build. The publisher downloads the same artifact, verifies its digest and contents, and signs the APT indexes. It adds the four archives, two Debian packages, `SHA256SUMS` and the public key `kora.asc` to the existing pre-release. Once the eight uploaded digests match, it keeps the title and notes, appends installation information and the signing fingerprint, and marks the release **Latest**.

The publisher then updates only `Formula/kora.rb` in `realkarych/homebrew-tap`, pushes the signed indexes and public key to Kora's `gh-pages` branch, and starts **Documentation** on `master`. The [Pages build](../scripts/release/pages.sh) verifies the signatures and the two Debian packages downloaded from Releases before serving them alongside the guide under `/apt/`. The publisher checks the served files. Wait for **Publish Kora** to finish before starting the next release.

### Recovery

If publication is interrupted, use **Re-run failed jobs** in the same **Publish Kora** run and approve the deployment again when prompted. Matching files and commits are reused. If GitHub left an [empty upload](https://docs.github.com/en/rest/releases/assets#upload-a-release-asset), the publisher removes only its own unfinished placeholder for an expected pre-release asset. The publisher refuses a moved tag, changed candidate, conflicting upload or channel downgrade. Never replace published files. Fix a bad stable release with a higher patch version. Candidate artifacts expire after 30 days.

If the build itself fails, the pre-release stays public and the stable channels stay put. Apply the [CI rerun rules](contributing.md#ci-reruns) to that build. An eligible build retry needs **Re-run all jobs** so every package belongs to one attempt. For a source fix, merge the fix and choose a new tag.

### Repository configuration

Keep the `kora-release` environment restricted to the `master` branch with the two owners as required reviewers and administrator bypass disabled. Only the publishing job uses it. Keep release immutability off because the pre-release must accept files after it becomes public. The Pages deployment environment stays restricted to `master`.

| Environment setting | Purpose |
| --- | --- |
| Secret `KORA_APT_SIGNING_KEY` | ASCII-armored dedicated OpenPGP signing subkey, with the primary private key kept offline |
| Secret `KORA_APT_PASSPHRASE` | Unlocks the subkey in an isolated temporary keyring |
| Variable `KORA_APT_FINGERPRINT` | Full uppercase primary fingerprint |
| Secret `KORA_TAP_DEPLOY_KEY` | SSH deploy key with write access to `realkarych/homebrew-tap` only |

Keep the encrypted backup and revocation certificate separate from the repository. The initial primary fingerprint is `EE6B04CF781C847E67E580C570B8B464B11ADFC5`. Plan renewal before the signing subkey expires on 25 December 2028 UTC. Coordinate key rotation separately. The publisher stops if the public key differs from the one already on Pages.
