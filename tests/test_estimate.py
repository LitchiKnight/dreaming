import io
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from dreaming import cli
from dreaming.estimate import (
    estimate_files,
    format_estimate_lines,
    print_estimate,
    run_estimate,
)
from dreaming.orchestrator import (
    EXIT_BUDGET,
    EXIT_INPUT,
    EXIT_OK,
    Orchestrator,
    TranscriptFile,
    discover_transcripts,
)
from dreaming.pricing import PRICES
from dreaming.llm import UsageLedger

from helpers import TEST_API_KEY, TEST_MODEL_ENV, ScriptedLLM, make_config
from test_orchestrator import (
    MemoryRunner,
    build_script,
    find_record_dir,
    happy_lead_responses,
    run_orch,
    write_transcripts,
)

OFF_PEAK = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)  # Monday, off-peak
PEAK = datetime(2026, 12, 21, 2, 0, tzinfo=UTC)  # Monday, 01:00-04:00 UTC peak


def expected_estimate(sizes, cfg, now):
    """Independent re-implementation of the documented formula for assertions."""
    period = "peak" if (now.weekday() < 5 and any(a <= now.hour < b for a, b in ((1, 4), (6, 10)))) else "off_peak"
    flash = PRICES["deepseek-flash"][period]
    pro = PRICES["deepseek-v4-pro"][period]
    n = len(sizes)
    total = 0
    an_in = an_out = an_cost = 0.0
    per_file = []
    for name, size in sorted(sizes):
        t = math.ceil(size / 3)
        total += t
        ai = 2.5 * t + 5000
        ao = 0.5 * t + 2000
        c = (ai * flash["input_miss"] + ao * flash["output"]) / 1e6
        an_in += ai
        an_out += ao
        an_cost += c
        per_file.append((c, name))
    org_in = 1.5 * an_out + 15000
    org_out = 0.15 * an_out + 4000
    org_cost = (org_in * flash["input_miss"] + org_out * flash["output"]) / 1e6
    lead_in = 30000 + 300 * n
    lead_out = 4000
    lead_cost = (lead_in * pro["input_miss"] + lead_out * pro["output"]) / 1e6
    most_cost, most_name = max(per_file, key=lambda x: x[0]) if per_file else (0.0, None)
    return {
        "total_tokens": total,
        "an_in": an_in,
        "an_out": an_out,
        "org_in": org_in,
        "org_out": org_out,
        "lead_in": lead_in,
        "lead_out": lead_out,
        "an_cost": an_cost,
        "org_cost": org_cost,
        "lead_cost": lead_cost,
        "total_cost": an_cost + org_cost + lead_cost,
        "most_name": most_name,
        "most_cost": most_cost,
    }


def test_estimate_formula_deterministic_and_peak_switch(tmp_path):
    cfg = make_config(tmp_path)
    sizes = [("a.txt", 300), ("b.txt", 1), ("c.txt", 12345)]
    files = [TranscriptFile(path=Path(tmp_path / name), name=name, size=size) for name, size in sizes]
    off = estimate_files(files, cfg, OFF_PEAK)
    exp = expected_estimate(sizes, cfg, OFF_PEAK)
    assert off["files"] == 3
    assert off["total_bytes"] == 300 + 1 + 12345
    assert off["pricing_period"] == "off-peak"
    assert off["approx_tokens"] == exp["total_tokens"] == 100 + 1 + 4115
    assert off["tokens"]["analyzer_in"] == pytest.approx(exp["an_in"])
    assert off["tokens"]["analyzer_out"] == pytest.approx(exp["an_out"])
    assert off["tokens"]["organizer_in"] == pytest.approx(exp["org_in"])
    assert off["tokens"]["organizer_out"] == pytest.approx(exp["org_out"])
    assert off["tokens"]["lead_in"] == 30000 + 300 * 3
    assert off["tokens"]["lead_out"] == 4000
    assert off["cost_usd"]["analyzers"] == pytest.approx(exp["an_cost"], abs=1e-5)
    assert off["cost_usd"]["organizer"] == pytest.approx(exp["org_cost"], abs=1e-5)
    assert off["cost_usd"]["lead"] == pytest.approx(exp["lead_cost"], abs=1e-5)
    assert off["cost_usd"]["total"] == pytest.approx(exp["total_cost"], abs=1e-5)
    assert off["most_expensive_file"]["name"] == "c.txt"
    assert off["most_expensive_file"]["cost_usd"] == pytest.approx(exp["most_cost"], abs=1e-5)
    assert off["budget_usd"] == 5.0
    assert off["within_budget"] is True
    # deterministic
    assert estimate_files(files, cfg, OFF_PEAK) == off

    # peak prices are exactly double off-peak prices -> total/role costs double
    peak = estimate_files(files, cfg, PEAK)
    assert peak["pricing_period"] == "peak"
    assert peak["cost_usd"]["total"] == pytest.approx(off["cost_usd"]["total"] * 2, rel=1e-5)
    assert peak["cost_usd"]["analyzers"] == pytest.approx(off["cost_usd"]["analyzers"] * 2, rel=1e-5)
    assert peak["cost_usd"]["organizer"] == pytest.approx(off["cost_usd"]["organizer"] * 2, rel=1e-5)
    assert peak["cost_usd"]["lead"] == pytest.approx(off["cost_usd"]["lead"] * 2, rel=1e-5)
    assert peak["tokens"] == off["tokens"]


def test_estimate_budget_flag_and_unknown_model_note(tmp_path):
    cfg = make_config(tmp_path, budget_usd=0.001)
    files = [TranscriptFile(path=Path(tmp_path / "a.txt"), name="a.txt", size=3000)]
    est = estimate_files(files, cfg, OFF_PEAK)
    assert est["within_budget"] is False
    lines = format_estimate_lines(est)
    assert any("EXCEEDS budget by $" in line for line in lines)
    assert lines[-1].startswith("Budget:") and "EXCEEDS budget by $" in lines[-1]
    assert any("approximate" in line.lower() for line in lines)

    import os

    old = os.environ.get("DREAMING_LEAD_MODEL")
    os.environ["DREAMING_LEAD_MODEL"] = "mystery-model"
    try:
        from dreaming.config import resolve_config

        cfg2 = resolve_config(
            cli={"budget_usd": "5"},
            environ={
                **TEST_MODEL_ENV,
                "DREAMING_API_KEY": TEST_API_KEY,
                "DREAMING_BASE_URL": "https://api.deepseek.com",
                "DREAMING_LEAD_MODEL": "mystery-model",
            },
            dotenv={},
            project_root=tmp_path,
        )
    finally:
        if old is None:
            os.environ.pop("DREAMING_LEAD_MODEL", None)
        else:
            os.environ["DREAMING_LEAD_MODEL"] = old
    est2 = estimate_files(files, cfg2, OFF_PEAK)
    assert est2["notes"] and any("mystery-model" in n for n in est2["notes"])
    assert any("note:" in line for line in format_estimate_lines(est2))


def test_example_transcripts_estimate_and_display(tmp_path):
    from dreaming.config import PROJECT_ROOT

    example = PROJECT_ROOT / "example_data" / "memory_distill" / "transcripts"
    files, _skipped = discover_transcripts(example)
    cfg = resolve_config_for_example(tmp_path)
    est = estimate_files(files, cfg, OFF_PEAK)
    assert est["files"] == 11
    assert est["total_bytes"] == 290222
    assert est["approx_tokens"] == 96743
    assert est["cost_usd"]["total"] == pytest.approx(0.143467, abs=1e-4)
    assert est["most_expensive_file"]["name"] == "04-off-by-an-hour.txt"
    assert est["most_expensive_file"]["cost_usd"] == pytest.approx(0.013318, abs=1e-4)
    lines = format_estimate_lines(est)
    assert lines[0] == "11 transcripts, 290 KB in all (about 96,743 tokens)."
    assert lines[1] == "Estimated cost (DeepSeek list price, off-peak): $0.14 total"
    assert lines[2] == (
        "  analyzers (deepseek-flash): $0.09 (most expensive file: 04-off-by-an-hour.txt $0.01)"
    )
    assert lines[3] == "  organizer (deepseek-flash): $0.03"
    assert lines[4] == "  lead (deepseek-v4-pro): $0.03"
    assert lines[5] == "Budget: $5.00 — within budget."
    out = io.StringIO()
    print_estimate(est, out)
    assert out.getvalue().splitlines() == lines


def resolve_config_for_example(tmp_path):
    from dreaming.config import resolve_config

    return resolve_config(
        cli={"budget_usd": "5"},
        environ={"DREAMING_API_KEY": TEST_API_KEY, "DREAMING_BASE_URL": "https://api.deepseek.com", **TEST_MODEL_ENV},
        dotenv={},
        project_root=tmp_path,
    )


def test_pre_run_budget_gate_blocks_before_creating_anything(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path, budget_usd=0.001)
    llm = ScriptedLLM([])
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    out, err = io.StringIO(), io.StringIO()
    code = Orchestrator(cfg, llm=llm, ledger=UsageLedger(0.001), thread_runner=runner, out=out, err=err).run()
    assert code == EXIT_BUDGET
    assert "Estimated cost" in out.getvalue()
    assert "EXCEEDS budget by" in out.getvalue()
    assert "budget" in err.getvalue().lower()
    assert "exceeds budget" in err.getvalue()
    assert not (tmp_path / "records").exists()
    assert not (tmp_path / "memory_store").exists()
    assert not (tmp_path / "memory_versions").exists()
    assert llm.calls == []
    assert runner.max_active == 0


def test_raise_budget_after_gate_runs_and_reports_estimate(tmp_path):
    paths = write_transcripts(tmp_path)
    cfg = make_config(tmp_path, budget_usd=5)
    script = build_script(paths, cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["01-alpha.txt", "02-beta.txt"])
    responses = happy_lead_responses(script, expected=2, processed=2, index_entries=2)
    code, llm, out, err = run_orch(cfg, responses, runner)
    assert code == EXIT_OK, err
    assert "Estimated cost (DeepSeek list price" in out
    assert "Estimated cost vs actual usage" in out
    rec = find_record_dir(tmp_path)
    report = json.loads((rec / "report.json").read_text())
    est = report["estimate"]
    for key in ("files", "total_bytes", "tokens", "cost_usd", "most_expensive_file", "pricing_period", "budget_usd", "within_budget"):
        assert key in est
    assert est["files"] == 2
    assert set(est["tokens"]) >= {"analyzer_in", "analyzer_out", "organizer_in", "organizer_out", "lead_in", "lead_out"}
    assert set(est["cost_usd"]) >= {"analyzers", "organizer", "lead", "total"}
    assert est["within_budget"] is True
    assert report["usage"]["total"]["estimated_cost_usd"] > 0
    md = (rec / "report.md").read_text()
    assert "## Pre-run cost estimate vs actual usage" in md
    assert "Actual cost" in md and "Estimated cost" in md
    assert "04-off-by-an-hour" not in md  # example name not from this tiny run


def test_estimate_subcommand_offline_no_side_effects(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    for env_name, model_name in TEST_MODEL_ENV.items():
        monkeypatch.setenv(env_name, model_name)
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    (transcripts / "01-a.txt").write_text("USER:\nhello\n", encoding="utf-8")
    mem_before = set(tmp_path.iterdir())
    code = cli.main(["estimate", "--transcripts", str(transcripts), "--budget-usd", "5"])
    assert code == 0
    out = capsys.readouterr().out
    assert "1 transcript," in out
    assert "Estimated cost (DeepSeek list price," in out
    assert "Budget: $5.00 — within budget." in out
    assert set(tmp_path.iterdir()) == mem_before
    assert not (tmp_path / "records").exists()
    assert not (tmp_path / "memory_store").exists()
    assert not (tmp_path / "memory_versions").exists()

    # over budget -> exit 4 (still no files)
    code = cli.main(["estimate", "--transcripts", str(transcripts), "--budget-usd", "0.001"])
    assert code == 4
    cap = capsys.readouterr()
    assert "EXCEEDS budget by" in cap.out
    assert "exceeds budget" in cap.err

    # missing transcripts dir -> exit 3
    code = cli.main(["estimate", "--transcripts", str(tmp_path / "missing")])
    assert code == 3
    assert "does not exist" in capsys.readouterr().err
    assert set(tmp_path.iterdir()) == mem_before


def test_run_estimate_programmatic_respects_budget(tmp_path):
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    (transcripts / "01-a.txt").write_text("USER:\nhello\n", encoding="utf-8")
    cfg = make_config(tmp_path, budget_usd=5)
    out = io.StringIO()
    assert run_estimate(cfg, out=out, err=io.StringIO(), now_fn=lambda: OFF_PEAK) == EXIT_OK
    assert "within budget" in out.getvalue()
    cfg_low = make_config(tmp_path, budget_usd=0.001)
    out2, err2 = io.StringIO(), io.StringIO()
    assert run_estimate(cfg_low, out=out2, err=err2, now_fn=lambda: OFF_PEAK) == EXIT_BUDGET
    assert "EXCEEDS" in out2.getvalue()
    assert "exceeds budget" in err2.getvalue()
    cfg_missing = make_config(tmp_path, transcripts=tmp_path / "missing")
    assert run_estimate(cfg_missing, out=io.StringIO(), err=io.StringIO()) == EXIT_INPUT


# ---------------------------------------------------------------------------
# F1 + D9: projected export estimate and `estimate --from`
# ---------------------------------------------------------------------------


def _write_cc_session(folder: Path, name: str, session_id: str, ts: str, text: str, *, thinking: str = ""):
    import os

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
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": thinking or "internal reasoning"},
                    {"type": "text", "text": "noted"},
                ],
            },
        },
    ]
    # A large internal row that is never exported (used to inflate the raw JSONL size).
    entries.append(
        {
            "type": "internal-request-dump",
            "isSidechain": False,
            "sessionId": session_id,
            "timestamp": ts,
            "uuid": "u3",
            "payload": {"blob": "x" * 10},
        }
    )
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    ts_epoch = datetime(2026, 12, 19, 10, 0, tzinfo=UTC).timestamp()
    os.utime(path, (ts_epoch, ts_epoch))
    return path


def test_estimate_from_claude_code_projects_exported_text_and_creates_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})
    for env_name, model_name in TEST_MODEL_ENV.items():
        monkeypatch.setenv(env_name, model_name)
    monkeypatch.setenv("DREAMING_NIGHTLY_STATE_FILE", str(tmp_path / "nightly-state.json"))
    src = tmp_path / "cc-source"
    # Large skipped thinking/internal content: raw JSONL is much bigger than the export.
    _write_cc_session(src, "s1.jsonl", "s1", "2026-12-19T10:00:00Z", "visible session one", thinking="z" * 200_000)
    _write_cc_session(src, "old.jsonl", "old", "2026-11-01T00:00:00Z", "old session")

    from dreaming.exporters.command import export_sessions, project_export_sessions

    projected = project_export_sessions(
        source_name="claude-code",
        source_path=src,
        since=datetime(2026, 12, 19, 0, 0, tzinfo=UTC),
        now=OFF_PEAK,
    )
    assert [p["session_id"] for p in projected] == ["s1"]
    projected_size = projected[0]["size"]
    raw_size = (src / "s1.jsonl").stat().st_size
    assert projected_size < raw_size / 10

    before = set(tmp_path.rglob("*"))
    code = cli.main(
        [
            "estimate",
            "--from",
            "claude-code",
            "--source",
            str(src),
            "--since",
            "2026-12-19T00:00:00Z",
            "--budget-usd",
            "5",
        ]
    )
    assert code == 0
    cap = capsys.readouterr()
    out = cap.out
    assert cap.err == ""
    assert "Estimate basis: projected exported transcripts" in out
    assert "Source: claude-code" in out
    assert "Nightly window since: 2026-12-19T00:00:00Z (source: cli)" in out
    assert f"1 transcript, {int(round(projected_size / 1000.0)):,} KB in all" in out
    assert "Budget: $5.00 — within budget." in out
    # Nothing was created anywhere (no export, records, memory, state).
    after = set(tmp_path.rglob("*"))
    assert after == before
    assert not (tmp_path / "records").exists()
    assert not (tmp_path / "memory_store").exists()
    assert not (tmp_path / "nightly-state.json").exists()

    # The projected size equals the real export's rendered file size (same adapter/renderer).
    out_dir = tmp_path / "real-export"
    manifest = export_sessions(
        source_name="claude-code",
        source_path=src,
        out_dir=out_dir,
        since=datetime(2026, 12, 19, 0, 0, tzinfo=UTC),
        now=OFF_PEAK,
    )
    exported_file = Path(manifest["exported"][0]["output"])
    assert exported_file.stat().st_size == projected_size
    actual_est = estimate_files(
        [TranscriptFile(path=exported_file, name=exported_file.name, size=exported_file.stat().st_size)],
        make_config(tmp_path),
        OFF_PEAK,
    )
    projected_est = estimate_files(
        [("s1.txt", projected_size)], make_config(tmp_path), OFF_PEAK, basis="projected_export"
    )
    assert actual_est["total_bytes"] == projected_est["total_bytes"] == projected_size
    assert actual_est["cost_usd"] == projected_est["cost_usd"]

    # --from estimate window uses nightly state last_run when --since is omitted.
    state_file = tmp_path / "nightly-state.json"
    state_file.write_text(
        json.dumps(
            {
                "schema": "dreaming.nightly_state/v1",
                "last_run": "2026-12-19T00:00:00Z",
                "last_status": "ok",
                "last_finished_at": "2026-12-19T00:00:00Z",
                "last_attempt_at": "2026-12-19T00:00:00Z",
                "last_exit_code": 0,
                "last_records_dir": None,
            }
        ),
        encoding="utf-8",
    )
    code = cli.main(["estimate", "--from", "claude-code", "--source", str(src), "--budget-usd", "5"])
    assert code == 0
    out_state = capsys.readouterr().out
    assert "Nightly window since: 2026-12-19T00:00:00Z (source: state)" in out_state
    assert "1 transcript," in out_state

    # Missing/unreadable state falls back to now - 24h (source: default_24h).
    state_file.unlink()
    code = cli.main(["estimate", "--from", "claude-code", "--source", str(src), "--budget-usd", "5"])
    assert code == 0
    out_default = capsys.readouterr().out
    assert "(source: default_24h)" in out_default

    # Budget over limit -> exit 4, still no files created.
    code = cli.main(
        [
            "estimate",
            "--from",
            "claude-code",
            "--source",
            str(src),
            "--since",
            "2026-12-19T00:00:00Z",
            "--budget-usd",
            "0.001",
        ]
    )
    assert code == 4
    cap = capsys.readouterr()
    assert "EXCEEDS budget by" in cap.out
    assert "exceeds budget" in cap.err
    assert set(tmp_path.rglob("*")) - {out_dir, *out_dir.rglob("*")} == before


def test_estimate_from_cli_errors_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})
    for env_name, model_name in TEST_MODEL_ENV.items():
        monkeypatch.setenv(env_name, model_name)
    monkeypatch.setenv("DREAMING_NIGHTLY_STATE_FILE", str(tmp_path / "missing-state.json"))
    src = tmp_path / "cc-source"
    _write_cc_session(src, "s1.jsonl", "s1", "2026-12-19T10:00:00Z", "hello")
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    (transcripts / "01-a.txt").write_text("USER:\nhi\n", encoding="utf-8")

    cases = [
        (["estimate", "--from", "claude-code"], 2, "together"),
        (["estimate", "--source", str(src)], 2, "together"),
        (
            [
                "estimate",
                "--from",
                "claude-code",
                "--source",
                str(src),
                "--transcripts",
                str(transcripts),
            ],
            2,
            "either --from/--source or --transcripts",
        ),
        (["estimate", "--from", "nope", "--source", str(src)], 2, "Unknown export source"),
        (["estimate", "--from", "claude-code", "--source", str(src), "--since", "bad"], 2, "invalid --since"),
        (
            ["estimate", "--from", "claude-code", "--source", str(src), "--settle-seconds", "-1"],
            2,
            "--settle-seconds",
        ),
        (
            ["estimate", "--from", "claude-code", "--source", str(tmp_path / "missing")],
            3,
            "does not exist",
        ),
    ]
    for argv, expected_code, needle in cases:
        code = cli.main(argv)
        assert code == expected_code, (argv, code)
        assert needle in capsys.readouterr().err
    # No files/dirs were created by any of the failing invocations.
    assert not (tmp_path / "missing-state.json").exists()
    assert not (tmp_path / "records").exists()
