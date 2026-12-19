"""Builders for offline monitoring fixtures (records, state, history, versions)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from helpers import make_config


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def write_json(path: Path, obj: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def base_report(
    record_dir: Path,
    *,
    run_id: str,
    started_at: datetime,
    ended_at: datetime,
    status: str = "success",
    exit_code: int = 0,
) -> dict[str, Any]:
    return {
        "schema": "dreaming.report/v1",
        "run_id": run_id,
        "status": status,
        "exit_code": exit_code,
        "started_at": iso(started_at),
        "ended_at": iso(ended_at),
        "duration_s": round((ended_at - started_at).total_seconds(), 3),
        "records_dir": str(record_dir),
        "transcripts": {
            "dir": "/tmp/transcripts",
            "count": 2,
            "total_bytes": 120,
            "files": [{"name": "a.txt"}, {"name": "b.txt"}],
            "skipped": [],
        },
        "reconciliation": {
            "expected_inputs": 2,
            "analyzed_count": 2,
            "engine_failures": [],
            "warnings": [],
            "consistent": True,
            "missing_inputs": [],
        },
        "lead": {"report": {"inputs_processed": 2, "failures": []}, "error": None},
        "engine": {"error": None},
        "organizer": {"ok": True, "index_entries": 2, "changes": []},
        "memory": {
            "dir": "/tmp/memory",
            "files_before": 2,
            "files_after": 3,
            "memory_files": 2,
            "index_entries_actual": 2,
            "missing_from_index": [],
            "dangling_index_entries": [],
        },
        "usage": {
            "total": {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "cache_hit_tokens": 0,
                "cache_miss_tokens": 1000,
                "reasoning_tokens": 0,
                "estimated_cost_usd": 0.0123,
            }
        },
        "estimate": {"cost_usd": {"total": 0.02}},
        "versions": {"captured": 2, "first_id": "v-1", "last_id": "v-2"},
        "warnings": [],
        "problems": [],
    }


def nightly_payload(
    *,
    started_at: datetime,
    previous_run: datetime | None = None,
    candidates: int = 2,
    result: str = "run_ok",
    exit_code: int = 0,
    since_source: str = "state",
) -> dict[str, Any]:
    since = previous_run or (started_at - timedelta(hours=24))
    return {
        "schema": "dreaming.nightly/v1",
        "started_at": iso(started_at),
        "since": iso(since),
        "since_source": since_source,
        "window_end": iso(started_at),
        "state_file": "/tmp/state.json",
        "candidates": [
            {"path": f"/t/{i}.txt", "size": 10, "mtime": iso(started_at)}
            for i in range(candidates)
        ],
        "skipped": [],
        "export": None,
        "result": result,
        "run_exit_code": exit_code,
    }


def add_record(
    records_dir: Path | str,
    dirname: str,
    *,
    started: datetime,
    ended: datetime | None = None,
    status: str = "success",
    exit_code: int = 0,
    report_overrides: dict[str, Any] | None = None,
    report_text: str | None = None,
    nightly: dict[str, Any] | None = None,
) -> Path:
    record_dir = Path(records_dir) / dirname
    record_dir.mkdir(parents=True, exist_ok=True)
    if report_text is not None:
        (record_dir / "report.json").write_text(report_text, encoding="utf-8")
    else:
        ended = ended or (started + timedelta(seconds=10))
        report = base_report(
            record_dir,
            run_id=dirname,
            started_at=started,
            ended_at=ended,
            status=status,
            exit_code=exit_code,
        )
        if report_overrides:
            report.update(report_overrides)
        write_json(record_dir / "report.json", report)
        (record_dir / "report.md").write_text(f"# report {dirname}\n", encoding="utf-8")
    if nightly is not None:
        write_json(record_dir / "nightly.json", nightly)
    return record_dir


def history_entry(
    *,
    ts: datetime,
    status: str,
    exit_code: int = 0,
    records_dir: str | None = None,
    candidates: int = 0,
    exported: int | None = None,
    since: datetime | None = None,
    since_source: str | None = "state",
    duration_s: float = 1.0,
    reason: str | None = None,
    finished_at: datetime | None = None,
) -> dict[str, Any]:
    start = ts
    finished = finished_at or (ts + timedelta(seconds=duration_s))
    return {
        "schema": "dreaming.nightly_history/v1",
        "ts": iso(start),
        "finished_at": iso(finished),
        "since": iso(since) if since is not None else None,
        "since_source": since_source,
        "status": status,
        "exit_code": exit_code,
        "records_dir": records_dir,
        "candidates": candidates,
        "exported": exported,
        "duration_s": duration_s,
        "reason": reason,
    }


def write_history(path: Path, entries: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries),
        encoding="utf-8",
    )
    return path


def build_fixture(root: Path, *, now: datetime | None = None) -> dict[str, Path]:
    """AC-M1 style fixture: ok nightly, manual run, nothing, failed, warnings run."""
    now = now or datetime.now(UTC).replace(microsecond=0)
    root = Path(root)
    paths = {
        "root": root,
        "records": root / "records",
        "memory": root / "memory",
        "versions": root / "versions",
        "cache": root / "cache",
        "state": root / "cache" / "nightly.json",
        "history": root / "cache" / "nightly_history.jsonl",
        "logs": root / "cache" / "nightly",
        "dashboard": root / "dashboard.html",
    }
    paths["records"].mkdir(parents=True, exist_ok=True)

    # 1) ok nightly, one day ago (has nightly.json + report.json + estimate/versions)
    ok_start = now - timedelta(days=1)
    ok_dir = add_record(
        paths["records"],
        "20261218T010000Z",
        started=ok_start,
        ended=ok_start + timedelta(seconds=12),
        nightly=nightly_payload(
            started_at=ok_start, previous_run=now - timedelta(days=2), candidates=2
        ),
        report_overrides={
            "memory": {
                "dir": "/tmp/memory",
                "files_before": 2,
                "files_after": 3,
                "memory_files": 2,
                "index_entries_actual": 2,
                "missing_from_index": [],
                "dangling_index_entries": [],
            },
            "usage": {
                "total": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 200,
                    "estimated_cost_usd": 0.0123,
                }
            },
            "estimate": {"cost_usd": {"total": 0.02}},
            "versions": {"captured": 2},
        },
    )
    (ok_dir / "memory_before").mkdir()
    (ok_dir / "memory_before" / "_index.md").write_text(
        "- [[old-topic]] — old\n", encoding="utf-8"
    )

    # 2) manual run, three days ago (plain success)
    manual_start = now - timedelta(days=3)
    manual_dir = add_record(
        paths["records"],
        "20261216T120000Z",
        started=manual_start,
        ended=manual_start + timedelta(seconds=30),
        report_overrides={
            "usage": {"total": {"prompt_tokens": 500, "completion_tokens": 100, "estimated_cost_usd": 0.005}},
            "estimate": {"cost_usd": {"total": 0.008}},
            "versions": {"captured": 1},
        },
    )

    # 3) run with warnings + problems, two days ago (failed, exit 1)
    warn_start = now - timedelta(days=2)
    warn_dir = add_record(
        paths["records"],
        "20261217T180000Z",
        started=warn_start,
        ended=warn_start + timedelta(seconds=45),
        status="failed",
        exit_code=1,
        report_overrides={
            "warnings": ["manual warning one"],
            "problems": ["manual problem one"],
            "reconciliation": {
                "expected_inputs": 2,
                "analyzed_count": 1,
                "engine_failures": [{"input": "/t/b.txt", "input_file": "b.txt", "reason": "analyzer failed"}],
                "warnings": [],
                "consistent": False,
                "missing_inputs": ["/t/b.txt"],
            },
            "usage": {"total": {"prompt_tokens": 300, "completion_tokens": 50, "estimated_cost_usd": 0.003}},
            "estimate": {"cost_usd": {"total": 0.01}},
            "versions": {"captured": 0},
        },
    )

    # 4) old success run, 40 days ago (only counted in "all", not 30d)
    old_success_start = now - timedelta(days=40)
    add_record(
        paths["records"],
        "20261109T120000Z",
        started=old_success_start,
        ended=old_success_start + timedelta(seconds=5),
        report_overrides={
            "usage": {"total": {"prompt_tokens": 10, "completion_tokens": 5, "estimated_cost_usd": 0.0001}},
            "estimate": {"cost_usd": {"total": 0.0002}},
            "versions": {"captured": 0},
        },
    )

    # history: nothing night (3 days ago), recent failed night (2h ago), old failed (20d ago)
    failed_ts = now - timedelta(hours=2)
    write_history(
        paths["history"],
        [
            history_entry(
                ts=now - timedelta(days=3) + timedelta(hours=6),
                status="nothing",
                exit_code=0,
                records_dir=None,
                candidates=0,
                since=now - timedelta(days=4),
                since_source="default_24h",
                duration_s=0.5,
            ),
            history_entry(
                ts=failed_ts,
                status="failed",
                exit_code=4,
                records_dir=None,
                candidates=2,
                since=now - timedelta(days=1),
                since_source="state",
                duration_s=5.0,
                reason="estimated cost exceeds budget",
            ),
            history_entry(
                ts=now - timedelta(days=20),
                status="failed",
                exit_code=1,
                records_dir=None,
                candidates=1,
                since=now - timedelta(days=21),
                since_source="state",
                duration_s=3.0,
                reason="old failure outside seven days",
            ),
        ],
    )

    # state: latest attempt failed (budget)
    write_json(
        paths["state"],
        {
            "schema": "dreaming.nightly_state/v1",
            "last_run": iso(ok_start),
            "last_status": "failed",
            "last_finished_at": iso(ok_start + timedelta(seconds=12)),
            "last_attempt_at": iso(failed_ts),
            "last_exit_code": 4,
            "last_records_dir": str(ok_dir),
        },
    )

    # memory: consistent index with 2 entries + 2 files (+ _index.md = 3 files)
    paths["memory"].mkdir(parents=True, exist_ok=True)
    (paths["memory"] / "_index.md").write_text(
        "- [[alpha]] — first topic\n- [[beta]] — second topic\n", encoding="utf-8"
    )
    (paths["memory"] / "alpha.md").write_text("alpha\n", encoding="utf-8")
    (paths["memory"] / "beta.md").write_text("beta\n", encoding="utf-8")

    # versions: 3 valid records, no lock file in the fixture before status runs
    paths["versions"].mkdir(parents=True, exist_ok=True)
    (paths["versions"] / "versions.jsonl").write_text(
        "".join(
            json.dumps({"kind": "file", "id": f"v-000{i}", "ts": iso(now - timedelta(days=i))})
            + "\n"
            for i in (1, 2, 3)
        ),
        encoding="utf-8",
    )
    paths["manual_dir"] = manual_dir
    paths["warn_dir"] = warn_dir
    paths["ok_dir"] = ok_dir
    return paths


def fixture_cli_args(paths: dict[str, Path], *, dashboard: Path | None = None) -> list[str]:
    return [
        "--records-dir",
        str(paths["records"]),
        "--memory-dir",
        str(paths["memory"]),
        "--versions-dir",
        str(paths["versions"]),
        "--nightly-state-file",
        str(paths["state"]),
        "--nightly-history-file",
        str(paths["history"]),
        "--nightly-log-dir",
        str(paths["logs"]),
        "--dashboard-html",
        str(dashboard if dashboard is not None else paths["dashboard"]),
    ]


def fixture_config(root: Path, paths: dict[str, Path]):
    return make_config(
        root,
        records_dir=paths["records"],
        memory_dir=paths["memory"],
        versions_dir=paths["versions"],
        nightly_state_file=paths["state"],
        nightly_history_file=paths["history"],
        nightly_log_dir=paths["logs"],
        dashboard_html=paths["dashboard"],
    )
