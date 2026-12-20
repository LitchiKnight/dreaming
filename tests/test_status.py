import io
import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dreaming import cli
from dreaming.config import CONFIG_SPECS, PROJECT_ROOT, resolve_config
from dreaming.status import (
    STATUS_SCHEMA,
    build_status_model,
    run_status,
    status_payload,
)
from helpers import TEST_API_KEY, TEST_MODEL_ENV
from monitoring_helpers import (
    add_record,
    build_fixture,
    fixture_cli_args,
    fixture_config,
    history_entry,
    iso,
    write_history,
    write_json,
)


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int, int]]:
    snap: dict[str, tuple[str, int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            st = path.stat()
            content = path.read_text(encoding="utf-8", errors="replace")
            snap[rel] = (content, st.st_mtime_ns, stat.S_IMODE(st.st_mode))
        for name in sorted(dirnames):
            path = Path(dirpath) / name
            snap[path.relative_to(root).as_posix() + "/"] = ("", 0, 0)
    return snap


# ---------------------------------------------------------------------------
# AC-M1: status human output, JSON, alerts, filters, tolerance, read-only
# ---------------------------------------------------------------------------


def test_status_human_output_contains_header_table_and_anomalies(tmp_path, capsys):
    paths = build_fixture(tmp_path)
    code = cli.main(["status", *fixture_cli_args(paths)])
    assert code == 0
    cap = capsys.readouterr()
    out = cap.out
    assert cap.err == ""
    assert "Dreaming status" in out
    assert "(UTC)" in out
    assert "Nightly state:" in out
    assert "last_status=failed" in out
    assert "last_exit_code=4" in out
    assert f"Memory: dir={paths['memory'].resolve()}" in out
    assert "files=3" in out and "index_entries=2" in out and "index_consistent=yes" in out
    assert "Versions: total=3 latest_id=v-0003" in out
    assert "Summary (last 7 days, UTC): runs=5 ok=2 failed=2 nothing=1" in out
    assert "Summary (last 30 days, UTC): runs=6 ok=2 failed=3 nothing=1" in out
    assert "Summary (all, UTC): runs=7 ok=3 failed=3 nothing=1" in out
    assert "Time (UTC)" in out and "Kind" in out and "Status" in out
    assert "Cand/Exp/Proc/Fail" in out and "Est $" in out and "Actual $" in out
    assert "Mem files" in out and "Index" in out and "Versions" in out and "Warn/Prob" in out
    # rows from records and history
    assert str(paths["ok_dir"]) in out
    assert "nothing" in out and "estimated cost exceeds budget" in out
    assert "manual problem one" in out
    assert "2/2/1/1" in out  # warnings/problems run: candidates/expected/processed/failures
    assert "2→3" in out and "1→2" in out  # memory files and index before→after
    # anomalies
    assert "Anomalies:" in out
    assert "Latest nightly FAILED: exit=4 reason=estimated cost exceeds budget" in out
    assert "Recent failures (last 7 days, UTC): 2" in out
    assert "Runs with warnings/problems (last 7 days, UTC): 1" in out
    assert f"Latest report.md: {paths['ok_dir'] / 'report.md'}" in out
    assert f"Dashboard HTML: {paths['dashboard'].resolve()} (not generated yet)" in out
    # old failure (>7d) is present in the table but not in the 7-day alert list
    alerts_block = out.split("Anomalies:")[-1]
    assert "old failure outside seven days" not in alerts_block


def test_status_json_schema_values_and_alerts(tmp_path, capsys):
    paths = build_fixture(tmp_path)
    code = cli.main(["status", "--json", *fixture_cli_args(paths)])
    assert code == 0
    cap = capsys.readouterr()
    assert cap.err == ""
    data = json.loads(cap.out)
    assert data["schema"] == STATUS_SCHEMA == "dreaming.status/v1"
    assert data["generated_at"].endswith("Z")
    assert set(data) >= {
        "schema",
        "generated_at",
        "nightly_state",
        "memory",
        "versions",
        "summary",
        "runs",
        "alerts",
    }
    assert data["nightly_state"] == {
        "last_run": json.loads(paths["state"].read_text())["last_run"],
        "last_status": "failed",
        "last_finished_at": json.loads(paths["state"].read_text())["last_finished_at"],
        "last_attempt_at": json.loads(paths["state"].read_text())["last_attempt_at"],
        "last_exit_code": 4,
        "last_records_dir": str(paths["ok_dir"]),
    }
    assert data["memory"] == {
        "dir": str(paths["memory"].resolve()),
        "files": 3,
        "index_entries": 2,
        "index_consistent": True,
    }
    assert data["versions"] == {"total": 3, "latest_id": "v-0003"}

    summary = data["summary"]
    assert summary["runs_total"] == 7
    assert summary["ok"] == 3 and summary["failed"] == 3 and summary["nothing"] == 1
    assert summary["tokens_total"] == 2165
    assert summary["processed_total"] == 7  # 2 + 2 + 1 + 2 across the four reports
    assert summary["cost_estimate_usd"] == pytest.approx(0.0382)
    assert summary["cost_actual_usd"] == pytest.approx(0.0204)
    assert summary["last_success_at"] == json.loads(
        (paths["ok_dir"] / "report.json").read_text()
    )["started_at"]
    s7 = summary["last_7d"]
    assert (s7["runs_total"], s7["ok"], s7["failed"], s7["nothing"]) == (5, 2, 2, 1)
    assert s7["tokens_total"] == 2150
    assert s7["cost_estimate_usd"] == pytest.approx(0.038)
    assert s7["cost_actual_usd"] == pytest.approx(0.0203)
    assert s7["last_success_at"] is not None
    s30 = summary["last_30d"]
    assert (s30["runs_total"], s30["ok"], s30["failed"], s30["nothing"]) == (6, 2, 3, 1)

    runs = data["runs"]
    assert len(runs) == 7
    # newest first: failed history night (2h ago) then ok nightly (1 day ago)
    assert runs[0]["kind"] == "nightly"
    assert runs[0]["status"] == "failed"
    assert runs[0]["source"] == "history"
    assert runs[0]["exit_code"] == 4
    assert runs[0]["records_dir"] is None
    assert runs[0]["failure_summary"] == "estimated cost exceeds budget"
    assert runs[0]["window_since"] is not None and runs[0]["since_source"] == "state"

    ok_row = next(r for r in runs if r["records_dir"] == str(paths["ok_dir"]))
    assert ok_row["kind"] == "nightly"
    assert ok_row["status"] == "success"
    assert ok_row["exit_code"] == 0
    assert ok_row["candidates"] == 2
    assert ok_row["expected_inputs"] == 2
    assert ok_row["processed"] == 2
    assert ok_row["failures"] == 0
    assert ok_row["tokens_total"] == 1200
    assert ok_row["cost_estimate_usd"] == pytest.approx(0.02)
    assert ok_row["cost_actual_usd"] == pytest.approx(0.0123)
    assert ok_row["memory_files_before"] == 2 and ok_row["memory_files_after"] == 3
    assert ok_row["index_entries_before"] == 1 and ok_row["index_entries_after"] == 2
    assert ok_row["versions_captured"] == 2
    assert ok_row["warnings_count"] == 0 and ok_row["problems_count"] == 0
    assert ok_row["failure_summary"] is None
    assert ok_row["duration_s"] == 12.0

    warn_row = next(r for r in runs if r["records_dir"] == str(paths["warn_dir"]))
    assert warn_row["kind"] == "run"
    assert warn_row["status"] == "failed" and warn_row["exit_code"] == 1
    assert warn_row["warnings_count"] == 1 and warn_row["problems_count"] == 1
    assert warn_row["warnings"] == ["manual warning one"]
    assert warn_row["problems"] == ["manual problem one"]
    assert "manual problem one" in warn_row["failure_summary"]
    assert warn_row["failures"] == 1

    nothing_row = next(r for r in runs if r["status"] == "nothing")
    assert nothing_row["kind"] == "nightly" and nothing_row["source"] == "history"
    assert nothing_row["records_dir"] is None

    alerts = data["alerts"]
    assert alerts["latest_status"] == "failed"
    assert alerts["latest_failed"] is True
    assert alerts["has_issue"] is True
    assert len(alerts["recent_failures"]) == 2
    assert alerts["recent_failures"][0]["exit_code"] == 4
    assert alerts["recent_failures"][0]["reason"] == "estimated cost exceeds budget"
    assert all(len(item["reason"]) <= 200 for item in alerts["recent_failures"])
    assert all("records_dir" in item and "ts" in item and "exit_code" in item for item in alerts["recent_failures"])
    assert len(alerts["recent_warnings_or_problems"]) == 1
    warn_item = alerts["recent_warnings_or_problems"][0]
    assert warn_item["warnings_count"] == 1 and warn_item["problems_count"] == 1
    assert warn_item["records_dir"] == str(paths["warn_dir"])
    assert data["issues"] == []

    # No API key or other secrets leak into the JSON
    assert TEST_API_KEY not in cap.out


def test_status_kind_last_filters_and_usage_errors(tmp_path, capsys):
    paths = build_fixture(tmp_path)
    args = fixture_cli_args(paths)

    assert cli.main(["status", "--json", "--kind", "nightly", *args]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["runs"] and all(r["kind"] == "nightly" for r in data["runs"])
    assert len(data["runs"]) == 4  # ok nightly, nothing, failed history, old failed history
    assert data["summary"]["runs_total"] == 7  # summary is not filtered by --kind

    assert cli.main(["status", "--json", "--kind", "run", *args]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["runs"] and all(r["kind"] == "run" for r in data["runs"])
    assert len(data["runs"]) == 3
    assert data["summary"]["runs_total"] == 7

    assert cli.main(["status", "--json", "--last", "2", *args]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data["runs"]) == 2
    assert data["runs"][0]["source"] == "history"
    assert data["summary"]["runs_total"] == 7

    assert cli.main(["status", "--json", "--last", "1", "--kind", "nightly", *args]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data["runs"]) == 1 and data["runs"][0]["kind"] == "nightly"

    # Usage errors -> exit 2, nothing on stdout
    for bad in (["--last", "0"], ["--last", "1001"], ["--last", "abc"], ["--kind", "bogus"]):
        code = cli.main(["status", *bad, *args])
        assert code == 2, bad
        cap = capsys.readouterr()
        assert cap.out == ""
        assert cap.err != ""


def test_status_tolerates_missing_and_corrupt_data(tmp_path, capsys):
    # Completely missing stores/files -> empty status, exit 0, no false alarm.
    missing = tmp_path / "missing"
    args = [
        "--records-dir",
        str(missing / "records"),
        "--memory-dir",
        str(missing / "memory"),
        "--versions-dir",
        str(missing / "versions"),
        "--nightly-state-file",
        str(missing / "cache" / "state.json"),
        "--nightly-history-file",
        str(missing / "cache" / "history.jsonl"),
        "--nightly-log-dir",
        str(missing / "cache" / "nightly"),
        "--dashboard-html",
        str(missing / "dashboard.html"),
    ]
    assert cli.main(["status", "--json", *args]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema"] == STATUS_SCHEMA
    assert data["runs"] == []
    assert data["summary"]["runs_total"] == 0
    assert data["nightly_state"]["last_status"] is None
    assert data["memory"] == {
        "dir": str((missing / "memory").resolve()),
        "files": 0,
        "index_entries": 0,
        "index_consistent": False,
    }
    assert data["versions"] == {"total": 0, "latest_id": None}
    assert data["alerts"] == {
        "latest_status": "unknown",
        "latest_failed": False,
        "latest_context_failed": False,
        "recent_failures": [],
        "recent_warnings_or_problems": [],
        "has_issue": False,
    }
    assert data["issues"] == []

    assert cli.main(["status", *args]) == 0
    human = capsys.readouterr().out
    assert "Runs: none." in human
    assert "Latest nightly status: unknown" in human
    assert "Last failure: none" in human

    # Only a corrupt report.json -> skipped and noted, still no false failure.
    corrupt_only = tmp_path / "corrupt_only"
    bad = add_record(corrupt_only / "records", "20261219T000000Z", started=datetime.now(UTC), report_text="{not json")
    (bad / "nightly.json").write_text(json.dumps({"schema": "dreaming.nightly/v1"}), encoding="utf-8")
    args2 = [a.replace(str(missing), str(corrupt_only)) for a in args]
    assert cli.main(["status", "--json", *args2]) == 0
    data2 = json.loads(capsys.readouterr().out)
    assert data2["runs"] == []
    assert data2["alerts"]["latest_status"] == "unknown"
    assert data2["alerts"]["latest_failed"] is False
    assert data2["alerts"]["has_issue"] is False
    assert any("report.json" in issue for issue in data2["issues"])

    # Mixed corrupt + valid files across all data sources.
    now = datetime.now(UTC).replace(microsecond=0)
    root = tmp_path / "mixed"
    paths = build_fixture(root, now=now)
    # corrupt report dir
    add_record(paths["records"], "20261218T000000Z", started=now, report_text="not json at all")
    # corrupt nightly.json + valid report (falls back to transcripts count)
    good_dir = add_record(
        paths["records"],
        "20261218T020000Z",
        started=now - timedelta(hours=5),
        nightly=None,
    )
    (good_dir / "nightly.json").write_text("{broken", encoding="utf-8")
    # corrupt state file
    paths["state"].write_text("{ nope", encoding="utf-8")
    # append corrupt lines to history and versions
    with paths["history"].open("a", encoding="utf-8") as handle:
        handle.write("{bad history line\n")
        handle.write(json.dumps({"schema": "other/v9", "status": "ok", "ts": iso(now)}) + "\n")
        handle.write(json.dumps(history_entry(ts=now - timedelta(hours=1), status="failed", exit_code=1, reason="bad input")) + "\n")
    with (paths["versions"] / "versions.jsonl").open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
        handle.write(json.dumps(["not", "an", "object"]) + "\n")

    assert cli.main(["status", "--json", *fixture_cli_args(paths)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == STATUS_SCHEMA
    # state is all null but noted
    assert all(v is None for v in payload["nightly_state"].values())
    assert any("state" in issue for issue in payload["issues"])
    # good record with corrupt nightly.json is still a nightly row with fallback counts
    fallback_row = next(r for r in payload["runs"] if r["records_dir"] == str(good_dir))
    assert fallback_row["kind"] == "nightly"
    assert fallback_row["candidates"] == 2
    assert any("nightly.json" in issue for issue in payload["issues"])
    # new history failed row included, corrupt lines skipped
    bad_input = next(r for r in payload["runs"] if r["failure_summary"] == "bad input")
    assert bad_input["status"] == "failed"
    assert any("history" in issue for issue in payload["issues"])
    # corrupt versions lines skipped: 3 valid + maybe snapshot? only 3 valid remain
    assert payload["versions"]["total"] == 3
    assert payload["versions"]["latest_id"] == "v-0003"
    assert any("versions" in issue for issue in payload["issues"])
    # alerts now reflect the latest failed history row (1h ago) rather than corrupt state
    assert payload["alerts"]["latest_status"] == "failed"
    assert payload["alerts"]["latest_failed"] is True
    assert payload["alerts"]["recent_failures"][0]["reason"] == "bad input"

    # human output still renders and lists data issues
    assert cli.main(["status", *fixture_cli_args(paths)]) == 0
    human2 = capsys.readouterr().out
    assert "Data issues:" in human2


def test_status_is_read_only(tmp_path, capsys):
    paths = build_fixture(tmp_path)
    before = _snapshot_tree(tmp_path)
    args = fixture_cli_args(paths)
    assert cli.main(["status", *args]) == 0
    assert cli.main(["status", "--json", *args]) == 0
    assert cli.main(["status", "--json", "--kind", "nightly", "--last", "3", *args]) == 0
    after = _snapshot_tree(tmp_path)
    assert after == before
    # No lock file created in the versions directory by the read-only version scan.
    assert not (paths["versions"] / "lock").exists()
    # And no writes to the default project records/memory/versions directories occurred
    # (all paths above are temp dirs; no dashboard was requested).


def test_status_html_and_json_html(tmp_path, capsys):
    paths = build_fixture(tmp_path)
    dashboard = tmp_path / "nested" / "dir" / "dashboard.html"
    args = fixture_cli_args(paths, dashboard=dashboard)

    assert cli.main(["status", "--html", *args]) == 0
    cap = capsys.readouterr()
    assert cap.err == ""
    assert str(dashboard) in cap.out
    assert "Dashboard HTML written:" in cap.out
    assert dashboard.exists()
    assert stat.S_IMODE(dashboard.stat().st_mode) == 0o600
    html_text = dashboard.read_text(encoding="utf-8")
    assert "dreaming 每晚监测看板" in html_text
    assert "Content-Security-Policy" in html_text

    dashboard.unlink()
    code = cli.main(["status", "--json", "--html", *args])
    assert code == 0
    cap = capsys.readouterr()
    assert cap.err == ""
    payload = json.loads(cap.out)  # stdout is pure JSON
    assert payload["schema"] == STATUS_SCHEMA
    assert payload["dashboard_html"] == str(dashboard.resolve())
    assert payload["dashboard_html_written"] is True
    assert dashboard.exists()
    assert stat.S_IMODE(dashboard.stat().st_mode) == 0o600

    # Dashboard failure: warning on stderr, exit 0, JSON stays pure.
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    bad_dashboard = blocker / "dashboard.html"
    bad_args = fixture_cli_args(paths, dashboard=bad_dashboard)
    assert cli.main(["status", "--json", "--html", *bad_args]) == 0
    cap = capsys.readouterr()
    payload2 = json.loads(cap.out)
    assert payload2["dashboard_html"] == str(bad_dashboard)
    assert payload2["dashboard_html_written"] is False
    assert "dashboard_error" in payload2
    assert "could not write dashboard HTML" in cap.err
    assert cli.main(["status", "--html", *bad_args]) == 0
    cap = capsys.readouterr()
    assert "could not write dashboard HTML" in cap.err
    assert "Dashboard HTML" in cap.out


def test_status_offline_without_api_key(tmp_path):
    paths = build_fixture(tmp_path)
    config = resolve_config(
        cli={
            "records_dir": str(paths["records"]),
            "memory_dir": str(paths["memory"]),
            "versions_dir": str(paths["versions"]),
            "nightly_state_file": str(paths["state"]),
            "nightly_history_file": str(paths["history"]),
            "nightly_log_dir": str(paths["logs"]),
            "dashboard_html": str(paths["dashboard"]),
        },
        environ={},
        dotenv={},
        project_root=tmp_path,
        require_api_key=False,
    )
    assert config.api_key is None
    out = io.StringIO()
    err = io.StringIO()
    code = run_status(config, as_json=True, out=out, err=err)
    assert code == 0
    assert err.getvalue() == ""
    payload = json.loads(out.getvalue())
    assert payload["schema"] == STATUS_SCHEMA
    assert len(payload["runs"]) == 7


def test_status_alerts_and_windows_when_latest_is_ok(tmp_path):
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    root = tmp_path
    paths = build_fixture(root, now=now)
    # Overwrite history to keep only an ok-duplicating row and a nothing night
    # newer than the records so the latest nightly is "nothing" with no failure.
    ok_dir = paths["ok_dir"]
    ok_start = now - timedelta(hours=2)
    ok_report = json.loads((ok_dir / "report.json").read_text())
    ok_report["started_at"] = iso(ok_start)
    ok_report["ended_at"] = iso(ok_start + timedelta(seconds=10))
    (ok_dir / "report.json").write_text(json.dumps(ok_report), encoding="utf-8")
    nightly = json.loads((ok_dir / "nightly.json").read_text())
    nightly["started_at"] = iso(ok_start)
    (ok_dir / "nightly.json").write_text(json.dumps(nightly), encoding="utf-8")
    write_history(
        paths["history"],
        [
            # duplicate ok history for the record above (must not double count)
            history_entry(
                ts=ok_start,
                status="ok",
                exit_code=0,
                records_dir=str(ok_dir),
                candidates=2,
                duration_s=10.0,
            ),
            history_entry(
                ts=now - timedelta(hours=1),
                status="nothing",
                exit_code=0,
                records_dir=None,
                candidates=0,
                duration_s=0.5,
            ),
            # failed entry older than 7 days
            history_entry(
                ts=now - timedelta(days=10),
                status="failed",
                exit_code=1,
                reason="stale failure",
            ),
        ],
    )
    config = fixture_config(root, paths)
    model = build_status_model(config, now=now)
    # 4 records + 2 history rows (nothing + old failed); ok history deduplicated
    assert len(model["runs_all"]) == 6
    assert sum(1 for r in model["runs_all"] if r["source"] == "history") == 2
    payload = status_payload(model)
    alerts = payload["alerts"]
    assert alerts["latest_status"] == "nothing"
    assert alerts["latest_failed"] is False
    # only the old (>7d) failure is excluded; the fixture's 2-day-old failed run remains
    assert len(alerts["recent_failures"]) == 1
    assert alerts["recent_failures"][0]["reason"] != "stale failure"
    assert alerts["recent_warnings_or_problems"] and len(alerts["recent_warnings_or_problems"]) == 1
    assert alerts["has_issue"] is True
    assert payload["summary"]["last_7d"]["nothing"] == 1
    assert payload["summary"]["last_30d"]["failed"] >= 1


# ---------------------------------------------------------------------------
# AC-M4: docs / configuration consistency
# ---------------------------------------------------------------------------


def test_new_config_specs_cli_docs_and_env_example(tmp_path):
    keys = {spec.key for spec in CONFIG_SPECS}
    assert {"nightly_history_file", "dashboard_html"} <= keys
    by_key = {spec.key: spec for spec in CONFIG_SPECS}
    assert by_key["nightly_history_file"].cli == "--nightly-history-file"
    assert by_key["nightly_history_file"].env == "DREAMING_NIGHTLY_HISTORY_FILE"
    assert by_key["nightly_history_file"].default == "~/.cache/dreaming/nightly_history.jsonl"
    assert by_key["dashboard_html"].cli == "--dashboard-html"
    assert by_key["dashboard_html"].env == "DREAMING_DASHBOARD_HTML"
    assert by_key["dashboard_html"].default == "records/dashboard.html"

    cfg = resolve_config(
        cli={},
        environ={"DREAMING_API_KEY": TEST_API_KEY, "DREAMING_BASE_URL": "https://api.deepseek.com", **TEST_MODEL_ENV},
        dotenv={},
        project_root=tmp_path,
    )
    assert cfg.nightly_history_file == (
        Path.home() / ".cache" / "dreaming" / "nightly_history.jsonl"
    )
    assert cfg.dashboard_html == (tmp_path / "records" / "dashboard.html").resolve()

    cfg_cli = resolve_config(
        cli={
            "nightly_history_file": "hist/custom.jsonl",
            "dashboard_html": "dash/custom.html",
        },
        environ={"DREAMING_API_KEY": TEST_API_KEY, "DREAMING_BASE_URL": "https://api.deepseek.com", **TEST_MODEL_ENV},
        dotenv={},
        project_root=tmp_path,
    )
    assert cfg_cli.nightly_history_file == (tmp_path / "hist" / "custom.jsonl").resolve()
    assert cfg_cli.dashboard_html == (tmp_path / "dash" / "custom.html").resolve()

    cfg_env = resolve_config(
        cli={},
        environ={
            **TEST_MODEL_ENV,
            "DREAMING_API_KEY": TEST_API_KEY,
            "DREAMING_BASE_URL": "https://api.deepseek.com",
            "DREAMING_NIGHTLY_HISTORY_FILE": str(tmp_path / "env.jsonl"),
            "DREAMING_DASHBOARD_HTML": str(tmp_path / "env.html"),
        },
        dotenv={},
        project_root=tmp_path,
    )
    assert cfg_env.nightly_history_file == tmp_path / "env.jsonl"
    assert cfg_env.dashboard_html == tmp_path / "env.html"

    # CLI parsers expose the new flags and status filter flags.
    def flags_of(command):
        parser = cli.build_parser(command)
        out = set()
        for action in parser._actions:
            for opt in action.option_strings:
                out.add(opt)
        return out

    nightly_flags = flags_of("nightly")
    assert {"--nightly-history-file", "--dashboard-html"} <= nightly_flags
    status_flags = flags_of("status")
    assert {
        "--last",
        "--kind",
        "--json",
        "--html",
        "--records-dir",
        "--memory-dir",
        "--versions-dir",
        "--nightly-state-file",
        "--nightly-log-dir",
        "--nightly-history-file",
        "--dashboard-html",
    } <= status_flags

    docs = (PROJECT_ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    for needle in (
        "nightly_history_file",
        "--nightly-history-file",
        "DREAMING_NIGHTLY_HISTORY_FILE",
        "dashboard_html",
        "--dashboard-html",
        "DREAMING_DASHBOARD_HTML",
        "status",
        "--last",
        "--kind",
        "status --json",
        "status --html",
    ):
        assert needle in docs, needle
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "DREAMING_NIGHTLY_HISTORY_FILE=" in env_example
    assert "DREAMING_DASHBOARD_HTML=" in env_example
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    for needle in (
        "docs/monitoring.md",
        "status --json",
        "status --html",
        "--nightly-history-file",
        "DREAMING_NIGHTLY_HISTORY_FILE",
        "--dashboard-html",
        "DREAMING_DASHBOARD_HTML",
        "nightly_history.jsonl",
        "records/dashboard.html",
    ):
        assert needle in readme, needle


def test_docs_monitoring_required_content():
    doc_path = PROJECT_ROOT / "docs" / "monitoring.md"
    assert doc_path.exists()
    text = doc_path.read_text(encoding="utf-8")
    for needle in (
        # data sources
        "report.json",
        "nightly.json",
        "nightly_history.jsonl",
        "dreaming.nightly_state/v1",
        "nightly/<UTC 时间戳>.log",
        "memory_versions",
        # status usage + schema
        "status --json",
        "status --html",
        "--last",
        "--kind",
        "dreaming.status/v1",
        "generated_at",
        "nightly_state",
        "alerts",
        "latest_status",
        "latest_failed",
        "recent_failures",
        "recent_warnings_or_problems",
        "has_issue",
        "7 天",
        "200 字符",
        # dashboard
        "records/dashboard.html",
        "浏览器",
        "Content-Security-Policy",
        "转义",
        # Orca automation templates
        "orca automations create",
        "--bot",
        "--trigger daily --time 08:30",
        "--trigger daily --time 01:30",
        "--runs-in chat",
        "--json",
        "status --json --last 7",
        "NO_REPLY",
        "⚠️ dreaming 昨晚失败",
        "只读",
        "不要修改任何文件",
        "失败提醒",
        "每日摘要",
        # daily-summary failure branch is based on the latest nightly, not the 7-day window
        "最新一条",
        'kind=="nightly"',
        "exit_code != 0",
        "最近 7 天另有",
        "只在摘要末尾附注",
    ):
        assert needle in text, needle
    # The old buggy conditions (treating any 7-day failure as last-night failure) are gone.
    assert "alerts.latest_failed 为 true 或 alerts.recent_failures 非空" not in text
    assert "正常分支（alerts.latest_failed 为 false 且 alerts.recent_failures 为空）" not in text
    # §4.2 failure reminder keeps its latest-nightly-only condition.
    assert "仅当 alerts.latest_failed 为 true，或最新一次 nightly 运行失败" in text


def test_config_status_help_exit_codes(capsys):
    assert cli.main(["status", "--help"]) == 0
    help_out = capsys.readouterr().out
    for flag in ("--last", "--kind", "--json", "--html", "--records-dir", "--dashboard-html"):
        assert flag in help_out
    assert cli.main(["--help"]) == 0
    top = capsys.readouterr().out
    assert "status" in top
