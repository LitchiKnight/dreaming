import json
import re
from pathlib import Path

import pytest

from dreaming import cli
from dreaming.config import (
    CONFIG_SPECS,
    PROJECT_ROOT,
    ConfigError,
    parse_dotenv_text,
    redact_secret,
    resolve_config,
)
from helpers import TEST_API_KEY, TEST_MODEL_ENV, make_config

DOCS = PROJECT_ROOT / "docs" / "configuration.md"
ENV_EXAMPLE = PROJECT_ROOT / ".env.example"


def _resolve(tmp_path, cli=None, environ=None, dotenv=None):
    return resolve_config(
        cli=cli or {},
        environ=environ
        if environ is not None
        else {"DREAMING_API_KEY": TEST_API_KEY, "DREAMING_BASE_URL": "https://api.example.com", **TEST_MODEL_ENV},
        dotenv=dotenv or {},
        project_root=tmp_path,
    )


def test_defaults(tmp_path):
    cfg = _resolve(
        tmp_path,
        environ={"DREAMING_API_KEY": TEST_API_KEY, "DREAMING_BASE_URL": "https://api.example.com", **TEST_MODEL_ENV},
    )
    assert cfg.base_url == "https://api.example.com"
    assert cfg.transcripts == (tmp_path / "example_data/memory_distill/transcripts").resolve()
    assert cfg.memory_dir == (tmp_path / "memory_store").resolve()
    assert cfg.records_dir == (tmp_path / "records").resolve()
    assert cfg.lead_model == "deepseek-v4-pro"
    assert cfg.analyzer_model == "deepseek-flash"
    assert cfg.organizer_model == "deepseek-flash"
    assert cfg.max_concurrency == 64
    assert cfg.group_size == 20
    assert cfg.run_timeout_minutes == 180
    assert cfg.budget_usd == 5.0
    assert cfg.thinking == "enabled"
    assert cfg.context_max_entries == 5
    assert cfg.context_ranking == "enabled"
    assert cfg.usage_stats_file == (Path.home() / ".cache" / "dreaming" / "memory_usage.json")
    assert cfg.reader_model == "deepseek-flash"
    assert cfg.reader_max_turns == 12
    assert cfg.nightly_state_file == (Path.home() / ".cache" / "dreaming" / "nightly.json")
    assert cfg.nightly_log_dir == (Path.home() / ".cache" / "dreaming" / "nightly")
    assert cfg.versions_dir == (tmp_path / "memory_versions").resolve()
    assert cfg.version_retention_days == 30
    assert all(
        source == "default"
        for key, source in cfg.sources.items()
        if key not in ("api_key", "base_url", "lead_model", "analyzer_model", "organizer_model", "reader_model")
    )
    assert cfg.sources["api_key"] == "env"
    assert cfg.sources["base_url"] == "env"
    for model_key in ("lead_model", "analyzer_model", "organizer_model", "reader_model"):
        assert cfg.sources[model_key] == "env"


def test_base_url_is_required_with_no_default(tmp_path):
    with pytest.raises(ConfigError) as info:
        _resolve(tmp_path, environ={"DREAMING_API_KEY": TEST_API_KEY})
    text = "\n".join(info.value.errors)
    assert "base_url" in text and "--base-url" in text and "DREAMING_BASE_URL" in text

    # Offline commands (require_api_key=False) do not need a base_url.
    cfg = resolve_config(
        cli={},
        environ={"DREAMING_API_KEY": TEST_API_KEY},
        dotenv={},
        project_root=tmp_path,
        require_api_key=False,
    )
    assert cfg.base_url is None
    assert cfg.sources["base_url"] == "default"
    assert cfg.display_dict()["base_url"] == "<unset>"
    assert cfg.display_dict()["lead_model"] == "<unset>"
    assert cfg.lead_model is None and cfg.sources["lead_model"] == "default"


def test_models_are_required_with_no_default(tmp_path):
    with pytest.raises(ConfigError) as info:
        _resolve(
            tmp_path,
            environ={"DREAMING_API_KEY": TEST_API_KEY, "DREAMING_BASE_URL": "https://api.deepseek.com"},
        )
    joined = "\n".join(info.value.errors)
    for env_name in ("DREAMING_LEAD_MODEL", "DREAMING_ANALYZER_MODEL", "DREAMING_ORGANIZER_MODEL", "DREAMING_READER_MODEL"):
        assert env_name in joined
    assert len(info.value.errors) == 4


def test_precedence_cli_env_dotenv_default(tmp_path):
    environ = {
        "DREAMING_API_KEY": TEST_API_KEY,
        "DREAMING_BASE_URL": "https://api.deepseek.com",
        "DREAMING_GROUP_SIZE": "9",
        "DREAMING_MAX_CONCURRENCY": "12",
        **TEST_MODEL_ENV,
    }
    dotenv = {"DREAMING_GROUP_SIZE": "5", "DREAMING_MAX_CONCURRENCY": "4", "DREAMING_THINKING": "disabled"}
    cfg = _resolve(tmp_path, cli={"group_size": "3"}, environ=environ, dotenv=dotenv)
    assert cfg.group_size == 3 and cfg.sources["group_size"] == "cli"
    assert cfg.max_concurrency == 12 and cfg.sources["max_concurrency"] == "env"
    assert cfg.thinking == "disabled" and cfg.sources["thinking"] == "dotenv"
    assert cfg.run_timeout_minutes == 180 and cfg.sources["run_timeout_minutes"] == "default"


def test_paths_resolve_against_project_root(tmp_path):
    cfg = _resolve(
        tmp_path,
        cli={"transcripts": "in", "memory_dir": "mem", "records_dir": str(tmp_path / "abs_rec")},
    )
    assert cfg.transcripts == tmp_path / "in"
    assert cfg.memory_dir == tmp_path / "mem"
    assert cfg.records_dir == tmp_path / "abs_rec"


def test_dotenv_parser():
    text = """
# comment
DREAMING_API_KEY=abc123
export DREAMING_GROUP_SIZE=5
DREAMING_LEAD_MODEL="deepseek-flash"  # trailing
DREAMING_ANALYZER_MODEL='deepseek-flash'
QUOTED_HASH="a # b"
UNQUOTED_HASH=val # comment
EMPTY=
"""
    parsed = parse_dotenv_text(text)
    assert parsed["DREAMING_API_KEY"] == "abc123"
    assert parsed["DREAMING_GROUP_SIZE"] == "5"
    assert parsed["DREAMING_LEAD_MODEL"] == "deepseek-flash"
    assert parsed["DREAMING_ANALYZER_MODEL"] == "deepseek-flash"
    assert parsed["QUOTED_HASH"] == "a # b"
    assert parsed["UNQUOTED_HASH"] == "val"
    assert parsed["EMPTY"] == ""


@pytest.mark.parametrize(
    "cli, environ, needle",
    [
        ({}, {}, "DREAMING_API_KEY"),
        ({}, {"DREAMING_API_KEY": "   "}, "DREAMING_API_KEY"),
        ({"base_url": "ftp://api.deepseek.com"}, None, "base_url"),
        ({"max_concurrency": "0"}, None, "--max-concurrency"),
        ({"max_concurrency": "65"}, None, "1–64"),
        ({"max_concurrency": "abc"}, None, "not an integer"),
        ({"max_concurrency": "1.5"}, None, "not an integer"),
        ({"group_size": "0"}, None, "1–500"),
        ({"group_size": "501"}, None, "1–500"),
        ({"run_timeout_minutes": "0"}, None, "1–1440"),
        ({"run_timeout_minutes": "1441"}, None, "1–1440"),
        ({"budget_usd": "0"}, None, "> 0"),
        ({"budget_usd": "-1"}, None, "> 0"),
        ({"budget_usd": "10001"}, None, "10000"),
        ({"budget_usd": "abc"}, None, "not a number"),
        ({"budget_usd": "nan"}, None, "finite"),
        ({"budget_usd": "inf"}, None, "finite"),
        ({"thinking": "maybe"}, None, "enabled | disabled"),
        ({"context_ranking": "maybe"}, None, "enabled | disabled"),
        ({"context_max_entries": "0"}, None, "1–500"),
        ({"context_max_entries": "501"}, None, "1–500"),
        ({"context_max_entries": "abc"}, None, "1–500"),
    ],
)
def test_invalid_values_fail_with_clear_errors(tmp_path, cli, environ, needle):
    env = (
        {"DREAMING_API_KEY": TEST_API_KEY, "DREAMING_BASE_URL": "https://api.deepseek.com", **TEST_MODEL_ENV}
        if environ is None
        else environ
    )
    with pytest.raises(ConfigError) as info:
        _resolve(tmp_path, cli=cli, environ=env)
    text = "\n".join(info.value.errors)
    assert needle in text


def test_multiple_errors_are_collected(tmp_path):
    with pytest.raises(ConfigError) as info:
        _resolve(tmp_path, cli={"max_concurrency": "999", "thinking": "x"}, environ={})
    joined = "\n".join(info.value.errors)
    assert "DREAMING_API_KEY" in joined
    assert "base_url" in joined
    assert "--max-concurrency" in joined
    assert "DREAMING_THINKING" in joined
    for env_name in ("DREAMING_LEAD_MODEL", "DREAMING_ANALYZER_MODEL", "DREAMING_ORGANIZER_MODEL", "DREAMING_READER_MODEL"):
        assert env_name in joined
    assert len(info.value.errors) == 8


def test_empty_env_model_name_is_rejected(tmp_path):
    with pytest.raises(ConfigError) as info:
        _resolve(
            tmp_path,
            environ={
                "DREAMING_API_KEY": TEST_API_KEY,
                "DREAMING_BASE_URL": "https://api.deepseek.com",
                "DREAMING_LEAD_MODEL": "  ",
            },
        )
    assert "DREAMING_LEAD_MODEL" in str(info.value)


def test_redaction_and_sources(tmp_path):
    cfg = make_config(tmp_path)
    display = cfg.display_dict()
    assert display["api_key"] == "<redacted>"
    assert TEST_API_KEY not in json.dumps(display)
    assert TEST_API_KEY not in repr(cfg)
    items = dict((name, (value, source)) for name, value, source in cfg.display_items())
    assert items["api_key"][0] == "<redacted>"
    assert TEST_API_KEY not in str(cfg.display_items())
    assert redact_secret(f"error with {TEST_API_KEY} inside", TEST_API_KEY) == "error with <redacted> inside"
    assert redact_secret("nothing", None) == "nothing"


def _parse_docs_table():
    text = DOCS.read_text(encoding="utf-8")
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if line.startswith("| Config key |"):
            start = i
            break
    assert start is not None, "configuration options table not found"
    rows = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        cells = [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)[1:-1]]
        rows.append(cells)
    return rows


def test_configuration_docs_match_specs():
    assert DOCS.exists()
    rows = _parse_docs_table()
    type_names = {"secret": "string (secret)", "str": "string", "path": "path", "int": "integer", "float": "number", "enum": "enum"}
    expected = []
    for spec in CONFIG_SPECS:
        default_text = spec.default_doc()
        expected.append(
            [
                spec.key,
                spec.cli_label(),
                spec.env,
                type_names[spec.kind],
                default_text,
                spec.range_text,
                spec.description,
                spec.example,
            ]
        )
    assert rows == expected


def test_env_example_lists_every_env_var_without_real_key():
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    for spec in CONFIG_SPECS:
        assert re.search(rf"^#?\s*{re.escape(spec.env)}=", text, flags=re.MULTILINE), spec.env
    assert re.search(r"^DREAMING_API_KEY=\s*$", text, flags=re.MULTILINE)
    assert not re.search(r"sk-[A-Za-z0-9]{16,}", text)
    assert "DREAMING_API_KEY" in text


def test_gitignore_hides_env_and_run_outputs():
    text = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    lines = {line.strip() for line in text.splitlines()}
    assert ".env" in lines
    assert "records/" in lines
    assert "memory_store/" in lines
    assert "memory_versions/" in lines
    assert "!.env.example" in lines


def test_no_anthropic_sdk_or_endpoint_in_code():
    files = list((PROJECT_ROOT / "dreaming").rglob("*.py")) + [PROJECT_ROOT / "run_dream.py"]
    forbidden = [r"^\s*import\s+anthropic", r"^\s*from\s+anthropic", r"api\.anthropic\.com", r"ANTHROPIC_API_KEY"]
    for path in files:
        text = path.read_text(encoding="utf-8")
        for pattern in forbidden:
            assert not re.search(pattern, text, flags=re.MULTILINE), f"{pattern} found in {path}"
    req = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "anthropic" not in req
    env_example = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "ANTHROPIC" not in env_example
    assert "anthropic" not in env_example.lower()


def test_cli_parser_flags_match_specs():
    parser = cli.build_run_parser()
    flags = set()
    for action in parser._actions:
        for opt in action.option_strings:
            flags.add(opt)
    expected = {spec.cli_flag_for("run") for spec in CONFIG_SPECS if spec.cli_flag_for("run")}
    assert flags - {"-h", "--help"} == expected
    assert cli.parse_cli(["run", "--max-concurrency", "8", "--thinking", "disabled"]) == {
        "base_url": None,
        "transcripts": None,
        "memory_dir": None,
        "records_dir": None,
        "max_concurrency": "8",
        "group_size": None,
        "run_timeout_minutes": None,
        "budget_usd": None,
        "thinking": "disabled",
        "versions_dir": None,
        "version_retention_days": None,
        "instructions": None,
        "instructions_file": None,
    }
    assert cli.parse_cli([])["max_concurrency"] is None
    with pytest.raises(SystemExit) as info:
        cli.parse_cli(["--not-a-flag"])
    assert info.value.code == 2


def test_subcommand_parsers_expose_their_flags_and_aliases():
    def flags_of(command):
        parser = cli.build_parser(command)
        out = set()
        for action in parser._actions:
            for opt in action.option_strings:
                out.add(opt)
        return out

    assert "--max-entries" in flags_of("context") and "--out" in flags_of("context")
    assert "--context-ranking" in flags_of("context")
    assert "--max-chars" not in flags_of("context")
    assert "--transcripts" not in flags_of("context")
    reader_flags = flags_of("reader")
    assert {"--question", "--reader-model", "--reader-max-turns", "--max-turns",
            "--inject-max-entries", "--no-inject", "--context-ranking"} <= reader_flags
    assert "--inject-max-chars" not in reader_flags
    usage_flags = flags_of("usage")
    assert {"--source", "--window-days", "--out"} <= usage_flags
    assert "--memory-dir" not in usage_flags
    nightly_flags = flags_of("nightly")
    assert {"--since", "--from", "--source", "--dry-run", "--nightly-state-file",
            "--nightly-log-dir", "--transcripts", "--versions-dir"} <= nightly_flags
    export_flags = flags_of("export")
    assert {"--from", "--source", "--out", "--since", "--settle-seconds"} <= export_flags
    versions_flags = flags_of("versions")
    assert {"--versions-dir", "--version-retention-days", "--memory-dir"} <= versions_flags
    estimate_flags = flags_of("estimate")
    assert {"--transcripts", "--budget-usd"} <= estimate_flags


def test_offline_commands_do_not_require_api_key(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})
    monkeypatch.delenv("DREAMING_TRANSCRIPTS", raising=False)
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "_index.md").write_text("# Index\n[[topic]] — test\n", encoding="utf-8")
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    (transcripts / "01-a.txt").write_text("USER:\nhello\n", encoding="utf-8")
    for env_name, model_name in TEST_MODEL_ENV.items():
        monkeypatch.setenv(env_name, model_name)

    code = cli.main(["context", "--memory-dir", str(mem)])
    assert code == 0 and "[[topic]]" in capsys.readouterr().out
    usage_src = tmp_path / "usage_src"
    usage_src.mkdir()
    monkeypatch.setenv("DREAMING_MEMORY_DIR", str(mem))
    code = cli.main(["usage", "--source", str(usage_src), "--out", str(tmp_path / "usage.json")])
    assert code == 0 and "Usage stats written" in capsys.readouterr().out
    code = cli.main(["estimate", "--transcripts", str(transcripts), "--budget-usd", "5"])
    assert code == 0 and "Estimated cost" in capsys.readouterr().out
    code = cli.main(["versions", "list", "--versions-dir", str(tmp_path / "versions"), "--memory-dir", str(mem)])
    assert code == 0
    out = capsys.readouterr().out
    assert "No versions found" in out
    code = cli.main(["nightly", "--dry-run", "--transcripts", str(transcripts),
                     "--memory-dir", str(tmp_path / "m2"), "--records-dir", str(tmp_path / "r2"),
                     "--versions-dir", str(tmp_path / "v2"),
                     "--nightly-state-file", str(tmp_path / "nope" / "state.json"),
                     "--nightly-log-dir", str(tmp_path / "nope" / "logs"),
                     "--nightly-history-file", str(tmp_path / "nope" / "nightly_history.jsonl"),
                     "--dashboard-html", str(tmp_path / "nope" / "dashboard.html")])
    assert code == 0
    cap = capsys.readouterr()
    assert "Nightly window since:" in cap.out
    assert not (tmp_path / "m2").exists()
    assert not (tmp_path / "r2").exists()
    assert not (tmp_path / "v2").exists()
    assert not (tmp_path / "nope").exists()
    src = tmp_path / "src"
    src.mkdir()
    code = cli.main(["export", "--from", "claude-code", "--source", str(src), "--out", str(tmp_path / "out")])
    assert code == 0
    assert "No sessions exported" in capsys.readouterr().out
    assert (tmp_path / "out" / "export_manifest.json").exists()


def test_key_requiring_commands_exit_2_without_api_key(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    # Ignore any real project .env so the test never loads a live key.
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    (transcripts / "01-a.txt").write_text("USER:\nhello\n", encoding="utf-8")
    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "_index.md").write_text("# Index\n", encoding="utf-8")

    assert cli.main(["run", "--transcripts", str(transcripts), "--memory-dir", str(tmp_path / "m")]) == 2
    assert "DREAMING_API_KEY" in capsys.readouterr().err
    assert cli.main(["reader", "--question", "hi", "--memory-dir", str(mem)]) == 2
    assert "DREAMING_API_KEY" in capsys.readouterr().err
    assert cli.main(["nightly", "--transcripts", str(transcripts),
                     "--nightly-state-file", str(tmp_path / "state.json"),
                     "--nightly-log-dir", str(tmp_path / "logs"),
                     "--nightly-history-file", str(tmp_path / "history.jsonl"),
                     "--dashboard-html", str(tmp_path / "dashboard.html"),
                     "--memory-dir", str(tmp_path / "m2"),
                     "--records-dir", str(tmp_path / "r2"),
                     "--versions-dir", str(tmp_path / "v2")]) == 2
    assert "DREAMING_API_KEY" in capsys.readouterr().err
    assert not (tmp_path / "state.json").exists()
    assert not (tmp_path / "logs").exists()
    assert not (tmp_path / "history.jsonl").exists()
    assert not (tmp_path / "dashboard.html").exists()
    assert not (tmp_path / "m2").exists()
    assert not (tmp_path / "r2").exists()
    assert not (tmp_path / "v2").exists()


def test_cli_missing_key_exits_2_without_creating_outputs(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})
    monkeypatch.chdir(tmp_path)
    code = cli.main(["--transcripts", str(tmp_path / "t"), "--memory-dir", str(tmp_path / "m")])
    assert code == 2
    err = capsys.readouterr().err
    assert "DREAMING_API_KEY" in err
    assert "Configuration error" in err
    assert not (tmp_path / "m").exists()


def test_cli_invalid_value_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DREAMING_API_KEY", TEST_API_KEY)
    code = cli.main(["--max-concurrency", "100"])
    assert code == 2
    err = capsys.readouterr().err
    assert "--max-concurrency" in err
    assert "1–64" in err


def test_actual_dotenv_file_is_loaded_and_env_wins(tmp_path):
    (tmp_path / ".env").write_text(
        "DREAMING_API_KEY=from-dotenv-file\nDREAMING_BASE_URL=https://api.example.com\n"
        "DREAMING_LEAD_MODEL=dotenv-lead\nDREAMING_ANALYZER_MODEL=dotenv-an\n"
        "DREAMING_ORGANIZER_MODEL=dotenv-org\nDREAMING_READER_MODEL=dotenv-read\n"
        "DREAMING_GROUP_SIZE=7\nDREAMING_THINKING=disabled\n",
        encoding="utf-8",
    )
    cfg = resolve_config(cli={}, environ={"DREAMING_GROUP_SIZE": "9"}, dotenv=None, project_root=tmp_path)
    assert cfg.api_key == "from-dotenv-file"
    assert cfg.sources["api_key"] == "dotenv"
    assert cfg.base_url == "https://api.example.com" and cfg.sources["base_url"] == "dotenv"
    assert cfg.lead_model == "dotenv-lead" and cfg.sources["lead_model"] == "dotenv"
    assert cfg.reader_model == "dotenv-read" and cfg.sources["reader_model"] == "dotenv"
    assert cfg.group_size == 9 and cfg.sources["group_size"] == "env"
    assert cfg.thinking == "disabled" and cfg.sources["thinking"] == "dotenv"
    cfg2 = resolve_config(cli={"thinking": "enabled"}, environ={}, dotenv=None, project_root=tmp_path)
    assert cfg2.thinking == "enabled" and cfg2.sources["thinking"] == "cli"


def test_cli_help_exits_zero(capsys):
    assert cli.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "usage: dreaming run" in out
    assert "--max-concurrency" in out
    assert "--group-size" in out
    assert "docs/configuration.md" in out
    for name in ("context", "reader", "usage", "nightly", "export", "versions", "estimate"):
        assert name in out
    assert cli.main(["run", "--help"]) == 0
    assert "--thinking" in capsys.readouterr().out
    assert cli.main(["--version"]) == 0
    assert "dreaming" in capsys.readouterr().out


def test_node_bin_is_resolved_from_unified_config(tmp_path):
    cfg = _resolve(tmp_path)
    assert cfg.node_bin is None
    assert cfg.sources["node_bin"] == "default"
    assert cfg.display_dict()["node_bin"] == "<auto>"
    shown = {name: value for name, value, _source in cfg.display_items()}
    assert shown["node_bin"] == "<auto>"

    cfg_env = _resolve(
        tmp_path,
        environ={
            **TEST_MODEL_ENV,
            "DREAMING_API_KEY": TEST_API_KEY,
            "DREAMING_BASE_URL": "https://api.deepseek.com",
            "DREAMING_NODE_BIN": "/custom/bin/node",
        },
    )
    assert cfg_env.node_bin == "/custom/bin/node"
    assert cfg_env.sources["node_bin"] == "env"
    assert cfg_env.display_dict()["node_bin"] == "/custom/bin/node"

    cfg_dotenv = _resolve(
        tmp_path,
        environ={"DREAMING_API_KEY": TEST_API_KEY, "DREAMING_BASE_URL": "https://api.deepseek.com", **TEST_MODEL_ENV},
        dotenv={"DREAMING_NODE_BIN": "/from/dotenv/node"},
    )
    assert cfg_dotenv.node_bin == "/from/dotenv/node"
    assert cfg_dotenv.sources["node_bin"] == "dotenv"

    cfg_mix = _resolve(
        tmp_path,
        environ={
            **TEST_MODEL_ENV,
            "DREAMING_API_KEY": TEST_API_KEY,
            "DREAMING_BASE_URL": "https://api.deepseek.com",
            "DREAMING_NODE_BIN": "/env/node",
        },
        dotenv={"DREAMING_NODE_BIN": "/dotenv/node"},
    )
    assert cfg_mix.node_bin == "/env/node"
    assert cfg_mix.sources["node_bin"] == "env"

    cfg_blank = _resolve(
        tmp_path,
        environ={
            **TEST_MODEL_ENV,
            "DREAMING_API_KEY": TEST_API_KEY,
            "DREAMING_BASE_URL": "https://api.deepseek.com",
            "DREAMING_NODE_BIN": "   ",
        },
    )
    assert cfg_blank.node_bin is None
    assert cfg_blank.display_dict()["node_bin"] == "<auto>"


def test_node_bin_from_actual_dotenv_file(tmp_path):
    (tmp_path / ".env").write_text(
        "DREAMING_API_KEY=from-dotenv-file\nDREAMING_BASE_URL=https://api.deepseek.com\n"
        "DREAMING_LEAD_MODEL=deepseek-v4-pro\nDREAMING_ANALYZER_MODEL=deepseek-flash\n"
        "DREAMING_ORGANIZER_MODEL=deepseek-flash\nDREAMING_READER_MODEL=deepseek-flash\n"
        "DREAMING_NODE_BIN=/opt/homebrew/bin/node\n",
        encoding="utf-8",
    )
    cfg = resolve_config(cli={}, environ={}, dotenv=None, project_root=tmp_path)
    assert cfg.node_bin == "/opt/homebrew/bin/node"
    assert cfg.sources["node_bin"] == "dotenv"


def test_context_max_entries_config_default_range_precedence_and_old_env(tmp_path):
    base_env = {
        "DREAMING_API_KEY": TEST_API_KEY,
        "DREAMING_BASE_URL": "https://api.deepseek.com",
        **TEST_MODEL_ENV,
    }

    def resolve(cli_map=None, env_extra=None, dotenv=None):
        env = dict(base_env)
        env.update(env_extra or {})
        return resolve_config(
            cli=cli_map or {}, environ=env, dotenv=dotenv or {}, project_root=tmp_path
        )

    default = resolve()
    assert default.context_max_entries == 5
    assert default.sources["context_max_entries"] == "default"
    assert default.display_dict()["context_max_entries"] == 5
    assert resolve(env_extra={"DREAMING_CONTEXT_MAX_ENTRIES": "1"}).context_max_entries == 1
    assert resolve(env_extra={"DREAMING_CONTEXT_MAX_ENTRIES": "500"}).context_max_entries == 500

    dot = resolve(dotenv={"DREAMING_CONTEXT_MAX_ENTRIES": "7"})
    assert dot.context_max_entries == 7 and dot.sources["context_max_entries"] == "dotenv"
    env = resolve(
        env_extra={"DREAMING_CONTEXT_MAX_ENTRIES": "8"},
        dotenv={"DREAMING_CONTEXT_MAX_ENTRIES": "7"},
    )
    assert env.context_max_entries == 8 and env.sources["context_max_entries"] == "env"
    cli_cfg = resolve(
        cli_map={"context_max_entries": "9"},
        env_extra={"DREAMING_CONTEXT_MAX_ENTRIES": "8"},
        dotenv={"DREAMING_CONTEXT_MAX_ENTRIES": "7"},
    )
    assert cli_cfg.context_max_entries == 9 and cli_cfg.sources["context_max_entries"] == "cli"

    for bad in ("0", "501", "-1", "abc"):
        with pytest.raises(ConfigError) as info:
            resolve(env_extra={"DREAMING_CONTEXT_MAX_ENTRIES": bad})
        text = "\n".join(info.value.errors)
        assert "DREAMING_CONTEXT_MAX_ENTRIES" in text and "1–500" in text

    # The removed chars option is unknown to CONFIG_SPECS/Config; its old env var
    # is silently ignored (even with an invalid value).
    assert "context_max_chars" not in {spec.key for spec in CONFIG_SPECS}
    assert not hasattr(default, "context_max_chars")
    old_env = resolve(env_extra={"DREAMING_CONTEXT_MAX_CHARS": "not-a-number"})
    assert old_env.context_max_entries == 5
    assert old_env.sources["context_max_entries"] == "default"
    old_dotenv = resolve(dotenv={"DREAMING_CONTEXT_MAX_CHARS": "0"})
    assert old_dotenv.context_max_entries == 5


def test_context_max_entries_cli_flags_and_removed_flags(tmp_path, monkeypatch, capsys):
    ctx_parser = cli.build_parser("context")
    ns = ctx_parser.parse_args(["--max-entries", "10"])
    assert ns.context_max_entries == "10"
    reader_parser = cli.build_parser("reader")
    ns2 = reader_parser.parse_args(["--question", "q", "--inject-max-entries", "3"])
    assert ns2.context_max_entries == "3"
    for command, argv in (
        ("context", ["--max-chars", "4096"]),
        ("reader", ["--question", "q", "--inject-max-chars", "4096"]),
    ):
        parser = cli.build_parser(command)
        with pytest.raises(SystemExit) as info:
            parser.parse_args(argv)
        assert info.value.code == 2
        capsys.readouterr()

    # Removed CLI flag is a usage error (exit 2) through cli.main too.
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    assert cli.main(["context", "--max-chars", "4096"]) == 2
    assert "--max-chars" in capsys.readouterr().err
    assert cli.main(["reader", "--question", "q", "--inject-max-chars", "4096"]) == 2
    assert "--inject-max-chars" in capsys.readouterr().err

    # Invalid --max-entries exits 2 with range 1–500.
    assert cli.main(["context", "--max-entries", "501"]) == 2
    err = capsys.readouterr().err
    assert "1–500" in err and "DREAMING_CONTEXT_MAX_ENTRIES" in err


def test_context_max_chars_removed_from_docs_env_example_and_readme():
    env_text = ENV_EXAMPLE.read_text(encoding="utf-8")
    docs_text = DOCS.read_text(encoding="utf-8")
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    impl = (PROJECT_ROOT / "docs" / "implementation.md").read_text(encoding="utf-8")
    for needle in ("DREAMING_CONTEXT_MAX_CHARS", "context_max_chars", "--max-chars", "--inject-max-chars"):
        assert needle not in env_text, needle
        assert needle not in docs_text, needle
    assert "DREAMING_CONTEXT_MAX_CHARS" not in readme
    assert "--max-chars" not in readme
    assert "--inject-max-chars" not in readme
    assert "4096" not in readme
    for needle in ("--max-chars", "--inject-max-chars", "max_chars", "4096"):
        assert needle not in impl, needle
    assert "DREAMING_CONTEXT_MAX_ENTRIES" in env_text
    assert "# DREAMING_CONTEXT_MAX_ENTRIES=5" in env_text
    assert "DREAMING_CONTEXT_MAX_ENTRIES" in docs_text
    assert "context_max_entries" in docs_text
    assert "--max-entries" in docs_text and "--inject-max-entries" in docs_text
    assert "--max-entries" in readme and "--inject-max-entries" in readme
    assert "context_max_entries" in impl and "1–500" in impl
    assert "4096" not in docs_text
