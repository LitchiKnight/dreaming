import os
import stat
from pathlib import Path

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


def test_build_context_contains_header_abs_path_and_full_index(tmp_path):
    mem = make_memory(tmp_path)
    text = build_context(mem, 4096)
    abs_mem = mem.resolve()
    assert text.startswith(
        HEADER_TEMPLATE.format(memory_dir=abs_mem)
    )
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
    # deterministic: no timestamps / random content, identical on repeat calls
    assert build_context(mem, 4096) == text
    assert build_context(mem, 1_000_000) == text


def test_build_context_disabled_is_byte_identical_to_legacy(tmp_path):
    mem = make_memory(tmp_path)
    index = (mem / "_index.md").read_text(encoding="utf-8")
    expected = HEADER_TEMPLATE.format(memory_dir=mem.resolve()) + "\n\n" + index
    if not expected.endswith("\n"):
        expected += "\n"
    assert build_context(mem, 4096, context_ranking="disabled") == expected
    assert build_context(mem, 4096, context_ranking="disabled") == expected
    # ranking enabled must differ here (no headings, sorted entries)
    assert build_context(mem, 4096) != expected

    # legacy truncation keeps original lines (including headings) and counts entries
    entries = [f"[[topic-{i:03d}]] — description number {i:03d}" for i in range(40)]
    index_text = "# Memory index\n\n## Topics\n" + "\n".join(entries) + "\n"
    mem2 = make_memory(tmp_path / "trunc", index_text)
    text = build_context(mem2, 700, context_ranking="disabled")
    assert len(text) <= 700
    assert "## Topics" in text
    assert "[... truncated:" in text
    assert "[[topic-000]]" in text
    # enabled at the same limit has no headings
    enabled = build_context(mem2, 700)
    assert len(enabled) <= 700
    assert "# Memory index" not in enabled and "## Topics" not in enabled


def test_build_context_truncation_keeps_whole_lines_and_respects_max_chars(tmp_path):
    entries = [f"[[topic-{i:03d}]] — a fairly long description of topic number {i:03d}" for i in range(60)]
    index_text = "# Memory index\n\n## Topics\n" + "\n".join(entries) + "\n"
    mem = make_memory(tmp_path, index_text)
    max_chars = 700
    text = build_context(mem, max_chars)
    assert len(text) <= max_chars
    assert str(mem.resolve()) in text
    lines = text.splitlines()
    # every kept index line is a complete line from the index (never cut mid-line)
    index_lines = set(index_text.splitlines())
    body_lines = lines[2:]  # after header + blank line
    assert body_lines, "expected some index lines to be kept"
    note = body_lines[-1]
    assert note.startswith("[... truncated: ")
    assert f"full index: {(mem / '_index.md').resolve()}]" in note
    kept = body_lines[:-1]
    assert kept
    for line in kept:
        assert line in index_lines
    import re

    match = re.search(r"truncated: (\d+) of (\d+) index lines shown", note)
    assert match
    shown, total = int(match.group(1)), int(match.group(2))
    assert total == len(entries)
    assert 0 < shown < total
    assert shown == sum(1 for line in kept if INDEX_ENTRY_RE.match(line))
    # a larger limit keeps more lines; full output fits when limit is huge
    bigger = build_context(mem, 8000)
    assert len(bigger) <= 8000 and "truncated:" not in bigger
    assert all(line in bigger for line in entries)


def test_build_context_first_line_does_not_fit_gives_k_zero(tmp_path):
    long_first = "[[huge]] — " + ("x" * 2000)
    index_text = "# Index\n" + long_first + "\n[[small]] — ok\n"
    mem = make_memory(tmp_path, index_text)
    text = build_context(mem, 512)
    assert len(text) <= 512
    assert "truncated: 0 of 2 index lines shown" in text
    assert long_first not in text
    assert "[[small]]" not in text


def test_build_context_extreme_long_path_still_within_limit(tmp_path):
    deep = tmp_path
    for i in range(3):
        deep = deep / (f"very-long-directory-name-segment-{i}-" + "a" * 70)
    deep.mkdir(parents=True)
    (deep / "_index.md").write_text("# Index\n[[a]] — one\n" + "x" * 2000 + "\n", encoding="utf-8")
    text = build_context(deep, 512)
    assert len(text) <= 512
    assert "truncated" in text
    assert "Index" in text or "Memory" in text


def test_build_context_errors_for_missing_and_empty(tmp_path):
    with pytest.raises(ContextError):
        build_context(tmp_path / "missing", 4096)
    mem = tmp_path / "mem"
    mem.mkdir()
    with pytest.raises(ContextError):
        build_context(mem, 4096)  # no _index.md
    (mem / "_index.md").write_text("   \n\n", encoding="utf-8")
    with pytest.raises(ContextError):
        build_context(mem, 4096)  # empty _index.md


def _cfg(tmp_path, mem):
    return resolve_config(
        cli={"memory_dir": str(mem)},
        environ={"DREAMING_API_KEY": TEST_API_KEY, "DREAMING_BASE_URL": "https://api.deepseek.com", **TEST_MODEL_ENV},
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
    code = cli.main(["context", "--memory-dir", str(mem), "--max-chars", "512", "--out", str(out_file)])
    assert code == 0
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err == ""
    assert out_file.exists()
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    written = out_file.read_text(encoding="utf-8")
    assert len(written) <= 512
    assert "[[alpha]]" in written

    code = cli.main(["context", "--memory-dir", str(mem)])
    assert code == 0
    printed = capsys.readouterr().out
    assert printed == written

    # invalid --max-chars is a configuration error (exit 2)
    code = cli.main(["context", "--memory-dir", str(mem), "--max-chars", "100"])
    assert code == 2
    assert "512" in capsys.readouterr().err


def test_context_out_file_error_returns_nonzero(tmp_path):
    mem = make_memory(tmp_path)
    cfg = _cfg(tmp_path, mem)
    out = tmp_path / "as_dir"
    out.mkdir()
    import io

    err = io.StringIO()
    code = run_context(cfg, out_path=out, err=err)
    assert code == 1
    assert "could not write" in err.getvalue()
