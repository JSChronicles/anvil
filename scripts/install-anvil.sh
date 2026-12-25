#!/bin/sh
# Install or upgrade the two standalone executables together.
set -eu
version=${1:-latest}
prefix=${ANVIL_INSTALL_DIR:-"$HOME/.local/anvil/bin"}
case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) platform=linux_x86_64 ;;
  Linux-aarch64|Linux-arm64) platform=linux_aarch64 ;;
  Darwin-x86_64) platform=macosx_13_0_x86_64 ;;
  Darwin-arm64) platform=macosx_13_0_arm64 ;;
  *) echo "Unsupported system or architecture" >&2; exit 1 ;;
esac
base=https://github.com/JSChronicles/anvil/releases
case "$version" in
  latest) url="$base/latest/download" ;;
  v[0-9]*) url="$base/download/$version" ;;
  *) echo "Expected latest or a release tag such as v0.44.1" >&2; exit 1 ;;
esac
archive=anvil-$platform.tar.gz
tmp=$(mktemp -d)
trap 'rm -f "$tmp/$archive" "$tmp/SHA256SUMS" "$tmp/anvil" "$tmp/anvil-rust-engine"; rmdir "$tmp"' EXIT
for file in "$archive" SHA256SUMS; do
  if [ -n "${ANVIL_RELEASE_DIR:-}" ]; then
    cp "$ANVIL_RELEASE_DIR/$file" "$tmp/$file"
  else
    curl -fsSL --proto '=https' --proto-redir '=https' "$url/$file" -o "$tmp/$file"
  fi
done
expected=$(awk -v file="$archive" '$2 == file {print $1}' "$tmp/SHA256SUMS")
if command -v sha256sum >/dev/null 2>&1; then
  actual=$(sha256sum "$tmp/$archive")
else
  actual=$(shasum -a 256 "$tmp/$archive")
fi
[ "${actual%% *}" = "$expected" ] || { echo "Archive checksum mismatch" >&2; exit 1; }
for binary in anvil anvil-rust-engine; do
  tar -xOzf "$tmp/$archive" "$binary" > "$tmp/$binary"
  test -s "$tmp/$binary"
  chmod 755 "$tmp/$binary"
done
"$tmp/anvil" --version
mkdir -p "$prefix"
for binary in anvil-rust-engine anvil; do
  install -m 755 "$tmp/$binary" "$prefix/$binary"
done
printf 'Installed Anvil in %s. Add this directory to PATH.\n' "$prefix"
