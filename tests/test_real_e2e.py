"""Real DeepSeek end-to-end test (marked ``real``; skipped by default).

Run with:
    DREAMING_REAL_E2E=1 DEEPSEEK_API_KEY=... python3 -m pytest -m real tests/test_real_e2e.py

It runs the real CLI on two small vendored transcripts into temporary directories so the
default test suite never spends money or touches the network.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "example_data" / "memory_distill" / "transcripts"


@pytest.mark.real
def test_real_cli_two_transcripts(tmp_path):
    if os.environ.get("DREAMING_REAL_E2E") != "1":
        pytest.skip("real e2e disabled (set DREAMING_REAL_E2E=1 and DEEPSEEK_API_KEY)")
    if not os.environ.get("DEEPSEEK_API_KEY"):
        pytest.skip("DEEPSEEK_API_KEY is not set")

    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    for name in ("06-ci-data-dir.txt", "08-new-station.txt"):
        shutil.copy2(EXAMPLE / name, transcripts / name)
    memory = tmp_path / "memory_store"
    records = tmp_path / "records"

    env = dict(os.environ)
    cmd = [
        sys.executable,
        str(ROOT / "run_dream.py"),
        "--transcripts",
        str(transcripts),
        "--memory-dir",
        str(memory),
        "--records-dir",
        str(records),
        "--group-size",
        "5",
        "--max-concurrency",
        "2",
        "--budget-usd",
        "1.0",
    ]
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=20 * 60)
    assert proc.returncode == 0, proc.stdout[-2000:] + "\n" + proc.stderr[-2000:]

    report_dirs = [p for p in records.iterdir() if p.is_dir()]
    assert len(report_dirs) == 1
    report = json.loads((report_dirs[0] / "report.json").read_text())
    assert report["status"] == "success"
    assert report["lead"]["report"]["inputs_processed"] == 2
    assert report["reconciliation"]["analyzed_count"] == 2
    assert report["reconciliation"]["consistent"] is True
    assert report["organizer"]["ok"] is True
    assert report["engine"]["max_concurrency_observed"] <= 2
    assert "groups of about 5" in (report_dirs[0] / "work_request.txt").read_text()
    assert (memory / "_index.md").exists()
    index_entries = report["memory"]["index_entries_actual"]
    assert index_entries is not None and index_entries >= 1
    # the API key never appears in records or memory
    key = os.environ["DEEPSEEK_API_KEY"]
    for path in list(report_dirs[0].rglob("*")) + list(memory.rglob("*")):
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            assert key not in text
