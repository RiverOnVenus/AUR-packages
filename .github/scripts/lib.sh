#!/bin/bash
# Shared helpers for AUR-packages CI scripts.

# Strip comments, leading/trailing whitespace, and blank lines from stdin.
parse_list() {
  sed -e 's/^[[:space:]]*//' -e 's/#.*//' -e 's/[[:space:]]*$//' | grep -v '^$' || true
}

# Returns 0 if a package directory is a VCS package refreshed by devel.yml
# (defines pkgver() and is not a -bin package).
is_vcs_pkg() {
  local dir=$1
  local pkgbuild="$dir/PKGBUILD"
  [ -f "$pkgbuild" ] || return 1
  case "$dir" in
    *-bin) return 1 ;;
  esac
  grep -Eq '^[[:space:]]*pkgver[[:space:]]*\(\)' "$pkgbuild"
}

# Emit a GitHub Actions warning annotation with proper escaping.
warn() {
  local text=${1:-}
  [ -n "$text" ] || return 0
  text="${text//'%'/'%25'}"
  text="${text//$'\n'/'%0A'}"
  text="${text//$'\r'/'%0D'}"
  echo "::warning::$text"
}

# Retry a command with linear backoff: retry <max_attempts> <base_delay_sec> <cmd...>
retry() {
  local max_attempts=$1
  local base_delay=$2
  shift 2
  local attempt=1
  while true; do
    if "$@"; then
      return 0
    fi
    if [ "$attempt" -ge "$max_attempts" ]; then
      return 1
    fi
    local delay=$((attempt * base_delay))
    echo "Attempt $attempt/$max_attempts failed; retrying in ${delay}s: $*" >&2
    sleep "$delay"
    attempt=$((attempt + 1))
  done
}

# Pull a preferred GHCR CI image if available (optionally authenticating via
# GH_TOKEN, then immediately logging out so credentials never linger), falling
# back to archlinux:base-devel. Prints the resolved image name to stdout.
resolve_image() {
  local target=$1
  local fallback=${2:-archlinux:base-devel}
  local owner_raw=${GITHUB_REPOSITORY_OWNER:-}
  if [ -n "$owner_raw" ]; then
    local owner
    owner=$(tr '[:upper:]' '[:lower:]' <<< "$owner_raw")
    local candidate="ghcr.io/${owner}/${target}:latest"
    if [ -n "${GH_TOKEN:-}" ] && [ -n "${GITHUB_ACTOR:-}" ]; then
      echo "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin >&2 2>/dev/null || true
    fi
    local pulled=0
    if docker pull "$candidate" >&2 2>/dev/null; then
      pulled=1
    fi
    docker logout ghcr.io >&2 2>/dev/null || true
    if [ "$pulled" -eq 1 ]; then
      echo "$candidate"
      return 0
    fi
    echo "GHCR image $candidate unavailable; falling back to $fallback" >&2
  fi
  docker pull "$fallback" >&2
  echo "$fallback"
}

# Rebuild the temporary [ci-local] pacman database inside an offline,
# unprivileged container so stage 2 builds resolve freshly built stage 1/2
# packages first.
refresh_local_db() {
  local image=$1
  local repo_dir=$2
  local repo_abs
  repo_abs=$(cd "$repo_dir" && pwd)
  local pkgs=()
  local saved_nullglob
  saved_nullglob=$(shopt -p nullglob || true)
  shopt -s nullglob
  pkgs=("$repo_abs"/*.pkg.tar.zst)
  eval "$saved_nullglob"
  if [ ${#pkgs[@]} -gt 0 ]; then
    docker run --rm --network=none --user "$(id -u):$(id -g)" \
      -e HOME=/tmp \
      -v "$repo_abs:/local-repo" \
      "$image" bash -euo pipefail -c 'cd /local-repo && rm -f ci-local.db* ci-local.files* && repo-add ci-local.db.tar.gz *.pkg.tar.zst'
  fi
}
