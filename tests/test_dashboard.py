import io
import json
import re
import shutil
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dreaming.dashboard import CSP, render_dashboard, write_dashboard
from dreaming.llm import LLMError, UsageLedger
from dreaming.nightly import run_nightly
from dreaming.status import build_status_model
from helpers import ScriptedLLM
from monitoring_helpers import (
    add_record,
    build_fixture,
    fixture_config,
    history_entry,
    iso,
    write_history,
    write_json,
)
from test_nightly import (
    Clock,
    T1,
    latest_record_dir,
    log_files,
    make_transcript,
    nightly_cfg,
    success_run,
)
from test_orchestrator import MemoryRunner


def test_nightly_auto_dashboard_refreshes_for_ok_nothing_and_failed(tmp_path):
    transcripts = tmp_path / "transcripts"
    f = make_transcript(transcripts, "01-a.txt", T1 - timedelta(hours=1))
    cfg1 = nightly_cfg(tmp_path, transcripts, "1")
    dashboard = Path(cfg1.dashboard_html)
    assert not dashboard.exists()

    code, out, err, _, _ = success_run(
        cfg1, Clock(T1), [f.resolve()], runner_names=["01-a.txt"]
    )
    assert code == 0, err + out
    assert dashboard.exists()
    assert stat.S_IMODE(dashboard.stat().st_mode) == 0o600
    html1 = dashboard.read_text(encoding="utf-8")
    assert "dreaming 每晚监测看板" in html1
    assert f'content="{CSP}"' in html1
    assert str(latest_record_dir(cfg1)) in html1
    assert "badge-ok" in html1
    assert "run-row bad" not in html1

    # Second night: nothing to distill -> dashboard refreshed with the nothing row.
    t2 = T1 + timedelta(days=1)
    cfg2 = nightly_cfg(tmp_path, transcripts, "2")
    out2, err2 = io.StringIO(), io.StringIO()
    code2 = run_nightly(cfg2, now_fn=Clock(t2), llm=ScriptedLLM([]), out=out2, err=err2)
    assert code2 == 0, err2.getvalue()
    html2 = dashboard.read_text(encoding="utf-8")
    assert html2 != html1
    assert "badge-nothing" in html2
    assert "2026-12-20T12:00:00Z" in html2  # history row ts
    assert "nothing" in html2

    # Third night: failure before any records dir exists -> history + dashboard refreshed.
    shutil.rmtree(transcripts)
    t3 = t2 + timedelta(days=1)
    cfg3 = nightly_cfg(tmp_path, transcripts, "3")
    out3, err3 = io.StringIO(), io.StringIO()
    code3 = run_nightly(cfg3, now_fn=Clock(t3), out=out3, err=err3)
    assert code3 == 3
    html3 = dashboard.read_text(encoding="utf-8")
    assert html3 != html2
    assert "badge-failed" in html3
    assert "run-row bad" in html3
    assert "does not exist" in html3
    assert "2026-12-21T12:00:00Z" in html3  # failed history row ts
    assert "failed" in html3
    # state and history were updated before the dashboard rebuild
    state = json.loads(Path(cfg3.nightly_state_file).read_text(encoding="utf-8"))
    assert state["last_status"] == "failed" and state["last_exit_code"] == 3
    history_lines = Path(cfg3.nightly_history_file).read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["status"] for line in history_lines] == [
        "ok",
        "nothing",
        "failed",
    ]


def test_dashboard_sections_rows_selection_and_empty_state(tmp_path):
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    root = tmp_path / "fixture"
    root.mkdir()
    paths = build_fixture(root, now=now)
    config = fixture_config(root, paths)
    model = build_status_model(config, now=now)
    html = render_dashboard(model)

    assert iso(now) in html
    assert "最新 nightly 状态" in html
    assert "记忆与版本概览" in html
    assert "最近 7 天" in html and "最近 30 天" in html
    assert "总预估费用" in html and "总实际费用" in html
    # Three inline SVG charts with captions.
    assert html.count("<svg") >= 3
    assert "每日 tokens" in html
    assert "费用：预估 vs 实际" in html
    assert "处理 vs 失败数" in html
    assert "axis-label" in html
    # Required table columns and special rows.
    for header in (
        "时间 (UTC)",
        "kind",
        "status",
        "exit",
        "窗口 since (UTC)",
        "候选/预期/处理/失败",
        "耗时",
        "tokens",
        "预估 $",
        "实际 $",
        "记忆 files (前→后)",
        "记忆 index (前→后)",
        "versions",
        "warnings/problems",
        "详情",
    ):
        assert header in html, header
    # 6 runs within 30 days (the 40-day-old success is excluded from the table).
    assert html.count('class="run-row') == 6
    assert "2026-11-09T12:00:00Z" not in html
    assert "nothing" in html
    assert "estimated cost exceeds budget" in html
    assert "manual warning one" in html and "manual problem one" in html
    assert html.count('class="run-row bad"') == 3  # failed history + 2 failed records
    assert "<details" in html and "<summary>详情</summary>" in html
    assert "expand-all" in html and "collapse-all" in html

    # Row selection: at most 50 rows even with 60 recent runs.
    root60 = tmp_path / "many"
    root60.mkdir()
    records60 = root60 / "records"
    records60.mkdir()
    for i in range(60):
        started = now - timedelta(minutes=i + 1)
        add_record(
            records60,
            f"20261219T{i:06d}Z",
            started=started,
            ended=started + timedelta(seconds=5),
        )
    paths60 = {
        "root": root60,
        "records": records60,
        "memory": root60 / "memory",
        "versions": root60 / "versions",
        "state": root60 / "cache" / "nightly.json",
        "history": root60 / "cache" / "nightly_history.jsonl",
        "logs": root60 / "cache" / "nightly",
        "dashboard": root60 / "dashboard.html",
    }
    model60 = build_status_model(fixture_config(root60, paths60), now=now)
    html60 = render_dashboard(model60)
    assert html60.count('class="run-row') == 50
    assert model60["summary"]["last_30d"]["runs_total"] == 60
    # The 10 oldest records (rows 50..59: 11:09Z and older) are not in the table.
    assert "2026-12-19T11:09:00Z" not in html60
    assert "2026-12-19T11:08:00Z" not in html60
    assert "2026-12-19T11:59:00Z" in html60
    assert "2026-12-19T11:49:00Z" in html60

    # Empty state when there is no data at all.
    empty = tmp_path / "empty"
    empty.mkdir()
    empty_paths = {
        "root": empty,
        "records": empty / "records",
        "memory": empty / "memory",
        "versions": empty / "versions",
        "state": empty / "cache" / "nightly.json",
        "history": empty / "cache" / "nightly_history.jsonl",
        "logs": empty / "cache" / "nightly",
        "dashboard": empty / "dashboard.html",
    }
    empty_html = render_dashboard(
        build_status_model(fixture_config(empty, empty_paths), now=now)
    )
    assert "还没有运行记录" in empty_html
    assert "最近 30 天没有数据" in empty_html
    assert "<svg" not in empty_html
    assert "badge-unknown" in empty_html


def test_dashboard_escapes_untrusted_strings_and_has_no_external_resources(tmp_path):
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    root = tmp_path / "xss"
    root.mkdir()
    paths = {
        "root": root,
        "records": root / "records",
        "memory": root / "memory",
        "versions": root / "versions",
        "state": root / "cache" / "nightly.json",
        "history": root / "cache" / "nightly_history.jsonl",
        "logs": root / "cache" / "nightly",
        "dashboard": root / "dashboard.html",
    }
    payloads = [
        "<script>alert('xss')</script>",
        '"><img src=x onerror=alert(1)>',
        "</script><script>alert(2)</script>",
        "' onmouseover='alert(3)",
    ]
    evil_dir = "/tmp/evil<&\"'>" + payloads[0]
    bad_dir = add_record(
        paths["records"],
        "20261218T010000Z",
        started=now - timedelta(days=1),
        status="failed",
        exit_code=1,
        report_overrides={
            "records_dir": evil_dir,
            "warnings": [payloads[0], payloads[1], "A" * 800],
            "problems": [payloads[2], payloads[3], "B" * 600],
            "reconciliation": {
                "expected_inputs": 1,
                "analyzed_count": 0,
                "engine_failures": [{"input": "/t/a.txt", "input_file": "a.txt", "reason": payloads[1]}],
                "warnings": [],
                "consistent": False,
            },
        },
    )
    other_dir = add_record(
        paths["records"],
        "20261217T010000Z",
        started=now - timedelta(days=2),
        status="failed",
        exit_code=1,
        report_overrides={
            "warnings": [],
            "problems": ["C" * 800],
        },
    )
    write_history(
        paths["history"],
        [
            history_entry(
                ts=now - timedelta(hours=1),
                status="failed",
                exit_code=1,
                records_dir=payloads[2],
                reason=f"{payloads[0]} {payloads[1]}",
            )
        ],
    )
    write_json(
        paths["state"],
        {
            "schema": "dreaming.nightly_state/v1",
            "last_run": iso(now - timedelta(days=1)),
            "last_status": "failed",
            "last_finished_at": iso(now - timedelta(days=1)),
            "last_attempt_at": iso(now - timedelta(hours=1)),
            "last_exit_code": 1,
            "last_records_dir": payloads[3],
        },
    )
    config = fixture_config(root, paths)
    model = build_status_model(config, now=now)
    html = render_dashboard(model)

    # CSP meta tag exactly as required.
    assert (
        f'<meta http-equiv="Content-Security-Policy" content="{CSP}">' in html
    )
    assert CSP == (
        "default-src 'none'; style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; img-src data:"
    )

    # No raw untrusted markup anywhere.
    for payload in payloads:
        assert payload not in html, payload
    assert "<img" not in html
    assert re.search(r"<[^>]*\bonerror\s*=", html) is None
    assert re.search(r"<[^>]*\bonmouseover\s*=", html) is None
    assert html.count("<script") == 1
    assert html.count("</script>") == 1
    script_blocks = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    assert len(script_blocks) == 1
    for payload in payloads:
        assert payload not in script_blocks[0]
    assert "expand-all" in script_blocks[0] and "run-detail" in script_blocks[0]

    # Escaped forms are present as text.
    assert "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;" in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    assert "&lt;/script&gt;&lt;script&gt;alert(2)&lt;/script&gt;" in html
    assert "&#x27; onmouseover=&#x27;alert(3)" in html

    # Self-contained: no external resources or network APIs.
    for forbidden in (
        "http://",
        "https://",
        "<link",
        "@import",
        "url(",
        "fetch(",
        "XMLHttpRequest",
        "iframe",
    ):
        assert forbidden not in html, forbidden
    assert re.search(r"<[^>]*\ssrc\s*=", html) is None

    # Size bounds: detail strings <=500 chars, failure summary <=200 chars.
    assert "A" * 490 in html
    assert "A" * 500 not in html
    assert "B" * 490 in html
    assert "B" * 500 not in html
    assert "C" * 490 in html
    assert "C" * 500 not in html
    other_row = next(r for r in model["runs_all"] if r["records_dir"] == str(other_dir))
    assert other_row["failure_summary"] is not None
    assert len(other_row["failure_summary"]) <= 200
    assert "C" * 201 not in other_row["failure_summary"]
    assert len(html) < 200_000


def test_dashboard_atomic_write_permissions_and_failure(tmp_path):
    paths = build_fixture(tmp_path)
    model = build_status_model(
        fixture_config(tmp_path, paths), now=datetime.now(UTC)
    )
    target = tmp_path / "nested" / "deeper" / "dashboard.html"
    written = write_dashboard(model, target)
    assert written == target
    assert target.exists()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert not list(target.parent.glob(".dreaming-*"))
    first = target.read_text(encoding="utf-8")
    write_dashboard(model, target)
    assert target.read_text(encoding="utf-8") == first
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    # Failure while writing (target is a directory): raises, leaves no temp file.
    bad_target = tmp_path / "target-dir"
    bad_target.mkdir()
    with pytest.raises(OSError):
        write_dashboard(model, bad_target)
    assert bad_target.is_dir()
    assert not list(tmp_path.glob(".dreaming-*"))


def test_dashboard_write_failure_does_not_change_nightly_exit_code(tmp_path):
    transcripts = tmp_path / "transcripts"
    make_transcript(transcripts, "00-old.txt", T1 - timedelta(hours=48))
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    history = tmp_path / "cache" / "history2.jsonl"
    cfg = nightly_cfg(
        tmp_path,
        transcripts,
        "1",
        dashboard_html=str(blocker / "dashboard.html"),
        nightly_history_file=str(history),
    )
    out, err = io.StringIO(), io.StringIO()
    code = run_nightly(cfg, now_fn=Clock(T1), llm=ScriptedLLM([]), out=out, err=err)
    assert code == 0, err.getvalue()
    assert "could not write dashboard HTML" in err.getvalue()
    assert not (blocker / "dashboard.html").exists()
    assert history.exists()
    assert len(history.read_text(encoding="utf-8").splitlines()) == 1
    logs = log_files(cfg)
    assert logs and "could not write dashboard HTML" in logs[-1].read_text(encoding="utf-8")

    # Failure night: the real exit code (1) is unchanged by the dashboard failure.
    make_transcript(transcripts, "01-fresh.txt", T1 + timedelta(hours=1))
    cfg2 = nightly_cfg(
        tmp_path,
        transcripts,
        "2",
        dashboard_html=str(blocker / "dashboard.html"),
        nightly_history_file=str(history),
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
    assert "could not write dashboard HTML" in err2.getvalue()
    lines = history.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[-1])["status"] == "failed"
