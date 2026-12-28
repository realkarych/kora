#!/bin/bash
set -euo pipefail

stable='^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$'
if [[ $# != 2 || ! $1 =~ $stable || ! -d $2 ]]; then
    echo 'Usage: scripts/release/brew.sh VERSION ASSET_DIR' >&2
    exit 2
fi

version=$1
assets=$2
base=https://github.com/realkarych/kora/releases/download/v$version
hash=(shasum -a 256)
if command -v sha256sum >/dev/null; then
    hash=(sha256sum)
fi

platform() {
    local os=$1 arch=$2 file digest
    file=kora-$version-$os-$arch.tar.gz
    if [[ ! -s $assets/$file || ! -f $assets/$file || -L $assets/$file ]]; then
        echo "Missing or invalid release archive: $file" >&2
        return 1
    fi
    digest=$("${hash[@]}" < "$assets/$file") || return 1
    digest=${digest%% *}
    [[ $digest =~ ^[0-9a-f]{64}$ ]] || return 1
    printf '      url "%s/%s", using: :nounzip\n      sha256 "%s"' "$base" "$file" "$digest"
}

mac_arm=$(platform darwin arm64)
mac_intel=$(platform darwin amd64)
linux_arm=$(platform linux arm64)
linux_intel=$(platform linux amd64)

cat <<RUBY
class Kora < Formula
  desc "Self-hosted orchestration for coding agents"
  homepage "https://github.com/realkarych/kora"
  version "$version"
  license "Apache-2.0"

  on_macos do
    on_arm do
$mac_arm
    end
    on_intel do
$mac_intel
    end
  end

  on_linux do
    on_arm do
$linux_arm
    end
    on_intel do
$linux_intel
    end
  end
RUBY

cat <<'RUBY'

  def install
    archive = File.basename(stable.url)
    libexec.install archive
    (bin/"kora").write "#!/bin/bash\n" + <<~BASH
      set -euo pipefail
      command=${0##*/}
      if [[ $command == kora && $# == 1 && $1 == --version ]]; then
          echo "kora #{version}"
          exit 0
      fi
      [[ $command == kora || $command == kora-runner ]] || exit 1

      refuse() {
          echo "kora: unsafe or incomplete Homebrew installation" >&2
          exit 1
      }

      private_dir() {
          [[ -d $1 && ! -L $1 && -O $1 && $(find "$1" -prune -perm 0700) == "$1" ]] || refuse
      }

      if [[ -z ${HOME:-} ]]; then
          echo "kora: set HOME to your home directory to run the Homebrew installation" >&2
          exit 1
      fi
      [[ $HOME == /* && -O $HOME && ! -L $HOME ]] || refuse
      base=$HOME/.kora-homebrew
      name=#{File.basename(archive, ".tar.gz")}
      digest=#{stable.checksum}
      root=$base/$name-$digest
      (
          PATH=/usr/bin:/bin
          umask 077
          [[ $(find "$HOME" -prune -type d ! -perm -0020 ! -perm -0002) == "$HOME" ]] || refuse
          mkdir -p "$base"
          private_dir "$base"
          if [[ ! -e $root && ! -L $root ]]; then
              archive=#{(libexec/archive).to_s.shellescape}
              [[ -f $archive && ! -L $archive ]] || refuse
              stage=$(mktemp -d "$base/.install.XXXXXXXX")
              trap 'rm -rf "$stage"' EXIT
              cp "$archive" "$stage/archive"
              if [[ -x /usr/bin/sha256sum ]]; then
                  actual=$(sha256sum < "$stage/archive")
              else
                  actual=$(shasum -a 256 < "$stage/archive")
              fi
              [[ ${actual%% *} == "$digest" ]] || refuse
              unset TAR_OPTIONS
              mkdir "$stage/$name-$digest"
              tar -xzpf "$stage/archive" -C "$stage/$name-$digest" --strip-components=1 "$name"
              mv -n "$stage/$name-$digest" "$base/" 2>/dev/null || [[ -d $root ]] || refuse
          fi
          private_dir "$root"
          [[ -d $root/runtime && ! -L $root/runtime ]] || refuse
          [[ -d $root/bin && ! -L $root/bin && -f $root/bin/$command && ! -L $root/bin/$command ]] || refuse
      )
      exec "$root/bin/$command" "$@"
    BASH
    bin.install_symlink "kora" => "kora-runner"
  end

  test do
    assert_equal "kora #{version}", shell_output("#{bin}/kora --version").strip
    assert_match "kora", shell_output("#{bin}/kora --help")
  end
end
RUBY
