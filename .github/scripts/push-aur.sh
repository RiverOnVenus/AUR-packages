#!/bin/bash
# Pushes one or more already-built packages with pre-generated .SRCINFO to the AUR
# from a single VM using SSH ControlMaster multiplexing.
#
# Usage: push-aur.sh <srcinfo-dir> <pkg1> [pkg2 ...]
#   <srcinfo-dir>: directory containing <pkg>/.SRCINFO generated before SSH key setup
set -euo pipefail

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=.github/scripts/lib.sh
source "$script_dir/lib.sh"

srcinfo_dir=$1
shift

if [ $# -eq 0 ]; then
  echo "No packages to push to the AUR."
  exit 0
fi

# Multiplex all AUR git SSH operations over a single persistent connection to
# eliminate repeated TLS/SSH handshakes and avoid AUR connection rate limits.
ctrl_dir=$(mktemp -d)
work_base=$(mktemp -d)
trap 'ssh -S "$ctrl_dir/aur.sock" -O exit aur@aur.archlinux.org 2>/dev/null || true; rm -rf "$ctrl_dir" "$work_base"' EXIT
export GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=15 -o ControlMaster=auto -o ControlPath=$ctrl_dir/aur.sock -o ControlPersist=60"

pushed=()
unchanged=()
failed=()

for pkg in "$@"; do
  echo "::group::Push $pkg to AUR"
  if [ ! -f "$srcinfo_dir/$pkg/.SRCINFO" ]; then
    echo "::error::missing generated .SRCINFO for $pkg"
    failed+=("$pkg")
    echo "::endgroup::"
    continue
  fi

  aur_dir="$work_base/$pkg"
  if ! retry 3 5 git clone "ssh://aur@aur.archlinux.org/${pkg}.git" "$aur_dir"; then
    echo "::error::failed to clone AUR repo for $pkg"
    failed+=("$pkg")
    echo "::endgroup::"
    continue
  fi

  # Remove all tracked/untracked files including subdirectories, keeping .git.
  find "$aur_dir" -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +

  # Copy package directory contents and generated .SRCINFO, excluding local metadata.
  cp -a "$pkg/." "$aur_dir/"
  cp -f "$srcinfo_dir/$pkg/.SRCINFO" "$aur_dir/.SRCINFO"
  rm -f "$aur_dir/.nvchecker.toml"

  message=$(git log -n1 --pretty='%B' -- "$pkg")

  status=0
  (
    cd "$aur_dir"
    git config user.name "GitHub Action"
    git config user.email "action@github.com"

    # Brand-new AUR repos have an unborn HEAD; ensure it targets master.
    if ! git rev-parse --verify HEAD >/dev/null 2>&1; then
      git symbolic-ref HEAD refs/heads/master
    fi

    git add -A
    if git rev-parse --verify HEAD >/dev/null 2>&1 && git diff --cached --quiet; then
      echo "$pkg has no AUR changes"
      exit 10
    fi

    git commit -m "Update from GitHub Actions: $message

https://github.com/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}"
    retry 3 5 git push origin HEAD:master
  ) || status=$?

  if [ "$status" -eq 0 ]; then
    echo "::notice::pushed $pkg to the AUR"
    pushed+=("$pkg")
  elif [ "$status" -eq 10 ]; then
    unchanged+=("$pkg")
  else
    echo "::error::failed to push $pkg to the AUR"
    failed+=("$pkg")
  fi
  echo "::endgroup::"
done

if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  {
    echo "## AUR Push Summary"
    echo
    echo "- **Pushed:** ${#pushed[@]}"
    echo "- **Unchanged:** ${#unchanged[@]}"
    echo "- **Failed:** ${#failed[@]}"
    echo
    if [ ${#pushed[@]} -gt 0 ]; then
      echo "### Pushed"
      printf -- "- \`%s\`\n" "${pushed[@]}"
      echo
    fi
    if [ ${#unchanged[@]} -gt 0 ]; then
      echo "### Unchanged"
      printf -- "- \`%s\`\n" "${unchanged[@]}"
      echo
    fi
    if [ ${#failed[@]} -gt 0 ]; then
      echo "### Failed"
      printf -- "- \`%s\`\n" "${failed[@]}"
      echo
    fi
  } >> "$GITHUB_STEP_SUMMARY"
fi

[ ${#failed[@]} -eq 0 ]
