#!/bin/bash
# Builds a single package inside the CI builder container, cleans non-regular
# files from the output directory, and normalizes filenames for GitHub artifacts.
#
# Usage:
#   run-build.sh <image> <pkg> <out-dir> [--cache rust|go|none] [--local-repo <dir>]
set -euo pipefail

if [ $# -lt 3 ]; then
  echo "Usage: $0 <image> <pkg> <out-dir> [--cache rust|go|none] [--local-repo <dir>]" >&2
  exit 2
fi

image=$1
pkg=$2
out_dir=$3
shift 3

cache_type=none
local_repo=""

while [ $# -gt 0 ]; do
  case "$1" in
    --cache)
      cache_type=$2
      shift 2
      ;;
    --local-repo)
      local_repo=$2
      shift 2
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

scratch_base=${RUNNER_TEMP:-/tmp}
work_dir="$scratch_base/work"
rm -rf "$out_dir" "$work_dir"
mkdir -p "$out_dir" "$work_dir"
out_abs=$(cd "$out_dir" && pwd)

docker_args=(
  --rm
  -e PACKAGER
  -e REPO_URL
  -e "HOST_UID=$(id -u)"
  -e "HOST_GID=$(id -g)"
  -v "$PWD/$pkg:/src:ro"
  -v "$PWD/.github/scripts/build-package.sh:/build-package.sh:ro"
  -v "$out_abs:/out"
  -v "$work_dir:/work"
)

if [ "$cache_type" = "rust" ]; then
  mkdir -p "$scratch_base/cache/cargo"
  docker_args+=(-v "$scratch_base/cache/cargo:/cache/cargo")
elif [ "$cache_type" = "go" ]; then
  mkdir -p "$scratch_base/cache/gomod"
  docker_args+=(-v "$scratch_base/cache/gomod:/cache/gomod")
fi

build_cmd=(bash /build-package.sh /src /out)
if [ -n "$local_repo" ]; then
  local_repo_abs=$(cd "$local_repo" && pwd)
  docker_args+=(-v "$local_repo_abs:/local-repo:ro")
  build_cmd+=(/local-repo)
fi

docker run "${docker_args[@]}" "$image" "${build_cmd[@]}"

# Build code runs as root in the container and could leave a symlink to a
# runner file here; the artifact upload would follow it.
find "$out_abs" -mindepth 1 ! -type f -print -delete

# Artifact names cannot contain ':', which an epoch puts in the file name.
# Release assets get the same sanitized name.
shopt -s nullglob
for f in "$out_abs"/*; do
  name=$(basename "$f")
  safe=${name//[^A-Za-z0-9._-]/_}
  [ "$name" = "$safe" ] || mv "$f" "$out_abs/$safe"
done
ls -lh "$out_abs"
