"""Tests for the offline ``usage`` subcommand and A (usage frequency) extraction."""

from __future__ import annotations

import io
import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dreaming import cli
from dreaming.config import ConfigError, resolve_config
from dreaming.fsutil import iso_utc
from dreaming.usage import (
    DEFAULT_SOURCE_DISPLAY,
    SCHEMA,
    collect_usage,
    load_usage_stats,
    run_usage,
)

from helpers import TEST_MODEL_ENV, make_config

NOW = datetime(2026, 12, 20, 16, 0, 0, tzinfo=UTC)
DAY = 86400.0


def make_memory(tmp_path, slugs=("alpha", "beta", "gamma", "delta")):
    mem = tmp_path / "memory_store"
    mem.mkdir(parents=True, exist_ok=True)
    lines = ["# Memory index", "", "## Topics"]
    for slug in slugs:
        lines.append(f"- [[{slug}]] — {slug} description")
        (mem / f"{slug}.md").write_text(
            f"---\nname: {slug}\ndescription: {slug} desc\n---\n\n{slug} body\n",
            encoding="utf-8",
        )
    (mem / "_index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return mem


def line(etype, content, ts=None, **extra):
    obj = {"type": etype, "message": {"role": etype, "content": content}}
    if ts is not None:
        obj["timestamp"] = iso_utc(ts)
    obj.update(extra)
    return json.dumps(obj)


def tool_use(name, tool_input, ts=None):
    return line(
        "assistant",
        [{"type": "tool_use", "id": "t1", "name": name, "input": tool_input}],
        ts,
    )


def write_session(source, relpath, lines):
    path = source / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def cfg_for(tmp_path, mem, stats):
    return make_config(tmp_path, memory_dir=mem, usage_stats_file=stats)


def test_usage_extracts_weights_dedup_and_ignores_unknown_slugs(tmp_path):
    mem = make_memory(tmp_path)
    # memory file whose frontmatter name matches epsilon (filename does not)
    (mem / "renamed.md").write_text(
        "---\nname: epsilon\ndescription: e\n---\n\ne\n", encoding="utf-8"
    )
    index = (mem / "_index.md").read_text(encoding="utf-8") + "- [[epsilon]] — epsilon description\n"
    (mem / "_index.md").write_text(index, encoding="utf-8")

    source = tmp_path / "projects"
    t1, t2 = NOW - timedelta(days=1), NOW - timedelta(days=2)
    write_session(
        source,
        "p1/s1.jsonl",
        [
            tool_use("Read", {"file_path": str(mem / "alpha.md")}, t1),
            tool_use("Read", {"file_path": str(mem / "alpha.md")}, t1),  # same session: once
            line("assistant", [{"type": "text", "text": "notes see [[beta]] SECRET_MARKER_A"}], t1),
            tool_use("Grep", {"pattern": "gamma", "path": str(mem)}, t1),
            tool_use("Glob", {"pattern": "*delta*.md", "path": str(mem)}, t1),
            line("assistant", [{"type": "text", "text": "[[not-in-index]] SECRET_MARKER_B"}], t1),
        ],
    )
    write_session(
        source,
        "p2/s2.jsonl",
        [
            line("user", "user mentions [[beta]] SECRET_MARKER_C", t2),
            tool_use("Grep", {"pattern": "[[gamma]]", "path": str(mem)}, t2),
        ],
    )
    write_session(
        source,
        "p2/nested/deep/s3.jsonl",
        [tool_use("Read", {"file_path": str(mem / "renamed.md")}, NOW)],
    )

    stats_path = tmp_path / "cache" / "usage.json"
    cfg = cfg_for(tmp_path, mem, stats_path)
    out, err = io.StringIO(), io.StringIO()
    code = run_usage(cfg, source=source, out_path=stats_path, now=NOW, out=out, err=err)
    assert code == 0
    assert err.getvalue() == ""

    raw = stats_path.read_text(encoding="utf-8")
    for marker in ("SECRET_MARKER_A", "SECRET_MARKER_B", "SECRET_MARKER_C"):
        assert marker not in raw
        assert marker not in out.getvalue()
    data = json.loads(raw)
    assert data["schema"] == SCHEMA
    assert data["generated_at"] == iso_utc(NOW)
    assert data["window_days"] == 30
    assert data["half_life_days"] == 30
    assert data["source"] == str(source)
    assert data["warnings"] == []
    entries = data["entries"]
    assert set(entries) == {"alpha", "beta", "gamma", "delta", "epsilon"}

    decay1 = 0.5 ** (1 / 30)
    decay2 = 0.5 ** (2 / 30)
    assert entries["alpha"]["sessions"] == 1
    assert entries["alpha"]["weighted"] == pytest.approx(3 * decay1)
    assert entries["alpha"]["last_used"] == iso_utc(t1)
    assert entries["beta"]["sessions"] == 2
    assert entries["beta"]["weighted"] == pytest.approx(1 * decay1 + 1 * decay2)
    assert entries["beta"]["last_used"] == iso_utc(t1)
    assert entries["gamma"]["sessions"] == 2
    assert entries["gamma"]["weighted"] == pytest.approx(2 * decay1 + 2 * decay2)
    # Glob pattern "*delta*.md" explicitly contains delta; Read must be a memory .md file
    assert entries["delta"]["sessions"] == 1
    assert entries["delta"]["weighted"] == pytest.approx(2 * decay1)
    assert entries["epsilon"]["sessions"] == 1
    assert entries["epsilon"]["weighted"] == pytest.approx(3.0)

    summary = out.getvalue()
    assert "Scanned 3 session files" in summary
    assert "skipped 0 malformed JSON lines" in summary
    assert "5 slugs with usage" in summary
    assert "Top slugs:" in summary
    assert "alpha: sessions=1 weighted=" in summary
    assert str(stats_path) in summary
    assert stat.S_IMODE(stats_path.stat().st_mode) == 0o600


def test_usage_excludes_system_reminder_attachment_and_tool_result(tmp_path):
    mem = make_memory(tmp_path)
    source = tmp_path / "projects"
    write_session(
        source,
        "s.jsonl",
        [
            line(
                "user",
                "<system-reminder>injected [[alpha]] memory_store/alpha.md</system-reminder>",
                NOW,
            ),
            json.dumps({
                "type": "attachment",
                "timestamp": iso_utc(NOW),
                "message": {"role": "user", "content": "[[beta]] attachment text"},
            }),
            line(
                "user",
                [{"type": "tool_result", "tool_use_id": "t1", "content": "[[gamma]] memory_store/gamma.md"}],
                NOW,
            ),
            line(
                "user",
                [{"type": "text", "text": "plain text outside reminder [[delta]]"}],
                NOW,
            ),
        ],
    )
    stats_path = tmp_path / "usage.json"
    cfg = cfg_for(tmp_path, mem, stats_path)
    out, err = io.StringIO(), io.StringIO()
    assert run_usage(cfg, source=source, out_path=stats_path, now=NOW, out=out, err=err) == 0
    data = json.loads(stats_path.read_text(encoding="utf-8"))
    assert set(data["entries"]) == {"delta"}
    assert data["entries"]["delta"]["sessions"] == 1
    assert data["entries"]["delta"]["weighted"] == pytest.approx(1.0)


def test_usage_search_requires_memory_path_and_explicit_slug(tmp_path):
    mem = make_memory(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    source = tmp_path / "projects"
    write_session(
        source,
        "s.jsonl",
        [
            tool_use("Grep", {"pattern": "alpha", "path": str(outside)}, NOW),
            tool_use("Grep", {"pattern": "unrelated", "path": str(mem)}, NOW),
            tool_use("Grep", {"pattern": "alpha-two", "path": str(mem)}, NOW),
            tool_use("Glob", {"pattern": "[[beta]]", "path": str(mem)}, NOW),
            tool_use("Glob", {"pattern": "alpha"}, NOW),  # no path -> not memory_dir
            tool_use("Read", {"file_path": str(mem / "alpha.txt")}, NOW),  # not .md
            tool_use("Read", {"file_path": str(mem / "_index.md")}, NOW),
        ],
    )
    stats_path = tmp_path / "usage.json"
    cfg = cfg_for(tmp_path, mem, stats_path)
    out, err = io.StringIO(), io.StringIO()
    assert run_usage(cfg, source=source, out_path=stats_path, now=NOW, out=out, err=err) == 0
    data = json.loads(stats_path.read_text(encoding="utf-8"))
    assert set(data["entries"]) == {"beta"}
    assert data["entries"]["beta"]["weighted"] == pytest.approx(2.0)


def test_usage_read_matches_frontmatter_name_and_missing_target(tmp_path):
    mem = make_memory(tmp_path, slugs=("alpha", "beta"))
    # file filename does not match slug, frontmatter name does
    (mem / "notes.md").write_text(
        "---\nname: beta\ndescription: b\n---\n\nbody\n", encoding="utf-8"
    )
    source = tmp_path / "projects"
    write_session(
        source,
        "s.jsonl",
        [
            tool_use("Read", {"file_path": str(mem / "notes.md")}, NOW),
            tool_use("Read", {"file_path": str(mem / "missing-slug.md")}, NOW),
            tool_use("Read", {"file_path": str(tmp_path / "elsewhere" / "alpha.md")}, NOW),
        ],
    )
    stats_path = tmp_path / "usage.json"
    cfg = cfg_for(tmp_path, mem, stats_path)
    assert run_usage(
        cfg, source=source, out_path=stats_path, now=NOW, out=io.StringIO(), err=io.StringIO()
    ) == 0
    data = json.loads(stats_path.read_text(encoding="utf-8"))
    assert set(data["entries"]) == {"beta"}
    assert data["entries"]["beta"]["weighted"] == pytest.approx(3.0)


def test_usage_window_decay_last_session_time_and_mtime_fallback(tmp_path):
    mem = make_memory(tmp_path)
    source = tmp_path / "projects"
    write_session(
        source,
        "now.jsonl",
        [tool_use("Read", {"file_path": str(mem / "alpha.md")}, NOW)],
    )
    # session time is the LAST valid record timestamp (30 days ago -> boundary included)
    write_session(
        source,
        "thirty.jsonl",
        [
            tool_use("Read", {"file_path": str(mem / "beta.md")}, NOW - timedelta(days=31)),
            tool_use("Read", {"file_path": str(mem / "beta.md")}, NOW - timedelta(days=30)),
        ],
    )
    write_session(
        source,
        "old.jsonl",
        [tool_use("Read", {"file_path": str(mem / "gamma.md")}, NOW - timedelta(days=31))],
    )
    mtime_session = NOW - timedelta(days=10)
    mtime_path = write_session(
        source,
        "mtime.jsonl",
        [tool_use("Read", {"file_path": str(mem / "delta.md")})],
    )
    os.utime(mtime_path, (mtime_session.timestamp(), mtime_session.timestamp()))

    stats_path = tmp_path / "usage.json"
    cfg = cfg_for(tmp_path, mem, stats_path)
    out, err = io.StringIO(), io.StringIO()
    assert run_usage(cfg, source=source, out_path=stats_path, now=NOW, out=out, err=err) == 0
    data = json.loads(stats_path.read_text(encoding="utf-8"))
    entries = data["entries"]
    assert set(entries) == {"alpha", "beta", "delta"}
    assert entries["alpha"]["weighted"] == pytest.approx(3.0)
    assert entries["beta"]["weighted"] == pytest.approx(3 * (0.5 ** (30 / 30)))
    assert entries["delta"]["weighted"] == pytest.approx(3 * (0.5 ** (10 / 30)))
    assert entries["delta"]["last_used"] == iso_utc(mtime_session)

    # wider window includes the 31-day-old session and records --window-days
    stats_wide = tmp_path / "usage_wide.json"
    assert run_usage(
        cfg,
        source=source,
        window_days=365,
        out_path=stats_wide,
        now=NOW,
        out=io.StringIO(),
        err=io.StringIO(),
    ) == 0
    wide = json.loads(stats_wide.read_text(encoding="utf-8"))
    assert wide["window_days"] == 365
    assert "gamma" in wide["entries"]
    assert wide["entries"]["gamma"]["weighted"] == pytest.approx(
        3 * (0.5 ** (31 / 30))
    )


def test_usage_bad_json_lines_skipped_and_counted(tmp_path):
    mem = make_memory(tmp_path)
    source = tmp_path / "projects"
    write_session(
        source,
        "s.jsonl",
        [
            tool_use("Read", {"file_path": str(mem / "alpha.md")}, NOW),
            "{broken json line",
            "another broken line",
            "",
            tool_use("Grep", {"pattern": "beta", "path": str(mem)}, NOW),
        ],
    )
    stats_path = tmp_path / "usage.json"
    cfg = cfg_for(tmp_path, mem, stats_path)
    out, err = io.StringIO(), io.StringIO()
    assert run_usage(cfg, source=source, out_path=stats_path, now=NOW, out=out, err=err) == 0
    data = json.loads(stats_path.read_text(encoding="utf-8"))
    assert data["warnings"] == ["2 malformed JSON lines skipped"]
    assert "skipped 2 malformed JSON lines" in out.getvalue()
    assert set(data["entries"]) == {"alpha", "beta"}


def test_usage_stats_file_out_override_and_load_validation(tmp_path):
    mem = make_memory(tmp_path)
    source = tmp_path / "projects"
    write_session(
        source,
        "s.jsonl",
        [tool_use("Read", {"file_path": str(mem / "alpha.md")}, NOW)],
    )
    configured = tmp_path / "configured" / "usage.json"
    out_file = tmp_path / "custom" / "nested" / "stats.json"
    cfg = cfg_for(tmp_path, mem, configured)
    err = io.StringIO()
    assert run_usage(
        cfg,
        source=source,
        out_path=out_file,
        now=NOW,
        out=io.StringIO(),
        err=err,
    ) == 0
    assert out_file.exists()
    assert not configured.exists()
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["schema"] == SCHEMA
    weighted, corrupt = load_usage_stats(out_file)
    assert corrupt is False
    assert weighted == pytest.approx({"alpha": 3.0})
    assert load_usage_stats(tmp_path / "missing.json") == (None, False)
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    assert load_usage_stats(bad) == (None, True)
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"schema": "x", "entries": {}}), encoding="utf-8")
    assert load_usage_stats(wrong) == (None, True)


def test_usage_cli_flags_and_exit_codes(tmp_path, monkeypatch, capsys):
    mem = make_memory(tmp_path)
    source = tmp_path / "projects"
    write_session(
        source,
        "nested/s.jsonl",
        [tool_use("Read", {"file_path": str(mem / "alpha.md")}, NOW)],
    )
    monkeypatch.setenv("DREAMING_MEMORY_DIR", str(mem))
    configured = tmp_path / "configured.json"
    monkeypatch.setenv("DREAMING_USAGE_STATS_FILE", str(configured))
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})

    out_file = tmp_path / "out" / "usage.json"
    code = cli.main([
        "usage",
        "--source", str(source),
        "--window-days", "365",
        "--out", str(out_file),
    ])
    assert code == 0
    cap = capsys.readouterr()
    assert "1 slugs with usage" in cap.out
    assert "alpha: sessions=1" in cap.out
    assert str(out_file) in cap.out
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["window_days"] == 365
    assert data["source"] == str(source)
    assert not configured.exists()

    # missing source directory -> exit 3
    code = cli.main(["usage", "--source", str(tmp_path / "nope"), "--out", str(tmp_path / "x.json")])
    assert code == 3
    assert "does not exist" in capsys.readouterr().err
    assert not (tmp_path / "x.json").exists()

    # missing memory index -> exit 3
    empty_mem = tmp_path / "empty_mem"
    empty_mem.mkdir()
    monkeypatch.setenv("DREAMING_MEMORY_DIR", str(empty_mem))
    code = cli.main(["usage", "--source", str(source), "--out", str(tmp_path / "x.json")])
    assert code == 3
    assert "_index.md" in capsys.readouterr().err
    assert not (tmp_path / "x.json").exists()
    monkeypatch.setenv("DREAMING_MEMORY_DIR", str(mem))

    # write failure (out is a directory) -> exit 1
    as_dir = tmp_path / "as_dir"
    as_dir.mkdir()
    code = cli.main(["usage", "--source", str(source), "--out", str(as_dir)])
    assert code == 1
    assert "could not write" in capsys.readouterr().err

    # invalid --window-days -> exit 2
    for bad_value in ("0", "366", "abc"):
        code = cli.main([
            "usage",
            "--source", str(source),
            "--window-days", bad_value,
            "--out", str(tmp_path / "bad.json"),
        ])
        assert code == 2
        assert capsys.readouterr().err
        assert not (tmp_path / "bad.json").exists()


def test_usage_default_source_missing_exits_3_under_isolated_home(tmp_path):
    mem = make_memory(tmp_path)
    cfg = cfg_for(tmp_path, mem, tmp_path / "usage.json")
    out, err = io.StringIO(), io.StringIO()
    code = run_usage(cfg, out_path=tmp_path / "usage.json", now=NOW, out=out, err=err)
    assert code == 3
    assert "source directory does not exist" in err.getvalue()
    assert str(Path.home() / ".claude" / "projects") in err.getvalue()
    assert out.getvalue() == ""
    assert not (tmp_path / "usage.json").exists()
    # default display constant is the documented tilde path
    assert DEFAULT_SOURCE_DISPLAY == "~/.claude/projects"


def test_usage_stats_file_config_default_and_cli_source_validation(tmp_path):
    env = {
        "DREAMING_API_KEY": "sk-test",
        "DREAMING_BASE_URL": "https://api.example.com",
        **TEST_MODEL_ENV,
    }
    cfg = resolve_config(
        cli={}, environ=env, dotenv={}, project_root=tmp_path, require_api_key=False
    )
    assert cfg.usage_stats_file == (Path.home() / ".cache" / "dreaming" / "memory_usage.json")
    assert cfg.sources["usage_stats_file"] == "default"

    cfg_env = resolve_config(
        cli={},
        environ={**env, "DREAMING_USAGE_STATS_FILE": "custom/usage.json"},
        dotenv={},
        project_root=tmp_path,
        require_api_key=False,
    )
    assert cfg_env.usage_stats_file == (tmp_path / "custom" / "usage.json")
    assert cfg_env.sources["usage_stats_file"] == "env"

    with pytest.raises(ConfigError) as info:
        resolve_config(
            cli={},
            environ={**env, "DREAMING_USAGE_STATS_FILE": "   "},
            dotenv={},
            project_root=tmp_path,
            require_api_key=False,
        )
    assert "DREAMING_USAGE_STATS_FILE" in "\n".join(info.value.errors)


def test_collect_usage_only_current_index_slugs(tmp_path):
    mem = make_memory(tmp_path, slugs=("alpha",))
    source = tmp_path / "projects"
    write_session(
        source,
        "s.jsonl",
        [
            tool_use("Read", {"file_path": str(mem / "beta.md")}, NOW),
            tool_use("Grep", {"pattern": "beta", "path": str(mem)}, NOW),
            line("assistant", [{"type": "text", "text": "[[beta]]"}], NOW),
        ],
    )
    result = collect_usage(source, mem, ["alpha"], window_days=30, now=NOW)
    assert result.entries == {}
    assert result.scanned_files == 1
