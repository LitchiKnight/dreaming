import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from helpers import make_config  # noqa: E402

_REAL_HOME = Path(os.path.expanduser("~"))
_REAL_PROJECT_ROOT = ROOT
_TEST_HISTORY_REASONS = {
    "use either --from/--source or --transcripts, not both.",
    "--from and --source must be given together.",
    "Unknown export source 'nope'; available sources: claude-code.",
}
_TEST_TEXT_MARKERS = (
    "pytest-of-",
    "use either --from/--source or --transcripts, not both.",
    "--from and --source must be given together.",
    "Unknown export source 'nope'",
)


def _looks_like_test_history_entry(obj: dict) -> bool:
    reason = str(obj.get("reason") or "")
    records_dir = str(obj.get("records_dir") or "")
    if "pytest-of-" in reason or "pytest-of-" in records_dir:
        return True
    if obj.get("status") == "failed" and reason in _TEST_HISTORY_REASONS:
        return True
    if (
        obj.get("status") == "failed"
        and obj.get("exit_code") == 2
        and obj.get("records_dir") is None
        and reason.startswith("Nightly state file ")
        and "/T/pytest-" in reason
    ):
        return True
    return False


@pytest.fixture(scope="session", autouse=True)
def _assert_no_test_artifacts_in_real_paths():
    """Regression guard: no pytest run may leave artifacts in real default paths.

    Runs after the whole session (HOME/env isolation is restored by then) and
    only looks for unambiguous test signatures (pytest temp paths or the exact
    nightly test error messages), so concurrent real deployment writes do not
    cause false positives.
    """
    yield
    problems: list[str] = []
    real_history = _REAL_HOME / ".cache" / "dreaming" / "nightly_history.jsonl"
    if real_history.exists():
        try:
            text = real_history.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and _looks_like_test_history_entry(obj):
                problems.append(
                    f"real nightly history has a test entry (ts={obj.get('ts')!r}, "
                    f"reason={str(obj.get('reason') or '')[:80]!r})"
                )
    real_logs = _REAL_HOME / ".cache" / "dreaming" / "nightly"
    if real_logs.is_dir():
        for log_path in sorted(real_logs.glob("*.log")):
            if log_path.name in ("cron.log", "launchd.err.log", "launchd.out.log"):
                continue
            try:
                log_text = log_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "pytest-of-" in log_text:
                problems.append(f"real nightly log contains a pytest temp path: {log_path}")
    real_usage = _REAL_HOME / ".cache" / "dreaming" / "memory_usage.json"
    if real_usage.exists():
        try:
            usage_text = real_usage.read_text(encoding="utf-8", errors="replace")
        except OSError:
            usage_text = ""
        if "pytest-of-" in usage_text:
            problems.append(
                f"real memory_usage.json contains a pytest temp path: {real_usage}"
            )
    real_context_state = _REAL_HOME / ".cache" / "dreaming" / "context_refresh.json"
    if real_context_state.exists():
        try:
            context_text = real_context_state.read_text(encoding="utf-8", errors="replace")
        except OSError:
            context_text = ""
        if "pytest-of-" in context_text:
            problems.append(
                f"real context_refresh.json contains a pytest temp path: {real_context_state}"
            )
    real_dashboard = _REAL_PROJECT_ROOT / "records" / "dashboard.html"
    if real_dashboard.exists():
        try:
            dashboard_text = real_dashboard.read_text(encoding="utf-8", errors="replace")
        except OSError:
            dashboard_text = ""
        for marker in _TEST_TEXT_MARKERS:
            if marker in dashboard_text:
                problems.append(
                    f"real dashboard contains a test marker ({marker!r}): {real_dashboard}"
                )
                break
    real_records = _REAL_PROJECT_ROOT / "records"
    if real_records.is_dir():
        for child in sorted(real_records.iterdir()):
            if not child.is_dir():
                continue
            run_config = child / "run_config.json"
            if not run_config.is_file():
                continue
            try:
                config_text = run_config.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "pytest-of-" in config_text:
                problems.append(f"real records dir came from pytest: {child}")
    if problems:
        raise AssertionError(
            "test isolation guard failed:\n  - " + "\n  - ".join(problems)
        )


@pytest.fixture
def cfg_factory(tmp_path):
    def factory(**overrides):
        return make_config(tmp_path, **overrides)

    return factory


@pytest.fixture(autouse=True)
def _isolate_dreaming_paths(tmp_path, monkeypatch):
    """Isolate every default runtime path under ``tmp_path`` for each test.

    Tests must never read or write the real deployment state: default paths such as
    ``~/.cache/dreaming/nightly_history.jsonl``, ``nightly.json``, ``nightly/*.log``
    and the project-root ``records/``, ``memory_store/``, ``memory_versions/`` and
    ``records/dashboard.html`` are redirected to temporary locations here.  Tests
    that pass explicit ``--*-dir``/``--*-file`` flags (or build Config via
    ``helpers.make_config``) are unaffected and stay isolated as well.
    """
    home = tmp_path / "home"
    cache_dir = home / ".cache" / "dreaming"
    home.mkdir(parents=True, exist_ok=True)
    isolated_root = tmp_path / "isolated"
    env_defaults = {
        "HOME": home,
        "XDG_CACHE_HOME": home / ".cache",
        "DREAMING_RECORDS_DIR": isolated_root / "records",
        "DREAMING_MEMORY_DIR": isolated_root / "memory_store",
        "DREAMING_VERSIONS_DIR": isolated_root / "memory_versions",
        "DREAMING_DASHBOARD_HTML": isolated_root / "records" / "dashboard.html",
        "DREAMING_NIGHTLY_STATE_FILE": cache_dir / "nightly.json",
        "DREAMING_NIGHTLY_LOG_DIR": cache_dir / "nightly",
        "DREAMING_NIGHTLY_HISTORY_FILE": cache_dir / "nightly_history.jsonl",
        "DREAMING_USAGE_STATS_FILE": cache_dir / "memory_usage.json",
        "DREAMING_CONTEXT_STATE_FILE": cache_dir / "context_refresh.json",
        "DREAMING_CONTEXT_RANKING": "enabled",
        "DREAMING_CONTEXT_MAX_ENTRIES": "5",
    }
    for key, value in env_defaults.items():
        monkeypatch.setenv(key, str(value))


@pytest.fixture
def transcripts_dir(tmp_path):
    d = tmp_path / "transcripts"
    d.mkdir()
    return d
