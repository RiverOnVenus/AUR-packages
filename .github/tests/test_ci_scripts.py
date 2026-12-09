"""Unit tests for AUR-packages CI scripts."""

from __future__ import annotations

import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / ".github" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ci_common  # noqa: E402


def _load_script(module_name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


generate_matrix = _load_script("generate_matrix_mod", "generate-matrix.py")
check_devel = _load_script("check_devel_mod", "check-devel.py")


def _write_pkgbuild(repo: Path, name: str, body: str) -> Path:
    d = repo / name
    d.mkdir(parents=True, exist_ok=True)
    pb = d / "PKGBUILD"
    pb.write_text(body, encoding="utf-8")
    return pb


def _make_db(path: Path, entries: list[tuple[str, str, str, str]]) -> Path:
    """Build a synthetic pacman .db.tar.gz from (dir, name, version, filename) tuples."""
    with tarfile.open(path, "w:gz") as tf:
        for pkg_dir, name, version, filename in entries:
            content = (
                f"%FILENAME%\n{filename}\n\n"
                f"%NAME%\n{name}\n\n"
                f"%VERSION%\n{version}\n\n"
                f"%BUILDDATE%\n1700000000\n"
            ).encode("utf-8")
            info = tarfile.TarInfo(name=f"{pkg_dir}/desc")
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    return path


# ---------------------------------------------------------------------------
# ci_common tests
# ---------------------------------------------------------------------------


def test_parse_list_strips_comments_and_whitespace(tmp_path: Path) -> None:
    p = tmp_path / "list.txt"
    p.write_text("# header\n  foo  # inline comment\n\n\tbar\n# only comment\n", encoding="utf-8")
    assert ci_common.parse_list(p) == ["foo", "bar"]
    assert ci_common.parse_list(tmp_path / "missing.txt") == []


def test_is_vcs_pkg(tmp_path: Path) -> None:
    _write_pkgbuild(tmp_path, "tool-git", "pkgname=tool-git\npkgver() {\n  echo 1\n}\n")
    _write_pkgbuild(tmp_path, "tool-bin", "pkgname=tool-bin\npkgver() {\n  echo 1\n}\n")
    _write_pkgbuild(tmp_path, "tool", "pkgname=tool\npkgver=1.0\n")

    assert ci_common.is_vcs_pkg(tmp_path / "tool-git") is True
    assert ci_common.is_vcs_pkg(tmp_path / "tool-bin") is False
    assert ci_common.is_vcs_pkg(tmp_path / "tool") is False


def test_ci_common_db_cli_verify_and_filenames(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = _make_db(
        tmp_path / "zhui-arch.db.tar.gz",
        [
            ("alpha-1.0-1", "alpha", "1.0-1", "alpha-1.0-1-x86_64.pkg.tar.zst"),
            ("beta-2.0-1", "beta", "2.0-1", "beta-2.0-1-any.pkg.tar.zst"),
        ],
    )
    assert ci_common.main(["verify-db", str(db)]) == 0
    assert ci_common.main(["db-filenames", str(db), "--include-db-files", "zhui-arch"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines == [
        "alpha-1.0-1-x86_64.pkg.tar.zst",
        "beta-2.0-1-any.pkg.tar.zst",
        "zhui-arch.db",
        "zhui-arch.files",
    ]


def test_ci_common_rejects_empty_and_corrupt_db(tmp_path: Path) -> None:
    empty_db = _make_db(tmp_path / "empty.db.tar.gz", [])
    assert ci_common.main(["verify-db", str(empty_db)]) == 1
    assert ci_common.main(["db-filenames", str(empty_db)]) == 1

    corrupt_db = tmp_path / "corrupt.db.tar.gz"
    corrupt_db.write_bytes(b"not a tar archive")
    assert ci_common.main(["verify-db", str(corrupt_db)]) == 1
    assert ci_common.main(["db-filenames", str(corrupt_db)]) == 1


# ---------------------------------------------------------------------------
# generate-matrix.py tests
# ---------------------------------------------------------------------------


def test_split_stages_dag_and_provides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_pkgbuild(tmp_path, "lib-a", "pkgname=lib-a\nprovides=('lib-a-virtual=1.0')\ndepends=('glibc')\n")
    _write_pkgbuild(tmp_path, "mid-b", "pkgname=mid-b\ndepends=('lib-a-virtual>=1.0')\n")
    _write_pkgbuild(tmp_path, "app-c", "pkgname=app-c\nmakedepends=('mid-b')\n")
    _write_pkgbuild(tmp_path, "indep-d", "pkgname=indep-d\ndepends=('bash')\n")

    monkeypatch.chdir(tmp_path)
    stage1, stage2 = generate_matrix.split_stages(["app-c", "indep-d", "lib-a", "mid-b"])
    assert stage1 == ["indep-d", "lib-a"]
    assert stage2 == ["mid-b", "app-c"]


def test_split_stages_handles_cycle_deterministically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_pkgbuild(tmp_path, "cyc-a", "pkgname=cyc-a\ndepends=('cyc-b')\n")
    _write_pkgbuild(tmp_path, "cyc-b", "pkgname=cyc-b\ndepends=('cyc-a')\n")
    _write_pkgbuild(tmp_path, "plain", "pkgname=plain\ndepends=()\n")

    monkeypatch.chdir(tmp_path)
    stage1, stage2 = generate_matrix.split_stages(["cyc-b", "cyc-a", "plain"])
    assert stage1 == ["plain"]
    assert stage2 == ["cyc-a", "cyc-b"]


def test_detect_cache_type(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_pkgbuild(tmp_path, "rust-pkg", "pkgname=rust-pkg\nmakedepends=('cargo')\nbuild() { cargo build; }\n")
    _write_pkgbuild(tmp_path, "go-pkg", "pkgname=go-pkg\nbuild() { go build .; }\n")
    _write_pkgbuild(tmp_path, "rust-bin", "pkgname=rust-bin\n# mentions cargo\n")
    _write_pkgbuild(tmp_path, "py-pkg", "pkgname=py-pkg\nmakedepends=('python-build')\n")

    monkeypatch.chdir(tmp_path)
    assert generate_matrix.detect_cache_type("rust-pkg") == "rust"
    assert generate_matrix.detect_cache_type("go-pkg") == "go"
    assert generate_matrix.detect_cache_type("rust-bin") == "none"
    assert generate_matrix.detect_cache_type("py-pkg") == "none"


def test_pr_diff_uses_merge_base_not_master_tip(tmp_path: Path) -> None:
    """Changes landed on master after PR branched off must not leak into PR diff."""

    git_env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
    }

    def git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            env=git_env,
            text=True,
            capture_output=True,
            check=True,
        )
        return res.stdout.strip()

    git("init", "-b", "master")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("config", "commit.gpgsign", "false")

    (tmp_path / "aur-packages.txt").write_text("pkg-a\npkg-c\n", encoding="utf-8")
    _write_pkgbuild(tmp_path, "pkg-a", "pkgname=pkg-a\npkgver=1.0\narch=('x86_64')\n")
    _write_pkgbuild(tmp_path, "pkg-c", "pkgname=pkg-c\npkgver=1.0\narch=('x86_64')\n")
    git("add", "-A")
    git("commit", "-m", "init")

    # Branch PR and modify only pkg-c (plus an unrelated .nvchecker.toml).
    git("checkout", "-b", "pr-branch")
    _write_pkgbuild(tmp_path, "pkg-c", "pkgname=pkg-c\npkgver=2.0\narch=('x86_64')\n")
    (tmp_path / "pkg-a" / ".nvchecker.toml").write_text("[pkg-a]\nsource = 'manual'\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-m", "pr: update pkg-c")
    pr_head = git("rev-parse", "HEAD")

    # Advance master with updates to pkg-a and a brand-new pkg-b.
    git("checkout", "master")
    _write_pkgbuild(tmp_path, "pkg-a", "pkgname=pkg-a\npkgver=1.1\narch=('x86_64')\n")
    _write_pkgbuild(tmp_path, "pkg-b", "pkgname=pkg-b\npkgver=1.0\narch=('x86_64')\n")
    git("add", "-A")
    git("commit", "-m", "master: update pkg-a and add pkg-b")
    master_tip = git("rev-parse", "HEAD")

    # Checkout PR head (mirrors PR workflow).
    git("checkout", pr_head)
    out_file = tmp_path / "gh_output.txt"
    env = {
        **os.environ,
        "EVENT": "pull_request",
        "PR_BASE_SHA": master_tip,
        "GITHUB_SHA": pr_head,
        "GITHUB_OUTPUT": str(out_file),
    }
    res = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "generate-matrix.py")],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    assert "merge-base" in res.stdout

    outputs = dict(line.split("=", 1) for line in out_file.read_text(encoding="utf-8").splitlines())
    assert outputs["count"] == "1"
    assert outputs["all_packages"] == "pkg-c"
    assert outputs["has_deletions"] == "false"
    assert outputs["ci_changed"] == "false"


# ---------------------------------------------------------------------------
# check-devel.py tests
# ---------------------------------------------------------------------------


def test_parse_git_sources() -> None:
    git_refs, has_non_git = check_devel.parse_git_sources(
        [
            "foo::git+https://example.com/foo.git",
            "git+https://example.com/bar.git?signed#branch=dev",
            "git+https://example.com/pinned-tag.git#tag=v1.0",
            "git+https://example.com/pinned-commit.git#commit=abcdef1",
            "local.patch",
            "https://example.com/archive.tar.gz",
        ]
    )
    assert git_refs == [
        ("https://example.com/foo.git", "HEAD"),
        ("https://example.com/bar.git", "refs/heads/dev"),
    ]
    assert has_non_git is False

    _, has_non_git_svn = check_devel.parse_git_sources(["svn+https://example.com/repo"])
    assert has_non_git_svn is True


def test_version_matches_sha() -> None:
    sha = "ab3eb1e999999999999999999999999999999999"
    assert check_devel.version_matches_sha("1.9.2.r3.gab3eb1e-1", sha) is True
    assert check_devel.version_matches_sha("r35.ab3eb1e-1", sha) is True
    assert check_devel.version_matches_sha("20261101.r12.gab3eb1e-1", sha) is True
    assert check_devel.version_matches_sha("1.9.2.r3.gdeadbee-1", sha) is False
    assert check_devel.version_matches_sha("1.9.2-1", sha) is False


def test_evaluate_multi_source_state_machine() -> None:
    refs_v1 = {"a#HEAD": "1111111" + "0" * 33, "b#HEAD": "2222222" + "0" * 33}
    refs_v2 = {"a#HEAD": "1111111" + "0" * 33, "b#HEAD": "3333333" + "0" * 33}

    # 1. No prior state -> must build and record pending against current DB builddate.
    should_build, _, st1 = check_devel.evaluate_multi_source("pkg", refs_v1, "1000", None, refs_v1["a#HEAD"])
    assert should_build is True
    assert st1 == {
        "confirmed_refs": None,
        "pending_refs": refs_v1,
        "pending_base_builddate": "1000",
    }

    # 2. Build failed -> DB builddate unchanged -> retries build, does NOT confirm.
    should_build, _, st2 = check_devel.evaluate_multi_source("pkg", refs_v1, "1000", st1, refs_v1["a#HEAD"])
    assert should_build is True
    assert st2["confirmed_refs"] is None

    # 3. Build succeeded -> DB builddate advanced -> promotes pending to confirmed and skips.
    should_build, _, st3 = check_devel.evaluate_multi_source("pkg", refs_v1, "2000", st2, refs_v1["a#HEAD"])
    assert should_build is False
    assert st3 == {
        "confirmed_refs": refs_v1,
        "pending_refs": None,
        "pending_base_builddate": None,
    }

    # 4. Secondary repo changes -> builds while keeping old confirmed_refs intact.
    should_build, _, st4 = check_devel.evaluate_multi_source("pkg", refs_v2, "2000", st3, refs_v2["a#HEAD"])
    assert should_build is True
    assert st4 == {
        "confirmed_refs": refs_v1,
        "pending_refs": refs_v2,
        "pending_base_builddate": "2000",
    }

    # 5. Legacy flat dict format is normalized as confirmed.
    should_build, _, st5 = check_devel.evaluate_multi_source("pkg", refs_v1, "2000", refs_v1, refs_v1["a#HEAD"])
    assert should_build is False
    assert st5["confirmed_refs"] == refs_v1


def test_load_published_packages_handles_valid_and_corrupt(tmp_path: Path) -> None:
    db = _make_db(
        tmp_path / "zhui-arch.db",
        [("foo-git-r1.abcdef1-1", "foo-git", "r1.abcdef1-1", "foo-git-r1.abcdef1-1-x86_64.pkg.tar.zst")],
    )
    loaded = check_devel.load_published_packages(db)
    assert loaded == {"foo-git": check_devel.PublishedPkg(version="r1.abcdef1-1", builddate="1700000000")}

    corrupt = tmp_path / "broken.db"
    corrupt.write_bytes(b"corrupt")
    assert check_devel.load_published_packages(corrupt) == {}
    assert check_devel.load_published_packages(tmp_path / "missing.db") == {}


# ---------------------------------------------------------------------------
# reconcile-repo.sh test (runs whenever pacman repo-remove is installed)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("repo-remove") is None, reason="pacman repo-remove not installed on host")
def test_reconcile_repo_prunes_stale_and_supports_relative_pkgbuild_dir(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    work = tmp_path / "work"
    (work / "new").mkdir(parents=True)

    # Package whose PKGBUILD reads a sibling file via relative path.
    pkg_dir = repo / "rel-pkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "meta.sh").write_text("pkgname=rel-pkg\n", encoding="utf-8")
    (pkg_dir / "PKGBUILD").write_text("source ./meta.sh\npkgver=1\npkgrel=1\narch=('any')\n", encoding="utf-8")

    assert ci_common.main(["seed-dryrun-db", str(work), "--keep-pkg", "rel-pkg", "--stale-pkg", "gone-pkg"]) == 0

    subprocess.run(
        ["bash", str(SCRIPTS_DIR / "reconcile-repo.sh"), str(repo), str(work)],
        check=True,
    )

    assert (work / "changed").read_text(encoding="utf-8").strip() == "1"
    assert (work / "removed.txt").read_text(encoding="utf-8").strip() == "gone-pkg"
    assert ci_common.main(["verify-db", str(work / "zhui-arch.db.tar.gz")]) == 0
