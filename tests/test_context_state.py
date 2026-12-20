"""F3: context refresh state file and status/dashboard observability."""

from __future__ import annotations

import io
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dreaming import cli
from dreaming.config import CONFIG_SPECS, PROJECT_ROOT, resolve_config
from dreaming.context import STATE_SCHEMA, run_context
from dreaming.dashboard import render_dashboard
from dreaming.status import build_status_model

from helpers import TEST_API_KEY, TEST_MODEL_ENV, make_config


def make_memory(tmp_path: Path, *, count: int = 7, name: str = "memory_store") -> Path:
    mem = tmp_path / name
    mem.mkdir(parents=True, exist_ok=True)
    lines = ["# Memory index", "", "## Topics"]
    for i in range(count):
        lines.append(f"- [[topic-{i:03d}]] — topic {i:03d} description")
    (mem / "_index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for i in range(count):
        (mem / f"topic-{i:03d}.md").write_text(f"fact {i}\n", encoding="utf-8")
    return mem


def test_context_out_success_writes_state_file_0600(tmp_path):
    mem = make_memory(tmp_path, count=7)
    cfg = make_config(tmp_path, memory_dir=mem, context_max_entries=3)
    out_file = tmp_path / "ctx" / "context.txt"
    fixed = datetime(2026, 12, 20, 1, 2, 3, tzinfo=UTC)
    err = io.StringIO()
    code = run_context(cfg, out_path=out_file, err=err, now_fn=lambda: fixed)
    assert code == 0 and err.getvalue() == ""
    assert out_file.exists()
    state_path = Path(cfg.context_state_file)
    assert state_path.exists()
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    assert payload == {
        "schema": STATE_SCHEMA == "dreaming.context_refresh/v1",
        "updated_at": "2026-12-20T01:02:03Z",
        "status": "ok",
        "exit_code": 0,
        "output_path": str(out_file.resolve()),
        "entries_shown": 3,
        "entries_total": 7,
        "context_max_entries": 3,
        "context_ranking": "enabled",
        "error": "",
    } or payload == {
        "schema": "dreaming.context_refresh/v1",
        "updated_at": "2026-12-20T01:02:03Z",
        "status": "ok",
        "exit_code": 0,
        "output_path": str(out_file.resolve()),
        "entries_shown": 3,
        "entries_total": 7,
        "context_max_entries": 3,
        "context_ranking": "enabled",
        "error": "",
    }
    assert payload["schema"] == "dreaming.context_refresh/v1"
    assert payload["status"] == "ok" and payload["error"] == ""
    assert payload["entries_shown"] == 3 and payload["entries_total"] == 7
    assert payload["context_max_entries"] == 3
    assert payload["context_ranking"] == "enabled"
    assert payload["output_path"] == str(out_file.resolve())
    assert TEST_API_KEY not in state_path.read_text(encoding="utf-8")


def test_context_out_failure_paths_write_failed_state(tmp_path):
    cfg = make_config(tmp_path, memory_dir=tmp_path / "missing-memory")
    out_file = tmp_path / "ctx.txt"
    err = io.StringIO()
    code = run_context(cfg, out_path=out_file, err=err)
    assert code == 3
    assert "does not exist" in err.getvalue()
    state_path = Path(cfg.context_state_file)
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    assert payload["schema"] == "dreaming.context_refresh/v1"
    assert payload["status"] == "failed"
    assert payload["exit_code"] == 3
    assert payload["output_path"] == str(out_file.resolve())
    assert payload["entries_shown"] == 0 and payload["entries_total"] == 0
    assert "does not exist" in payload["error"]
    assert TEST_API_KEY not in payload["error"]

    # Write failure (target directory): exit 1 and failed state written too.
    mem = make_memory(tmp_path, count=4)
    cfg2 = make_config(
        tmp_path,
        memory_dir=mem,
        context_state_file=tmp_path / "cache2" / "context_refresh.json",
    )
    bad_out = tmp_path / "as-dir"
    bad_out.mkdir()
    err2 = io.StringIO()
    code2 = run_context(cfg2, out_path=bad_out, err=err2)
    assert code2 == 1
    assert "could not write" in err2.getvalue()
    state2 = json.loads(Path(cfg2.context_state_file).read_text(encoding="utf-8"))
    assert state2["status"] == "failed" and state2["exit_code"] == 1
    assert "could not write" in state2["error"]
    assert state2["entries_total"] == 4 and state2["entries_shown"] == 0


def test_context_state_write_failure_does_not_mask_exit_code(tmp_path, monkeypatch):
    mem = make_memory(tmp_path, count=2)
    cfg = make_config(tmp_path, memory_dir=mem)
    out_file = tmp_path / "ctx.txt"
    calls = {"n": 0}

    def boom(path, obj, *, mode=0o600):
        calls["n"] += 1
        raise OSError("disk full")

    monkeypatch.setattr("dreaming.context.atomic_write_json", boom)
    err = io.StringIO()
    assert run_context(cfg, out_path=out_file, err=err) == 0
    assert "Warning: could not write context state file" in err.getvalue()
    assert out_file.exists()
    assert calls["n"] == 1

    # A ContextError exit code 3 is also preserved when the state write fails.
    missing_cfg = make_config(tmp_path, memory_dir=tmp_path / "nope")
    err2 = io.StringIO()
    assert run_context(missing_cfg, out_path=tmp_path / "x.txt", err=err2) == 3
    assert "Warning: could not write context state file" in err2.getvalue()

    # An unexpected error while building also writes a failed state (exit 1) when the
    # state file itself can be written.
    monkeypatch.undo()
    cfg3 = make_config(
        tmp_path,
        memory_dir=mem,
        context_state_file=tmp_path / "cache3" / "context_refresh.json",
    )
    monkeypatch.setattr(
        "dreaming.context.build_context",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    err3 = io.StringIO()
    assert run_context(cfg3, out_path=tmp_path / "y.txt", err=err3) == 1
    state3 = json.loads(Path(cfg3.context_state_file).read_text(encoding="utf-8"))
    assert state3["status"] == "failed" and state3["exit_code"] == 1
    assert "boom" in state3["error"]


def test_context_stdout_mode_writes_no_state_file(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})
    mem = make_memory(tmp_path, count=2)
    cfg = make_config(tmp_path, memory_dir=mem)
    out = io.StringIO()
    assert run_context(cfg, out=out, err=io.StringIO()) == 0
    assert "[[topic-000]]" in out.getvalue()
    assert not Path(cfg.context_state_file).exists()
    state_env_path = Path(os.environ["DREAMING_CONTEXT_STATE_FILE"])
    assert not state_env_path.exists()
    code = cli.main(["context", "--memory-dir", str(mem)])
    assert code == 0
    assert "[[topic-000]]" in capsys.readouterr().out
    assert not state_env_path.exists()


def test_status_reads_context_state_ok_failed_missing_and_corrupt(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})
    mem = make_memory(tmp_path, count=3)
    state_path = Path(os.environ["DREAMING_CONTEXT_STATE_FILE"])
    out_file = tmp_path / "injected.txt"

    # 1) success via CLI context --out -> state written at default/env path
    code = cli.main(["context", "--memory-dir", str(mem), "--out", str(out_file)])
    assert code == 0 and out_file.exists()
    assert state_path.exists()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["schema"] == "dreaming.context_refresh/v1"
    assert state["status"] == "ok" and state["exit_code"] == 0
    assert state["entries_shown"] == 3 and state["entries_total"] == 3

    code = cli.main(["status", "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    cr = data["context_refresh"]
    assert cr["recorded"] is True and cr["status"] == "ok"
    assert cr["updated_at"] == state["updated_at"]
    assert cr["output_path"] == str(out_file.resolve())
    assert cr["entries_shown"] == 3 and cr["entries_total"] == 3
    assert cr["exit_code"] == 0
    assert data["alerts"]["latest_context_failed"] is False

    # 2) failed context --out (missing memory dir) -> failed state + alert
    code = cli.main(["context", "--memory-dir", str(tmp_path / "missing"), "--out", str(out_file)])
    assert code == 3
    capsys.readouterr()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["status"] == "failed" and state["exit_code"] == 3
    code = cli.main(["status", "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["context_refresh"]["status"] == "failed"
    assert data["context_refresh"]["exit_code"] == 3
    assert "does not exist" in data["context_refresh"]["error"]
    assert data["alerts"]["latest_context_failed"] is True
    assert data["alerts"]["has_issue"] is True
    assert data["issues"] == []

    # human-readable output shows the context refresh status/failure
    code = cli.main(["status"])
    assert code == 0
    human = capsys.readouterr().out
    assert "Context refresh: status=failed" in human
    assert "Latest context refresh FAILED:" in human and "exit=3" in human
    assert "does not exist" in human

    # dashboard shows the failed context refresh state
    code = cli.main(["status", "--html"])
    assert code == 0
    capsys.readouterr()
    dashboard_path = Path(os.environ["DREAMING_DASHBOARD_HTML"])
    html = dashboard_path.read_text(encoding="utf-8")
    assert "最近 context 刷新" in html
    assert "badge-failed" in html
    assert "does not exist" in html

    # 3) missing state -> not recorded, no alert, no false positive
    state_path.unlink()
    code = cli.main(["status", "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["context_refresh"]["recorded"] is False
    assert data["context_refresh"]["status"] is None
    assert data["alerts"]["latest_context_failed"] is False
    assert data["alerts"]["has_issue"] is False
    assert data["issues"] == []
    cfg = make_config(tmp_path, memory_dir=mem)
    cfg = type(cfg)(**{**cfg.__dict__, "context_state_file": state_path})
    assert cfg.context_state_file == state_path
    html_missing = render_dashboard(build_status_model(cfg))
    assert "最近 context 刷新" in html_missing and "未记录" in html_missing

    # 4) corrupt state -> skipped, issue noted, no crash / still exit 0, no false alert
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{ not json", encoding="utf-8")
    code = cli.main(["status", "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["context_refresh"]["recorded"] is False
    assert data["alerts"]["latest_context_failed"] is False
    assert any("context_refresh" in issue and "invalid JSON" in issue for issue in data["issues"])
    # wrong schema is also skipped and noted
    state_path.write_text(json.dumps({"schema": "other/v9", "status": "failed"}), encoding="utf-8")
    code = cli.main(["status", "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["context_refresh"]["recorded"] is False
    assert data["alerts"]["latest_context_failed"] is False
    assert any("context_refresh" in issue and "unexpected schema" in issue for issue in data["issues"])


def test_context_state_config_spec_env_dotenv_and_docs(tmp_path):
    by_key = {spec.key: spec for spec in CONFIG_SPECS}
    spec = by_key["context_state_file"]
    assert spec.env == "DREAMING_CONTEXT_STATE_FILE"
    assert spec.kind == "path"
    assert spec.default == "~/.cache/dreaming/context_refresh.json"
    assert spec.cli is None

    cfg = resolve_config(
        cli={},
        environ={
            "DREAMING_API_KEY": TEST_API_KEY,
            "DREAMING_BASE_URL": "https://api.deepseek.com",
            **TEST_MODEL_ENV,
        },
        dotenv={},
        project_root=tmp_path,
    )
    assert cfg.context_state_file == (
        Path.home() / ".cache" / "dreaming" / "context_refresh.json"
    )
    cfg_env = resolve_config(
        cli={},
        environ={
            "DREAMING_API_KEY": TEST_API_KEY,
            "DREAMING_BASE_URL": "https://api.deepseek.com",
            **TEST_MODEL_ENV,
            "DREAMING_CONTEXT_STATE_FILE": str(tmp_path / "state" / "ctx.json"),
        },
        dotenv={},
        project_root=tmp_path,
    )
    assert cfg_env.context_state_file == tmp_path / "state" / "ctx.json"
    cfg_dotenv = resolve_config(
        cli={},
        environ={
            "DREAMING_API_KEY": TEST_API_KEY,
            "DREAMING_BASE_URL": "https://api.deepseek.com",
            **TEST_MODEL_ENV,
        },
        dotenv={"DREAMING_CONTEXT_STATE_FILE": "rel/ctx.json"},
        project_root=tmp_path,
    )
    assert cfg_dotenv.context_state_file == (tmp_path / "rel" / "ctx.json").resolve()

    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "DREAMING_CONTEXT_STATE_FILE=" in env_example
    docs = (PROJECT_ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    assert "context_state_file" in docs and "DREAMING_CONTEXT_STATE_FILE" in docs
    monitoring = (PROJECT_ROOT / "docs" / "monitoring.md").read_text(encoding="utf-8")
    for needle in (
        "dreaming.context_refresh/v1",
        "context_refresh.json",
        "context_refresh",
        "latest_context_failed",
        "entries_shown",
        "entries_total",
    ):
        assert needle in monitoring, needle
    deployment = (PROJECT_ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")
    assert "context_refresh.json" in deployment
    assert "context 刷新失败目前不会进入" not in deployment
