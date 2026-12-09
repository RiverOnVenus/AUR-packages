#!/bin/bash
# Generates .SRCINFO files for one or more packages inside a single offline,
# unprivileged container mounted read-only over the repository checkout.
#
# Usage: generate-srcinfo.sh <image> <output-dir> <pkg1> [pkg2 ...]
set -euo pipefail

if [ $# -lt 3 ]; then
  echo "Usage: $0 <image> <output-dir> <pkg1> [pkg2 ...]" >&2
  exit 2
fi

image=$1
out_dir=$2
shift 2

mkdir -p "$out_dir"
out_abs=$(cd "$out_dir" && pwd)

docker run --rm --network=none --user "$(id -u):$(id -g)" \
  -e HOME=/tmp \
  -e BUILDDIR=/tmp/makepkg \
  -e PKGDEST=/tmp/makepkg \
  -e SRCDEST=/tmp/makepkg \
  -e SRCPKGDEST=/tmp/makepkg \
  -e LOGDEST=/tmp/makepkg \
  -v "$PWD:/repo:ro" \
  -v "$out_abs:/out" \
  "$image" bash -euo pipefail -c '
    mkdir -p /tmp/makepkg
    for pkg in "$@"; do
      mkdir -p "/out/$pkg"
      (cd "/repo/$pkg" && makepkg --printsrcinfo > "/out/$pkg/.SRCINFO")
    done
  ' _ "$@"

for pkg in "$@"; do
  srcinfo="$out_abs/$pkg/.SRCINFO"
  if [ ! -s "$srcinfo" ] || ! grep -q '^pkgbase = ' "$srcinfo"; then
    echo "::error::generated invalid or empty .SRCINFO for $pkg" >&2
    exit 1
  fi
done
