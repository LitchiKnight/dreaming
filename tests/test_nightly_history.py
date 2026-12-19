import io
import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

from dreaming import cli
from dreaming.llm import LLMError, UsageLedger
from dreaming.nightly import HISTORY_SCHEMA, append_history, run_nightly
from dreaming.status import build_status_model, status_payload
from helpers import ScriptedLLM, make_config
from test_nightly import (
    Clock,
    T1,
    latest_record_dir,
    log_files,
    make_transcript,
    nightly_cfg,
    record_dirs,
    success_run,
)
from test_orchestrator import MemoryRunner


def test_nightly_history_appends_ok_nothing_failed_and_status_merges(tmp_path):
    transcripts = tmp_path / "transcripts"
    f1 = make_transcript(transcripts, "01-a.txt", T1 - timedelta(hours=1))
    cfg1 = nightly_cfg(tmp_path, transcripts, "1")
    code, out, err, _, _ = success_run(
        cfg1, Clock(T1), [f1.resolve()], runner_names=["01-a.txt"]
    )
    assert code == 0, err + out
    hist = Path(cfg1.nightly_history_file)
    assert hist.exists()
    assert stat.S_IMODE(hist.stat().st_mode) == 0o600
    assert stat.S_IMODE(hist.parent.stat().st_mode) == 0o700
    lines = hist.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    first = json.loads(lines[0])
    assert first["schema"] == HISTORY_SCHEMA == "dreaming.nightly_history/v1"
    assert first["ts"] == "2026-12-19T12:00:00Z"
    assert first["finished_at"] == "2026-12-19T12:00:00Z"
    assert first["since"] == "2026-12-18T12:00:00Z"
    assert first["since_source"] == "default_24h"
    assert first["status"] == "ok"
    assert first["exit_code"] == 0
    assert first["records_dir"] == str(latest_record_dir(cfg1))
    assert first["candidates"] == 1
    assert first["exported"] is None
    assert first["duration_s"] == 0.0
    assert first["reason"] is None

    # Second night: nothing to distill -> history appended, no records dir created.
    t2 = T1 + timedelta(days=1)
    cfg2 = nightly_cfg(tmp_path, transcripts, "2")
    out2, err2 = io.StringIO(), io.StringIO()
    code2 = run_nightly(cfg2, now_fn=Clock(t2), llm=ScriptedLLM([]), out=out2, err=err2)
    assert code2 == 0, err2.getvalue()
    lines = hist.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    second = json.loads(lines[1])
    assert second["ts"] == "2026-12-20T12:00:00Z"
    assert second["status"] == "nothing"
    assert second["exit_code"] == 0
    assert second["records_dir"] is None
    assert second["candidates"] == 0
    assert second["exported"] is None
    assert second["reason"] is None
    assert second["since"] == "2026-12-19T12:00:00Z"
    assert second["since_source"] == "state"
    assert len(record_dirs(cfg2)) == 1

    # Third night: LLM failure -> failed line, last_run unchanged (window retried).
    t3 = t2 + timedelta(days=1)
    make_transcript(transcripts, "02-b.txt", t3 - timedelta(hours=1))
    cfg3 = nightly_cfg(tmp_path, transcripts, "3")
    llm_fail = ScriptedLLM([LLMError("upstream failure")], ledger=UsageLedger(5))
    runner = MemoryRunner(cfg3.memory_dir, ["02-b.txt"])
    out3, err3 = io.StringIO(), io.StringIO()
    code3 = run_nightly(
        cfg3,
        now_fn=Clock(t3),
        llm=llm_fail,
        ledger=llm_fail.ledger,
        thread_runner=runner,
        out=out3,
        err=err3,
    )
    assert code3 == 1
    lines = hist.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    third = json.loads(lines[2])
    assert third["status"] == "failed"
    assert third["exit_code"] == 1
    assert third["records_dir"] is not None
    assert Path(third["records_dir"]).is_dir()
    assert third["candidates"] == 1
    assert third["since"] == "2026-12-20T12:00:00Z"
    assert third["since_source"] == "state"
    assert third["reason"] and len(third["reason"]) <= 200
    state = json.loads(Path(cfg3.nightly_state_file).read_text())
    assert state["last_run"] == "2026-12-20T12:00:00Z"
    assert state["last_status"] == "failed" and state["last_exit_code"] == 1

    # Merge/dedupe: 3 nights -> ok record + nothing history + failed record;
    # the ok/failed history lines matching records are not counted twice.
    model = build_status_model(cfg3, now=t3)
    assert len(model["runs_all"]) == 3
    assert sorted(row["status"] for row in model["runs_all"]) == [
        "failed",
        "nothing",
        "success",
    ]
    assert sum(1 for row in model["runs_all"] if row["source"] == "history") == 1
    payload = status_payload(model)
    assert payload["summary"]["runs_total"] == 3
    assert payload["summary"]["ok"] == 1
    assert payload["summary"]["failed"] == 1
    assert payload["summary"]["nothing"] == 1


def test_history_records_budget_input_and_corrupt_state_failures(tmp_path):
    transcripts = tmp_path / "transcripts"
    first = make_transcript(transcripts, "01-first.txt", T1 - timedelta(hours=1))
    cfg1 = nightly_cfg(tmp_path, transcripts, "1")
    code, out, err, _, _ = success_run(cfg1, Clock(T1), [first.resolve()])
    assert code == 0, err
    hist = Path(cfg1.nightly_history_file)

    # Budget gate failure (exit 4): history records failed + reason + candidates.
    t2 = T1 + timedelta(days=1)
    make_transcript(transcripts, "02-mod.txt", t2 - timedelta(hours=1))
    cfg2 = nightly_cfg(tmp_path, transcripts, "2", budget_usd=0.001)
    out2, err2 = io.StringIO(), io.StringIO()
    code2 = run_nightly(
        cfg2,
        now_fn=Clock(t2),
        llm=ScriptedLLM([]),
        ledger=UsageLedger(5),
        thread_runner=MemoryRunner(cfg2.memory_dir, ["02-mod.txt"]),
        out=out2,
        err=err2,
    )
    assert code2 == 4
    budget_row = json.loads(hist.read_text(encoding="utf-8").splitlines()[-1])
    assert budget_row["status"] == "failed"
    assert budget_row["exit_code"] == 4
    assert budget_row["records_dir"] is None
    assert budget_row["candidates"] == 1
    assert "budget" in budget_row["reason"].lower()

    # Input error (missing transcripts directory, exit 3).
    cfg_missing = make_config(
        tmp_path,
        transcripts=tmp_path / "does-not-exist",
        memory_dir=tmp_path / "memory-missing",
        records_dir=tmp_path / "records-missing",
        versions_dir=tmp_path / "versions-missing",
        nightly_state_file=tmp_path / "cache" / "nightly.json",
        nightly_log_dir=tmp_path / "cache" / "nightly",
    )
    out3, err3 = io.StringIO(), io.StringIO()
    code3 = run_nightly(cfg_missing, now_fn=Clock(t2 + timedelta(hours=1)), out=out3, err=err3)
    assert code3 == 3
    input_row = json.loads(Path(cfg_missing.nightly_history_file).read_text(encoding="utf-8").splitlines()[-1])
    assert input_row["status"] == "failed" and input_row["exit_code"] == 3
    assert input_row["records_dir"] is None
    assert "does not exist" in input_row["reason"]
    assert not Path(cfg_missing.records_dir).exists()
    assert not cfg_missing.memory_dir.exists()

    # Corrupt state file (exit 2): history records the failure; dry-run writes nothing.
    cfg_corrupt = make_config(
        tmp_path,
        transcripts=transcripts,
        memory_dir=tmp_path / "memory-corrupt",
        records_dir=tmp_path / "records-corrupt",
        versions_dir=tmp_path / "versions-corrupt",
        nightly_state_file=tmp_path / "cache" / "corrupt-state.json",
        nightly_log_dir=tmp_path / "cache" / "nightly",
        nightly_history_file=str(tmp_path / "cache" / "corrupt-history.jsonl"),
        dashboard_html=str(tmp_path / "corrupt-dashboard.html"),
    )
    state_path = Path(cfg_corrupt.nightly_state_file)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{ broken", encoding="utf-8")
    out4, err4 = io.StringIO(), io.StringIO()
    code4 = run_nightly(cfg_corrupt, now_fn=Clock(t2 + timedelta(hours=2)), dry_run=True, out=out4, err=err4)
    assert code4 == 2
    assert not Path(cfg_corrupt.nightly_history_file).exists()
    assert not Path(cfg_corrupt.dashboard_html).exists()
    out5, err5 = io.StringIO(), io.StringIO()
    code5 = run_nightly(cfg_corrupt, now_fn=Clock(t2 + timedelta(hours=2)), out=out5, err=err5)
    assert code5 == 2
    corrupt_row = json.loads(Path(cfg_corrupt.nightly_history_file).read_text(encoding="utf-8").splitlines()[-1])
    assert corrupt_row["status"] == "failed" and corrupt_row["exit_code"] == 2
    assert corrupt_row["records_dir"] is None
    assert "corrupt" in corrupt_row["reason"].lower()
    assert state_path.read_text(encoding="utf-8") == "{ broken"
    assert not Path(cfg_corrupt.records_dir).exists()
    # dashboard is still refreshed for the corrupt-state failure (shows latest failed)
    dashboard = Path(cfg_corrupt.dashboard_html)
    assert dashboard.exists() and stat.S_IMODE(dashboard.stat().st_mode) == 0o600
    assert "badge-failed" in dashboard.read_text(encoding="utf-8")


def test_nightly_dry_run_does_not_write_history_or_dashboard(tmp_path):
    transcripts = tmp_path / "transcripts"
    make_transcript(transcripts, "00-old.txt", T1 - timedelta(hours=48))
    cfg = nightly_cfg(tmp_path, transcripts)
    dashboard = Path(cfg.dashboard_html)
    dashboard.write_text("sentinel-dashboard", encoding="utf-8")
    history = Path(cfg.nightly_history_file)
    out, err = io.StringIO(), io.StringIO()
    code = run_nightly(cfg, now_fn=Clock(T1), dry_run=True, out=out, err=err)
    assert code == 0, err.getvalue()
    assert dashboard.read_text(encoding="utf-8") == "sentinel-dashboard"
    assert not history.exists()
    assert not Path(cfg.nightly_state_file).exists()
    assert not Path(cfg.records_dir).exists()

    # Same via CLI (no API key needed) with explicit temp paths.
    code_cli = cli.main(
        [
            "nightly",
            "--dry-run",
            "--transcripts",
            str(transcripts),
            "--memory-dir",
            str(tmp_path / "cli-memory"),
            "--records-dir",
            str(tmp_path / "cli-records"),
            "--versions-dir",
            str(tmp_path / "cli-versions"),
            "--nightly-state-file",
            str(tmp_path / "cli-state.json"),
            "--nightly-log-dir",
            str(tmp_path / "cli-logs"),
            "--nightly-history-file",
            str(tmp_path / "cli-history.jsonl"),
            "--dashboard-html",
            str(tmp_path / "cli-dashboard.html"),
        ]
    )
    assert code_cli == 0
    assert not (tmp_path / "cli-history.jsonl").exists()
    assert not (tmp_path / "cli-dashboard.html").exists()


def test_history_write_failure_does_not_change_nightly_exit_code(tmp_path):
    transcripts = tmp_path / "transcripts"
    # Night with nothing to distill -> normally exit 0.
    make_transcript(transcripts, "00-old.txt", T1 - timedelta(hours=48))
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    cfg = nightly_cfg(
        tmp_path,
        transcripts,
        "1",
        nightly_history_file=str(blocker / "nightly_history.jsonl"),
    )
    out, err = io.StringIO(), io.StringIO()
    code = run_nightly(cfg, now_fn=Clock(T1), llm=ScriptedLLM([]), out=out, err=err)
    assert code == 0, err.getvalue()
    assert "could not append nightly history" in err.getvalue()
    # The state and dashboard still work; the log records the warning.
    assert Path(cfg.nightly_state_file).exists()
    assert Path(cfg.dashboard_html).exists()
    logs = log_files(cfg)
    assert logs and "could not append nightly history" in logs[-1].read_text(encoding="utf-8")

    # Failure night: the real exit code (1) is unchanged by the history write failure.
    make_transcript(transcripts, "01-fresh.txt", T1 + timedelta(hours=1))
    cfg2 = nightly_cfg(
        tmp_path,
        transcripts,
        "2",
        nightly_history_file=str(blocker / "nightly_history.jsonl"),
    )
    llm_fail = ScriptedLLM([LLMError("boom")], ledger=UsageLedger(5))
    out2, err2 = io.StringIO(), io.StringIO()
    code2 = run_nightly(
        cfg2,
        now_fn=Clock(T1 + timedelta(days=1)),
        llm=llm_fail,
        ledger=llm_fail.ledger,
        thread_runner=MemoryRunner(cfg2.memory_dir, ["01-fresh.txt"]),
        out=out2,
        err=err2,
    )
    assert code2 == 1
    assert "could not append nightly history" in err2.getvalue()


def test_append_history_permissions_and_lock_safe_append(tmp_path):
    path = tmp_path / "nested" / "cache" / "history.jsonl"
    record = {
        "schema": HISTORY_SCHEMA,
        "ts": "2026-12-19T01:00:00Z",
        "finished_at": "2026-12-19T01:00:01Z",
        "since": None,
        "since_source": None,
        "status": "nothing",
        "exit_code": 0,
        "records_dir": None,
        "candidates": 0,
        "exported": None,
        "duration_s": 1.0,
        "reason": None,
    }
    append_history(path, record)
    append_history(path, {**record, "ts": "2026-12-20T01:00:00Z"})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["ts"] == "2026-12-19T01:00:00Z"
    assert json.loads(lines[1])["ts"] == "2026-12-20T01:00:00Z"

    # Existing content is never rewritten; a missing trailing newline is repaired
    # by prefixing a newline to the appended line only.
    legacy = tmp_path / "legacy" / "history.jsonl"
    legacy.parent.mkdir()
    legacy.write_text("not-a-full-line", encoding="utf-8")
    append_history(legacy, record)
    legacy_lines = legacy.read_text(encoding="utf-8").splitlines()
    assert legacy_lines[0] == "not-a-full-line"
    assert json.loads(legacy_lines[1])["schema"] == HISTORY_SCHEMA
    assert stat.S_IMODE(legacy.stat().st_mode) == 0o600
    assert stat.S_IMODE(legacy.parent.stat().st_mode) == 0o700
