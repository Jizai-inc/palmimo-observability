#!/usr/bin/env bash
set -euo pipefail

readonly WEAVER_VERSION="0.29.0"

case "${1:-}" in
  --version)
    echo "$WEAVER_VERSION"
    exit 0
    ;;
  --check)
    found="$("${2:?weaver binary required}" --version | awk '{print $2}')"
    if [[ "$found" != "$WEAVER_VERSION" ]]; then
      echo "weaver $WEAVER_VERSION is required, found ${found:-none}" >&2
      exit 1
    fi
    exit 0
    ;;
esac

case "$(uname -s)-$(uname -m)" in
  Linux-x86_64)
    asset=weaver-x86_64-unknown-linux-gnu.tar.xz
    sha256=4d15f5cd47ff667b4a7b373c4c0ecfaeb1e8f4718a41e239ccae6a9833831da2
    ;;
  Darwin-arm64)
    asset=weaver-aarch64-apple-darwin.tar.xz
    sha256=ced60fe9bf254db9105687f43abe6cb6722c9c1dfe0e777f632a69a84a0fda20
    ;;
  *) echo "unsupported Weaver platform: $(uname -s)-$(uname -m)" >&2; exit 1 ;;
esac

destination="${1:?usage: scripts/get_weaver.sh <bin-directory> | --version | --check <binary>}"
mkdir -p "$destination"
destination="$(cd "$destination" && pwd)"
temporary="$(mktemp -d "$destination/.weaver.XXXXXX")"
trap 'rm -rf "$temporary"' EXIT
curl --fail --location --retry 3 \
  "https://github.com/open-telemetry/weaver/releases/download/v${WEAVER_VERSION}/${asset}" \
  --output "$temporary/$asset"
if command -v sha256sum >/dev/null 2>&1; then
  actual="$(sha256sum "$temporary/$asset" | awk '{print $1}')"
else
  actual="$(shasum -a 256 "$temporary/$asset" | awk '{print $1}')"
fi
if [[ "$actual" != "$sha256" ]]; then
  echo "SHA-256 mismatch for $asset: expected $sha256, found $actual" >&2
  exit 1
fi
# The archive holds one directory named after the asset.
tar -xJf "$temporary/$asset" -C "$temporary" "${asset%.tar.xz}/weaver"
chmod +x "$temporary/${asset%.tar.xz}/weaver"
mv "$temporary/${asset%.tar.xz}/weaver" "$destination/weaver"
printf '%s\n' "$destination/weaver"
