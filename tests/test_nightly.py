import io
import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dreaming import cli
from dreaming.llm import LLMError, UsageLedger
from dreaming.nightly import (
    NIGHTLY_SCHEMA,
    STATE_SCHEMA,
    NightlyStateError,
    load_state,
    run_nightly,
    select_transcripts,
)

from helpers import TEST_API_KEY, ScriptedLLM, chat_result, make_config
from test_orchestrator import MemoryRunner, build_script, happy_lead_responses

T1 = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)


class Clock:
    def __init__(self, dt):
        self.dt = dt

    def __call__(self):
        return self.dt

    def advance(self, **kwargs):
        self.dt = self.dt + timedelta(**kwargs)
        return self.dt


def set_mtime(path: Path, dt: datetime):
    ts = dt.timestamp()
    os.utime(path, (ts, ts))
    return path


def make_transcript(folder: Path, name: str, mtime: datetime, content: str | None = None):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(content or f"SESSION {name}\nUSER:\nWork on {name}.\n", encoding="utf-8")
    set_mtime(path, mtime)
    return path


def nightly_cfg(tmp_path: Path, transcripts: Path, tag: str = "1", **overrides):
    return make_config(
        tmp_path,
        transcripts=transcripts,
        memory_dir=tmp_path / f"memory-{tag}",
        records_dir=tmp_path / "records",
        versions_dir=tmp_path / f"versions-{tag}",
        nightly_state_file=tmp_path / "cache" / "nightly.json",
        nightly_log_dir=tmp_path / "cache" / "nightly",
        **overrides,
    )


def success_run(cfg, clock, candidate_paths, *, runner_names=None, **kwargs):
    names = runner_names or [Path(p).name for p in candidate_paths]
    script = build_script([str(p) for p in candidate_paths], cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, names)
    responses = happy_lead_responses(
        script, expected=len(candidate_paths), processed=len(candidate_paths), index_entries=len(candidate_paths)
    )
    llm = ScriptedLLM(responses, ledger=UsageLedger(cfg.budget_usd))
    out, err = io.StringIO(), io.StringIO()
    code = run_nightly(
        cfg,
        now_fn=clock,
        llm=llm,
        ledger=llm.ledger,
        thread_runner=runner,
        out=out,
        err=err,
        **kwargs,
    )
    return code, out.getvalue(), err.getvalue(), llm, runner


def record_dirs(cfg):
    root = Path(cfg.records_dir)
    if not root.exists():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir())


def latest_record_dir(cfg):
    dirs = record_dirs(cfg)
    assert dirs, "expected a records directory"
    return dirs[-1]


def log_files(cfg):
    root = Path(cfg.nightly_log_dir)
    if not root.exists():
        return []
    return sorted(p for p in root.iterdir() if p.is_file())


def write_cc_source(folder: Path, name: str, session_id: str, ts: str, text: str, *, mtime: datetime | None = None):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    entries = [
        {
            "type": "user",
            "isSidechain": False,
            "sessionId": session_id,
            "timestamp": ts,
            "uuid": "u1",
            "message": {"role": "user", "content": text},
        },
        {
            "type": "assistant",
            "isSidechain": False,
            "sessionId": session_id,
            "timestamp": ts,
            "uuid": "u2",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "noted"}]},
        },
    ]
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    if mtime is not None:
        set_mtime(path, mtime)
    return path


# ---------------------------------------------------------------------------
# Window, incremental, nothing, state/log/nightly.json
# ---------------------------------------------------------------------------


def test_first_night_window_second_night_incremental_and_nothing(tmp_path):
    transcripts = tmp_path / "transcripts"
    since1 = T1 - timedelta(hours=24)
    old = make_transcript(transcripts, "00-old.txt", T1 - timedelta(hours=48))
    boundary = make_transcript(transcripts, "01-boundary.txt", since1)
    fresh = make_transcript(transcripts, "02-fresh.txt", T1 - timedelta(hours=1))

    cfg1 = nightly_cfg(tmp_path, transcripts, "1")
    clock = Clock(T1)
    code, out, err, llm, runner = success_run(
        cfg1, clock, [boundary.resolve(), fresh.resolve()], runner_names=["01-boundary.txt", "02-fresh.txt"]
    )
    assert code == 0, err + out
    assert "Nightly window since: 2026-12-18T12:00:00Z (source: default_24h)" in out
    assert "00-old.txt" not in "".join(llm.calls[0]["messages"][1]["content"])
    work_request = (latest_record_dir(cfg1) / "work_request.txt").read_text()
    assert str(boundary.resolve()) in work_request and str(fresh.resolve()) in work_request
    assert str(old.resolve()) not in work_request

    # state file: schema, 0600, advanced last_run
    state_path = tmp_path / "cache" / "nightly.json"
    assert state_path.exists()
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    state = json.loads(state_path.read_text())
    assert state["schema"] == STATE_SCHEMA == "dreaming.nightly_state/v1"
    assert state["last_run"] == "2026-12-19T12:00:00Z"
    assert state["last_status"] == "ok"
    assert state["last_exit_code"] == 0
    assert state["last_finished_at"] == "2026-12-19T12:00:00Z"
    assert state["last_attempt_at"] == "2026-12-19T12:00:00Z"
    assert state["last_records_dir"] == str(latest_record_dir(cfg1))

    # log dir 0700, log file 0600, contains window/config/out/err/exit/records
    log_dir = tmp_path / "cache" / "nightly"
    assert stat.S_IMODE(log_dir.stat().st_mode) == 0o700
    logs = log_files(cfg1)
    assert len(logs) == 1
    assert stat.S_IMODE(logs[0].stat().st_mode) == 0o600
    log_text = logs[0].read_text()
    assert "2026-12-18T12:00:00Z (default_24h)" in log_text
    assert "exit code: 0" in log_text
    assert str(latest_record_dir(cfg1)) in log_text
    assert TEST_API_KEY not in log_text
    assert "<redacted>" in log_text
    assert "Nightly window since:" in log_text  # captured stdout

    # nightly.json in the same records directory
    rec_dir = latest_record_dir(cfg1)
    nightly = json.loads((rec_dir / "nightly.json").read_text())
    assert nightly["schema"] == NIGHTLY_SCHEMA == "dreaming.nightly/v1"
    assert nightly["started_at"] == "2026-12-19T12:00:00Z"
    assert nightly["since"] == "2026-12-18T12:00:00Z"
    assert nightly["since_source"] == "default_24h"
    assert nightly["window_end"] == "2026-12-19T12:00:00Z"
    assert nightly["state_file"] == str(state_path)
    cand_paths = {c["path"] for c in nightly["candidates"]}
    assert cand_paths == {str(boundary.resolve()), str(fresh.resolve())}
    skipped = {s["path"]: s["reason"] for s in nightly["skipped"]}
    assert skipped[str(old.resolve())] == "older-than-window"
    assert nightly["export"] is None
    assert nightly["result"] == "run_ok" and nightly["run_exit_code"] == 0
    assert "Estimated cost" in out
    assert "Memory versions: captured=0" in out  # fake runner bypasses ToolBox

    # second night: last_run is the window start, nothing was modified -> nothing to distill
    cfg2 = nightly_cfg(tmp_path, transcripts, "2")
    clock2 = Clock(T1 + timedelta(days=1))
    llm2 = ScriptedLLM([])
    out2, err2 = io.StringIO(), io.StringIO()
    code2 = run_nightly(cfg2, now_fn=clock2, llm=llm2, out=out2, err=err2)
    assert code2 == 0, err2.getvalue()
    assert llm2.calls == []
    assert "Nothing to distill: no transcript modified since 2026-12-19T12:00:00Z" in out2.getvalue()
    state2 = json.loads(state_path.read_text())
    assert state2["last_run"] == "2026-12-20T12:00:00Z"
    assert state2["last_status"] == "nothing"
    assert state2["last_exit_code"] == 0
    assert state2["last_records_dir"] is None
    assert len(record_dirs(cfg2)) == 1  # no new records directory for nothing
    logs2 = log_files(cfg2)
    assert len(logs2) == 2
    newest_log = logs2[-1].read_text()
    assert "2026-12-19T12:00:00Z (state)" in newest_log
    assert "Nothing to distill" in newest_log
    assert "exit code: 0" in newest_log

    # third night: modified + new files since last_run are processed; old ones are not
    set_mtime(fresh, T1 + timedelta(days=1, hours=1))
    new_file = make_transcript(transcripts, "03-new.txt", T1 + timedelta(days=1, hours=2))
    cfg3 = nightly_cfg(tmp_path, transcripts, "3")
    clock3 = Clock(T1 + timedelta(days=2))
    code3, out3, err3, llm3, _ = success_run(
        cfg3, clock3, [fresh.resolve(), new_file.resolve()], runner_names=["02-fresh.txt", "03-new.txt"]
    )
    assert code3 == 0, err3 + out3
    assert "2026-12-20T12:00:00Z (source: state)" in out3
    nightly3 = json.loads((latest_record_dir(cfg3) / "nightly.json").read_text())
    assert nightly3["since_source"] == "state"
    assert {c["path"] for c in nightly3["candidates"]} == {str(fresh.resolve()), str(new_file.resolve())}
    skipped3 = {s["path"]: s["reason"] for s in nightly3["skipped"]}
    assert skipped3[str(boundary.resolve())] == "older-than-window"
    assert json.loads(state_path.read_text())["last_run"] == "2026-12-21T12:00:00Z"


def test_failure_does_not_advance_last_run_and_next_night_retries_same_window(tmp_path):
    transcripts = tmp_path / "transcripts"
    first = make_transcript(transcripts, "01-first.txt", T1 - timedelta(hours=1))
    cfg1 = nightly_cfg(tmp_path, transcripts, "1")
    code, out, err, _, _ = success_run(cfg1, Clock(T1), [first.resolve()])
    assert code == 0, err
    state_path = tmp_path / "cache" / "nightly.json"
    state1 = json.loads(state_path.read_text())
    assert state1["last_run"] == "2026-12-19T12:00:00Z"

    # night 2: a file modified after T1; the LLM fails -> exit 1, last_run stays T1
    t2 = T1 + timedelta(days=1)
    mod = make_transcript(transcripts, "02-mod.txt", t2 - timedelta(hours=1))
    cfg2 = nightly_cfg(tmp_path, transcripts, "2")
    llm_fail = ScriptedLLM([LLMError("upstream failure")], ledger=UsageLedger(5))
    runner = MemoryRunner(cfg2.memory_dir, ["02-mod.txt"])
    out2, err2 = io.StringIO(), io.StringIO()
    code2 = run_nightly(
        cfg2, now_fn=Clock(t2), llm=llm_fail, ledger=llm_fail.ledger, thread_runner=runner, out=out2, err=err2
    )
    assert code2 == 1
    state2 = json.loads(state_path.read_text())
    assert state2["last_run"] == "2026-12-19T12:00:00Z"  # not advanced
    assert state2["last_status"] == "failed"
    assert state2["last_exit_code"] == 1
    assert state2["last_attempt_at"] == "2026-12-20T12:00:00Z"
    assert state2["last_finished_at"] == state1["last_finished_at"]
    rec2 = latest_record_dir(cfg2)
    nightly2 = json.loads((rec2 / "nightly.json").read_text())
    assert nightly2["since"] == "2026-12-19T12:00:00Z"
    assert nightly2["result"] == "run_failed" and nightly2["run_exit_code"] == 1
    report2 = json.loads((rec2 / "report.json").read_text())
    assert report2["status"] == "failed" and report2["exit_code"] == 1
    newest_log = log_files(cfg2)[-1].read_text()
    assert "exit code: 1" in newest_log and "2026-12-19T12:00:00Z (state)" in newest_log

    # night 3 (a day later): the same file (now >24h old relative to t3) is still picked
    # up because the window start stayed T1; the run succeeds and advances last_run.
    t3 = t2 + timedelta(days=1)
    cfg3 = nightly_cfg(tmp_path, transcripts, "3")
    code3, out3, err3, _, _ = success_run(cfg3, Clock(t3), [mod.resolve()], runner_names=["02-mod.txt"])
    assert code3 == 0, err3 + out3
    assert "2026-12-19T12:00:00Z (source: state)" in out3
    nightly3 = json.loads((latest_record_dir(cfg3) / "nightly.json").read_text())
    assert {c["path"] for c in nightly3["candidates"]} == {str(mod.resolve())}
    state3 = json.loads(state_path.read_text())
    assert state3["last_run"] == "2026-12-21T12:00:00Z"
    assert state3["last_status"] == "ok"


def test_budget_gate_failure_does_not_advance_last_run(tmp_path):
    transcripts = tmp_path / "transcripts"
    first = make_transcript(transcripts, "01-first.txt", T1 - timedelta(hours=1))
    cfg1 = nightly_cfg(tmp_path, transcripts, "1")
    code, out, err, _, _ = success_run(cfg1, Clock(T1), [first.resolve()])
    assert code == 0, err
    state_path = tmp_path / "cache" / "nightly.json"
    assert json.loads(state_path.read_text())["last_run"] == "2026-12-19T12:00:00Z"

    t2 = T1 + timedelta(days=1)
    mod = make_transcript(transcripts, "02-mod.txt", t2 - timedelta(hours=1))
    cfg2 = nightly_cfg(tmp_path, transcripts, "2", budget_usd=0.001)
    llm = ScriptedLLM([])
    runner = MemoryRunner(cfg2.memory_dir, ["02-mod.txt"])
    out2, err2 = io.StringIO(), io.StringIO()
    code2 = run_nightly(cfg2, now_fn=Clock(t2), llm=llm, ledger=UsageLedger(5), thread_runner=runner, out=out2, err=err2)
    assert code2 == 4
    assert "EXCEEDS budget by" in out2.getvalue()
    assert "exceeds budget" in err2.getvalue()
    assert not cfg2.memory_dir.exists()
    assert len(record_dirs(cfg2)) == 1  # no records directory for the blocked night
    state2 = json.loads(state_path.read_text())
    assert state2["last_run"] == "2026-12-19T12:00:00Z"
    assert state2["last_status"] == "failed" and state2["last_exit_code"] == 4
    assert log_files(cfg2)[-1].read_text().count("exit code: 4") == 1

    # retry with normal budget succeeds over the same window
    cfg3 = nightly_cfg(tmp_path, transcripts, "3")
    code3, out3, err3, _, _ = success_run(cfg3, Clock(t2 + timedelta(days=1)), [mod.resolve()], runner_names=["02-mod.txt"])
    assert code3 == 0, err3 + out3
    assert json.loads(state_path.read_text())["last_run"] == "2026-12-21T12:00:00Z"


def test_since_only_applies_to_one_run_and_success_still_advances_last_run(tmp_path):
    transcripts = tmp_path / "transcripts"
    a = make_transcript(transcripts, "01-a.txt", T1 - timedelta(hours=1))
    cfg1 = nightly_cfg(tmp_path, transcripts, "1")
    code, out, err, _, _ = success_run(cfg1, Clock(T1), [a.resolve()])
    assert code == 0, err
    state_path = tmp_path / "cache" / "nightly.json"
    assert json.loads(state_path.read_text())["last_run"] == "2026-12-19T12:00:00Z"

    t0 = T1 - timedelta(days=3)
    old_backfill = make_transcript(transcripts, "00-backfill.txt", t0 + timedelta(hours=2))
    t2 = T1 + timedelta(days=2)
    cfg2 = nightly_cfg(tmp_path, transcripts, "2")
    code2, out2, err2, _, _ = success_run(
        cfg2,
        Clock(t2),
        [old_backfill.resolve(), a.resolve()],
        runner_names=["00-backfill.txt", "01-a.txt"],
        since_text=t0.isoformat().replace("+00:00", "Z"),
    )
    assert code2 == 0, err2 + out2
    nightly2 = json.loads((latest_record_dir(cfg2) / "nightly.json").read_text())
    assert nightly2["since"] == "2026-12-16T12:00:00Z"
    assert nightly2["since_source"] == "cli"
    # --since is not persisted: last_run advances to this run's start
    state2 = json.loads(state_path.read_text())
    assert state2["last_run"] == "2026-12-21T12:00:00Z"

    # next dry-run uses state.last_run, not the --since value
    cfg3 = nightly_cfg(tmp_path, transcripts, "3")
    out3, err3 = io.StringIO(), io.StringIO()
    code3 = run_nightly(cfg3, now_fn=Clock(t2 + timedelta(days=1)), dry_run=True, out=out3, err=err3)
    assert code3 == 0, err3.getvalue()
    assert "2026-12-21T12:00:00Z (source: state)" in out3.getvalue()


def test_dry_run_reads_only_and_corrupt_state_exits_2(tmp_path, monkeypatch, capsys):
    transcripts = tmp_path / "transcripts"
    old = make_transcript(transcripts, "00-old.txt", T1 - timedelta(hours=48))
    fresh = make_transcript(transcripts, "01-fresh.txt", T1 - timedelta(hours=1))
    cfg = nightly_cfg(tmp_path, transcripts)
    state_path = Path(cfg.nightly_state_file)
    out, err = io.StringIO(), io.StringIO()
    code = run_nightly(cfg, now_fn=Clock(T1), dry_run=True, out=out, err=err)
    assert code == 0, err.getvalue()
    text = out.getvalue()
    assert "Nightly window since: 2026-12-18T12:00:00Z (source: default_24h)" in text
    assert "01-fresh.txt" in text and "00-old.txt" in text
    assert "older-than-window" in text
    assert not state_path.exists()
    assert not Path(cfg.nightly_log_dir).exists()
    assert not Path(cfg.records_dir).exists()
    assert not cfg.memory_dir.exists()
    assert err.getvalue() == ""

    # dry-run over the CLI needs no key and writes nothing
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    code = cli.main(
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
    assert code == 0
    cap = capsys.readouterr()
    assert "Nightly window since:" in cap.out
    assert "01-fresh.txt" in cap.out
    assert not (tmp_path / "cli-memory").exists()
    assert not (tmp_path / "cli-records").exists()
    assert not (tmp_path / "cli-state.json").exists()
    assert not (tmp_path / "cli-logs").exists()
    assert not (tmp_path / "cli-history.jsonl").exists()
    assert not (tmp_path / "cli-dashboard.html").exists()

    # corrupt state file -> exit 2 with clear error, never silently reset
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{ this is not valid json", encoding="utf-8")
    raw_before = state_path.read_text()
    out2, err2 = io.StringIO(), io.StringIO()
    code2 = run_nightly(cfg, now_fn=Clock(T1), dry_run=True, out=out2, err=err2)
    assert code2 == 2
    assert "corrupt" in err2.getvalue().lower()
    assert "Delete" in err2.getvalue() or "repair" in err2.getvalue()
    assert state_path.read_text() == raw_before
    out3, err3 = io.StringIO(), io.StringIO()
    code3 = run_nightly(cfg, now_fn=Clock(T1), out=out3, err=err3)
    assert code3 == 2
    assert "corrupt" in err3.getvalue().lower()
    assert state_path.read_text() == raw_before
    assert not Path(cfg.nightly_log_dir).exists() or len(log_files(cfg)) <= 1

    # wrong schema also exit 2
    state_path.write_text(json.dumps({"schema": "other/v9", "last_run": None}), encoding="utf-8")
    with pytest.raises(NightlyStateError):
        load_state(state_path)
    code4 = run_nightly(cfg, now_fn=Clock(T1), dry_run=True, out=io.StringIO(), err=io.StringIO())
    assert code4 == 2

    # corrupt state via CLI exits 2 and writes no records/memory
    monkeypatch.setenv("DREAMING_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("DREAMING_BASE_URL", "https://api.deepseek.com")
    for env_name, model_name in {
        "DREAMING_LEAD_MODEL": "deepseek-v4-pro",
        "DREAMING_ANALYZER_MODEL": "deepseek-flash",
        "DREAMING_ORGANIZER_MODEL": "deepseek-flash",
        "DREAMING_READER_MODEL": "deepseek-flash",
    }.items():
        monkeypatch.setenv(env_name, model_name)
    code5 = cli.main(
        [
            "nightly",
            "--transcripts",
            str(transcripts),
            "--memory-dir",
            str(tmp_path / "cli2-memory"),
            "--records-dir",
            str(tmp_path / "cli2-records"),
            "--versions-dir",
            str(tmp_path / "cli2-versions"),
            "--nightly-state-file",
            str(state_path),
            "--nightly-log-dir",
            str(tmp_path / "cli2-logs"),
            "--nightly-history-file",
            str(tmp_path / "cli2-history.jsonl"),
            "--dashboard-html",
            str(tmp_path / "cli2-dashboard.html"),
        ]
    )
    assert code5 == 2
    assert "corrupt" in capsys.readouterr().err.lower()
    assert not (tmp_path / "cli2-memory").exists()
    assert not (tmp_path / "cli2-records").exists()


def test_missing_key_exits_2_for_non_dry_nightly(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    # Ignore any real project .env so the test never loads a live key.
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})
    transcripts = tmp_path / "transcripts"
    make_transcript(transcripts, "01-a.txt", T1 - timedelta(hours=1))
    code = cli.main(
        [
            "nightly",
            "--transcripts",
            str(transcripts),
            "--memory-dir",
            str(tmp_path / "m"),
            "--records-dir",
            str(tmp_path / "r"),
            "--versions-dir",
            str(tmp_path / "v"),
            "--nightly-state-file",
            str(tmp_path / "s.json"),
            "--nightly-log-dir",
            str(tmp_path / "logs"),
        ]
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "DREAMING_API_KEY" in err
    assert not (tmp_path / "s.json").exists()
    assert not (tmp_path / "logs").exists()
    assert not (tmp_path / "r").exists()
    assert not (tmp_path / "m").exists()


# ---------------------------------------------------------------------------
# Built-in export (--from claude-code --source ...)
# ---------------------------------------------------------------------------


def test_nightly_builtin_export_end_to_end(tmp_path):
    src = tmp_path / "cc-source"
    in_file = write_cc_source(src, "in.jsonl", "s1", "2026-12-19T10:00:00Z", "in-window session", mtime=T1 - timedelta(days=3))
    old_file = write_cc_source(src, "old.jsonl", "old", "2026-11-01T00:00:00Z", "old session", mtime=T1 - timedelta(days=3))
    transcripts_dir = tmp_path / "example_transcripts"  # should not be read in export mode
    transcripts_dir.mkdir()

    # dry-run first: prints sessions to export and skipped, writes nothing
    cfg_dry = nightly_cfg(tmp_path, transcripts_dir, "dry")
    out_d, err_d = io.StringIO(), io.StringIO()
    code_d = run_nightly(
        cfg_dry,
        now_fn=Clock(T1),
        from_source="claude-code",
        source_path=str(src),
        dry_run=True,
        out=out_d,
        err=err_d,
    )
    assert code_d == 0, err_d.getvalue()
    dry_text = out_d.getvalue()
    assert "Nightly window since: 2026-12-18T12:00:00Z" in dry_text
    assert "in.jsonl -> s1.txt" in dry_text
    assert "old.jsonl: before-since" in dry_text
    assert not Path(cfg_dry.records_dir).exists()
    assert not cfg_dry.memory_dir.exists()
    assert not Path(cfg_dry.nightly_state_file).exists()
    assert not Path(cfg_dry.nightly_log_dir).exists()

    # real run exports to records/<ts>/transcripts_exported/ and dreams over it
    cfg = nightly_cfg(tmp_path, transcripts_dir, "1")
    clock = Clock(T1)
    exported_path = tmp_path / "records" / "20261219T120000Z" / "transcripts_exported" / "s1.txt"
    script = build_script([str(exported_path.resolve())], cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["s1.txt"])
    responses = happy_lead_responses(script, expected=1, processed=1, index_entries=1)
    llm = ScriptedLLM(responses, ledger=UsageLedger(cfg.budget_usd))
    out, err = io.StringIO(), io.StringIO()
    code = run_nightly(
        cfg,
        now_fn=clock,
        llm=llm,
        ledger=llm.ledger,
        thread_runner=runner,
        from_source="claude-code",
        source_path=str(src),
        out=out,
        err=err,
    )
    assert code == 0, err.getvalue() + out.getvalue()
    rec_dir = latest_record_dir(cfg)
    exported_dir = rec_dir / "transcripts_exported"
    assert exported_dir.is_dir()
    assert stat.S_IMODE(exported_dir.stat().st_mode) == 0o700
    exported_file = exported_dir / "s1.txt"
    assert exported_file.exists()
    assert stat.S_IMODE(exported_file.stat().st_mode) == 0o600
    assert exported_file.read_text().startswith("SESSION s1 |")
    assert not (exported_dir / "old.txt").exists()
    assert (exported_dir / "export_manifest.json").exists()
    # the dream workflow consumed the exported file, not the transcripts dir
    work_request = (rec_dir / "work_request.txt").read_text()
    assert str(exported_file.resolve()) in work_request
    assert str(transcripts_dir.resolve()) not in work_request
    assert (cfg.memory_dir / "s1.txt".replace(".txt", ".md")).exists() or any(cfg.memory_dir.glob("*.md"))
    # nightly.json records export stage + window
    nightly = json.loads((rec_dir / "nightly.json").read_text())
    assert nightly["schema"] == "dreaming.nightly/v1"
    assert nightly["since"] == "2026-12-18T12:00:00Z" and nightly["since_source"] == "default_24h"
    export = nightly["export"]
    assert export["source"] == "claude-code"
    assert export["source_path"] == str(src.resolve())
    assert export["exported_dir"] == str(exported_dir.resolve())
    assert export["sessions"] == [str(exported_file.resolve())]
    assert export["skipped"] == [{"path": str(old_file.resolve()), "reason": "before-since"}]
    assert {c["path"] for c in nightly["candidates"]} == {str(exported_file.resolve())}
    assert nightly["result"] == "run_ok" and nightly["run_exit_code"] == 0
    state = json.loads(Path(cfg.nightly_state_file).read_text())
    assert state["last_run"] == "2026-12-19T12:00:00Z" and state["last_status"] == "ok"
    assert "in-window session" in exported_file.read_text()
    # log exists
    assert len(log_files(cfg)) == 1


def test_nightly_builtin_export_zero_sessions_is_nothing(tmp_path):
    src = tmp_path / "cc-source"
    write_cc_source(src, "old.jsonl", "old", "2026-11-01T00:00:00Z", "old", mtime=T1 - timedelta(days=3))
    transcripts = tmp_path / "t"
    transcripts.mkdir()
    cfg = nightly_cfg(tmp_path, transcripts)
    llm = ScriptedLLM([])
    out, err = io.StringIO(), io.StringIO()
    code = run_nightly(
        cfg,
        now_fn=Clock(T1),
        llm=llm,
        ledger=llm.ledger,
        from_source="claude-code",
        source_path=str(src),
        out=out,
        err=err,
    )
    assert code == 0, err.getvalue()
    assert llm.calls == []
    assert "Nothing to distill: no transcript modified since 2026-12-18T12:00:00Z" in out.getvalue()
    assert not Path(cfg.records_dir).exists()
    assert not cfg.memory_dir.exists()
    state = json.loads(Path(cfg.nightly_state_file).read_text())
    assert state["last_run"] == "2026-12-19T12:00:00Z"
    assert state["last_status"] == "nothing" and state["last_exit_code"] == 0
    assert len(log_files(cfg)) == 1


def test_nightly_builtin_export_failure_does_not_advance_and_retries_export(tmp_path):
    src = tmp_path / "cc-source"
    transcripts = tmp_path / "t"
    transcripts.mkdir()
    write_cc_source(src, "s1.jsonl", "s1", "2026-12-19T10:00:00Z", "first", mtime=T1 - timedelta(days=3))
    cfg1 = nightly_cfg(tmp_path, transcripts, "1")
    exported1 = tmp_path / "records" / "20261219T120000Z" / "transcripts_exported" / "s1.txt"
    script1 = build_script([str(exported1.resolve())], cfg1.memory_dir)
    runner1 = MemoryRunner(cfg1.memory_dir, ["s1.txt"])
    responses1 = happy_lead_responses(script1, expected=1, processed=1, index_entries=1)
    llm1 = ScriptedLLM(responses1, ledger=UsageLedger(cfg1.budget_usd))
    out1, err1 = io.StringIO(), io.StringIO()
    code1 = run_nightly(
        cfg1,
        now_fn=Clock(T1),
        llm=llm1,
        ledger=llm1.ledger,
        thread_runner=runner1,
        from_source="claude-code",
        source_path=str(src),
        out=out1,
        err=err1,
    )
    assert code1 == 0, err1.getvalue() + out1.getvalue()
    state_path = Path(cfg1.nightly_state_file)
    assert json.loads(state_path.read_text())["last_run"] == "2026-12-19T12:00:00Z"

    # night 2: a new session appears; export succeeds but the dream fails
    t2 = T1 + timedelta(days=1)
    write_cc_source(src, "s2.jsonl", "s2", "2026-12-20T10:00:00Z", "second", mtime=t2 - timedelta(days=2))
    cfg2 = nightly_cfg(tmp_path, transcripts, "2")
    llm2 = ScriptedLLM([LLMError("boom")], ledger=UsageLedger(cfg2.budget_usd))
    runner2 = MemoryRunner(cfg2.memory_dir, ["s2.txt"])
    out2, err2 = io.StringIO(), io.StringIO()
    code2 = run_nightly(
        cfg2,
        now_fn=Clock(t2),
        llm=llm2,
        ledger=llm2.ledger,
        thread_runner=runner2,
        from_source="claude-code",
        source_path=str(src),
        out=out2,
        err=err2,
    )
    assert code2 == 1
    state2 = json.loads(state_path.read_text())
    assert state2["last_run"] == "2026-12-19T12:00:00Z"
    assert state2["last_status"] == "failed" and state2["last_exit_code"] == 1
    rec2 = latest_record_dir(cfg2)
    nightly2 = json.loads((rec2 / "nightly.json").read_text())
    assert nightly2["result"] == "run_failed" and nightly2["run_exit_code"] == 1
    exported2 = rec2 / "transcripts_exported" / "s2.txt"
    assert exported2.exists()
    assert nightly2["export"]["sessions"] == [str(exported2.resolve())]

    # night 3: retries from the same since; s2 is exported again and the run succeeds
    t3 = t2 + timedelta(days=1)
    cfg3 = nightly_cfg(tmp_path, transcripts, "3")
    exported3 = tmp_path / "records" / "20261221T120000Z" / "transcripts_exported" / "s2.txt"
    script3 = build_script([str(exported3.resolve())], cfg3.memory_dir)
    runner3 = MemoryRunner(cfg3.memory_dir, ["s2.txt"])
    responses3 = happy_lead_responses(script3, expected=1, processed=1, index_entries=1)
    llm3 = ScriptedLLM(responses3, ledger=UsageLedger(cfg3.budget_usd))
    out3, err3 = io.StringIO(), io.StringIO()
    code3 = run_nightly(
        cfg3,
        now_fn=Clock(t3),
        llm=llm3,
        ledger=llm3.ledger,
        thread_runner=runner3,
        from_source="claude-code",
        source_path=str(src),
        out=out3,
        err=err3,
    )
    assert code3 == 0, err3.getvalue() + out3.getvalue()
    rec3 = latest_record_dir(cfg3)
    nightly3 = json.loads((rec3 / "nightly.json").read_text())
    assert exported3.exists()
    assert nightly3["since"] == "2026-12-19T12:00:00Z"
    assert nightly3["export"]["sessions"] == [str(exported3.resolve())]
    # s1 was already exported on night 1 (last activity 10:00 before last_run 12:00)
    assert not (rec3 / "transcripts_exported" / "s1.txt").exists()
    assert json.loads(state_path.read_text())["last_run"] == "2026-12-21T12:00:00Z"


def test_nightly_builtin_export_budget_precheck_and_config_errors(tmp_path, monkeypatch, capsys):
    src = tmp_path / "cc-source"
    transcripts = tmp_path / "t"
    transcripts.mkdir()
    write_cc_source(src, "s1.jsonl", "s1", "2026-12-19T10:00:00Z", "first", mtime=T1 - timedelta(days=3))

    # conservative pre-export estimate over budget -> exit 4, no records/memory/export
    cfg = nightly_cfg(tmp_path, transcripts, "budget", budget_usd=0.001)
    llm = ScriptedLLM([])
    out, err = io.StringIO(), io.StringIO()
    code = run_nightly(
        cfg,
        now_fn=Clock(T1),
        llm=llm,
        ledger=UsageLedger(5),
        from_source="claude-code",
        source_path=str(src),
        out=out,
        err=err,
    )
    assert code == 4
    assert "EXCEEDS budget by" in out.getvalue()
    assert not Path(cfg.records_dir).exists()
    assert not cfg.memory_dir.exists()
    state = json.loads(Path(cfg.nightly_state_file).read_text())
    assert state["last_run"] is None and state["last_status"] == "failed" and state["last_exit_code"] == 4
    assert len(log_files(cfg)) == 1
    assert "exit code: 4" in log_files(cfg)[0].read_text()

    # config errors: both modes, partial flags, unknown source -> exit 2 and state not advanced
    monkeypatch.setenv("DREAMING_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("DREAMING_BASE_URL", "https://api.deepseek.com")
    for env_name, model_name in {
        "DREAMING_LEAD_MODEL": "deepseek-v4-pro",
        "DREAMING_ANALYZER_MODEL": "deepseek-flash",
        "DREAMING_ORGANIZER_MODEL": "deepseek-flash",
        "DREAMING_READER_MODEL": "deepseek-flash",
    }.items():
        monkeypatch.setenv(env_name, model_name)
    base_flags = [
        "--memory-dir", str(tmp_path / "m2"),
        "--records-dir", str(tmp_path / "r2"),
        "--versions-dir", str(tmp_path / "v2"),
        "--nightly-state-file", str(tmp_path / "state2.json"),
        "--nightly-log-dir", str(tmp_path / "logs2"),
        "--nightly-history-file", str(tmp_path / "history2.jsonl"),
        "--dashboard-html", str(tmp_path / "dashboard2.html"),
    ]
    state2 = tmp_path / "state2.json"
    state2.write_text(json.dumps({
        "schema": "dreaming.nightly_state/v1",
        "last_run": "2026-12-01T00:00:00Z",
        "last_status": "ok",
        "last_finished_at": "2026-12-01T00:00:00Z",
        "last_attempt_at": "2026-12-01T00:00:00Z",
        "last_exit_code": 0,
        "last_records_dir": None,
    }))
    code = cli.main(["nightly", "--from", "claude-code", "--source", str(src), "--transcripts", str(transcripts)] + base_flags)
    assert code == 2
    assert "either --from/--source or --transcripts" in capsys.readouterr().err
    state = json.loads(state2.read_text())
    assert state["last_run"] == "2026-12-01T00:00:00Z" and state["last_status"] == "failed" and state["last_exit_code"] == 2

    for partial in (["--from", "claude-code"], ["--source", str(src)]):
        code = cli.main(["nightly"] + partial + base_flags)
        assert code == 2
        assert "together" in capsys.readouterr().err
    code = cli.main(["nightly", "--from", "nope", "--source", str(src)] + base_flags)
    assert code == 2
    assert "Unknown export source" in capsys.readouterr().err
    assert json.loads(state2.read_text())["last_run"] == "2026-12-01T00:00:00Z"
    assert not (tmp_path / "m2").exists()
    assert not (tmp_path / "r2").exists()

    # unknown source with dry-run also exits 2 without creating state/log
    dry_state = tmp_path / "dry-state.json"
    code = cli.main([
        "nightly", "--dry-run", "--from", "nope", "--source", str(src),
        "--nightly-state-file", str(dry_state), "--nightly-log-dir", str(tmp_path / "dry-logs"),
        "--nightly-history-file", str(tmp_path / "dry-history.jsonl"),
        "--dashboard-html", str(tmp_path / "dry-dashboard.html"),
    ])
    assert code == 2
    capsys.readouterr()
    assert not dry_state.exists() and not (tmp_path / "dry-logs").exists()
    assert not (tmp_path / "dry-history.jsonl").exists()
    assert not (tmp_path / "dry-dashboard.html").exists()


def test_nightly_export_dry_run_cli_without_key_and_missing_source(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    src = tmp_path / "cc-source"
    write_cc_source(src, "in.jsonl", "s1", "2026-12-19T10:00:00Z", "hello", mtime=T1 - timedelta(days=3))
    write_cc_source(src, "old.jsonl", "old", "2026-11-01T00:00:00Z", "old", mtime=T1 - timedelta(days=3))
    state = tmp_path / "state.json"
    code = cli.main([
        "nightly", "--dry-run", "--from", "claude-code", "--source", str(src),
        "--since", "2026-12-18T12:00:00Z",
        "--nightly-state-file", str(state), "--nightly-log-dir", str(tmp_path / "logs"),
        "--memory-dir", str(tmp_path / "m"), "--records-dir", str(tmp_path / "r"),
        "--versions-dir", str(tmp_path / "v"),
        "--nightly-history-file", str(tmp_path / "history.jsonl"),
        "--dashboard-html", str(tmp_path / "dashboard.html"),
    ])
    assert code == 0
    out = capsys.readouterr().out
    assert "in.jsonl -> s1.txt" in out
    assert "old.jsonl: before-since" in out
    assert not state.exists() and not (tmp_path / "logs").exists()
    assert not (tmp_path / "r").exists() and not (tmp_path / "m").exists()
    assert not (tmp_path / "history.jsonl").exists()
    assert not (tmp_path / "dashboard.html").exists()

    # missing source -> input error (exit 3), still no files written for dry-run
    code = cli.main([
        "nightly", "--dry-run", "--from", "claude-code", "--source", str(tmp_path / "missing"),
        "--nightly-state-file", str(state), "--nightly-log-dir", str(tmp_path / "logs"),
        "--nightly-history-file", str(tmp_path / "history.jsonl"),
        "--dashboard-html", str(tmp_path / "dashboard.html"),
    ])
    assert code == 3
    assert "does not exist" in capsys.readouterr().err
    assert not state.exists() and not (tmp_path / "logs").exists()
    assert not (tmp_path / "history.jsonl").exists()
    assert not (tmp_path / "dashboard.html").exists()


def test_nightly_input_errors_exit_3_and_do_not_advance(tmp_path):
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    (transcripts / "empty.txt").write_text("", encoding="utf-8")
    cfg = nightly_cfg(tmp_path, transcripts)
    llm = ScriptedLLM([])
    out, err = io.StringIO(), io.StringIO()
    code = run_nightly(cfg, now_fn=Clock(T1), llm=llm, ledger=UsageLedger(5), out=out, err=err)
    assert code == 3
    assert "No transcript files found" in err.getvalue()
    state = json.loads(Path(cfg.nightly_state_file).read_text())
    assert state["last_run"] is None and state["last_status"] == "failed" and state["last_exit_code"] == 3
    assert not Path(cfg.records_dir).exists() and not cfg.memory_dir.exists()
    assert len(log_files(cfg)) == 1


def test_nightly_export_precheck_uses_projected_sizes_not_raw_jsonl(tmp_path):
    """F1: raw JSONL size would exceed the budget, but the projected export text does not."""
    from dreaming.estimate import estimate_files
    from dreaming.exporters.command import project_export_sessions

    src = tmp_path / "cc-source"
    transcripts = tmp_path / "t"
    transcripts.mkdir()
    path = write_cc_source(src, "s1.jsonl", "s1", "2026-12-19T10:00:00Z", "visible text", mtime=T1 - timedelta(days=3))
    # Append a huge skipped internal row + thinking block so raw JSONL dwarfs the export.
    entries = json.loads("[" + ",".join(path.read_text().splitlines()) + "]")
    entries.append({
        "type": "internal-request-dump",
        "isSidechain": False,
        "sessionId": "s1",
        "timestamp": "2026-12-19T10:00:00Z",
        "uuid": "u9",
        "payload": {"thinking": "z" * 400_000},
    })
    entries[1]["message"]["content"] = [{"type": "thinking", "thinking": "y" * 200_000}, {"type": "text", "text": "noted"}]
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    raw_size = path.stat().st_size

    projected = project_export_sessions(
        source_name="claude-code",
        source_path=src,
        since=datetime(2026, 12, 18, 12, 0, tzinfo=UTC),
        now=T1,
    )
    assert len(projected) == 1
    projected_size = projected[0]["size"]
    assert projected_size < raw_size / 100

    probe_cfg = nightly_cfg(tmp_path, transcripts, "probe", budget_usd=0.10)
    raw_est = estimate_files([("s1.jsonl", raw_size)], probe_cfg, T1)
    proj_est = estimate_files([("s1.txt", projected_size)], probe_cfg, T1, basis="projected_export")
    assert raw_est["within_budget"] is False  # the old raw-JSONL pre-check would have blocked
    assert proj_est["within_budget"] is True

    cfg = nightly_cfg(tmp_path, transcripts, "1", budget_usd=0.10)
    exported_path = tmp_path / "records" / "20261219T120000Z" / "transcripts_exported" / "s1.txt"
    code, out, err, llm, runner = success_run(
        cfg,
        Clock(T1),
        [exported_path.resolve()],
        runner_names=["s1.txt"],
        from_source="claude-code",
        source_path=str(src),
    )
    assert code == 0, err + out
    assert "Pre-export budget check (projected exported transcript sizes" in out
    assert "Estimate basis: projected exported transcripts" in out
    rec = latest_record_dir(cfg)
    report = json.loads((rec / "report.json").read_text())
    # Post-export re-estimate (actual exported file size) matches the projection exactly.
    assert report["estimate"]["total_bytes"] == projected_size
    assert report["estimate"]["cost_usd"]["total"] == pytest.approx(proj_est["cost_usd"]["total"])
    exported_file = rec / "transcripts_exported" / "s1.txt"
    assert exported_file.stat().st_size == projected_size
    kb = int(round(projected_size / 1000.0))
    assert out.count(f"1 transcript, {kb:,} KB in all") == 2


def test_nightly_failure_rolls_back_memory_keeps_last_run_and_retry_starts_clean(tmp_path):
    transcripts = tmp_path / "transcripts"
    first = make_transcript(transcripts, "01-first.txt", T1 - timedelta(hours=1))
    def shared_cfg():
        return make_config(
            tmp_path,
            transcripts=transcripts,
            memory_dir=tmp_path / "memory-shared",
            records_dir=tmp_path / "records",
            versions_dir=tmp_path / "versions-shared",
            nightly_state_file=tmp_path / "cache" / "nightly.json",
            nightly_log_dir=tmp_path / "cache" / "nightly",
            nightly_history_file=tmp_path / "cache" / "nightly_history.jsonl",
            dashboard_html=tmp_path / "dashboard.html",
            budget_usd=5,
        )

    cfg1 = shared_cfg()
    code1, out1, err1, _, _ = success_run(
        cfg1, Clock(T1), [first.resolve()], runner_names=["01-first.txt"]
    )
    assert code1 == 0, err1 + out1
    memory = cfg1.memory_dir
    assert (memory / "01-first.md").exists()
    index_after_night1 = (memory / "_index.md").read_text()
    state_path = Path(cfg1.nightly_state_file)
    assert json.loads(state_path.read_text())["last_run"] == "2026-12-19T12:00:00Z"

    # Night 2: analyzer writes 02-mod.md, organizer writes partial.md and fails -> exit 1.
    t2 = T1 + timedelta(days=1)
    mod = make_transcript(transcripts, "02-mod.txt", t2 - timedelta(hours=1))
    cfg2 = shared_cfg()
    script2 = build_script([str(mod.resolve())], cfg2.memory_dir)
    runner2 = MemoryRunner(
        cfg2.memory_dir,
        ["02-mod.txt"],
        organizer_fail=True,
        extra_files={"partial.md": "partial\n"},
    )
    responses2 = happy_lead_responses(
        script2, expected=1, processed=1, index_entries=2, organized=False, changes=[]
    )
    llm2 = ScriptedLLM(responses2, ledger=UsageLedger(cfg2.budget_usd))
    out2, err2 = io.StringIO(), io.StringIO()
    code2 = run_nightly(
        cfg2,
        now_fn=Clock(t2),
        llm=llm2,
        ledger=llm2.ledger,
        thread_runner=runner2,
        out=out2,
        err=err2,
    )
    assert code2 == 1
    # memory_store is back to the exact pre-night-2 state (added files removed)
    assert (memory / "01-first.md").exists()
    assert not (memory / "02-mod.md").exists()
    assert not (memory / "partial.md").exists()
    assert (memory / "_index.md").read_text() == index_after_night1
    rec2 = latest_record_dir(cfg2)
    report2 = json.loads((rec2 / "report.json").read_text())
    assert report2["rollback"]["performed"] is True
    assert "Rollback: performed" in out2.getvalue()
    # nightly failure keeps last_run unchanged; the retry re-processes the same window
    state2 = json.loads(state_path.read_text())
    assert state2["last_run"] == "2026-12-19T12:00:00Z"
    assert state2["last_status"] == "failed" and state2["last_exit_code"] == 1

    # Night 3: retry succeeds from the same window and starts from the restored memory.
    t3 = t2 + timedelta(days=1)
    cfg3 = shared_cfg()
    script3 = build_script([str(mod.resolve())], cfg3.memory_dir)
    runner3 = MemoryRunner(cfg3.memory_dir, ["02-mod.txt"])
    responses3 = happy_lead_responses(script3, expected=1, processed=1, index_entries=2)
    llm3 = ScriptedLLM(responses3, ledger=UsageLedger(cfg3.budget_usd))
    out3, err3 = io.StringIO(), io.StringIO()
    code3 = run_nightly(
        cfg3,
        now_fn=Clock(t3),
        llm=llm3,
        ledger=llm3.ledger,
        thread_runner=runner3,
        out=out3,
        err=err3,
    )
    out3, err3 = out3.getvalue(), err3.getvalue()
    assert code3 == 0, err3 + out3
    assert "2026-12-19T12:00:00Z (source: state)" in out3
    assert (memory / "01-first.md").exists() and (memory / "02-mod.md").exists()
    assert json.loads(state_path.read_text())["last_run"] == "2026-12-21T12:00:00Z"
