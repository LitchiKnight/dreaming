import io
import json
import os
import stat
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dreaming import cli
from dreaming.config import ConfigError, resolve_config
from dreaming.filedb import MemoryStore
from dreaming.tools import ToolBox
from dreaming.versions import (
    VersionError,
    VersionStore,
    diff_versions,
    list_versions,
    read_memory_tree,
    redact_secrets,
    restore_version,
    run_versions,
    sha256_text,
    show_version,
)

from helpers import TEST_API_KEY, ScriptedLLM, chat_result, make_config
from test_orchestrator import build_script, find_record_dir

BASE_TIME = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)


class Clock:
    def __init__(self, dt=BASE_TIME):
        self.dt = dt

    def __call__(self):
        return self.dt

    def advance(self, **kwargs):
        self.dt = self.dt + timedelta(**kwargs)
        return self.dt


def make_store(tmp_path, mem=None, *, clock=None, retention_days=30):
    mem = mem or (tmp_path / "memory")
    return VersionStore(
        tmp_path / "memory_versions",
        memory_dir=mem,
        retention_days=retention_days,
        now_fn=clock or Clock(),
    )


def attached_store(mem, vstore):
    store = MemoryStore(mem, version_store=vstore)
    store.version_run_id = "run-1"
    return store


def ctx(agent="transcript-analyzer", thread="t1"):
    return {"run_id": "run-1", "agent": agent, "thread_id": thread}


def test_toolbox_write_edit_capture_and_baseline(tmp_path):
    mem = tmp_path / "memory_store"
    mem.mkdir()
    (mem / "existing.md").write_text("old content\n", encoding="utf-8")
    (mem / "_index.md").write_text("# Index\n[[existing]] — x\n", encoding="utf-8")
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    clock = Clock()
    vstore = make_store(tmp_path, mem, clock=clock)
    store = attached_store(mem, vstore)
    box = ToolBox(store, transcripts)

    res1 = box.execute("write", {"path": "topic/new.md", "content": "new fact\n"}, context=ctx())
    assert res1 == f"Wrote 9 bytes to {mem.resolve() / 'topic' / 'new.md'}"
    assert (mem / "topic" / "new.md").read_text() == "new fact\n"
    clock.advance(seconds=1)
    res2 = box.execute(
        "edit",
        {"path": "existing.md", "old_string": "old content", "new_string": "new content"},
        context=ctx(agent="memory-organizer", thread="t9"),
    )
    assert res2 == f"Replaced 1 occurrence(s) in {mem.resolve() / 'existing.md'}"
    assert (mem / "existing.md").read_text() == "new content\n"

    records = vstore.read_records()
    assert [r["action"] for r in records] == ["baseline", "create", "edit"]
    baseline, create, edit = records
    assert baseline["kind"] == "snapshot" and baseline["action"] == "baseline"
    assert set(baseline["files"]) == {"existing.md", "_index.md"}
    assert create["kind"] == "file"
    assert create["path"] == "topic/new.md"
    assert create["agent"] == "transcript-analyzer" and create["thread_id"] == "t1" and create["run_id"] == "run-1"
    assert create["before"] is None and create["after"] is not None
    assert vstore.read_blob(create["after"]) == "new fact\n"
    assert edit["path"] == "existing.md"
    assert edit["agent"] == "memory-organizer" and edit["thread_id"] == "t9"
    assert edit["before"] == baseline["files"]["existing.md"]
    assert vstore.read_blob(edit["before"]) == "old content\n"
    assert vstore.read_blob(edit["after"]) == "new content\n"
    assert edit["before"] != edit["after"]
    # ids are unique and lexicographically sortable
    ids = [r["id"] for r in records]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    # memory directory contains only the expected files (no temp leftovers)
    assert (mem / "topic" / "new.md").exists() and not any(p.name.startswith(".dreaming-") for p in mem.rglob("*"))


def test_tool_outputs_identical_without_version_store(tmp_path):
    def build(with_store):
        mem = tmp_path / ("mem-v" if with_store else "mem-plain")
        mem.mkdir()
        transcripts = tmp_path / "t"
        transcripts.mkdir(exist_ok=True)
        if with_store:
            vstore = make_store(tmp_path / "v", mem)
            store = attached_store(mem, vstore)
        else:
            store = MemoryStore(mem)
        return ToolBox(store, transcripts), mem

    box_v, mem_v = build(True)
    box_p, mem_p = build(False)
    for box, mem in ((box_v, mem_v), (box_p, mem_p)):
        args = {"path": "a.md", "content": "hello\n"}
        assert box.execute("write", args).replace(str(mem), "<M>") == "Wrote 6 bytes to <M>/a.md"
        assert box.execute("edit", {"path": "a.md", "old_string": "hello", "new_string": "bye"}).replace(str(mem), "<M>") == "Replaced 1 occurrence(s) in <M>/a.md"
        assert (mem / "a.md").read_text() == "bye\n"


def test_sweep_placeholders_records_delete(tmp_path):
    mem = tmp_path / "mem"
    mem.mkdir()
    (mem / "target.md").write_text("fact\n", encoding="utf-8")
    (mem / "old.md").write_text("MOVED TO [[target]]\n", encoding="utf-8")
    (mem / "_index.md").write_text("# Index\n", encoding="utf-8")
    vstore = make_store(tmp_path, mem)
    store = attached_store(mem, vstore)
    store.version_run_id = "run-sweep"
    deleted, left = store.sweep_placeholders()
    assert deleted == [{"file": "old.md", "target": "target"}]
    assert left == []
    assert not (mem / "old.md").exists()
    records = vstore.read_records()
    assert records[0]["action"] == "baseline"
    delete_rec = records[-1]
    assert delete_rec["action"] == "delete"
    assert delete_rec["path"] == "old.md"
    assert delete_rec["reason"] == "placeholder-cleanup"
    assert delete_rec["agent"] == "orchestrator"
    assert delete_rec["run_id"] == "run-sweep"
    assert delete_rec["before"] is not None and delete_rec["after"] is None
    assert vstore.read_blob(delete_rec["before"]) == "MOVED TO [[target]]\n"


def test_concurrent_toolbox_writes_do_not_lose_versions(tmp_path):
    mem = tmp_path / "mem"
    mem.mkdir()
    transcripts = tmp_path / "t"
    transcripts.mkdir()
    vstore = make_store(tmp_path, mem)
    store = attached_store(mem, vstore)
    box = ToolBox(store, transcripts)
    n_threads = 10
    errors: list[str] = []

    def worker(i):
        try:
            for j in range(3):
                res = box.execute(
                    "write",
                    {"path": f"f-{i}-{j}.md", "content": f"content {i} {j}\n"},
                    context=ctx(thread=f"t{i}"),
                )
                if not res.startswith("Wrote "):
                    errors.append(res)
                res2 = box.execute(
                    "edit",
                    {"path": f"f-{i}-{j}.md", "old_string": f"content {i} {j}", "new_string": f"edited {i} {j}"},
                    context=ctx(thread=f"t{i}"),
                )
                if not res2.startswith("Replaced 1"):
                    errors.append(res2)
        except Exception as exc:  # pragma: no cover
            errors.append(repr(exc))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    records = vstore.read_records()
    assert len(records) == n_threads * 3 * 2
    assert not any(r["action"] == "baseline" for r in records)  # memory was empty
    ids = [r["id"] for r in records]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    paths_created = {r["path"] for r in records if r["action"] == "create"}
    assert len(paths_created) == n_threads * 3
    assert sum(1 for r in records if r["action"] == "edit") == n_threads * 3
    for r in records:
        assert r["thread_id"] in {f"t{i}" for i in range(n_threads)}
        if r["before"]:
            vstore.read_blob(r["before"])
        if r["after"]:
            vstore.read_blob(r["after"])
    # every file ends with edited content
    for i in range(n_threads):
        for j in range(3):
            assert (mem / f"f-{i}-{j}.md").read_text() == f"edited {i} {j}\n"


def _history(tmp_path, clock=None):
    mem = tmp_path / "memory"
    mem.mkdir()
    transcripts = tmp_path / "t"
    transcripts.mkdir()
    clock = clock or Clock()
    vstore = make_store(tmp_path, mem, clock=clock)
    store = attached_store(mem, vstore)
    box = ToolBox(store, transcripts)
    box.execute("write", {"path": "a.md", "content": "alpha\n"}, context=ctx())
    clock.advance(seconds=1)
    box.execute("edit", {"path": "a.md", "old_string": "alpha\n", "new_string": "alpha\nbeta\n"}, context=ctx())
    clock.advance(seconds=1)
    box.execute("write", {"path": "b.md", "content": "bee\n"}, context=ctx())
    clock.advance(seconds=1)
    box.execute("write", {"path": "sub/c.md", "content": "cee\n"}, context=ctx())
    recs = vstore.read_records()
    return mem, vstore, box, recs


def test_list_show_and_diff(tmp_path):
    mem, vstore, box, recs = _history(tmp_path)
    ids = [r["id"] for r in recs]
    assert [r["action"] for r in recs] == ["create", "edit", "create", "create"]

    out = io.StringIO()
    assert list_versions(vstore, out=out) == 0
    lines = out.getvalue().splitlines()
    assert len(lines) == 4
    assert ids[-1] in lines[0] and ids[0] in lines[-1]
    assert "a.md" in out.getvalue() and "create" in out.getvalue() and "edit" in out.getvalue()

    out = io.StringIO()
    list_versions(vstore, limit=2, out=out)
    assert len(out.getvalue().splitlines()) == 2

    out = io.StringIO()
    list_versions(vstore, file="a.md", out=out)
    file_lines = out.getvalue().splitlines()
    assert len(file_lines) == 2
    assert ids[1] in file_lines[0] and ids[0] in file_lines[1]

    out = io.StringIO()
    list_versions(vstore, as_json=True, out=out)
    data = json.loads(out.getvalue())
    assert [r["id"] for r in data] == list(reversed(ids))

    # show create version: contains full content as a diff
    out = io.StringIO()
    assert show_version(vstore, ids[0], out=out) == 0
    text = out.getvalue()
    assert f"Version: {ids[0]}" in text and "Path: a.md" in text and "Action: create" in text
    assert "+alpha" in text
    # show edit version: diff relative to previous version
    out = io.StringIO()
    assert show_version(vstore, ids[1], out=out) == 0
    text = out.getvalue()
    assert f"Version: {ids[1]}" in text and "+beta" in text
    # show a file in a snapshot (baseline with pre-existing file)
    mem2 = tmp_path / "mem2"
    mem2.mkdir()
    (mem2 / "x.md").write_text("old\n", encoding="utf-8")
    v2 = make_store(tmp_path / "v2", mem2)
    base = v2.ensure_baseline(mem2)
    out = io.StringIO()
    assert show_version(v2, base["id"], file="x.md", out=out) == 0
    assert "Status: added in this version" in out.getvalue() and "+old" in out.getvalue()
    out = io.StringIO()
    assert show_version(v2, base["id"], out=out) == 0
    assert "Files: 1" in out.getvalue() and "added x.md" in out.getvalue()

    # diff two versions
    out = io.StringIO()
    assert diff_versions(vstore, ids[0], ids[3], out=out) == 0
    text = out.getvalue()
    assert "added b.md" in text and "added sub/c.md" in text and "modified a.md" in text
    assert "+beta" in text
    out = io.StringIO()
    assert diff_versions(vstore, ids[1], ids[1], out=out) == 0
    assert "No differences." in out.getvalue()
    # diff against current memory directory (modify memory manually)
    (mem / "a.md").write_text("alpha\nbeta\ngamma\n")
    (mem / "d.md").write_text("dee\n")
    (mem / "b.md").unlink()
    out = io.StringIO()
    assert diff_versions(vstore, ids[3], out=out, memory_dir=mem) == 0
    text = out.getvalue()
    assert "added d.md" in text and "deleted b.md" in text and "modified a.md" in text
    assert "+gamma" in text


def test_restore_roundtrip_with_pre_restore_and_confirm(tmp_path):
    mem, vstore, box, recs = _history(tmp_path)
    ids = [r["id"] for r in recs]
    target_v2 = ids[2]  # a.md alpha beta, b.md, no sub/c.md
    current_v4_texts = read_memory_tree(mem)
    records_dir = tmp_path / "records"
    records_dir.mkdir()
    (records_dir / "keep.txt").write_text("untouched", encoding="utf-8")

    # non-TTY without --yes -> exit 2, nothing changed
    err = io.StringIO()
    assert restore_version(vstore, target_v2, yes=False, memory_dir=mem, err=err, is_tty=False) == 2
    assert "TTY" in err.getvalue() or "--yes" in err.getvalue()
    assert read_memory_tree(mem) == current_v4_texts

    # interactive decline -> cancelled, nothing changed
    out = io.StringIO()
    code = restore_version(
        vstore, target_v2, yes=False, memory_dir=mem, out=out, is_tty=True, input_fn=lambda p: "n"
    )
    assert code == 1
    assert "cancelled" in out.getvalue().lower()
    assert read_memory_tree(mem) == current_v4_texts

    # restore to v2
    out = io.StringIO()
    assert restore_version(vstore, target_v2, yes=True, memory_dir=mem, out=out) == 0
    restored = read_memory_tree(mem)
    assert restored == {"a.md": "alpha\nbeta\n", "b.md": "bee\n"}
    assert not (mem / "sub").exists()  # empty directory pruned
    assert "Restored" in out.getvalue()
    new_recs = vstore.read_records()
    assert new_recs[-2]["action"] == "pre-restore"
    assert new_recs[-1]["action"] == "restore"
    assert new_recs[-2]["files"] == {
        rel: sha256_text(text) for rel, text in sorted(current_v4_texts.items())
    }
    assert new_recs[-1]["files"] == {
        "a.md": sha256_text("alpha\nbeta\n"),
        "b.md": sha256_text("bee\n"),
    }
    pre_id = new_recs[-2]["id"]

    # records/ was not modified
    assert (records_dir / "keep.txt").read_text() == "untouched"

    # restoring the pre-restore snapshot brings the previous state back
    assert restore_version(vstore, pre_id, yes=True, memory_dir=mem) == 0
    assert read_memory_tree(mem) == current_v4_texts

    # missing memory directory -> exit 3
    err = io.StringIO()
    assert restore_version(vstore, target_v2, yes=True, memory_dir=tmp_path / "nope", err=err) == 3
    assert "not found" in err.getvalue().lower()
    # unknown version -> VersionError / exit 3 through CLI helper
    with pytest.raises(VersionError):
        show_version(vstore, "v-does-not-exist", out=io.StringIO())


def test_redact_versions_memory_and_records(tmp_path):
    mem = tmp_path / "memory"
    mem.mkdir()
    transcripts = tmp_path / "t"
    transcripts.mkdir()
    clock = Clock()
    vstore = make_store(tmp_path, mem, clock=clock)
    store = attached_store(mem, vstore)
    box = ToolBox(store, transcripts)
    box.execute("write", {"path": "a.md", "content": "intro SECRET-A keep-me\n"}, context=ctx())
    clock.advance(seconds=1)
    box.execute(
        "edit",
        {"path": "a.md", "old_string": "intro SECRET-A keep-me\n", "new_string": "intro SECRET-A keep-me\nsecond SECRET-A line\n"},
        context=ctx(),
    )
    clock.advance(seconds=1)
    box.execute("write", {"path": "sub/b.md", "content": "other SECRET-B and SECRET-A\n"}, context=ctx())
    clock.advance(seconds=1)
    box.execute("write", {"path": "_index.md", "content": "# Index\n[[a]] — SECRET-A\n"}, context=ctx())

    records_dir = tmp_path / "records"
    snap_dir = records_dir / "20261219T000000Z"
    (snap_dir / "memory_before").mkdir(parents=True)
    (snap_dir / "memory_after").mkdir(parents=True)
    (snap_dir / "memory_before" / "a.md").write_text("intro SECRET-A keep-me\n")
    (snap_dir / "memory_after" / "a.md").write_text("intro SECRET-A keep-me\nsecond SECRET-A line\n")
    unrelated = snap_dir / "notes.txt"
    unrelated.write_text("do not touch SECRET-A here\n")

    objects_before = sorted(p.name for p in (tmp_path / "memory_versions" / "objects").iterdir())
    out = io.StringIO()
    assert redact_secrets(
        vstore,
        ["SECRET-A", "SECRET-B"],
        replacement="[REDACTED]",
        include_records=True,
        memory_dir=mem,
        records_dir=records_dir,
        out=out,
    ) == 0
    text_out = out.getvalue()
    assert "SECRET-A" not in text_out and "SECRET-B" not in text_out
    assert "Redacted" in text_out and "hit(s)" in text_out
    assert "[REDACTED]" not in text_out  # only hit counts are printed

    # blob file names are unchanged (in-place keyed rewrite)
    assert sorted(p.name for p in (tmp_path / "memory_versions" / "objects").iterdir()) == objects_before
    # no blob contains the secrets; other content preserved
    for blob in (tmp_path / "memory_versions" / "objects").iterdir():
        content = blob.read_text()
        assert "SECRET-A" not in content and "SECRET-B" not in content
    assert "[REDACTED]" in vstore.read_blob(vstore.read_records()[1]["after"])
    assert "keep-me" in vstore.read_blob(vstore.read_records()[1]["after"])
    # current memory redacted, other content intact
    a_text = (mem / "a.md").read_text()
    assert "SECRET-A" not in a_text and "[REDACTED]" in a_text and "keep-me" in a_text
    assert "SECRET-B" not in (mem / "sub" / "b.md").read_text()
    assert "[REDACTED]" in (mem / "_index.md").read_text()
    assert "[[a]] — " in (mem / "_index.md").read_text()
    # records memory_before/memory_after redacted; other records files untouched
    assert "SECRET-A" not in (snap_dir / "memory_before" / "a.md").read_text()
    assert "SECRET-A" not in (snap_dir / "memory_after" / "a.md").read_text()
    assert "[REDACTED]" in (snap_dir / "memory_after" / "a.md").read_text()
    assert "SECRET-A" in unrelated.read_text()
    # versions.jsonl never had secrets; audit has only counts and no secret
    versions_text = (tmp_path / "memory_versions" / "versions.jsonl").read_text()
    audit_text = (tmp_path / "memory_versions" / "audit.jsonl").read_text()
    for secret in ("SECRET-A", "SECRET-B"):
        assert secret not in versions_text and secret not in audit_text
    audit_lines = [json.loads(line) for line in audit_text.splitlines() if line.strip()]
    redact_audit = [a for a in audit_lines if a.get("event") == "redact"]
    assert len(redact_audit) == 1
    assert redact_audit[0]["files_hit"] > 0 and redact_audit[0]["hits"] > 0
    assert redact_audit[0]["include_records"] is True
    assert set(redact_audit[0]["scope_hits"]) == {"objects", "memory", "records"}
    # redact snapshot record present
    recs = vstore.read_records()
    assert recs[-1]["action"] == "redact" and recs[-1]["kind"] == "snapshot"

    # show/diff/restore still work after redaction
    out = io.StringIO()
    edit_id = recs[1]["id"]
    assert show_version(vstore, edit_id, out=out) == 0
    shown = out.getvalue()
    assert "SECRET-A" not in shown and "[REDACTED]" in shown and "keep-me" in shown
    out = io.StringIO()
    assert diff_versions(vstore, recs[0]["id"], recs[1]["id"], out=out) == 0
    assert "SECRET-A" not in out.getvalue()
    assert restore_version(vstore, recs[1]["id"], yes=True, memory_dir=mem, out=io.StringIO()) == 0
    restored = (mem / "a.md").read_text()
    assert "SECRET-A" not in restored and "[REDACTED]" in restored
    assert not (mem / "sub" / "b.md").exists()


def test_redact_without_include_records_leaves_records_and_cli_validation(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    mem = tmp_path / "mem"
    mem.mkdir()
    (mem / "a.md").write_text("token=XYZ-SECRET\n", encoding="utf-8")
    vdir = tmp_path / "versions"
    vstore = VersionStore(vdir, memory_dir=mem)
    vstore.snapshot_tree(mem, action="baseline", reason="test")
    records_dir = tmp_path / "records"
    snap = records_dir / "r1" / "memory_before"
    snap.mkdir(parents=True)
    (snap / "a.md").write_text("token=XYZ-SECRET\n")

    # CLI validation errors
    base = ["versions", "redact", "--versions-dir", str(vdir), "--memory-dir", str(mem), "--records-dir", str(records_dir)]
    assert cli.main(base) == 2
    assert cli.main(base + ["--secret", "X", "--secret-file", str(tmp_path / "f")]) == 2
    assert cli.main(base + ["--secret-file", str(tmp_path / "missing.txt")]) == 3
    empty_file = tmp_path / "empty.txt"
    empty_file.write_text("\n\n")
    assert cli.main(base + ["--secret-file", str(empty_file)]) == 2
    assert cli.main(base + ["--secret", ""]) == 2

    # --secret without --include-records: only versions + memory redacted
    code = cli.main(base + ["--secret", "XYZ-SECRET", "--replacement", "MASK"])
    assert code == 0
    out = capsys.readouterr().out
    assert "XYZ-SECRET" not in out
    assert "Redacted" in out
    assert "XYZ-SECRET" not in (mem / "a.md").read_text() and "MASK" in (mem / "a.md").read_text()
    assert "XYZ-SECRET" in (snap / "a.md").read_text()  # records untouched without --include-records
    audit = (vdir / "audit.jsonl").read_text()
    assert "XYZ-SECRET" not in audit and "MASK" not in audit
    assert json.loads(audit.splitlines()[-1])["include_records"] is False

    # --secret-file with --include-records cleans records too
    secret_file = tmp_path / "secrets.txt"
    secret_file.write_text("XYZ-SECRET\n")
    code = cli.main(base + ["--secret-file", str(secret_file), "--include-records"])
    assert code == 0
    assert "XYZ-SECRET" not in (snap / "a.md").read_text()
    assert "XYZ-SECRET" not in capsys.readouterr().out


def test_retention_pruning_removes_old_versions_and_orphan_blobs(tmp_path):
    mem = tmp_path / "mem"
    mem.mkdir()
    current_file = mem / "current.md"
    current_file.write_text("KEEP-NOW\n", encoding="utf-8")
    os.utime(current_file, (1_700_000_000, 1_700_000_000))
    mtime_before = current_file.stat().st_mtime_ns
    old_time = BASE_TIME - timedelta(days=40)
    recent_time = BASE_TIME - timedelta(days=1)
    vstore = make_store(tmp_path, mem, clock=Clock(recent_time))
    r1 = vstore.capture_change(rel_path="old.md", action="create", before_text=None, after_text="OLD-ONLY\n", now=old_time, agent="a")
    r2 = vstore.capture_change(rel_path="shared.md", action="create", before_text=None, after_text="SHARED\n", now=old_time + timedelta(seconds=1), agent="a")
    r3 = vstore.capture_change(rel_path="shared.md", action="edit", before_text="SHARED\n", after_text="SHARED-NEW\n", now=recent_time, agent="a")
    r4 = vstore.capture_change(rel_path="recent.md", action="create", before_text=None, after_text="RECENT\n", now=recent_time + timedelta(seconds=1), agent="a")
    old_only_sha = r1["after"]
    assert (tmp_path / "memory_versions" / "objects" / old_only_sha).exists()

    result = vstore.prune_expired(now=BASE_TIME, retention_days=30)
    assert result["pruned_versions"] == 2
    assert result["pruned_blobs"] == 1  # only the OLD-ONLY blob is unreferenced
    assert result["kept_versions"] == 2
    remaining = vstore.read_records()
    assert [r["id"] for r in remaining] == [r3["id"], r4["id"]]
    # old-only blob deleted; shared old blob (still referenced as r3.before) kept
    objects = {p.name for p in (tmp_path / "memory_versions" / "objects").iterdir()}
    assert old_only_sha not in objects
    assert r3["before"] in objects and r3["after"] in objects and r4["after"] in objects
    audit = [json.loads(line) for line in (tmp_path / "memory_versions" / "audit.jsonl").read_text().splitlines() if line.strip()]
    assert any(a.get("event") == "prune" and a["pruned_versions"] == 2 and a["pruned_blobs"] == 1 for a in audit)
    # current memory directory untouched
    assert current_file.read_text() == "KEEP-NOW\n"
    assert current_file.stat().st_mtime_ns == mtime_before

    # default retention is 30 days
    assert VersionStore(tmp_path / "vdefault").retention_days == 30
    # versions list command prunes old records (real clock)
    vdir2 = tmp_path / "vcmd"
    real_now = datetime.now(UTC)
    v2 = VersionStore(vdir2, memory_dir=mem)
    v2.capture_change(rel_path="old.md", action="create", before_text=None, after_text="OLD\n", now=real_now - timedelta(days=45))
    v2.capture_change(rel_path="new.md", action="create", before_text=None, after_text="NEW\n", now=real_now)
    out = io.StringIO()
    ns = cli.build_versions_parser().parse_args(["list", "--versions-dir", str(vdir2), "--memory-dir", str(mem)])
    cfg = make_config(tmp_path, versions_dir=vdir2, memory_dir=mem)
    assert run_versions(ns, cfg, out=out, err=io.StringIO()) == 0
    assert len(v2.read_records()) == 1 and v2.read_records()[0]["path"] == "new.md"
    assert "old.md" not in out.getvalue()

    # retention config range validation
    for bad in ("0", "3651"):
        with pytest.raises(ConfigError) as info:
            resolve_config(
                cli={"version_retention_days": bad},
                environ={"DEEPSEEK_API_KEY": TEST_API_KEY},
                dotenv={},
                project_root=tmp_path,
            )
        assert "1–3650" in str(info.value)


def test_versions_cli_offline_list_show_diff_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    mem = tmp_path / "mem"
    mem.mkdir()
    (mem / "_index.md").write_text("# Index\n", encoding="utf-8")
    vdir = tmp_path / "versions"
    vstore = VersionStore(vdir, memory_dir=mem)
    rec = vstore.capture_change(rel_path="_index.md", action="create", before_text=None, after_text="# Index\n", agent="test")
    base = ["--versions-dir", str(vdir), "--memory-dir", str(mem)]

    assert cli.main(["versions", "list"] + base) == 0
    out = capsys.readouterr().out
    assert rec["id"] in out and "_index.md" in out

    assert cli.main(["versions", "list", "--json"] + base) == 0
    data = json.loads(capsys.readouterr().out)
    assert isinstance(data, list) and data[0]["id"] == rec["id"]

    assert cli.main(["versions", "list", "--limit", "0"] + base) == 2
    capsys.readouterr()

    assert cli.main(["versions", "show", rec["id"]] + base) == 0
    assert "Version:" in capsys.readouterr().out

    assert cli.main(["versions", "show", "v-missing"] + base) == 3
    assert "not found" in capsys.readouterr().err.lower()

    assert cli.main(["versions", "diff", rec["id"]] + base) == 0
    assert "No differences." in capsys.readouterr().out

    assert cli.main(["versions", "diff", "v-missing"] + base) == 3
    capsys.readouterr()

    # restore without --yes on non-TTY -> exit 2
    assert cli.main(["versions", "restore", rec["id"]] + base) == 2
    err_restore = capsys.readouterr().err
    assert "TTY" in err_restore or "--yes" in err_restore

    assert cli.main(["versions", "restore", "v-missing", "--yes"] + base) == 3
    capsys.readouterr()

    # restore valid id with --yes works
    assert cli.main(["versions", "restore", rec["id"], "--yes"] + base) == 0
    assert "Restored" in capsys.readouterr().out
    assert (mem / "_index.md").read_text() == "# Index\n"

    # no records/key not required and no network
    assert (vdir / "versions.jsonl").exists()


def test_mock_llm_run_captures_every_write_and_edit(tmp_path):
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    transcript = transcripts / "01-alpha.txt"
    transcript.write_text("SESSION alpha\nUSER:\nAdd a fact.\n", encoding="utf-8")
    cfg = make_config(
        tmp_path,
        versions_dir=tmp_path / "memory_versions",
    )
    script = build_script([str(transcript.resolve())], cfg.memory_dir)
    from dreaming.llm import UsageLedger

    ledger = UsageLedger(cfg.budget_usd)
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": script})]),
        # analyzer turn 1: create topic.md and _index.md
        chat_result(tool_calls=[
            ("write", {"path": "topic.md", "content": "---\nname: topic\n---\n\nFact A.\n"}),
            ("write", {"path": "_index.md", "content": "# Index\n[[topic]] — fact a\n"}),
        ]),
        # analyzer turn 2: edit topic.md
        chat_result(tool_calls=[
            ("edit", {"path": "topic.md", "old_string": "Fact A.\n", "new_string": "Fact A.\nFact B.\n"}),
        ]),
        chat_result(content='{"summary": "Wrote topic.md and added an index entry."}'),
        # organizer returns valid JSON without tools
        chat_result(content='{"index_entries": 1, "changes": ["created topic"]}'),
        # lead report + print workflow
        chat_result(content=json.dumps({
            "inputs_expected": 1,
            "inputs_processed": 1,
            "failures": [],
            "organized": True,
            "index_entries": 1,
            "changes": ["created topic"],
        })),
        chat_result(content=f"```js\n{script}\n```"),
    ]
    llm = ScriptedLLM(responses, ledger=ledger)
    out, err = io.StringIO(), io.StringIO()
    from dreaming.orchestrator import Orchestrator

    code = Orchestrator(cfg, llm=llm, ledger=ledger, out=out, err=err).run()
    assert code == 0, err.getvalue() + out.getvalue()
    rec_dir = find_record_dir(tmp_path)
    report = json.loads((rec_dir / "report.json").read_text())
    assert report["status"] == "success"
    assert "versions" in report
    versions = report["versions"]
    assert versions["captured"] == 3
    assert versions["first_id"] and versions["last_id"]
    assert versions["pruned_versions"] == 0 and versions["pruned_blobs"] == 0
    assert "Memory versions: captured=3" in out.getvalue()

    vstore = VersionStore(cfg.versions_dir)
    records = vstore.read_records()
    assert len(records) == 3
    assert [r["action"] for r in records] == ["create", "create", "edit"]
    assert [r["id"] for r in records] == [versions["first_id"], records[1]["id"], versions["last_id"]]
    for r in records:
        assert r["agent"] == "transcript-analyzer"
        assert r["run_id"] == rec_dir.name
        assert r["thread_id"]
    assert {r["path"] for r in records} == {"topic.md", "_index.md"}
    assert (cfg.memory_dir / "topic.md").read_text().endswith("Fact A.\nFact B.\n")
    assert vstore.read_blob(records[-1]["after"]).endswith("Fact A.\nFact B.\n")
    # records report.md and snapshots still normal
    assert (rec_dir / "memory_before").is_dir()
    assert (rec_dir / "memory_after" / "topic.md").exists()
    assert "## Memory versions" in (rec_dir / "report.md").read_text()
