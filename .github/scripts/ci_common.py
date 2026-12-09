#!/usr/bin/env python3
"""Shared Python helpers and pacman repository DB utilities for CI scripts.

CLI usage:
  ci_common.py verify-db <db-path>
  ci_common.py db-filenames <db-path> [--include-db-files <repo-name>]
"""

from __future__ import annotations

import argparse
import io
import re
import sys
import tarfile
from collections.abc import Iterable
from pathlib import Path

PKGVER_FN_RE = re.compile(r"^[ \t]*pkgver[ \t]*\(\)", re.M)


def parse_list_lines(lines: Iterable[str]) -> list[str]:
    """Strip # comments, surrounding whitespace, and blank lines."""
    out: list[str] = []
    for raw in lines:
        item = raw.split("#", 1)[0].strip()
        if item:
            out.append(item)
    return out


def parse_list(path: Path) -> list[str]:
    """Read a package list file (e.g. aur-packages.txt)."""
    if not path.is_file():
        return []
    return parse_list_lines(path.read_text(encoding="utf-8").splitlines())


def is_vcs_pkg(pkg_dir: Path, pkgbuild_text: str | None = None) -> bool:
    """Return True if pkg_dir is a VCS package refreshed by devel.yml."""
    if pkg_dir.name.endswith("-bin"):
        return False
    if pkgbuild_text is None:
        pb = pkg_dir / "PKGBUILD"
        if not pb.is_file():
            return False
        pkgbuild_text = pb.read_text(encoding="utf-8", errors="replace")
    return bool(PKGVER_FN_RE.search(pkgbuild_text))


def parse_desc(text: str) -> dict[str, list[str]]:
    """Parse a pacman sync database desc file into {SECTION_NAME: [values...]}."""
    sections: dict[str, list[str]] = {}
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("%") and line.endswith("%") and len(line) > 2:
            current = line[1:-1]
            sections.setdefault(current, [])
        elif current:
            sections[current].append(line)
    return sections


def load_db_entries(db_path: Path) -> list[dict[str, list[str]]]:
    """Read all */desc entries from a pacman sync database archive."""
    entries: list[dict[str, list[str]]] = []
    with tarfile.open(db_path, "r:*") as tf:
        for member in tf.getmembers():
            if not member.name.endswith("/desc"):
                continue
            fh = tf.extractfile(member)
            if fh is None:
                continue
            text = fh.read().decode("utf-8", errors="replace")
            entries.append(parse_desc(text))
    return entries


def cmd_verify_db(db_path: Path) -> int:
    try:
        entries = load_db_entries(db_path)
    except (tarfile.TarError, EOFError, OSError) as exc:
        print(f"::error::database {db_path} is not a valid archive: {exc}", file=sys.stderr)
        return 1
    if not any(entry.get("NAME") for entry in entries):
        print(f"::error::database {db_path} has no package entries", file=sys.stderr)
        return 1
    return 0


def cmd_db_filenames(db_path: Path, repo_name: str | None) -> int:
    try:
        entries = load_db_entries(db_path)
    except (tarfile.TarError, EOFError, OSError) as exc:
        print(f"::error::could not read database {db_path}: {exc}", file=sys.stderr)
        return 1

    names = {
        fn
        for entry in entries
        for fn in entry.get("FILENAME", [])
        if fn
    }
    if not names:
        print("refusing to prune: database has no entries", file=sys.stderr)
        return 1
    if repo_name:
        names.update({f"{repo_name}.db", f"{repo_name}.files"})
    for name in sorted(names):
        print(name)
    return 0


def cmd_seed_dryrun_db(work_dir: Path, keep_pkg: str, stale_pkg: str) -> int:
    """Create a minimal valid pacman DB + files archive for PR reconcile dry-runs."""
    work_dir.mkdir(parents=True, exist_ok=True)
    entries = [
        (keep_pkg, f"{keep_pkg}-1-1", f"{keep_pkg}-1-1-any.pkg.tar.zst"),
        (stale_pkg, f"{stale_pkg}-1-1", f"{stale_pkg}-1-1-any.pkg.tar.zst"),
    ]
    for archive_name, include_files in (("zhui-arch.db.tar.gz", False), ("zhui-arch.files.tar.gz", True)):
        with tarfile.open(work_dir / archive_name, "w:gz") as tf:
            for pkg_name, pkg_dir, filename in entries:
                desc = (
                    f"%FILENAME%\n{filename}\n\n"
                    f"%NAME%\n{pkg_name}\n\n"
                    f"%VERSION%\n1-1\n\n"
                    f"%BUILDDATE%\n1700000000\n"
                ).encode("utf-8")
                info = tarfile.TarInfo(name=f"{pkg_dir}/desc")
                info.size = len(desc)
                tf.addfile(info, io.BytesIO(desc))
                if include_files:
                    files_data = b"%FILES%\nusr/\n"
                    finfo = tarfile.TarInfo(name=f"{pkg_dir}/files")
                    finfo.size = len(files_data)
                    tf.addfile(finfo, io.BytesIO(files_data))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="CI pacman DB helpers")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_verify = sub.add_parser("verify-db", help="Verify a pacman DB archive has entries")
    p_verify.add_argument("db_path", type=Path)

    p_files = sub.add_parser("db-filenames", help="List package filenames in a pacman DB")
    p_files.add_argument("db_path", type=Path)
    p_files.add_argument(
        "--include-db-files",
        default=None,
        metavar="REPO_NAME",
        help="Also print <REPO_NAME>.db and <REPO_NAME>.files",
    )

    p_seed = sub.add_parser("seed-dryrun-db", help="Seed a synthetic pacman DB for PR dry-run")
    p_seed.add_argument("work_dir", type=Path)
    p_seed.add_argument("--keep-pkg", required=True)
    p_seed.add_argument("--stale-pkg", default="ci-dryrun-stale-pkg")

    args = ap.parse_args(argv)
    if args.cmd == "verify-db":
        return cmd_verify_db(args.db_path)
    if args.cmd == "db-filenames":
        return cmd_db_filenames(args.db_path, args.include_db_files)
    if args.cmd == "seed-dryrun-db":
        return cmd_seed_dryrun_db(args.work_dir, args.keep_pkg, args.stale_pkg)
    return 2


if __name__ == "__main__":
    sys.exit(main())
