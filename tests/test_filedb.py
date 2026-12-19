import threading
from pathlib import Path

from dreaming.filedb import MemoryStore, slugs_for


def test_atomic_write_and_no_temp_leftovers(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.ensure()
    target = store.root / "a" / "b.md"
    store.atomic_write(target, "first\n")
    assert target.read_text() == "first\n"
    store.atomic_write(target, "second\n")
    assert target.read_text() == "second\n"
    leftovers = [p for p in store.root.rglob("*") if p.name.startswith(".dreaming-")]
    assert leftovers == []


def test_lock_serializes_read_modify_write(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.ensure()
    counter = store.root / "counter.txt"
    counter.write_text("0\n")
    n_threads, per_thread = 8, 25

    def worker():
        for _ in range(per_thread):
            with store.lock:
                value = int(counter.read_text().strip())
                store.atomic_write(counter, f"{value + 1}\n")

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert int(counter.read_text().strip()) == n_threads * per_thread


def test_snapshot_to(tmp_path):
    root = tmp_path / "memory"
    (root / "nested").mkdir(parents=True)
    (root / "a.md").write_text("A")
    (root / "nested" / "b.md").write_text("B")
    store = MemoryStore(root)
    dest = tmp_path / "snapshot"
    count = store.snapshot_to(dest)
    assert count == 2
    assert (dest / "a.md").read_text() == "A"
    assert (dest / "nested" / "b.md").read_text() == "B"
    # missing root -> empty snapshot dir
    empty_dest = tmp_path / "empty_snap"
    assert MemoryStore(tmp_path / "missing").snapshot_to(empty_dest) == 0
    assert empty_dest.is_dir()


def test_index_entries_and_consistency(tmp_path):
    root = tmp_path / "memory"
    root.mkdir()
    (root / "alpha.md").write_text("---\nname: alpha\n---\n")
    (root / "sub").mkdir()
    (root / "sub" / "beta.md").write_text("---\nname: beta\n---\n")
    (root / "_index.md").write_text(
        "# Memory index\n\n## Core\n[[alpha]] — first\n- [[sub-beta]] — second\n\n## Extra\n- [[ghost]] — missing\n"
    )
    store = MemoryStore(root)
    assert store.index_entries() == 3
    stats = store.index_consistency()
    assert stats["memory_files"] == 2
    assert stats["index_entries_actual"] == 3
    assert stats["missing_from_index"] == []
    assert stats["dangling_index_entries"] == ["ghost"]

    (root / "gamma.md").write_text("x")
    stats = store.index_consistency()
    assert stats["missing_from_index"] == ["gamma.md"]


def test_index_entries_none_when_missing(tmp_path):
    store = MemoryStore(tmp_path / "nothing")
    assert store.index_entries() is None
    assert store.index_slugs() == []
    assert store.index_consistency()["index_present"] is False


def test_sweep_placeholders_only_existing_targets(tmp_path):
    root = tmp_path / "memory"
    root.mkdir()
    (root / "target-topic.md").write_text("---\nname: target-topic\n---\ncontent\n")
    (root / "old-name.md").write_text("MOVED TO [[target-topic]]\n")
    (root / "dangling.md").write_text("MOVED TO [[nowhere]]\n")
    (root / "padded.md").write_text("prefix\nMOVED TO [[target-topic]]\n")
    (root / "dot.md").write_text("MOVED TO [[target-topic]].\n")
    (root / "sub").mkdir()
    (root / "sub" / "nested.md").write_text("---\nname: nested\n---\n")
    (root / "old-nested.md").write_text("MOVED TO [[sub-nested]]\n")
    (root / "_index.md").write_text("[[target-topic]] — x\n[[sub-nested]] — y\n")
    store = MemoryStore(root)
    deleted, left = store.sweep_placeholders()
    deleted_files = sorted(item["file"] for item in deleted)
    assert deleted_files == ["dot.md", "old-name.md", "old-nested.md"]
    assert not (root / "old-name.md").exists()
    assert not (root / "dot.md").exists()
    assert not (root / "old-nested.md").exists()
    assert sorted(item["file"] for item in left) == ["dangling.md"]
    assert left[0]["reason"] == "missing target"
    assert (root / "dangling.md").exists()
    assert (root / "padded.md").exists()  # never touched: more than the one-line stub
    assert (root / "_index.md").exists()


def test_slugs_for():
    assert slugs_for(Path("tidewick/overview.md")) == {"overview", "tidewick-overview"}
    assert slugs_for("simple.md") == {"simple"}
