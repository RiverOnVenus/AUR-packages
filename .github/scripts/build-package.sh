#!/bin/bash
# Builds one package directory inside a clean Arch Linux container.
#
# Usage: build-package.sh <package-dir> <output-dir> [local-repo-dir]
#
# Compatible with both the pre-upgraded ghcr.io/<owner>/aur-builder image and
# vanilla archlinux:base-devel. Uses libalpm's parallel downloader with retries
# instead of serial curl XferCommand, and installs paru/archlinuxcn-keyring
# lazily only when at least one dependency is missing from official repos and
# zhui-arch.
set -euo pipefail

src=$1
out=$2
local_repo=${3:-}

cleanup_ownership() {
  # Clean scratch tree inside the container before exit so the host runner
  # (whose UID may differ from builder) never hits Permission denied on cleanup.
  rm -rf /work/pkg 2>/dev/null || true
  if [ -n "${HOST_UID:-}" ] && [ -n "${HOST_GID:-}" ]; then
    for dir in "$out" /work /cache/cargo /cache/gomod; do
      if [ -d "$dir" ]; then
        chmod -R u+rwX,go+rX "$dir" 2>/dev/null || true
        chown -R "${HOST_UID}:${HOST_GID}" "$dir" 2>/dev/null || true
      fi
    done
  fi
}
trap cleanup_ownership EXIT

warn() {
  local text=${1:-}
  [ -n "$text" ] || return 0
  text="${text//'%'/'%25'}"
  text="${text//$'\n'/'%0A'}"
  text="${text//$'\r'/'%0D'}"
  echo "::warning::$text"
}

# Retry pacman on transient mirror or GitHub release stalls. On retries, disable
# libalpm's 10s low-speed cutoff so slow release assets finish cleanly while
# keeping full ParallelDownloads speed (pacman resumes cached files in
# /var/cache/pacman/pkg/).
retry_pacman() {
  local attempt=1
  local max_attempts=4
  while true; do
    if [ "$attempt" -eq 1 ]; then
      if pacman "$@"; then
        return 0
      fi
    else
      if pacman --disable-download-timeout "$@"; then
        return 0
      fi
    fi
    if [ "$attempt" -ge "$max_attempts" ]; then
      return 1
    fi
    local delay=$((attempt * 5))
    echo "pacman attempt $attempt/$max_attempts failed; retrying in ${delay}s" >&2
    sleep "$delay"
    attempt=$((attempt + 1))
  done
}

install_paru() {
  echo "Enabling [archlinuxcn] temporarily to install paru for AUR dependencies"
  cat >> /etc/pacman.conf <<'EOF'
# BEGIN CI ARCHLINUXCN
[archlinuxcn]
Server = https://repo.archlinuxcn.org/$arch
# END CI ARCHLINUXCN
EOF
  pacman-key --init
  retry_pacman -Sy --noconfirm archlinuxcn-keyring
  retry_pacman -S --noconfirm paru
  pacman -Rns --noconfirm archlinuxcn-keyring
  sed -i '/^# BEGIN CI ARCHLINUXCN$/,/^# END CI ARCHLINUXCN$/d' /etc/pacman.conf
  rm -f /var/lib/pacman/sync/archlinuxcn.db*
}

echo "::group::Configure pacman"
# Ensure high-concurrency downloads without disabling libalpm's parallel engine.
if grep -q '^#\?ParallelDownloads' /etc/pacman.conf; then
  sed -i 's/^#\?ParallelDownloads.*/ParallelDownloads = 10/' /etc/pacman.conf
else
  sed -i '/^\[options\]/a ParallelDownloads = 10' /etc/pacman.conf
fi

# Enable [multilib] idempotently (already enabled in aur-builder).
if ! grep -q '^\[multilib\]$' /etc/pacman.conf; then
  cat >> /etc/pacman.conf <<'EOF'

[multilib]
Include = /etc/pacman.d/mirrorlist
EOF
fi

# Mount intra-batch freshly built packages at highest priority if provided,
# so dependent packages built in stage 2 resolve against new builds first.
if [ -n "$local_repo" ] && [ -f "$local_repo/ci-local.db.tar.gz" ]; then
  sed -i "/^\[core\]$/i [ci-local]\nSigLevel = Optional TrustAll\nServer = file://${local_repo}\n" /etc/pacman.conf
fi

# Dependencies resolve from official repositories first, then from this
# repository's own release, so a package depending on another one here gets
# the reviewed build instead of the AUR version. Only what neither provides
# falls through to the AUR.
repo_url=${REPO_URL:-https://github.com/RiverOnVenus/AUR-packages/releases/download/zhui-arch}
code=$(curl -sSLo /dev/null -w '%{http_code}' --retry 3 --retry-delay 5 \
  "$repo_url/zhui-arch.db" || true)
case "$code" in
  200)
    printf '\n[zhui-arch]\nSigLevel = Optional TrustAll\nServer = %s\n' "$repo_url" >> /etc/pacman.conf
    ;;
  404)
    warn "zhui-arch database not found, building without it"
    ;;
  *)
    echo "::error::could not reach the zhui-arch database (HTTP ${code:-none})"
    exit 1
    ;;
esac

retry_pacman -Syu --noconfirm

# The repository publishes no debug packages, so none is built, for AUR
# dependencies either. The last OPTIONS entry wins, and a PKGBUILD's own
# options still override it.
mkdir -p /etc/makepkg.conf.d
echo "OPTIONS+=('!debug')" > /etc/makepkg.conf.d/no-debug.conf
echo "::endgroup::"

echo "::group::Prepare build user"
if ! id -u builder >/dev/null 2>&1; then
  useradd -m builder
fi
echo 'builder ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/builder
chmod 0440 /etc/sudoers.d/builder

# Use mounted fast host scratch directory if provided to avoid overlayfs overhead.
if [ -d /work ] && [ -w /work ]; then
  work=/work/pkg
else
  work=/home/builder/pkg
fi
rm -rf "$work"
cp -a "$src" "$work"
chown -R builder:builder "$work"

# Wire optional per-package download caches (strictly scoped to this package).
builder_env=()
if [ -d /cache/cargo ]; then
  chown -R builder:builder /cache/cargo
  builder_env+=("CARGO_HOME=/cache/cargo")
fi
if [ -d /cache/gomod ]; then
  chown -R builder:builder /cache/gomod
  builder_env+=("GOMODCACHE=/cache/gomod")
fi

# Default parallel build flags to available cores.
ncpu=$(nproc)
export MAKEFLAGS="${MAKEFLAGS:--j${ncpu}}"
export CMAKE_BUILD_PARALLEL_LEVEL="${CMAKE_BUILD_PARALLEL_LEVEL:-${ncpu}}"
echo "MAKEFLAGS=$MAKEFLAGS CMAKE_BUILD_PARALLEL_LEVEL=$CMAKE_BUILD_PARALLEL_LEVEL"
echo "::endgroup::"

as_builder() {
  # runuser keeps MAKEFLAGS, CMAKE_BUILD_PARALLEL_LEVEL, and PACKAGER.
  if [ ${#builder_env[@]} -gt 0 ]; then
    (cd "$work" && runuser -u builder -- env "${builder_env[@]}" "$@")
  else
    (cd "$work" && runuser -u builder -- "$@")
  fi
}

echo "::group::Install dependencies"
as_builder makepkg --printsrcinfo > /tmp/srcinfo
pkgbase=$(sed -nE 's/^pkgbase = //p' /tmp/srcinfo | head -n 1)
# Reading .SRCINFO also covers architecture-specific arrays such as
# depends_x86_64, which sourcing the PKGBUILD would miss.
mapfile -t deps < <(sed -nE 's/^\t(depends|makedepends|checkdepends)(_x86_64)? = //p' /tmp/srcinfo | sort -u)

if [ ${#deps[@]} -gt 0 ]; then
  # Filter to deps not already satisfied by base-devel.
  mapfile -t missing_deps < <(pacman -T "${deps[@]}" || true)
  if [ ${#missing_deps[@]} -gt 0 ]; then
    if pacman -Sp --noconfirm --print-format '' "${missing_deps[@]}" >/dev/null 2>&1; then
      echo "All ${#missing_deps[@]} missing dependencies resolved from sync repos (skipping paru)"
      retry_pacman -S --noconfirm --needed --asdeps "${missing_deps[@]}"
    else
      repo_deps=()
      aur_deps=()
      for dep in "${missing_deps[@]}"; do
        if pacman -Sp --noconfirm --print-format '' "$dep" >/dev/null 2>&1; then
          repo_deps+=("$dep")
        else
          aur_deps+=("$dep")
        fi
      done
      if [ ${#repo_deps[@]} -gt 0 ]; then
        echo "Installing ${#repo_deps[@]} repository dependencies via pacman"
        retry_pacman -S --noconfirm --needed --asdeps "${repo_deps[@]}"
      fi
      if [ ${#aur_deps[@]} -gt 0 ]; then
        echo "Installing ${#aur_deps[@]} AUR dependencies via paru: ${aur_deps[*]}"
        install_paru
        as_builder paru -S --noconfirm --needed --asdeps --skipreview --nocheck --removemake "${aur_deps[@]}"
        pacman -Rns --noconfirm paru
      fi
    fi
  else
    echo "All ${#deps[@]} dependencies already satisfied"
  fi
fi
echo "::endgroup::"

echo "::group::Make package"
as_builder makepkg --noconfirm --syncdeps 2>&1 | tee /tmp/build.log
warn "$(grep 'WARNING' /tmp/build.log || true)"
echo "::endgroup::"

echo "::group::Collect packages"
# makepkg has written the pkgver() result back into the PKGBUILD by now, so
# the list names the files that were actually built.
# When a PKGBUILD turns debug back on, the list also names the debug package,
# whether or not one was built.
mapfile -t files < <(as_builder makepkg --packagelist)
copied=0
for f in "${files[@]}"; do
  [ -f "$f" ] || continue
  name=$(basename "$f")
  [ "${name%-*-*-*}" = "$pkgbase-debug" ] && continue
  pacman -Qip "$f"
  mapfile -t pkg_files < <(pacman -Qlp "$f")
  echo "Package file count: ${#pkg_files[@]}"
  printf '%s\n' "${pkg_files[@]:0:50}"
  if [ "${#pkg_files[@]}" -gt 50 ]; then
    echo "... ($(( ${#pkg_files[@]} - 50 )) more files omitted)"
  fi
  cp "$f" "$out/"
  copied=$((copied + 1))
done
if [ "$copied" -eq 0 ]; then
  echo "::error::no built packages found for $pkgbase"
  exit 1
fi
echo "::endgroup::"

echo "::group::Run namcap"
retry_pacman -S --noconfirm --needed namcap
namcap_pb=$(as_builder namcap PKGBUILD || true)
[ -n "$namcap_pb" ] && echo "$namcap_pb" && warn "$namcap_pb"
shopt -s nullglob
for f in "$out"/*.pkg.tar.*; do
  namcap_pkg=$(namcap "$f" || true)
  [ -n "$namcap_pkg" ] && echo "$namcap_pkg" && warn "$namcap_pkg"
done
echo "::endgroup::"
