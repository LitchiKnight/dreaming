"""P1: best-effort git HEAD/dirty capture in run records and reports."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dreaming.orchestrator import EXIT_OK
from dreaming.records import capture_git_state

from helpers import make_config
from test_orchestrator import (
    MemoryRunner,
    build_script,
    happy_lead_responses,
    run_orch,
    write_transcripts,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test User")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "initial")
    return git(repo, "rev-parse", "HEAD")


def run_success(tmp_path: Path, cfg):
    tdir = tmp_path / "transcripts"
    if not (tdir / "02-beta.txt").exists():
        write_transcripts(tmp_path)
    paths = [str((tdir / "01-alpha.txt").resolve()), str((tdir / "02-beta.txt").resolve())]
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=2)
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_OK, err
    records = sorted(p for p in Path(cfg.records_dir).iterdir() if p.is_dir())
    return records[-1], out, err


def test_capture_git_state_non_repo_and_unavailable(tmp_path, monkeypatch):
    assert capture_git_state(tmp_path) == {"head": None, "dirty": None}

    def raise_missing(*args, **kwargs):
        raise FileNotFoundError("git not found")

    monkeypatch.setattr("dreaming.records.subprocess", SimpleNamespace(run=raise_missing))
    assert capture_git_state(tmp_path) == {"head": None, "dirty": None}

    def raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="git", timeout=3.0)

    monkeypatch.setattr("dreaming.records.subprocess", SimpleNamespace(run=raise_timeout))
    assert capture_git_state(tmp_path) == {"head": None, "dirty": None}


def test_capture_git_state_clean_dirty_and_rev_parse_mismatch(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
    head = init_repo(repo)
    assert capture_git_state(repo) == {"head": head, "dirty": False}

    # Modified tracked file -> dirty.
    (repo / "tracked.txt").write_text("two\n", encoding="utf-8")
    assert capture_git_state(repo) == {"head": head, "dirty": True}

    # Untracked file also marks the tree dirty.
    git(repo, "checkout", "--", "tracked.txt")
    assert capture_git_state(repo)["dirty"] is False
    (repo / "untracked.txt").write_text("new\n", encoding="utf-8")
    assert capture_git_state(repo)["dirty"] is True

    # Missing/unreadable project root is treated as not a git repository.
    assert capture_git_state(tmp_path / "does-not-exist") == {"head": None, "dirty": None}


def test_run_records_git_head_and_clean_tree(tmp_path):
    # Commit the input transcripts before the run so the captured worktree is clean.
    write_transcripts(tmp_path)
    head = init_repo(tmp_path)
    cfg = make_config(tmp_path)
    rec, out, err = run_success(tmp_path, cfg)
    report = json.loads((rec / "report.json").read_text(encoding="utf-8"))
    run_config = json.loads((rec / "run_config.json").read_text(encoding="utf-8"))
    assert report["git"] == {"head": head, "dirty": False}
    assert run_config["git"] == {"head": head, "dirty": False}
    md = (rec / "report.md").read_text(encoding="utf-8")
    assert head in md and "working tree: clean" in md
    assert head in out and "Code version (git):" in out and "(clean)" in out


def test_run_records_git_dirty_worktree(tmp_path):
    write_transcripts(tmp_path)
    head = init_repo(tmp_path)
    # Leave an uncommitted modification in the working tree before the run.
    transcript = tmp_path / "transcripts" / "01-alpha.txt"
    transcript.write_text(transcript.read_text(encoding="utf-8") + "extra\n", encoding="utf-8")
    cfg = make_config(tmp_path)
    rec, out, _err = run_success(tmp_path, cfg)
    report = json.loads((rec / "report.json").read_text(encoding="utf-8"))
    run_config = json.loads((rec / "run_config.json").read_text(encoding="utf-8"))
    assert report["git"] == {"head": head, "dirty": True}
    assert run_config["git"] == {"head": head, "dirty": True}
    md = (rec / "report.md").read_text(encoding="utf-8")
    assert head in md and "working tree: dirty" in md
    assert head in out and "(dirty)" in out


def test_run_without_git_records_null_and_still_succeeds(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    rec, out, err = run_success(tmp_path, cfg)
    report = json.loads((rec / "report.json").read_text(encoding="utf-8"))
    run_config = json.loads((rec / "run_config.json").read_text(encoding="utf-8"))
    assert report["git"] == {"head": None, "dirty": None}
    assert run_config["git"] == {"head": None, "dirty": None}
    assert "Code version (git): not available" in out
    assert "Code version (git): not available" in (rec / "report.md").read_text(encoding="utf-8")

    # git unavailable (FileNotFoundError) does not affect the run either.
    root = tmp_path / "nogit"
    root.mkdir()
    cfg2 = make_config(root)
    monkeypatch.setattr(
        "dreaming.records.subprocess",
        SimpleNamespace(run=lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("git"))),
    )
    rec2, out2, err2 = run_success(root, cfg2)
    report2 = json.loads((rec2 / "report.json").read_text(encoding="utf-8"))
    assert report2["git"] == {"head": None, "dirty": None}
    assert "Code version (git): not available" in out2
