#!/usr/bin/env python3
"""Generate build, dependent-build, and AUR push matrices for push_aur.yml.

Features:
- Diffs against the last fully successful push run (with API retry) so failed
  or concurrency-superseded runs are automatically retried.
- Detects package deletions so publish-repo is skipped on pure docs/metadata
  commits while always reconciling removed packages.
- Splits builds into:
    * stage1 (`matrix`): parallel packages with no in-batch internal deps.
    * stage2 (`dependent_list`): topologically ordered packages that depend on
      another package being built in the same run (e.g. herdr-core-bin ->
      herdr-app-bin, python-thefuzz -> python-dbgpu -> whichllm).
- Detects per-package build cache type (`rust` / `go` / `none`) so only Rust
  and Go packages incur cache restore/save overhead.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections import defaultdict, deque
from pathlib import Path

from ci_common import parse_list, parse_list_lines


def run_cmd(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=True, check=check)


def gh_last_success_sha(repo: str) -> str:
    url = (
        f"repos/{repo}/actions/workflows/push_aur.yml/runs"
        "?branch=master&event=push&status=success&per_page=1"
    )
    last_err = ""
    for attempt in range(1, 5):
        res = run_cmd(
            ["gh", "api", url, "--jq", ".workflow_runs[0].head_sha // empty"],
            check=False,
        )
        if res.returncode == 0:
            return res.stdout.strip()
        last_err = res.stderr.strip()
        if attempt < 4:
            time.sleep(attempt * 5)
    print(f"::error::could not read the last successful run: {last_err}", file=sys.stderr)
    sys.exit(1)


def is_ancestor(older: str, newer: str) -> bool:
    res = run_cmd(["git", "merge-base", "--is-ancestor", older, newer], check=False)
    return res.returncode == 0


def resolve_pr_base(pr_base: str, head: str) -> str:
    """Resolve the merge-base between PR base and head so unrelated commits on
    the target branch are excluded from the PR diff."""
    res = run_cmd(["git", "merge-base", pr_base, head], check=False)
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    return pr_base


def all_package_dirs() -> list[str]:
    return sorted(
        p.name for p in Path(".").iterdir() if p.is_dir() and (p / "PKGBUILD").is_file()
    )


def detect_cache_type(pkg_dir: str) -> str:
    pb = Path(pkg_dir) / "PKGBUILD"
    txt = pb.read_text(encoding="utf-8", errors="replace")
    if pkg_dir.endswith("-bin"):
        return "none"
    if re.search(r"\bcargo\b", txt) or re.search(r"['\"]rust['\"]", txt):
        return "rust"
    if re.search(r"\bgo\s+(build|install|test)\b", txt):
        return "go"
    return "none"


def inspect_internal_deps(pkgs: list[str]) -> dict[str, set[str]]:
    """Return {pkg: {other_pkg_in_batch, ...}} for internal dependencies."""
    if len(pkgs) <= 1:
        return {p: set() for p in pkgs}

    # Source PKGBUILDs in one isolated subprocess (no tokens in env).
    script = r"""
for d in "$@"; do
  (
    source "$d/PKGBUILD" >/dev/null 2>&1 || exit 0
    printf 'PKG:%s\n' "$d"
    for v in "${pkgname[@]}" "${provides[@]}"; do
      [ -n "$v" ] && printf 'PROV:%s\n' "$v"
    done
    for v in "${depends[@]}" "${makedepends[@]}" "${checkdepends[@]}" "${depends_x86_64[@]}" "${makedepends_x86_64[@]}" "${checkdepends_x86_64[@]}"; do
      [ -n "$v" ] && printf 'DEP:%s\n' "$v"
    done
  )
done
"""
    clean_env = {k: v for k, v in os.environ.items() if "TOKEN" not in k and "SECRET" not in k}
    res = subprocess.run(
        ["bash", "-c", script, "_", *pkgs],
        text=True,
        capture_output=True,
        env=clean_env,
        check=False,
    )

    provides_to_dir: dict[str, str] = {p: p for p in pkgs}
    raw_deps: dict[str, set[str]] = {p: set() for p in pkgs}
    cur: str | None = None
    strip_ver = re.compile(r"[<>=].*$")
    for line in res.stdout.splitlines():
        if line.startswith("PKG:"):
            cur = line[4:]
        elif line.startswith("PROV:") and cur is not None:
            name = strip_ver.sub("", line[5:]).strip()
            if name:
                provides_to_dir[name] = cur
        elif line.startswith("DEP:") and cur is not None:
            name = strip_ver.sub("", line[4:]).strip()
            if name:
                raw_deps[cur].add(name)

    internal: dict[str, set[str]] = {}
    for p in pkgs:
        internal[p] = {
            provides_to_dir[d]
            for d in raw_deps[p]
            if d in provides_to_dir and provides_to_dir[d] != p
        }
    return internal


def split_stages(pkgs: list[str]) -> tuple[list[str], list[str]]:
    """Split pkgs into parallel stage1 and topologically ordered stage2."""
    if len(pkgs) <= 1:
        return list(pkgs), []

    deps = inspect_internal_deps(pkgs)
    stage1 = sorted(p for p in pkgs if not deps[p])
    stage2_set = set(pkgs) - set(stage1)
    if not stage2_set:
        return stage1, []

    # Kahn topological sort on stage2_set (all deps in stage1 are already satisfied).
    indeg: dict[str, int] = {}
    adj: dict[str, list[str]] = defaultdict(list)
    for p in sorted(stage2_set):
        s2_deps = deps[p] & stage2_set
        indeg[p] = len(s2_deps)
        for d in s2_deps:
            adj[d].append(p)

    q = deque(sorted(p for p, deg in indeg.items() if deg == 0))
    ordered: list[str] = []
    while q:
        node = q.popleft()
        ordered.append(node)
        for nxt in sorted(adj[node]):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                q.append(nxt)

    # Append any cycle members deterministically so nothing is ever dropped.
    remaining = sorted(stage2_set - set(ordered))
    ordered.extend(remaining)
    return stage1, ordered


def write_output(pairs: dict[str, str]) -> None:
    out_file = os.environ.get("GITHUB_OUTPUT")
    lines = [f"{k}={v}" for k, v in pairs.items()]
    if out_file:
        with open(out_file, "a", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line + "\n")
    else:
        for line in lines:
            print(line)


def main() -> int:
    event = os.environ.get("EVENT", "push")
    requested = os.environ.get("REQUESTED", "").strip()
    push_aur_input = os.environ.get("PUSH_AUR", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    sha = os.environ.get("GITHUB_SHA", "HEAD")

    aur_list = parse_list(Path("aur-packages.txt"))
    aur_set = set(aur_list)
    for p in aur_list:
        if not (Path(p) / "PKGBUILD").is_file():
            print(f"::error::aur-packages.txt entry has no PKGBUILD: {p}", file=sys.stderr)
            return 1

    base = ""
    scope = "all"
    if event == "push":
        base = gh_last_success_sha(repo)
        if not base:
            print("no successful push run found, building everything")
        elif is_ancestor(base, sha):
            print(f"diffing against last successful push: {base}")
            scope = "diff"
        elif is_ancestor(sha, base):
            print(f"{sha} is older than the last successful push {base}, nothing to do")
            scope = "none"
        else:
            print(f"last successful push {base} is not in this history, building everything")
    elif event == "pull_request":
        pr_base = os.environ.get("PR_BASE_SHA", "").strip()
        if pr_base:
            base = resolve_pr_base(pr_base, sha)
            scope = "diff"
            print(f"diffing PR against merge-base: {base} (base tip: {pr_base})")

    candidates: list[str] = []
    has_deletions = False
    ci_changed = False

    if event == "workflow_dispatch" and requested:
        candidates = sorted(set(requested.split()))
        for p in candidates:
            if "/" in p or p in (".", ".."):
                print(f"::error::invalid requested package: {p}", file=sys.stderr)
                return 1
            if not (Path(p) / "PKGBUILD").is_file():
                print(f"::error::requested package has no PKGBUILD: {p}", file=sys.stderr)
                return 1
        has_deletions = True  # manual dispatch always reconciles repo DB
    elif scope == "none":
        candidates = []
    elif scope == "diff":
        diff_res = run_cmd(["git", "-c", "core.quotepath=false", "diff", "--name-only", base, sha])
        changed_all = [l for l in diff_res.stdout.splitlines() if l.strip()]
        ci_changed = any(f.startswith(".github/") for f in changed_all)
        changed = [f for f in changed_all if not f.endswith("/.nvchecker.toml")]

        del_res = run_cmd(
            ["git", "-c", "core.quotepath=false", "diff", "--diff-filter=D", "--name-only", base, sha]
        )
        deleted_pkgbuilds = [
            f for f in del_res.stdout.splitlines() if re.match(r"^[^/]+/PKGBUILD$", f.strip())
        ]
        if deleted_pkgbuilds:
            has_deletions = True
            print(f"detected deleted PKGBUILDs: {', '.join(deleted_pkgbuilds)}")

        dirs = {f.split("/", 1)[0] for f in changed if "/" in f}
        added_aur: set[str] = set()
        if "aur-packages.txt" in changed:
            old_show = run_cmd(["git", "show", f"{base}:aur-packages.txt"], check=False)
            old_aur: set[str] = set()
            if old_show.returncode == 0:
                old_aur = set(parse_list_lines(old_show.stdout.splitlines()))
            added_aur = aur_set - old_aur
            if added_aur:
                print(f"newly whitelisted AUR packages: {', '.join(sorted(added_aur))}")

        candidates = sorted(dirs | added_aur)
    else:
        candidates = all_package_dirs()
        has_deletions = True

    build_pkgs = [p for p in candidates if (Path(p) / "PKGBUILD").is_file()]
    push_pkgs = [
        p for p in build_pkgs if push_aur_input != "false" and p in aur_set
    ]

    stage1, stage2 = split_stages(build_pkgs)
    stage1_entries = [{"name": p, "cache": detect_cache_type(p)} for p in stage1]

    print(f"total build: {len(build_pkgs)} (stage1 parallel: {len(stage1)}, stage2 dependent: {len(stage2)})")
    if stage2:
        print(f"stage2 topological order: {' -> '.join(stage2)}")
    print(f"aur push candidates: {len(push_pkgs)}, has_deletions: {has_deletions}")

    write_output(
        {
            "count": str(len(build_pkgs)),
            "all_packages": " ".join(build_pkgs),
            "stage1_count": str(len(stage1)),
            "matrix": json.dumps({"include": stage1_entries}, separators=(",", ":")),
            "stage2_count": str(len(stage2)),
            "stage2_packages": " ".join(stage2),
            "aur_count": str(len(push_pkgs)),
            "aur_packages": " ".join(push_pkgs),
            "has_deletions": "true" if has_deletions else "false",
            "ci_changed": "true" if ci_changed else "false",
        }
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
