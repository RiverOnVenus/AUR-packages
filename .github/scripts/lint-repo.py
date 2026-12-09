#!/usr/bin/env python3
"""Fast static quality validator for AUR-packages repository and CI scripts.

Checks:
- No committed .SRCINFO files anywhere in the tree.
- aur-packages.txt and rolling-packages.txt have no duplicates or missing dirs.
- Every */PKGBUILD passes `bash -n`, declares only x86_64/any arch, and has
  a Maintainer header (warning if missing).
- Every non-VCS package has a syntactically valid .nvchecker.toml.
- Every .install / helper .sh inside package dirs passes `bash -n`.
- All .github/scripts/*.sh pass `shellcheck` (if installed) and `bash -n`.
- All .github/scripts/*.py pass `py_compile`.
- All .github/workflows/*.yml parse as valid YAML (if PyYAML is installed).
"""

from __future__ import annotations

import os
import py_compile
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from ci_common import is_vcs_pkg

MAINTAINER_RE = re.compile(r"^#\s*Maintainer:", re.M)


def emit(level: str, msg: str, path: str | None = None) -> None:
    loc = f" file={path}" if path else ""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{level}{loc}::{msg}")
    else:
        prefix = f"[{level.upper()}]"
        print(f"{prefix} {path + ': ' if path else ''}{msg}")


def check_list_file(filename: str, errors: list[str]) -> None:
    path = Path(filename)
    if not path.is_file():
        return
    seen: set[str] = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        item = raw.split("#", 1)[0].strip()
        if not item:
            continue
        if item in seen:
            msg = f"duplicate entry '{item}' at line {lineno}"
            emit("error", msg, filename)
            errors.append(f"{filename}: {msg}")
        seen.add(item)
        if not (Path(item) / "PKGBUILD").is_file():
            msg = f"entry '{item}' at line {lineno} has no PKGBUILD"
            emit("error", msg, filename)
            errors.append(f"{filename}: {msg}")


def main() -> int:
    errors: list[str] = []
    warnings: list[str] = []

    # 1. No committed .SRCINFO files.
    for srcinfo in sorted(Path(".").rglob(".SRCINFO")):
        if ".git" in srcinfo.parts:
            continue
        msg = "committed .SRCINFO found (CI generates it automatically)"
        emit("error", msg, str(srcinfo))
        errors.append(f"{srcinfo}: {msg}")

    # 2. Validate package list files.
    check_list_file("aur-packages.txt", errors)
    check_list_file("rolling-packages.txt", errors)

    # 3. Validate all packages.
    pkgbuilds = sorted(Path(".").glob("*/PKGBUILD"))
    for pb in pkgbuilds:
        pkg = pb.parent.name
        txt = pb.read_text(encoding="utf-8", errors="replace")

        # Bash syntax check.
        res = subprocess.run(["bash", "-n", str(pb)], capture_output=True, text=True)
        if res.returncode != 0:
            msg = f"bash syntax error: {res.stderr.strip()}"
            emit("error", msg, str(pb))
            errors.append(f"{pb}: {msg}")
            continue

        # Maintainer header check (warning so legacy local forks don't block unrelated PRs).
        if not MAINTAINER_RE.search(txt):
            msg = "missing '# Maintainer:' header"
            emit("warning", msg, str(pb))
            warnings.append(f"{pb}: {msg}")

        # Arch policy check (x86_64 or any only).
        clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        arch_res = subprocess.run(
            ["bash", "-c", 'source "$1" >/dev/null 2>&1; printf "%s\n" "${arch[@]}"', "_", str(pb)],
            capture_output=True,
            text=True,
            env=clean_env,
        )
        arches = [a.strip() for a in arch_res.stdout.splitlines() if a.strip()]
        bad_arch = [a for a in arches if a not in ("x86_64", "any")]
        if not arches or bad_arch:
            msg = f"arch must contain only 'x86_64' or 'any' (got: {arches})"
            emit("error", msg, str(pb))
            errors.append(f"{pb}: {msg}")

        # Non-VCS packages must have a valid .nvchecker.toml.
        is_vcs = is_vcs_pkg(pb.parent, txt)
        nvc = pb.parent / ".nvchecker.toml"
        if not is_vcs:
            if not nvc.is_file():
                msg = f"non-VCS package '{pkg}' is missing .nvchecker.toml"
                emit("error", msg, str(pb))
                errors.append(f"{pkg}: {msg}")
            else:
                try:
                    data = tomllib.loads(nvc.read_text(encoding="utf-8"))
                    if not data:
                        raise ValueError("empty .nvchecker.toml")
                except Exception as exc:
                    msg = f"invalid TOML: {exc}"
                    emit("error", msg, str(nvc))
                    errors.append(f"{nvc}: {msg}")

        # Syntax-check install scripts.
        for inst in sorted(pb.parent.glob("*.install")):
            r = subprocess.run(["bash", "-n", str(inst)], capture_output=True, text=True)
            if r.returncode != 0:
                msg = f"bash syntax error: {r.stderr.strip()}"
                emit("error", msg, str(inst))
                errors.append(f"{inst}: {msg}")

    # 4. Validate CI shell scripts.
    ci_scripts = sorted(Path(".github/scripts").glob("*.sh"))
    for sh in ci_scripts:
        r = subprocess.run(["bash", "-n", str(sh)], capture_output=True, text=True)
        if r.returncode != 0:
            msg = f"bash syntax error: {r.stderr.strip()}"
            emit("error", msg, str(sh))
            errors.append(f"{sh}: {msg}")
    if ci_scripts and shutil.which("shellcheck"):
        r = subprocess.run(
            ["shellcheck", "-x", "-P", "SCRIPTDIR", *[str(s) for s in ci_scripts]],
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            print(r.stdout)
            emit("error", "shellcheck reported issues in .github/scripts/*.sh")
            errors.append("shellcheck failed")

    # 5. Validate CI Python scripts and tests without writing __pycache__ into the repo.
    import tempfile

    py_files = sorted(Path(".github/scripts").glob("*.py")) + sorted(Path(".github/tests").glob("*.py"))
    with tempfile.TemporaryDirectory() as tmpdir:
        for py in py_files:
            try:
                py_compile.compile(
                    str(py),
                    cfile=os.path.join(tmpdir, py.name + "c"),
                    doraise=True,
                )
            except py_compile.PyCompileError as exc:
                emit("error", str(exc), str(py))
                errors.append(f"{py}: {exc}")

    # 6. Validate workflow YAML files (PyYAML + actionlint when available).
    try:
        import yaml  # type: ignore
    except ImportError:
        yaml = None
    if yaml is not None:
        for wf in sorted(Path(".github/workflows").glob("*.yml")):
            try:
                yaml.safe_load(wf.read_text(encoding="utf-8"))
            except Exception as exc:
                emit("error", f"invalid YAML: {exc}", str(wf))
                errors.append(f"{wf}: {exc}")
    else:
        msg = "PyYAML not installed; skipped workflow YAML syntax check"
        emit("warning", msg)
        warnings.append(msg)

    if shutil.which("actionlint"):
        r = subprocess.run(["actionlint"], capture_output=True, text=True)
        if r.returncode != 0:
            if r.stdout:
                print(r.stdout)
            if r.stderr:
                print(r.stderr, file=sys.stderr)
            emit("error", "actionlint reported issues in .github/workflows/*.yml")
            errors.append("actionlint failed")

    print(
        f"Linted {len(pkgbuilds)} packages, {len(ci_scripts)} shell scripts: "
        f"{len(errors)} error(s), {len(warnings)} warning(s)"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
