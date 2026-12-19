import os
import threading
from pathlib import Path

import pytest

from dreaming.filedb import MemoryStore
from dreaming.tools import TOOL_DEFINITIONS, TOOL_NAMES, ToolBox


@pytest.fixture
def env(tmp_path):
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    (transcripts / "01-example.txt").write_text("SESSION s1\nUSER:\nhello transcript\nSECRET line\n", encoding="utf-8")
    memory = tmp_path / "memory_store"
    memory.mkdir()
    (memory / "existing.md").write_text(
        "---\nname: existing\ndescription: existing file\n---\n\nAlpha fact\nBeta fact\nGamma fact\n",
        encoding="utf-8",
    )
    store = MemoryStore(memory)
    box = ToolBox(store, transcripts)
    return {"tmp": tmp_path, "transcripts": transcripts, "memory": memory, "store": store, "box": box}


def test_exactly_five_tools():
    assert TOOL_NAMES == ("read", "write", "edit", "glob", "grep")
    names = [t["function"]["name"] for t in TOOL_DEFINITIONS]
    assert names == ["read", "write", "edit", "glob", "grep"]
    for tool in TOOL_DEFINITIONS:
        assert tool["type"] == "function"
        assert "parameters" in tool["function"]


def test_read_line_numbers_and_pagination(env):
    box, memory = env["box"], env["memory"]
    target = str(memory / "existing.md")
    out = box.execute("read", {"path": target})
    assert "     1\t---" in out
    assert "Beta fact" in out
    page = box.execute("read", {"path": target, "offset": 5, "limit": 2})
    assert page.splitlines()[0].startswith("     5\t")
    assert "Alpha fact" in page
    assert "Beta fact" not in page
    assert "showing lines 5-6 of 8" in page
    assert "offset=7" in page
    # relative path resolves against the memory directory
    rel = box.execute("read", {"path": "existing.md", "offset": 6, "limit": 1})
    assert "Alpha fact" in rel


def test_read_errors(env):
    box, memory, transcripts = env["box"], env["memory"], env["transcripts"]
    assert box.execute("read", {"path": str(memory / "nope.md")}).startswith("Error: file not found")
    assert box.execute("read", {"path": str(memory)}).startswith("Error: path is a directory")
    assert box.execute("read", {"path": str(memory / "existing.md"), "offset": 999}).startswith("Error: offset 999")
    assert box.execute("read", {"path": str(memory / "existing.md"), "offset": 0}).startswith("Error: offset")
    assert box.execute("read", {"path": ""}).startswith("Error:")
    assert box.execute("read", {"path": 123}).startswith("Error:")
    # transcript is readable (read-only)
    out = box.execute("read", {"path": str(transcripts / "01-example.txt")})
    assert "hello transcript" in out


def test_write_and_edit_semantics(env):
    box, memory = env["box"], env["memory"]
    res = box.execute("write", {"path": "topic/new.md", "content": "line one\nline two\nline two\n"})
    assert res.startswith("Wrote ")
    assert (memory / "topic" / "new.md").read_text() == "line one\nline two\nline two\n"
    assert box.execute("write", {"path": "topic/new.md", "content": 5}).startswith("Error: content must be a string")

    res = box.execute("edit", {"path": "topic/new.md", "old_string": "line one", "new_string": "line 1"})
    assert "Replaced 1 occurrence" in res
    assert "line 1\n" in (memory / "topic" / "new.md").read_text()

    ambiguous = box.execute("edit", {"path": "topic/new.md", "old_string": "line two", "new_string": "x"})
    assert ambiguous.startswith("Error: old_string occurs 2 times")
    all_res = box.execute("edit", {"path": "topic/new.md", "old_string": "line two", "new_string": "x", "replace_all": True})
    assert "Replaced 2 occurrence" in all_res
    assert (memory / "topic" / "new.md").read_text() == "line 1\nx\nx\n"

    missing = box.execute("edit", {"path": "topic/new.md", "old_string": "not here", "new_string": "y"})
    assert missing.startswith("Error: old_string not found")
    assert box.execute("edit", {"path": "topic/absent.md", "old_string": "a", "new_string": "b"}).startswith("Error: file not found")
    assert box.execute("edit", {"path": "topic/new.md", "old_string": "", "new_string": "b"}).startswith("Error: old_string")


def test_glob(env):
    box, memory, transcripts = env["box"], env["memory"], env["transcripts"]
    (memory / "sub").mkdir()
    (memory / "sub" / "nested.md").write_text("x", encoding="utf-8")
    (memory / "notes.txt").write_text("x", encoding="utf-8")
    out = box.execute("glob", {"pattern": "**/*.md"})
    lines = out.splitlines()
    assert str(memory / "existing.md") in lines
    assert str(memory / "sub" / "nested.md") in lines
    assert all(not line.endswith(".txt") for line in lines)
    out = box.execute("glob", {"pattern": "*.md", "path": str(transcripts)})
    # no .md in transcripts
    assert out.startswith("No paths matched")
    out = box.execute("glob", {"pattern": "*.txt", "path": str(transcripts)})
    assert str(transcripts / "01-example.txt") in out
    assert box.execute("glob", {"pattern": "../*.md"}).startswith("Error:")
    assert box.execute("glob", {"pattern": "/etc/*"}).startswith("Error:")
    assert box.execute("glob", {"pattern": "*", "path": str(memory / "nope")}).startswith("Error:")


def test_grep(env):
    box, memory, transcripts = env["box"], env["memory"], env["transcripts"]
    (memory / "sub").mkdir()
    (memory / "sub" / "other.md").write_text("alpha lowercase\nnothing\n", encoding="utf-8")
    out = box.execute("grep", {"pattern": "Beta|Gamma"})
    assert "existing.md:7: Beta fact" in out
    assert "existing.md:8: Gamma fact" in out
    out = box.execute("grep", {"pattern": "ALPHA", "ignore_case": True})
    assert "other.md:1: alpha lowercase" in out
    out = box.execute("grep", {"pattern": "Beta", "glob": "*.md", "context": 1})
    assert "existing.md:6- Alpha fact" in out and "existing.md:7: Beta fact" in out
    out = box.execute("grep", {"pattern": "hello", "path": str(transcripts)})
    assert "01-example.txt:3: hello transcript" in out
    out = box.execute("grep", {"pattern": "SESSION", "path": str(transcripts / "01-example.txt")})
    assert "01-example.txt:1: SESSION s1" in out
    assert box.execute("grep", {"pattern": "zzz-not-found"}).startswith("No matches")
    assert box.execute("grep", {"pattern": "["}).startswith("Error: invalid regular expression")
    out = box.execute("grep", {"pattern": "fact", "head_limit": 1})
    assert "stopped at head_limit=1" in out


def test_sandbox_path_traversal_and_outside_absolute(env):
    box, memory, tmp = env["box"], env["memory"], env["tmp"]
    outside = tmp / "outside.txt"
    outside.write_text("top secret", encoding="utf-8")
    # '..' traversal
    r = box.execute("read", {"path": "../outside.txt"})
    assert r.startswith("Error:") and "traversal" in r
    r = box.execute("write", {"path": str(memory / "sub" / ".." / ".." / "outside.txt"), "content": "x"})
    assert r.startswith("Error:") and "traversal" in r
    assert outside.read_text() == "top secret"
    # outside absolute path
    r = box.execute("read", {"path": str(outside)})
    assert r.startswith("Error:") and "access denied" in r
    r = box.execute("write", {"path": str(outside), "content": "x"})
    assert r.startswith("Error:") and "access denied" in r
    r = box.execute("write", {"path": "/tmp/dreaming-should-not-exist.txt", "content": "x"})
    assert r.startswith("Error:") and "access denied" in r
    assert not Path("/tmp/dreaming-should-not-exist.txt").exists()
    # transcript directory is read-only
    r = box.execute("write", {"path": str(env["transcripts"] / "01-example.txt"), "content": "x"})
    assert r.startswith("Error:") and "read-only" in r
    r = box.execute("edit", {"path": str(env["transcripts"] / "01-example.txt"), "old_string": "hello", "new_string": "bye"})
    assert r.startswith("Error:") and "read-only" in r
    assert "hello transcript" in (env["transcripts"] / "01-example.txt").read_text()
    # cannot write the memory directory itself
    assert box.execute("write", {"path": str(memory), "content": "x"}).startswith("Error:")
    # errors from grep/glob outside
    assert box.execute("grep", {"pattern": "secret", "path": str(outside)}).startswith("Error: access denied")
    assert box.execute("glob", {"pattern": "*", "path": str(tmp)}).startswith("Error: access denied")


def test_sandbox_symlink_escape(env):
    box, memory, transcripts, tmp = env["box"], env["memory"], env["transcripts"], env["tmp"]
    outside = tmp / "outside.txt"
    outside.write_text("top secret", encoding="utf-8")
    link = memory / "escape-link.md"
    os.symlink(outside, link)
    link_dir = memory / "escape-dir"
    os.symlink(tmp, link_dir)
    r = box.execute("read", {"path": str(link)})
    assert r.startswith("Error:") and "access denied" in r
    r = box.execute("write", {"path": str(link), "content": "pwned"})
    assert r.startswith("Error:") and "access denied" in r
    assert outside.read_text() == "top secret"
    r = box.execute("write", {"path": str(link_dir / "new.txt"), "content": "pwned"})
    assert r.startswith("Error:") and "access denied" in r
    assert not (tmp / "new.txt").exists()
    assert box.execute("read", {"path": str(link_dir / "outside.txt")}).startswith("Error: access denied")
    # grep/glob must not follow the escaping symlink
    assert "top secret" not in box.execute("grep", {"pattern": "secret"})
    assert str(outside) not in box.execute("glob", {"pattern": "**/*.md"})
    # symlink inside memory that points into the transcript dir: read ok, write refused
    tlink = memory / "to-transcript.txt"
    os.symlink(transcripts / "01-example.txt", tlink)
    assert "hello transcript" in box.execute("read", {"path": str(tlink)})
    assert "read-only" in box.execute("write", {"path": str(tlink), "content": "x"})


def test_unknown_tool_and_bad_arguments(env):
    box = env["box"]
    assert "unknown tool" in box.execute("shell", {"cmd": "ls"})
    assert "must be a JSON object" in box.execute("read", "not a dict")
    assert "must be a JSON object" in box.execute("read", None)


def test_concurrent_targeted_edits_keep_every_index_entry(env):
    box, memory = env["box"], env["memory"]
    (memory / "_index.md").write_text("# Index\n\n## Topics\n", encoding="utf-8")
    n = 16
    errors = []

    def worker(i):
        try:
            res = box.execute(
                "edit",
                {
                    "path": "_index.md",
                    "old_string": "## Topics\n",
                    "new_string": f"## Topics\n[[topic-{i}]] — entry {i}\n",
                },
            )
            if not res.startswith("Replaced"):
                errors.append(res)
        except Exception as exc:  # pragma: no cover
            errors.append(repr(exc))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    text = (memory / "_index.md").read_text()
    for i in range(n):
        assert f"[[topic-{i}]] — entry {i}" in text
    assert box.execute("write", {"path": "concurrent.md", "content": "x"}) == f"Wrote 1 bytes to {memory / 'concurrent.md'}"
