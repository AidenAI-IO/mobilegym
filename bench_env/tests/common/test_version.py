"""Run provenance must be trustworthy, and must never be why a run fails.

Each test builds a throwaway git repo and points ``bench_env.version`` at it,
with the kind of user config that silently corrupts a naive ``git diff``.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from bench_env import version
from bench_env.env.recorder import RunRecorder


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    # Config that changes what a bare `git diff` prints.
    _git(root, "config", "color.ui", "always")
    _git(root, "config", "diff.noprefix", "true")
    _git(root, "config", "diff.mnemonicPrefix", "true")
    _git(root, "config", "diff.external", "false")  # any external tool would replace the output

    (root / "task.py").write_text("name = '收藏精选'\n", encoding="utf-8")
    (root / "latin1.txt").write_bytes("caf\xe9\n".encode("latin-1"))
    (root / "icon.bin").write_bytes(bytes(range(256)))
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")

    monkeypatch.setattr(version, "_REPO_ROOT", root)
    return root


def _dirty(repo: Path) -> None:
    (repo / "task.py").write_text("name = '我的最爱'\n", encoding="utf-8")
    (repo / "latin1.txt").write_bytes("caf\xe9 cr\xe8me\n".encode("latin-1"))
    (repo / "icon.bin").write_bytes(bytes(reversed(range(256))))


def test_clean_tree(repo: Path) -> None:
    info, diff = version.run_provenance()
    assert diff == b""
    assert info["git_dirty"] is False
    assert info["git_diff_sha"] is None
    assert info["git_commit"]


def test_patch_reproduces_the_dirty_tree_despite_user_config(repo: Path, tmp_path: Path) -> None:
    _dirty(repo)
    expected = {p.name: p.read_bytes() for p in repo.iterdir() if p.is_file()}
    info, diff = version.run_provenance()

    assert info["git_dirty"] is True
    assert diff and b"\x1b[" not in diff, "colour codes leaked into the patch"

    # HEAD + patch == the tree that ran, including non-UTF-8 text and binaries.
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    patch = tmp_path / "uncommitted.patch"
    patch.write_bytes(diff)
    subprocess.run(["git", "-C", str(clone), "apply", str(patch)], check=True)
    assert {p.name: p.read_bytes() for p in clone.iterdir() if p.is_file()} == expected


def test_diff_sha_ignores_user_config(repo: Path) -> None:
    _dirty(repo)
    with_config = version.run_provenance()[0]["git_diff_sha"]
    for key in ("color.ui", "diff.noprefix", "diff.mnemonicPrefix", "diff.external"):
        _git(repo, "config", "--unset", key)
    assert version.run_provenance()[0]["git_diff_sha"] == with_config


def test_state_is_not_cached_across_runs(repo: Path) -> None:
    assert version.run_provenance()[0]["git_dirty"] is False
    _dirty(repo)
    first = version.run_provenance()[0]
    assert first["git_dirty"] is True
    (repo / "task.py").write_text("name = 'third'\n", encoding="utf-8")
    assert version.run_provenance()[0]["git_diff_sha"] != first["git_diff_sha"]


def test_outside_a_checkout_nothing_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(version, "_REPO_ROOT", tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    info, diff = version.run_provenance()
    assert diff is None
    assert info["git_commit"] is None and info["git_dirty"] is None and info["git_diff_sha"] is None
    assert info["taskset_version"] == version.TASKSET_VERSION


def test_missing_git_binary_does_not_break_a_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(*_a, **_k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(version.subprocess, "run", boom)
    run_dir = tmp_path / "run"
    RunRecorder(tmp_path, fixed_run_dir=run_dir, save_trajectory=False).start_run(agent="a")
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["git_dirty"] is None
    assert not (run_dir / "uncommitted.patch").exists()


def test_reused_run_dir_does_not_keep_a_stale_patch(repo: Path, tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    _dirty(repo)
    RunRecorder(tmp_path, fixed_run_dir=run_dir, save_trajectory=False).start_run(agent="a")
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    patch = run_dir / "uncommitted.patch"
    assert meta["git_dirty"] is True
    assert version.diff_sha(patch.read_bytes()) == meta["git_diff_sha"]

    _git(repo, "commit", "-qam", "land it")
    RunRecorder(tmp_path, fixed_run_dir=run_dir, save_trajectory=False).start_run(agent="a")
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["git_dirty"] is False
    assert not patch.exists()


def test_diff_sha_ignores_hunk_layout_config(repo: Path) -> None:
    # Two changes far apart in one file stay separate hunks only when the
    # formatting options that can merge, reorder or re-quote them are pinned.
    lines = [f"line {i}\n" for i in range(200)]
    (repo / "long.txt").write_text("".join(lines), encoding="utf-8")
    (repo / "zz_first.txt").write_text("a\n\nb\n", encoding="utf-8")
    (repo / "名字.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "more files")
    lines[10], lines[150] = "changed 10\n", "changed 150\n"
    (repo / "long.txt").write_text("".join(lines), encoding="utf-8")
    (repo / "zz_first.txt").write_text("a\n\nb changed\n", encoding="utf-8")
    (repo / "名字.txt").write_text("y\n", encoding="utf-8")

    baseline = version.run_provenance()[0]["git_diff_sha"]
    order_file = repo / ".git" / "diff-order"
    order_file.write_text("zz_first.txt\n", encoding="utf-8")
    for key, value in (
        ("diff.interHunkContext", "100"),
        ("diff.orderFile", str(order_file)),
        ("diff.suppressBlankEmpty", "true"),
        ("diff.indentHeuristic", "false"),
        ("core.quotePath", "false"),
    ):
        _git(repo, "config", key, value)
    assert version.run_provenance()[0]["git_diff_sha"] == baseline


def test_patch_and_commit_describe_the_same_tree(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A commit landing while provenance is collected must not pair a patch
    # taken against one commit with metadata naming another.
    original_head = _git(repo, "rev-parse", "HEAD").strip()
    _dirty(repo)
    expected = {p.name: p.read_bytes() for p in repo.iterdir() if p.is_file()}
    real_git = version._git
    committed = False

    def git_then_commit(*args: str) -> bytes | None:
        nonlocal committed
        out = real_git(*args)
        if not committed:
            committed = True
            _git(repo, "commit", "-qam", "landed during the run")
        return out

    monkeypatch.setattr(version, "_git", git_then_commit)
    info, diff = version.run_provenance()

    assert original_head.startswith(str(info["git_commit"]))
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "checkout", "-q", original_head], check=True)
    patch = tmp_path / "uncommitted.patch"
    patch.write_bytes(diff or b"")
    subprocess.run(["git", "-C", str(clone), "apply", str(patch)], check=True)
    assert {p.name: p.read_bytes() for p in clone.iterdir() if p.is_file()} == expected
