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
