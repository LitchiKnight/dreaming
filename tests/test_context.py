import io
import stat

import pytest

from dreaming import cli
from dreaming.config import resolve_config
from dreaming.context import HEADER_TEMPLATE, ContextError, build_context, run_context
from dreaming.filedb import INDEX_ENTRY_RE

from helpers import TEST_API_KEY, TEST_MODEL_ENV


def make_memory(tmp_path, index_text="# Index\n\n## Topics\n[[alpha]] — first topic\n[[beta]] — second topic\n"):
    mem = tmp_path / "memory_store"
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "_index.md").write_text(index_text, encoding="utf-8")
    (mem / "alpha.md").write_text("---\nname: alpha\n---\n\nAlpha fact\n", encoding="utf-8")
    return mem


def make_entry_memory(tmp_path, count, desc_len=20, name="memory_store"):
    lines = ["# Memory index", "", "## Topics"]
    entries = []
    for i in range(count):
        desc = f"description for topic {i:03d} " + ("x" * desc_len)
        line = f"- [[topic-{i:03d}]] — {desc}"
        entries.append(line)
        lines.append(line)
    mem = tmp_path / name
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "_index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return mem, entries


def test_build_context_contains_header_abs_path_and_full_index(tmp_path):
    mem = make_memory(tmp_path)
    text = build_context(mem)
    abs_mem = mem.resolve()
    assert text.startswith(HEADER_TEMPLATE.format(memory_dir=abs_mem))
    assert str(abs_mem) in text
    assert "(read-only)" in text
    # ranking enabled by default: header + blank line + original-style entry lines,
    # without the "# Memory index" / "## <domain>" headings.
    assert "# Index" not in text and "## Topics" not in text
    assert "[[alpha]] — first topic" in text
    assert "[[beta]] — second topic" in text
    body = text[len(HEADER_TEMPLATE.format(memory_dir=abs_mem)) + 2 :]
    assert body.startswith("[[alpha]] — first topic\n")
    assert text.endswith("\n")
    assert "truncated" not in text
    # deterministic: no timestamps / random content, identical on repeat calls
    assert build_context(mem) == text
    assert build_context(mem, 2) == text
    assert build_context(mem, 500) == text


def test_build_context_enabled_default_five_complete_entries_no_char_limit(tmp_path):
    # 33 entries with long descriptions; the top 5 alone are far more than 4096 chars.
    mem, entries = make_entry_memory(tmp_path, 33, desc_len=900)
    text = build_context(mem)
    abs_mem = mem.resolve()
    lines = text.splitlines()
    assert lines[0] == HEADER_TEMPLATE.format(memory_dir=abs_mem)
    assert lines[1] == ""
    body = lines[2:]
    note = body[-1]
    assert note == (
        f"[... truncated: 5 of 33 index lines shown; "
        f"full index: {(mem / '_index.md').resolve()}]"
    )
    kept = body[:-1]
    assert kept == entries[:5]
    # every entry is complete, never cut or rewritten; no character limit applies
    assert len(text) > 4096
    for line in kept:
        assert line in text
        assert INDEX_ENTRY_RE.match(line)
    assert all((mem / "_index.md").read_text(encoding="utf-8").count(line) == 1 for line in kept)
    assert "topic-005" not in text
    assert "# Memory index" not in text and "## Topics" not in text
    assert text.endswith("\n")
    # deterministic
    assert build_context(mem) == text


@pytest.mark.parametrize(
    "limit, shown",
    [(1, 1), (2, 2), (10, 10), (500, 12), (12, 12), (13, 12)],
)
def test_build_context_custom_max_entries_and_m_le_n(tmp_path, limit, shown):
    mem, entries = make_entry_memory(tmp_path, 12, desc_len=100)
    text = build_context(mem, limit)
    body = text.split("\n\n", 1)[1].splitlines()
    if 12 > limit:
        assert body[:-1] == entries[:shown]
        assert body[-1] == (
            f"[... truncated: {limit} of 12 index lines shown; "
            f"full index: {(mem / '_index.md').resolve()}]"
        )
    else:
        assert body == entries
        assert "truncated" not in text
    assert text.endswith("\n")


def test_build_context_max_entries_one_is_valid(tmp_path):
    mem, entries = make_entry_memory(tmp_path, 3, desc_len=10)
    text = build_context(mem, 1)
    assert entries[0] in text
    assert entries[1] not in text and entries[2] not in text
    assert "truncated: 1 of 3 index lines shown" in text


def test_build_context_disabled_prefix_order_headings_and_stats_ignored(tmp_path):
    lines = ["# Memory index", "", "## Alpha"]
    entries = []
    for i in range(3):
        line = f"- [[a{i}]] — alpha entry {i}"
        lines.append(line)
        entries.append(line)
    lines.extend(["", "## Beta"])
    for i in range(5):
        line = f"- [[b{i}]] — beta entry {i}"
        lines.append(line)
        entries.append(line)
    index_text = "\n".join(lines) + "\n"
    mem = make_memory(tmp_path / "disabled", index_text)
    bad = tmp_path / "bad-stats.json"
    bad.write_text("{broken", encoding="utf-8")
    err = io.StringIO()
    text = build_context(
        mem,
        5,
        context_ranking="disabled",
        usage_stats_file=bad,
        err=err,
    )
    assert err.getvalue() == ""  # disabled neither reads stats nor warns
    prefix_expected = HEADER_TEMPLATE.format(memory_dir=mem.resolve()) + "\n\n"
    # keep all lines up to and including the 5th entry line (b1), drop the rest
    fifth_index = lines.index("- [[b1]] — beta entry 1")
    expected_body = "\n".join(lines[: fifth_index + 1]) + "\n"
    note = (
        f"[... truncated: 5 of 8 index lines shown; "
        f"full index: {(mem / '_index.md').resolve()}]"
    )
    assert text == prefix_expected + expected_body + note + "\n"
    assert "# Memory index" in text and "## Alpha" in text and "## Beta" in text
    assert "[[b1]]" in text
    assert "[[b2]]" not in text and "[[b3]]" not in text and "[[b4]]" not in text


def test_build_context_disabled_full_when_m_le_n_is_byte_identical(tmp_path):
    index_text = (
        "# Memory index\n\n## Alpha\n- [[a0]] — one\n- [[a1]] — two\n\n"
        "## Beta\n- [[b0]] — three\n"
    )
    mem = make_memory(tmp_path, index_text)
    expected = HEADER_TEMPLATE.format(memory_dir=mem.resolve()) + "\n\n" + index_text
    assert build_context(mem, 3, context_ranking="disabled") == expected
    assert build_context(mem, 5, context_ranking="disabled") == expected
    # also byte-identical when the original index lacks a trailing newline
    mem2 = make_memory(
        tmp_path / "no-newline",
        "# Memory index\n\n## Alpha\n- [[a0]] — one\n- [[a1]] — two",
    )
    expected2 = (
        HEADER_TEMPLATE.format(memory_dir=mem2.resolve())
        + "\n\n"
        + "# Memory index\n\n## Alpha\n- [[a0]] — one\n- [[a1]] — two\n"
    )
    assert build_context(mem2, 5, context_ranking="disabled") == expected2
    # ranking enabled must differ here (no headings, sorted entries)
    assert build_context(mem) != expected


def test_build_context_errors_for_missing_and_empty(tmp_path):
    with pytest.raises(ContextError):
        build_context(tmp_path / "missing")
    mem = tmp_path / "mem"
    mem.mkdir()
    with pytest.raises(ContextError):
        build_context(mem)  # no _index.md
    (mem / "_index.md").write_text("   \n\n", encoding="utf-8")
    with pytest.raises(ContextError):
        build_context(mem)  # empty _index.md
    with pytest.raises(ContextError):
        build_context(mem, 0)


def _cfg(tmp_path, mem):
    return resolve_config(
        cli={"memory_dir": str(mem)},
        environ={
            "DREAMING_API_KEY": TEST_API_KEY,
            "DREAMING_BASE_URL": "https://api.deepseek.com",
            **TEST_MODEL_ENV,
        },
        dotenv={},
        project_root=tmp_path,
    )


def test_context_cli_errors_exit_3_with_no_partial_stdout(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    missing = tmp_path / "missing"
    code = cli.main(["context", "--memory-dir", str(missing)])
    assert code == 3
    cap = capsys.readouterr()
    assert cap.out == ""
    assert "does not exist" in cap.err

    mem = tmp_path / "mem"
    mem.mkdir()
    code = cli.main(["context", "--memory-dir", str(mem)])
    assert code == 3
    cap = capsys.readouterr()
    assert cap.out == ""
    assert "_index.md" in cap.err

    (mem / "_index.md").write_text("", encoding="utf-8")
    code = cli.main(["context", "--memory-dir", str(mem)])
    assert code == 3
    cap = capsys.readouterr()
    assert cap.out == ""
    assert "empty" in cap.err.lower()


def test_context_cli_stdout_out_file_mode_and_offline(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    mem = make_memory(tmp_path)
    out_file = tmp_path / "nested" / "context.txt"
    code = cli.main(
        ["context", "--memory-dir", str(mem), "--max-entries", "1", "--out", str(out_file)]
    )
    assert code == 0
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err == ""
    assert out_file.exists()
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    written = out_file.read_text(encoding="utf-8")
    assert "[[alpha]]" in written
    assert "[[beta]]" not in written
    assert "[... truncated: 1 of 2 index lines shown;" in written

    code = cli.main(["context", "--memory-dir", str(mem), "--max-entries", "1"])
    assert code == 0
    printed = capsys.readouterr().out
    assert printed == written

    # default (5) shows all entries of this small index with no truncation note
    code = cli.main(["context", "--memory-dir", str(mem)])
    assert code == 0
    default_out = capsys.readouterr().out
    assert "[[alpha]]" in default_out and "[[beta]]" in default_out
    assert "truncated" not in default_out

    # invalid --max-entries is a configuration error (exit 2) naming range 1–500
    for bad in ("0", "501", "abc"):
        code = cli.main(["context", "--memory-dir", str(mem), "--max-entries", bad])
        assert code == 2
        err = capsys.readouterr().err
        assert "1–500" in err and "DREAMING_CONTEXT_MAX_ENTRIES" in err

    # removed --max-chars is an argparse usage error (exit 2)
    code = cli.main(["context", "--memory-dir", str(mem), "--max-chars", "4096"])
    assert code == 2
    err = capsys.readouterr().err
    assert "--max-chars" in err


def test_context_cli_cli_overrides_env_and_env_overrides_dotenv(tmp_path, monkeypatch, capsys):
    mem, entries = make_entry_memory(tmp_path, 8, desc_len=10)
    monkeypatch.setenv("DREAMING_MEMORY_DIR", str(mem))
    monkeypatch.setenv("DREAMING_CONTEXT_MAX_ENTRIES", "3")
    code = cli.main(["context"])
    assert code == 0
    out = capsys.readouterr().out
    assert "topic-002" in out and "topic-003" not in out
    assert "truncated: 3 of 8 index lines shown" in out

    # CLI flag wins over env
    code = cli.main(["context", "--max-entries", "2"])
    assert code == 0
    out2 = capsys.readouterr().out
    assert "topic-001" in out2 and "topic-002" not in out2
    assert "truncated: 2 of 8 index lines shown" in out2

    # .env is used when neither CLI nor env sets the value
    monkeypatch.delenv("DREAMING_CONTEXT_MAX_ENTRIES", raising=False)
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {"DREAMING_CONTEXT_MAX_ENTRIES": "4"})
    code = cli.main(["context"])
    assert code == 0
    out3 = capsys.readouterr().out
    assert "topic-003" in out3 and "topic-004" not in out3
    assert "truncated: 4 of 8 index lines shown" in out3


def test_context_cli_ignores_removed_max_chars_env(tmp_path, monkeypatch, capsys):
    mem, entries = make_entry_memory(tmp_path, 7, desc_len=10)
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    monkeypatch.setenv("DREAMING_MEMORY_DIR", str(mem))
    monkeypatch.delenv("DREAMING_CONTEXT_MAX_ENTRIES", raising=False)
    monkeypatch.setenv("DREAMING_CONTEXT_MAX_CHARS", "0")
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})
    code = cli.main(["context"])
    assert code == 0
    out = capsys.readouterr().out
    assert "topic-004" in out and "topic-005" not in out
    assert "truncated: 5 of 7 index lines shown" in out


def test_context_out_file_error_returns_nonzero(tmp_path):
    mem = make_memory(tmp_path)
    cfg = _cfg(tmp_path, mem)
    out = tmp_path / "as_dir"
    out.mkdir()

    err = io.StringIO()
    code = run_context(cfg, out_path=out, err=err)
    assert code == 1
    assert "could not write" in err.getvalue()
