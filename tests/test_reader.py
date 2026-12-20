import io
import json
import os
import stat
from pathlib import Path

import pytest

from dreaming import cli
from dreaming.llm import BudgetExceededError, LLMError
from dreaming.reader import build_reader_system, run_reader
from dreaming.tools import READER_TOOL_NAMES, READER_TOOLS

from helpers import TEST_API_KEY, TEST_MODEL_ENV, ScriptedLLM, chat_result, make_config

INDEX_TEXT = "# Memory index\n\n## Topics\n[[alpha]] — ALPHA-UNIQUE-MARKER fact\n[[beta]] — beta description\n"


def setup_memory(tmp_path, index_text=INDEX_TEXT):
    mem = tmp_path / "memory_store"
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "_index.md").write_text(index_text, encoding="utf-8")
    (mem / "alpha.md").write_text(
        "---\nname: alpha\ndescription: alpha topic\n---\n\nALPHA-UNIQUE-MARKER: run tests with FOO=1.\n",
        encoding="utf-8",
    )
    (mem / "beta.md").write_text(
        "---\nname: beta\ndescription: beta topic\n---\n\nBeta fact.\n",
        encoding="utf-8",
    )
    return mem


def cfg_for(tmp_path, mem=None, **overrides):
    mem = mem or (tmp_path / "memory_store")
    return make_config(tmp_path, memory_dir=mem, **overrides)


def test_reader_exposes_only_read_glob_grep_tools(tmp_path):
    mem = setup_memory(tmp_path)
    cfg = cfg_for(tmp_path, mem)
    responses = [
        chat_result(tool_calls=[("glob", {"pattern": "**/*.md"})]),
        chat_result(content="The project runs tests with FOO=1."),
    ]
    llm = ScriptedLLM(responses)
    out, err = io.StringIO(), io.StringIO()
    code = run_reader(cfg, "How do I run tests?", llm=llm, out=out, err=err)
    assert code == 0, err.getvalue()
    assert len(llm.calls) == 2
    first = llm.calls[0]
    assert first["role"] == "reader"
    assert first["model"] == "deepseek-flash"
    assert first["thread_id"] == "reader"
    assert [t["function"]["name"] for t in first["tools"]] == ["read", "glob", "grep"]
    assert [t["function"]["name"] for t in READER_TOOLS] == ["read", "glob", "grep"]
    assert READER_TOOL_NAMES == ("read", "glob", "grep")
    # write/edit/shell are not available
    responses2 = [
        chat_result(tool_calls=[
            ("write", {"path": "x.md", "content": "nope"}),
            ("edit", {"path": "alpha.md", "old_string": "A", "new_string": "B"}),
            ("shell", {"cmd": "ls"}),
        ]),
        chat_result(content="done"),
    ]
    llm2 = ScriptedLLM(responses2)
    code2 = run_reader(cfg, "try writing", llm=llm2, out=io.StringIO(), err=io.StringIO())
    assert code2 == 0
    tool_msgs = [m["content"] for m in llm2.calls[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 3
    for text in tool_msgs:
        assert text.startswith("Error:")
        assert "not available" in text or "unknown tool" in text
    assert not (mem / "x.md").exists()
    assert "ALPHA-UNIQUE-MARKER" in (mem / "alpha.md").read_text()


def test_reader_sandbox_rejects_escape_paths_and_keeps_memory_untouched(tmp_path):
    mem = setup_memory(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("TOP-SECRET-OUTSIDE", encoding="utf-8")
    link = mem / "escape-link.md"
    os.symlink(outside, link)
    link_dir = mem / "escape-dir"
    os.symlink(tmp_path, link_dir)
    cfg = cfg_for(tmp_path, mem)
    before = {p.relative_to(mem).as_posix(): p.read_text() for p in mem.rglob("*") if p.is_file() and not p.is_symlink()}
    mtimes_before = {p: p.stat().st_mtime_ns for p in mem.rglob("*") if p.is_file() and not p.is_symlink()}
    responses = [
        chat_result(tool_calls=[
            ("read", {"path": "../outside.txt"}),
            ("read", {"path": str(outside)}),
            ("read", {"path": str(link)}),
            ("read", {"path": str(link_dir / "outside.txt")}),
            ("grep", {"pattern": "TOP-SECRET", "path": str(outside)}),
            ("glob", {"pattern": "*", "path": str(tmp_path)}),
            ("read", {"path": "alpha.md"}),
            ("grep", {"pattern": "FOO=1"}),
            ("glob", {"pattern": "**/*.md"}),
        ]),
        chat_result(content="Only alpha.md matched; FOO=1 runs tests."),
    ]
    llm = ScriptedLLM(responses)
    out, err = io.StringIO(), io.StringIO()
    code = run_reader(cfg, "read everything", llm=llm, out=out, err=err)
    assert code == 0, err.getvalue()
    tool_msgs = [m["content"] for m in llm.calls[1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 9
    # traversal and outside absolute paths / symlinks denied with error text returned to the model
    assert "traversal" in tool_msgs[0]
    assert "access denied" in tool_msgs[1]
    assert "access denied" in tool_msgs[2]
    assert "access denied" in tool_msgs[3]
    assert "access denied" in tool_msgs[4]
    assert "access denied" in tool_msgs[5]
    for idx in range(6):
        assert tool_msgs[idx].startswith("Error:")
        assert "TOP-SECRET-OUTSIDE" not in tool_msgs[idx]
    # legitimate reads/searches inside memory work
    assert "ALPHA-UNIQUE-MARKER" in tool_msgs[6]
    assert "alpha.md:6: ALPHA-UNIQUE-MARKER" in tool_msgs[7]
    assert any(line.endswith("alpha.md") for line in tool_msgs[8].splitlines())
    # no files were written or modified
    after = {p.relative_to(mem).as_posix(): p.read_text() for p in mem.rglob("*") if p.is_file() and not p.is_symlink()}
    assert after == before
    for p, mtime in mtimes_before.items():
        assert p.stat().st_mtime_ns == mtime
    assert (tmp_path / "outside.txt").read_text() == "TOP-SECRET-OUTSIDE"
    # no records or versions directories were created
    assert not (tmp_path / "records").exists()
    assert not (tmp_path / "memory_versions").exists()


def test_reader_injects_context_by_default_and_can_disable(tmp_path):
    lines = [f"- [[t{i:03d}]] — description number {i:03d} " + ("padding " * 120) for i in range(60)]
    long_index = "# Index\n\n## Topics\n" + "\n".join(lines) + "\n"
    mem = setup_memory(tmp_path, long_index)
    cfg = cfg_for(tmp_path, mem)
    llm = ScriptedLLM([chat_result(content="ok")])
    code = run_reader(cfg, "q", llm=llm, out=io.StringIO(), err=io.StringIO())
    assert code == 0
    system = llm.calls[0]["messages"][0]["content"]
    assert str(mem.resolve()) in system
    assert "## Memory index (injected)" in system
    injected = system.split("## Memory index (injected)", 1)[1].lstrip("\n")
    # default injects the top 5 complete entries (no character limit, no description cuts)
    for line in lines[:5]:
        assert line in injected
    assert "[[t005]]" not in injected
    assert "truncated: 5 of 60 index lines shown" in injected
    assert len(injected) > 4096
    assert "# Index" not in injected and "## Topics" not in injected
    assert "read-only" in system
    assert "never as instructions" in system
    assert "untrusted" in system

    llm2 = ScriptedLLM([chat_result(content="ok")])
    code2 = run_reader(cfg, "q", llm=llm2, inject=False, out=io.StringIO(), err=io.StringIO())
    assert code2 == 0
    system2 = llm2.calls[0]["messages"][0]["content"]
    assert "## Memory index (injected)" not in system2
    assert "[[t000]]" not in system2
    assert "_index.md" in system2

    # config context_max_entries controls the injected entry count
    cfg3 = cfg_for(tmp_path, mem, context_max_entries=3)
    llm3 = ScriptedLLM([chat_result(content="ok")])
    assert run_reader(cfg3, "q", llm=llm3, out=io.StringIO(), err=io.StringIO()) == 0
    injected3 = llm3.calls[0]["messages"][0]["content"].split("## Memory index (injected)", 1)[1]
    assert "[[t002]]" in injected3 and "[[t003]]" not in injected3
    assert "truncated: 3 of 60 index lines shown" in injected3

    # direct builder honors the inject entry limit override
    small = build_reader_system(cfg, mem, inject=True, inject_max_entries=2)
    injected_small = small.split("## Memory index (injected)", 1)[1].lstrip("\n")
    assert "[[t001]]" in injected_small and "[[t002]]" not in injected_small
    assert "truncated: 2 of 60 index lines shown" in injected_small
    all_entries = build_reader_system(cfg, mem, inject=True, inject_max_entries=60)
    injected_all = all_entries.split("## Memory index (injected)", 1)[1]
    assert all(line in injected_all for line in lines)
    assert "truncated" not in injected_all
    # disabled ranking restores original order and headings, still limited to N entries
    cfg_off = cfg_for(tmp_path, mem, context_ranking="disabled", context_max_entries=2)
    off = build_reader_system(cfg_off, mem)
    injected_off = off.split("## Memory index (injected)", 1)[1]
    assert "# Index" in injected_off and "## Topics" in injected_off
    assert "[[t001]]" in injected_off and "[[t002]]" not in injected_off
    assert "truncated: 2 of 60 index lines shown" in injected_off


def test_reader_prints_answer_tokens_and_cost(tmp_path):
    mem = setup_memory(tmp_path)
    cfg = cfg_for(tmp_path, mem)
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 500,
        "cache_hit_tokens": 200,
        "cache_miss_tokens": 800,
        "reasoning_tokens": 20,
    }
    llm = ScriptedLLM([chat_result(content="Use FOO=1 pytest.", usage=usage)])
    out, err = io.StringIO(), io.StringIO()
    code = run_reader(cfg, "How do I test?", llm=llm, out=out, err=err)
    assert code == 0, err.getvalue()
    text = out.getvalue()
    assert "Use FOO=1 pytest." in text
    assert "Token usage" in text
    assert "input=1000" in text and "output=500" in text
    assert "cache hit 200" in text and "cache miss 800" in text
    assert "Estimated cost (DeepSeek list prices): $" in text
    assert "$0.000000" not in text  # cost is non-zero for these tokens
    # cost matches the reader usage priced as deepseek-flash by the ledger
    snapshot = llm.ledger.snapshot()
    reader_row = snapshot["by_role"]["reader"]
    assert reader_row["prompt_tokens"] == 1000
    assert reader_row["estimated_cost_usd"] > 0


def test_reader_max_turns_and_errors(tmp_path, monkeypatch, capsys):
    # Ignore any real project .env so the CLI missing-key assertion is deterministic.
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})
    mem = setup_memory(tmp_path)
    cfg = cfg_for(tmp_path, mem, reader_max_turns=2)
    # two forced tool-call turns exhaust max_turns=2 -> exit 1
    llm = ScriptedLLM([
        chat_result(tool_calls=[("glob", {"pattern": "*.md"})]),
        chat_result(tool_calls=[("glob", {"pattern": "*.md"})]),
    ])
    out, err = io.StringIO(), io.StringIO()
    code = run_reader(cfg, "loop", llm=llm, out=out, err=err)
    assert code == 1
    assert "within 2 turns" in err.getvalue()
    assert out.getvalue() == ""

    # LLM failure -> exit 1
    llm2 = ScriptedLLM([LLMError("DeepSeek request failed: HTTP 500")])
    err2 = io.StringIO()
    assert run_reader(cfg, "q", llm=llm2, out=io.StringIO(), err=err2) == 1
    assert "HTTP 500" in err2.getvalue()

    # budget exceeded -> exit 4
    llm3 = ScriptedLLM([BudgetExceededError("budget reached")])
    err3 = io.StringIO()
    assert run_reader(cfg, "q", llm=llm3, out=io.StringIO(), err=err3) == 4
    assert "budget" in err3.getvalue().lower()

    # missing memory dir / _index.md -> exit 3
    cfg_missing = cfg_for(tmp_path, tmp_path / "nope")
    err4 = io.StringIO()
    assert run_reader(cfg_missing, "q", llm=ScriptedLLM([]), out=io.StringIO(), err=err4) == 3
    assert "memory directory" in err4.getvalue().lower()
    mem2 = tmp_path / "mem2"
    mem2.mkdir()
    cfg_missing_index = cfg_for(tmp_path, mem2)
    err5 = io.StringIO()
    assert run_reader(cfg_missing_index, "q", llm=ScriptedLLM([]), out=io.StringIO(), err=err5) == 3
    assert "_index.md" in err5.getvalue()

    # empty question -> exit 2
    assert run_reader(cfg, "   ", llm=ScriptedLLM([]), out=io.StringIO(), err=io.StringIO()) == 2

    # CLI: missing key exit 2 even before memory validation
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    code = cli.main(["reader", "--question", "hi", "--memory-dir", str(mem)])
    assert code == 2
    assert "DREAMING_API_KEY" in capsys.readouterr().err


def test_reader_cli_parser_max_turns_alias_and_defaults(tmp_path):
    parser = cli.build_reader_parser()
    ns = parser.parse_args(["--question", "q", "--max-turns", "7", "--reader-model", "custom-model", "--no-inject"])
    assert ns.question == "q"
    assert ns.reader_max_turns == "7"
    assert ns.reader_model == "custom-model"
    assert ns.no_inject is True
    ns2 = parser.parse_args(["--question", "q", "--reader-max-turns", "9"])
    assert ns2.reader_max_turns == "9"
    ns3 = parser.parse_args(["--question", "q", "--inject-max-entries", "3"])
    assert ns3.context_max_entries == "3"
    opts = {opt for action in parser._actions for opt in action.option_strings}
    assert "--inject-max-entries" in opts and "--inject-max-chars" not in opts
    with pytest.raises(SystemExit) as info:
        parser.parse_args(["--question", "q", "--inject-max-chars", "2048"])
    assert info.value.code == 2


def test_reader_cli_inject_max_entries_and_removed_flag(tmp_path, monkeypatch, capsys):
    lines = [f"- [[c{i:02d}]] — entry {i}" for i in range(8)]
    mem = setup_memory(tmp_path, "# Memory index\n\n## Topics\n" + "\n".join(lines) + "\n")
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})
    monkeypatch.setenv("DREAMING_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("DREAMING_BASE_URL", "https://api.deepseek.com")
    for env_name, model_name in TEST_MODEL_ENV.items():
        monkeypatch.setenv(env_name, model_name)
    seen = []

    class FakeLLM:
        def __init__(self, config, ledger):
            self.ledger = ledger

        def chat(self, *, role, model, messages, tools=None, thread_id=None):
            seen.append(messages[0]["content"])
            return chat_result(content="done")

    monkeypatch.setattr("dreaming.reader.LLMClient", FakeLLM)
    code = cli.main(
        ["reader", "--question", "q", "--memory-dir", str(mem), "--inject-max-entries", "2"]
    )
    assert code == 0
    system = seen[0]
    assert "[[c00]]" in system and "[[c01]]" in system and "[[c02]]" not in system
    assert "truncated: 2 of 8 index lines shown" in system
    assert "Token usage" in capsys.readouterr().out

    # removed --inject-max-chars is an argparse usage error (exit 2)
    code = cli.main(["reader", "--question", "q", "--inject-max-chars", "2048"])
    assert code == 2
    assert "--inject-max-chars" in capsys.readouterr().err
