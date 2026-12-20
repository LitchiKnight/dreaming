"""Regression tests for the autouse path-isolation fixture in conftest.py."""

from __future__ import annotations

import os
from pathlib import Path

from dreaming.config import PROJECT_ROOT, resolve_config


def _under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def test_autouse_fixture_isolates_home_and_default_paths(tmp_path):
    # HOME itself is redirected so ~/.cache/dreaming/* defaults stay in tmp_path.
    assert Path.home() == tmp_path / "home"

    # Defaults resolved from the environment (as cli.main does) stay in tmp_path.
    env = dict(os.environ)
    env["DREAMING_API_KEY"] = "sk-test-isolation"
    env["DREAMING_BASE_URL"] = "https://api.deepseek.com"
    env["DREAMING_LEAD_MODEL"] = "deepseek-v4-pro"
    env["DREAMING_ANALYZER_MODEL"] = "deepseek-flash"
    env["DREAMING_ORGANIZER_MODEL"] = "deepseek-flash"
    env["DREAMING_READER_MODEL"] = "deepseek-flash"
    cfg = resolve_config(cli={}, environ=env, dotenv={})
    for name in (
        "records_dir",
        "memory_dir",
        "versions_dir",
        "nightly_state_file",
        "nightly_log_dir",
        "nightly_history_file",
        "usage_stats_file",
        "context_state_file",
        "dashboard_html",
    ):
        value = getattr(cfg, name)
        assert _under(value, tmp_path), (name, value)

    # None of the defaults point at the real workspace deployment directories.
    assert not _under(cfg.records_dir, PROJECT_ROOT)
    assert not _under(cfg.memory_dir, PROJECT_ROOT)
    assert not _under(cfg.versions_dir, PROJECT_ROOT)
    assert not _under(cfg.dashboard_html, PROJECT_ROOT)
    assert cfg.records_dir != PROJECT_ROOT / "records"
    assert cfg.dashboard_html != PROJECT_ROOT / "records" / "dashboard.html"
    assert cfg.sources["usage_stats_file"] == "env"
    assert cfg.sources["context_ranking"] == "env"
    assert cfg.context_ranking == "enabled"
    assert cfg.sources["context_max_entries"] == "env"
    assert cfg.context_max_entries == 5


def test_helpers_make_config_isolates_every_runtime_path(tmp_path):
    from helpers import make_config

    cfg = make_config(tmp_path)
    for name in (
        "records_dir",
        "memory_dir",
        "versions_dir",
        "nightly_state_file",
        "nightly_log_dir",
        "nightly_history_file",
        "usage_stats_file",
        "context_state_file",
        "dashboard_html",
    ):
        value = getattr(cfg, name)
        assert _under(value, tmp_path), (name, value)
