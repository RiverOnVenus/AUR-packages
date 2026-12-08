#!/usr/bin/env python3
"""Smart VCS package change detector for devel.yml.

Instead of blindly dispatching all ~24 VCS packages every day, this script:
1. Parses zhui-arch.db to read currently published package versions and
   %BUILDDATE% timestamps.
2. Resolves moving git+ sources from every VCS PKGBUILD (in a clean subshell
   with no tokens in the environment).
3. Runs `git ls-remote` in parallel (16 threads) across all upstream URLs (~2s).
4. Dispatches only packages that are missing from zhui-arch.db, whose upstream
   HEAD differs from the published version or confirmed multi-source refs, or
   whose upstream could not be verified (fail-safe: never silently skip on error).

For multi-source VCS packages (e.g. plasma6-wallpapers-wallpaper-engine-git),
state is tracked with explicit confirmation against zhui-arch.db %BUILDDATE%:
a newly detected secondary-repo change is stored as `pending_refs` paired with
the DB's current `pending_base_builddate`, and is ONLY promoted to
`confirmed_refs` on a subsequent run after zhui-arch.db shows a newer
%BUILDDATE% (proving publication actually succeeded). If a dispatched build
fails, %BUILDDATE% stays unchanged and the next run automatically retries it.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VCS_NON_GIT_PREFIXES = ("svn+", "hg+", "bzr+", "fossil+")
PKGVER_FN_RE = re.compile(r"^[ \t]*pkgver[ \t]*\(\)", re.M)
# Matches trailing commit hashes in Arch VCS versions such as:
#   r35.3b43056-1, 1.9.2.r3.gab3eb1e-1, 20261101.r12.g1234abc-1
HASH_SUFFIX_RE = re.compile(r"(?:^|[._-])g?([0-9a-f]{7,40})(?:-\d+)?$", re.I)


@dataclass(frozen=True)
class PublishedPkg:
    version: str
    builddate: str


def find_vcs_packages() -> list[str]:
    pkgs: list[str] = []
    for pb in sorted(Path(".").glob("*/PKGBUILD")):
        pkg = pb.parent.name
        if pkg.endswith("-bin"):
            continue
        txt = pb.read_text(encoding="utf-8", errors="replace")
        if PKGVER_FN_RE.search(txt):
            pkgs.append(pkg)
    return pkgs


def load_published_packages(db_path: Path | None) -> dict[str, PublishedPkg]:
    """Parse pacman sync database (.db / .db.tar.gz) -> {pkgname: PublishedPkg}."""
    if not db_path or not db_path.is_file():
        return {}
    packages: dict[str, PublishedPkg] = {}
    try:
        with tarfile.open(db_path, "r:*") as tf:
            for member in tf.getmembers():
                if not member.name.endswith("/desc"):
                    continue
                fh = tf.extractfile(member)
                if fh is None:
                    continue
                text = fh.read().decode("utf-8", errors="replace")
                name = ""
                ver = ""
                builddate = ""
                section = ""
                for raw in text.splitlines():
                    line = raw.strip()
                    if line.startswith("%") and line.endswith("%"):
                        section = line
                    elif line:
                        if section == "%NAME%" and not name:
                            name = line
                        elif section == "%VERSION%" and not ver:
                            ver = line
                        elif section == "%BUILDDATE%" and not builddate:
                            builddate = line
                if name and ver:
                    packages[name] = PublishedPkg(version=ver, builddate=builddate)
    except (tarfile.TarError, EOFError, OSError) as exc:
        print(
            f"Warning: unreadable release database {db_path} ({exc}); "
            "treating DB as unavailable",
            file=sys.stderr,
        )
        return {}
    return packages


def extract_pkg_metadata(pkgs: list[str]) -> dict[str, dict[str, list[str]]]:
    """Extract pkgname[] and source[] arrays in a token-free bash subshell."""
    if not pkgs:
        return {}
    script = r"""
for d in "$@"; do
  (
    source "$d/PKGBUILD" >/dev/null 2>&1 || exit 0
    printf 'PKG:%s\n' "$d"
    for n in "${pkgname[@]}"; do
      [ -n "$n" ] && printf 'NAME:%s\n' "$n"
    done
    for s in "${source[@]}" "${source_x86_64[@]}"; do
      [ -n "$s" ] && printf 'SRC:%s\n' "$s"
    done
  )
done
"""
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if "TOKEN" not in k and "SECRET" not in k and "KEY" not in k
    }
    res = subprocess.run(
        ["bash", "-c", script, "_", *pkgs],
        text=True,
        capture_output=True,
        env=clean_env,
        check=False,
    )
    meta: dict[str, dict[str, list[str]]] = {
        p: {"names": [], "sources": []} for p in pkgs
    }
    cur: str | None = None
    for line in res.stdout.splitlines():
        if line.startswith("PKG:"):
            cur = line[4:]
        elif line.startswith("NAME:") and cur in meta:
            meta[cur]["names"].append(line[5:])
        elif line.startswith("SRC:") and cur in meta:
            meta[cur]["sources"].append(line[4:])
    return meta


def parse_git_sources(sources: list[str]) -> tuple[list[tuple[str, str]], bool]:
    """Return ([(url, ref), ...], has_non_git_vcs)."""
    git_refs: list[tuple[str, str]] = []
    has_non_git = False
    for raw in sources:
        s = raw.split("::", 1)[1] if "::" in raw else raw
        if s.startswith(VCS_NON_GIT_PREFIXES):
            has_non_git = True
            continue
        if not s.startswith("git+"):
            continue
        rest = s[4:]
        frag = ""
        if "#" in rest:
            rest, frag = rest.split("#", 1)
        if "?" in rest:
            rest = rest.split("?", 1)[0]
        if frag.startswith(("tag=", "commit=")):
            # Pinned ref; not a moving VCS source.
            continue
        if frag.startswith("branch="):
            ref = "refs/heads/" + frag[len("branch=") :]
        else:
            ref = "HEAD"
        git_refs.append((rest, ref))
    return git_refs, has_non_git


def ls_remote(url: str, ref: str) -> str | None:
    """Resolve remote git ref to its 40-char commit SHA, with retry."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_TERMINAL_PROMPT": "0",
    }
    for attempt in range(1, 3):
        try:
            res = subprocess.run(
                ["git", "ls-remote", url, ref],
                text=True,
                capture_output=True,
                timeout=20,
                env=env,
                check=False,
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.split()
                    if parts and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
                        return parts[0]
        except subprocess.TimeoutExpired:
            pass
        if attempt < 2:
            time.sleep(2)
    return None


def version_matches_sha(published_ver: str, remote_sha: str) -> bool:
    m = HASH_SUFFIX_RE.search(published_ver)
    if not m:
        return False
    short_hash = m.group(1).lower()
    return remote_sha.lower().startswith(short_hash)


def normalize_pkg_state(raw_entry: Any) -> dict[str, Any]:
    """Normalize a cached state entry into the confirmed/pending schema."""
    if not isinstance(raw_entry, dict):
        return {"confirmed_refs": None, "pending_refs": None, "pending_base_builddate": None}
    if "confirmed_refs" in raw_entry or "pending_refs" in raw_entry:
        return {
            "confirmed_refs": raw_entry.get("confirmed_refs"),
            "pending_refs": raw_entry.get("pending_refs"),
            "pending_base_builddate": raw_entry.get("pending_base_builddate"),
        }
    # Legacy flat {url#ref: sha} format: treat as confirmed.
    return {"confirmed_refs": raw_entry, "pending_refs": None, "pending_base_builddate": None}


def evaluate_multi_source(
    pkg: str,
    cur_map: dict[str, str],
    pub_builddate: str,
    prev_entry: Any,
    primary_sha: str,
) -> tuple[bool, str, dict[str, Any]]:
    """Evaluate a multi-source VCS package with publication-confirmed state.

    Returns (should_build, reason, updated_state_entry).
    A pending ref snapshot is only promoted to confirmed_refs once zhui-arch.db
    reports a %BUILDDATE% newer than pending_base_builddate, guaranteeing that
    failed builds are retried on the next run instead of being skipped.
    """
    state = normalize_pkg_state(prev_entry)
    confirmed = state["confirmed_refs"]
    pending = state["pending_refs"]
    pending_base = state["pending_base_builddate"]

    # Promote pending refs only when the DB shows a new build was actually published.
    if pending is not None and pub_builddate and pending_base and pub_builddate != pending_base:
        confirmed = pending
        pending = None
        pending_base = None

    if confirmed is None:
        return (
            True,
            f"awaiting confirmed multi-source build ({len(cur_map)} repos)",
            {
                "confirmed_refs": None,
                "pending_refs": cur_map,
                "pending_base_builddate": pub_builddate or None,
            },
        )

    if confirmed != cur_map:
        detail = (
            f"retrying pending multi-source build ({len(cur_map)} repos)"
            if pending is not None
            else f"secondary/submodule repo changed ({len(cur_map)} repos)"
        )
        return (
            True,
            detail,
            {
                "confirmed_refs": confirmed,
                "pending_refs": cur_map,
                "pending_base_builddate": pub_builddate or None,
            },
        )

    return (
        False,
        f"unchanged ({len(cur_map)} repos @ `{primary_sha[:7]}`)",
        {
            "confirmed_refs": confirmed,
            "pending_refs": None,
            "pending_base_builddate": None,
        },
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=None, help="Path to zhui-arch.db")
    ap.add_argument("--state-in", type=Path, default=None, help="Previous cached refs JSON")
    ap.add_argument("--state-out", type=Path, default=None, help="Updated refs JSON path")
    ap.add_argument("--force", action="store_true", help="Force rebuild all VCS packages")
    args = ap.parse_args()

    vcs_pkgs = find_vcs_packages()
    if not vcs_pkgs:
        print("No VCS packages found.")
        _write_outputs([], [])
        return 0

    published = load_published_packages(args.db)
    print(f"Loaded {len(published)} published package versions from DB")

    prev_state: dict[str, Any] = {}
    if args.state_in and args.state_in.is_file():
        try:
            loaded_state = json.loads(args.state_in.read_text(encoding="utf-8"))
            if isinstance(loaded_state, dict):
                prev_state = loaded_state
            else:
                print("Warning: ignoring non-object cached state", file=sys.stderr)
        except Exception as exc:
            print(f"Warning: ignoring unreadable cached state: {exc}", file=sys.stderr)

    meta = extract_pkg_metadata(vcs_pkgs)
    parsed: dict[str, tuple[list[tuple[str, str]], bool]] = {}
    unique_queries: set[tuple[str, str]] = set()
    for p in vcs_pkgs:
        git_refs, has_non_git = parse_git_sources(meta[p]["sources"])
        parsed[p] = (git_refs, has_non_git)
        if not args.force:
            unique_queries.update(git_refs)

    resolved: dict[tuple[str, str], str | None] = {}
    if unique_queries:
        t0 = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            futs = {pool.submit(ls_remote, u, r): (u, r) for (u, r) in sorted(unique_queries)}
            for fut in concurrent.futures.as_completed(futs):
                resolved[futs[fut]] = fut.result()
        elapsed = time.monotonic() - t0
        ok_cnt = sum(1 for v in resolved.values() if v is not None)
        print(f"Queried {len(unique_queries)} upstream git refs in {elapsed:.2f}s ({ok_cnt} ok)")

    to_build: list[str] = []
    rows: list[tuple[str, str, str]] = []
    new_state: dict[str, Any] = dict(prev_state)

    for p in vcs_pkgs:
        names = meta[p]["names"] or [p]
        git_refs, has_non_git = parsed[p]

        if args.force:
            to_build.append(p)
            rows.append((p, "build", "forced via workflow_dispatch"))
            continue

        missing_from_db = [n for n in names if n not in published]
        if not published or missing_from_db:
            to_build.append(p)
            reason = "no DB available" if not published else f"missing in DB ({', '.join(missing_from_db)})"
            rows.append((p, "build", reason))
            continue

        if has_non_git or not git_refs:
            to_build.append(p)
            rows.append((p, "build", "non-git or unparseable VCS source"))
            continue

        cur_map: dict[str, str] = {}
        failed_urls: list[str] = []
        for u, r in git_refs:
            sha = resolved.get((u, r))
            if sha is None:
                failed_urls.append(u)
            else:
                cur_map[f"{u}#{r}"] = sha

        if failed_urls:
            to_build.append(p)
            rows.append((p, "build", f"ls-remote failed ({len(failed_urls)} url)"))
            continue

        primary_key = f"{git_refs[0][0]}#{git_refs[0][1]}"
        primary_sha = cur_map[primary_key]
        pub = published[names[0]]

        if not version_matches_sha(pub.version, primary_sha):
            to_build.append(p)
            rows.append((p, "build", f"new upstream commit `{primary_sha[:7]}` (DB: `{pub.version}`)"))
            if len(git_refs) > 1:
                st = normalize_pkg_state(prev_state.get(p))
                new_state[p] = {
                    "confirmed_refs": st["confirmed_refs"],
                    "pending_refs": cur_map,
                    "pending_base_builddate": pub.builddate or None,
                }
            continue

        if len(git_refs) > 1:
            should_build, detail, updated = evaluate_multi_source(
                p, cur_map, pub.builddate, prev_state.get(p), primary_sha
            )
            new_state[p] = updated
            if should_build:
                to_build.append(p)
                rows.append((p, "build", detail))
            else:
                rows.append((p, "skip", detail))
            continue

        rows.append((p, "skip", f"unchanged (`{pub.version}` matches `{primary_sha[:7]}`)"))

    if args.state_out:
        args.state_out.parent.mkdir(parents=True, exist_ok=True)
        args.state_out.write_text(json.dumps(new_state, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    _write_outputs(to_build, rows)
    return 0


def _write_outputs(to_build: list[str], rows: list[tuple[str, str, str]]) -> None:
    built = len(to_build)
    skipped = len(rows) - built
    print(f"Summary: {len(rows)} VCS packages checked — {built} to build, {skipped} skipped")
    for pkg, action, reason in rows:
        print(f"  [{action.upper():5s}] {pkg}: {reason}")

    out_file = os.environ.get("GITHUB_OUTPUT")
    if out_file:
        with open(out_file, "a", encoding="utf-8") as fh:
            fh.write(f"count={built}\n")
            fh.write(f"packages={' '.join(to_build)}\n")

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as fh:
            fh.write("## Devel VCS Refresh Check\n\n")
            fh.write(f"- **Checked:** {len(rows)}\n")
            fh.write(f"- **Dispatched:** {built}\n")
            fh.write(f"- **Skipped (unchanged):** {skipped}\n\n")
            if rows:
                fh.write("| Package | Action | Detail |\n")
                fh.write("| --- | --- | --- |\n")
                for pkg, action, reason in rows:
                    icon = "Build" if action == "build" else "Skip"
                    safe_reason = reason.replace("|", "\\|")
                    fh.write(f"| `{pkg}` | {icon} | {safe_reason} |\n")


if __name__ == "__main__":
    sys.exit(main())
