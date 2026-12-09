#!/bin/bash
# Reconciles zhui-arch.db and zhui-arch.files inside a --network=none container.
#
# Usage: reconcile-repo.sh <repo-root> <work-dir>
#   <repo-root>: mounted repository checkout (read-only)
#   <work-dir>:  writable dir containing:
#                - new/*.pkg.tar.zst (optional)
#                - zhui-arch.db.tar.gz / zhui-arch.files.tar.gz (if existing)
#
# Writes:
#   <work-dir>/changed          ("0" or "1")
#   <work-dir>/removed.txt      (stale package names removed)
#   <work-dir>/added.txt        (package filenames added)
#   <work-dir>/zhui-arch.db     (regular file, ready for release upload)
#   <work-dir>/zhui-arch.files  (regular file, ready for release upload)
set -euo pipefail

repo_root=$1
work_dir=$2

restore_ownership() {
  if [ "$(id -u)" -eq 0 ] && [ -n "${HOST_UID:-}" ] && [ -n "${HOST_GID:-}" ] && [ -d "$work_dir" ]; then
    chown -R "${HOST_UID}:${HOST_GID}" "$work_dir" 2>/dev/null || true
  fi
}
trap restore_ownership EXIT

shopt -s nullglob
cd "$work_dir"

packages=(new/*.pkg.tar.zst)
changed=0
: > removed.txt
: > added.txt

if [ -f zhui-arch.db.tar.gz ]; then
  declare -A current=()
  parsed=1
  while IFS= read -r -d '' pkgbuild; do
    pkg_dir=$(dirname "$pkgbuild")
    # shellcheck disable=SC2016
    names=$(env -i "PATH=$PATH" bash -c 'cd "$1" && source ./PKGBUILD >/dev/null 2>&1 && printf "%s\n" "${pkgname[@]}"' _ "$pkg_dir" || true)
    if [ -z "$names" ]; then
      echo "warning: could not read pkgname from $pkgbuild, skipping stale entry cleanup" >&2
      parsed=0
      break
    fi
    while IFS= read -r name; do
      [ -n "$name" ] && current["$name"]=1
    done <<< "$names"
  done < <(find "$repo_root" -mindepth 2 -maxdepth 2 -name PKGBUILD -print0)

  if [ "$parsed" -eq 1 ]; then
    while IFS= read -r name; do
      [ -n "$name" ] || continue
      if [ -z "${current[$name]:-}" ]; then
        echo "removing stale entry: $name"
        repo-remove zhui-arch.db.tar.gz "$name" || true
        echo "$name" >> removed.txt
        changed=1
      fi
    done < <(bsdtar -xOf zhui-arch.db.tar.gz --include='*/desc' | awk '/^%NAME%$/{getline; print}')
  fi
fi

if [ ${#packages[@]} -gt 0 ]; then
  repo-add zhui-arch.db.tar.gz "${packages[@]}"
  for pkg in "${packages[@]}"; do
    basename "$pkg" >> added.txt
  done
  changed=1
fi

if [ "$changed" -eq 1 ]; then
  # Produce regular files (not symlinks) so the host upload step is independent
  # of container path resolution.
  rm -f zhui-arch.db zhui-arch.files
  cp -L zhui-arch.db.tar.gz zhui-arch.db
  cp -L zhui-arch.files.tar.gz zhui-arch.files
fi

echo "$changed" > changed
