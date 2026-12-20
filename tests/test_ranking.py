"""Tests for structural ranking (C), A+C merge, output format and ranking toggles."""

from __future__ import annotations

import io
import json
import math
import os
import re
from pathlib import Path

import pytest

from dreaming import cli
from dreaming.config import ConfigError, PROJECT_ROOT, resolve_config
from dreaming.context import HEADER_TEMPLATE, build_context
from dreaming.filedb import INDEX_ENTRY_RE
from dreaming.ranking import (
    backlink_counts,
    compute_scores,
    freshness_values,
    parse_index_entries,
    rank_entries,
    structural_scores,
)
from dreaming.reader import build_reader_system, run_reader
from dreaming.usage import SCHEMA

from helpers import ScriptedLLM, chat_result, make_config

DAY = 86400.0
BASE = 1_600_000_000.0


def make_memory(tmp_path, entries, files=None, mtimes=None, name="memory_store"):
    mem = tmp_path / name
    mem.mkdir(parents=True, exist_ok=True)
    lines = ["# Memory index", "", "## Topics"]
    for item in entries:
        slug, desc = item if isinstance(item, tuple) else (item, f"{item} description")
        lines.append(f"- [[{slug}]] — {desc}")
    (mem / "_index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for slug, content in (files or {}).items():
        path = mem / f"{slug}.md"
        if not content.lstrip().startswith("---"):
            content = f"---\nname: {slug}\ndescription: {slug} desc\n---\n\n{content}"
        path.write_text(content, encoding="utf-8")
    if mtimes:
        for slug, stamp in mtimes.items():
            os.utime(mem / f"{slug}.md", (stamp, stamp))
    return mem


def write_stats(path, entries, **overrides):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = {}
    for slug, value in entries.items():
        if isinstance(value, dict):
            normalized[slug] = {
                "sessions": value.get("sessions", 1),
                "weighted": value.get("weighted", 1.0),
                "last_used": value.get("last_used"),
            }
        else:
            normalized[slug] = {"sessions": 1, "weighted": value, "last_used": None}
    doc = {
        "schema": overrides.pop("schema", SCHEMA),
        "generated_at": overrides.pop("generated_at", "2026-12-20T00:00:00Z"),
        "window_days": 30,
        "half_life_days": 30,
        "source": "~/.claude/projects",
        "entries": normalized,
        "warnings": [],
    }
    doc.update(overrides)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def entry_lines(text):
    body = text.split("\n\n", 1)[1]
    return [line for line in body.splitlines() if INDEX_ENTRY_RE.match(line)]


def slugs_in_output(text):
    return [match.group(1).strip() for match in (INDEX_ENTRY_RE.match(line) for line in entry_lines(text)) if match]


# ---------------------------------------------------------------------------
# C: backlinks / freshness / normalization
# ---------------------------------------------------------------------------


def test_backlink_counts_dedup_exclusions_and_link_forms(tmp_path):
    mem = make_memory(
        tmp_path,
        ["alpha", "beta", "gamma", "missing"],
        files={
            "alpha": "[[beta]] and [[beta]] again\n",
            "gamma": "see [[beta|Beta Alias]]\n",
            "delta": "see [[beta#Section]]\n",
            "beta": "self [[beta]] and [[alpha]]\n",
            "zeta": "unrelated [[beta-extra]]\n",
            "epsilon": "dangling [[missing]] and [[unknown-slug]]\n",
        },
    )
    counts = backlink_counts(mem, ["alpha", "beta", "gamma", "missing"])
    # distinct citing files only: alpha (cited twice once), gamma, delta = 3
    assert counts["beta"] == 3
    # beta cites alpha; alpha's self link and _index.md are excluded
    assert counts["alpha"] == 1
    assert counts["gamma"] == 0
    # dangling slug (no target file) is not counted even when cited
    assert counts["missing"] == 0

    # _index.md links do not count as backlinks for any slug
    (mem / "_index.md").write_text(
        "# Memory index\n- [[gamma]] — gamma\n- [[gamma]] — again\n", encoding="utf-8"
    )
    assert backlink_counts(mem, ["gamma"])["gamma"] == 0


def test_backlink_target_matches_frontmatter_name(tmp_path):
    mem = make_memory(
        tmp_path,
        ["frontmatter-slug", "other"],
        files={
            "renamed": "---\nname: frontmatter-slug\ndescription: x\n---\n\nbody\n",
            "other": "link to [[frontmatter-slug]]\n",
        },
    )
    counts = backlink_counts(mem, ["frontmatter-slug", "other"])
    assert counts["frontmatter-slug"] == 1
    assert counts["other"] == 0


def test_freshness_relative_to_newest_mtime_and_no_system_clock(tmp_path):
    mem = make_memory(
        tmp_path,
        ["alpha", "beta", "gamma", "missing"],
        files={"alpha": "a\n", "beta": "b\n", "gamma": "g\n"},
        mtimes={
            "beta": BASE,
            "alpha": BASE - 30 * DAY,
            "gamma": BASE - 15 * DAY,
        },
    )
    fresh = freshness_values(mem, ["alpha", "beta", "gamma", "missing"])
    assert fresh["beta"] == pytest.approx(1.0)
    assert fresh["alpha"] == pytest.approx(0.5)
    assert fresh["gamma"] == pytest.approx(0.5 ** 0.5)
    assert fresh["missing"] == pytest.approx(0.0)

    # no backlinks: C_raw = 0.5 * fresh, normalized by the newest file (beta)
    c = structural_scores(mem, ["alpha", "beta", "gamma", "missing"])
    assert c["beta"] == pytest.approx(1.0)
    assert c["alpha"] == pytest.approx(0.5)
    assert c["gamma"] == pytest.approx(0.5 ** 0.5)
    assert c["missing"] == pytest.approx(0.0)

    # same relative mtimes years in the past produce identical scores
    old = BASE - 500 * DAY
    for slug, offset in (("beta", 0), ("alpha", 30 * DAY), ("gamma", 15 * DAY)):
        os.utime(mem / f"{slug}.md", (old - offset, old - offset))
    expected = {key: fresh[key] for key in ("alpha", "beta", "gamma")}
    assert freshness_values(mem, ["alpha", "beta", "gamma"]) == pytest.approx(expected)


def test_structural_scores_formula_and_zero_case(tmp_path):
    mem = make_memory(
        tmp_path,
        ["hub", "leaf"],
        files={
            "hub": "hub body\n",
            "leaf": "leaf body\n",
            "a": "[[hub]]\n",
            "b": "[[hub]]\n",
        },
        mtimes={"hub": BASE, "leaf": BASE - 30 * DAY, "a": BASE, "b": BASE},
    )
    c = structural_scores(mem, ["hub", "leaf"])
    hub_raw = math.log(1 + 2) + 0.5 * 1.0
    leaf_raw = math.log(1 + 0) + 0.5 * 0.5
    assert c["hub"] == pytest.approx(1.0)
    assert c["leaf"] == pytest.approx(leaf_raw / hub_raw)

    empty = tmp_path / "empty_mem"
    empty.mkdir()
    assert structural_scores(empty, ["a", "b"]) == {"a": 0.0, "b": 0.0}


def test_ties_keep_original_index_order(tmp_path):
    mem = make_memory(tmp_path, ["zeta", "alpha", "middle"])
    entries = parse_index_entries((mem / "_index.md").read_text(encoding="utf-8"))
    ranked = rank_entries(entries, mem)
    # all C scores are 0 (no memory files): original order is kept, not slug sort
    assert [entry.slug for entry in ranked] == ["zeta", "alpha", "middle"]
    text = build_context(mem)
    assert slugs_in_output(text) == ["zeta", "alpha", "middle"]


# ---------------------------------------------------------------------------
# A+C merge, fallbacks and determinism
# ---------------------------------------------------------------------------


def test_high_frequency_entry_before_hub_and_zero_usage_sorted_by_c(tmp_path):
    mem = make_memory(
        tmp_path,
        ["leaf", "new", "hub", "hot"],
        files={
            "leaf": "leaf body\n",
            "new": "new body\n",
            "hub": "hub body\n",
            "hot": "hot body\n",
            "ref1": "[[hub]]\n",
            "ref2": "[[hub]]\n",
        },
        mtimes={"leaf": BASE, "new": BASE, "hub": BASE, "hot": BASE, "ref1": BASE, "ref2": BASE},
    )
    stats = write_stats(tmp_path / "usage.json", {"hot": 10.0})
    text = build_context(mem, usage_stats_file=stats)
    # hot: 0.7*1 + 0.3*c_low; hub: 0.3*1; leaf/new: 0.3*c_low (tie -> original order)
    assert slugs_in_output(text) == ["hot", "hub", "leaf", "new"]


def test_no_stats_file_pure_c_and_silent(tmp_path):
    mem = make_memory(
        tmp_path,
        ["leaf", "hub"],
        files={
            "leaf": "leaf body\n",
            "hub": "hub body\n",
            "ref": "[[hub]]\n",
        },
        mtimes={"leaf": BASE, "hub": BASE, "ref": BASE},
    )
    err = io.StringIO()
    missing = tmp_path / "does-not-exist" / "usage.json"
    text = build_context(mem, usage_stats_file=missing, err=err)
    assert slugs_in_output(text) == ["hub", "leaf"]
    assert err.getvalue() == ""


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        "[]",
        json.dumps({"schema": "other/v1", "entries": {}}),
        json.dumps({"schema": SCHEMA}),
        json.dumps({"schema": SCHEMA, "entries": {"alpha": "bad"}}),
        json.dumps({"schema": SCHEMA, "entries": {"alpha": {"weighted": "x"}}}),
        json.dumps({"schema": SCHEMA, "entries": {"alpha": {"weighted": -1}}}),
    ],
)
def test_corrupt_stats_falls_back_to_c_with_one_stderr_warning(tmp_path, payload):
    mem = make_memory(
        tmp_path,
        ["leaf", "hub"],
        files={"leaf": "l\n", "hub": "h\n", "ref": "[[hub]]\n"},
        mtimes={"leaf": BASE, "hub": BASE, "ref": BASE},
    )
    bad = tmp_path / "usage.json"
    bad.write_text(payload, encoding="utf-8")
    err = io.StringIO()
    text = build_context(mem, usage_stats_file=bad, err=err)
    assert slugs_in_output(text) == ["hub", "leaf"]
    lines = err.getvalue().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("warning: usage stats unreadable (")
    assert str(bad) in lines[0]
    assert lines[0].endswith("using structural ranking only")


def test_stats_with_no_positive_usage_or_stale_slugs_is_pure_c(tmp_path):
    mem = make_memory(
        tmp_path,
        ["leaf", "hub"],
        files={"leaf": "l\n", "hub": "h\n", "ref": "[[hub]]\n"},
        mtimes={"leaf": BASE, "hub": BASE, "ref": BASE},
    )
    zero = write_stats(tmp_path / "zero.json", {"hub": 0.0})
    err = io.StringIO()
    assert slugs_in_output(build_context(mem, usage_stats_file=zero, err=err)) == ["hub", "leaf"]
    assert err.getvalue() == ""

    stale = write_stats(tmp_path / "stale.json", {"removed-slug": 99.0, "hub": 0.0})
    err2 = io.StringIO()
    text = build_context(mem, usage_stats_file=stale, err=err2)
    assert slugs_in_output(text) == ["hub", "leaf"]
    assert "removed-slug" not in text
    assert err2.getvalue() == ""

    # stale high score must not distort normalization: hub has the only positive current A
    only_stale = write_stats(tmp_path / "stale2.json", {"removed-slug": 99.0})
    assert slugs_in_output(build_context(mem, usage_stats_file=only_stale)) == ["hub", "leaf"]


def test_slugs_absent_from_stats_are_kept_with_zero_usage(tmp_path):
    mem = make_memory(
        tmp_path,
        ["alpha", "beta", "gamma"],
        files={"alpha": "a\n", "beta": "b\n", "gamma": "c\n"},
        mtimes={"alpha": BASE, "beta": BASE - 10 * DAY, "gamma": BASE - 20 * DAY},
    )
    stats = write_stats(tmp_path / "usage.json", {"gamma": 5.0})
    order = slugs_in_output(build_context(mem, usage_stats_file=stats))
    assert set(order) == {"alpha", "beta", "gamma"}
    assert order[0] == "gamma"  # high usage beats fresher alpha
    assert order[1:] == ["alpha", "beta"]  # zero usage sorted by C (freshness)


def test_context_does_not_recompute_decay_or_use_clock(tmp_path):
    mem = make_memory(tmp_path, ["a", "b"], files={"a": "x\n", "b": "y\n"}, mtimes={"a": BASE, "b": BASE})
    first = write_stats(
        tmp_path / "s1.json",
        {"a": {"weighted": 0.1, "last_used": "2020-01-01T00:00:00Z"}},
        generated_at="2020-01-01T00:00:00Z",
    )
    second = write_stats(
        tmp_path / "s2.json",
        {"a": {"weighted": 0.1, "last_used": "2026-12-20T00:00:00Z"}},
        generated_at="2026-12-20T00:00:00Z",
    )
    out1 = build_context(mem, usage_stats_file=first)
    out2 = build_context(mem, usage_stats_file=second)
    assert out1 == out2
    assert build_context(mem, usage_stats_file=first) == out1
    assert slugs_in_output(out1)[0] == "a"


# ---------------------------------------------------------------------------
# Output format / truncation
# ---------------------------------------------------------------------------


def test_enabled_output_full_fit_sorted_entries_without_domain_headings(tmp_path):
    mem = make_memory(
        tmp_path,
        ["alpha", "beta", "gamma"],
        files={"alpha": "a\n", "beta": "b\n", "gamma": "c\n"},
        mtimes={"alpha": BASE, "beta": BASE - DAY, "gamma": BASE},
    )
    text = build_context(mem)
    abs_mem = mem.resolve()
    assert text.startswith(HEADER_TEMPLATE.format(memory_dir=abs_mem) + "\n\n")
    assert "# Memory index" not in text
    assert "## Topics" not in text
    assert text.endswith("\n")
    body = text.split("\n\n", 1)[1]
    assert body == (
        "- [[alpha]] — alpha description\n"
        "- [[gamma]] — gamma description\n"
        "- [[beta]] — beta description\n"
    )


def test_enabled_truncation_whole_lines_k_n_and_max_entries(tmp_path):
    entries = [(f"topic-{i:03d}", f"a fairly long description of topic number {i:03d}") for i in range(60)]
    mem = make_memory(tmp_path, entries)
    text = build_context(mem, 5)
    assert "# Memory index" not in text and "## Topics" not in text
    lines = text.splitlines()
    body = lines[2:]
    assert body and body[-1].startswith("[... truncated: ")
    kept = body[:-1]
    assert len(kept) == 5
    index_lines = set((mem / "_index.md").read_text(encoding="utf-8").splitlines())
    for line in kept:
        assert line in index_lines
        assert INDEX_ENTRY_RE.match(line)
    match = re.search(r"truncated: (\d+) of (\d+) index lines shown", body[-1])
    assert match
    shown, total = int(match.group(1)), int(match.group(2))
    assert total == 60
    assert shown == len(kept) == 5
    assert f"full index: {(mem / '_index.md').resolve()}]" in body[-1]
    assert slugs_in_output(text) == [slug for slug, _ in entries[:5]]

    # a limit at or above the entry count outputs everything, without a note
    full = build_context(mem, 60)
    assert "truncated:" not in full
    assert slugs_in_output(full) == [slug for slug, _ in entries]
    bigger = build_context(mem, 500)
    assert "truncated:" not in bigger
    assert slugs_in_output(bigger) == [slug for slug, _ in entries]


def test_enabled_default_five_ranked_complete_entries_no_char_limit(tmp_path):
    entries = [(f"topic-{i:03d}", "long description " + ("y" * 1000)) for i in range(8)]
    mem = make_memory(tmp_path, entries)
    stats = write_stats(tmp_path / "usage.json", {"topic-007": 10.0})
    text = build_context(mem, usage_stats_file=stats)
    # usage boosts topic-007 to the top; remaining ties keep original index order
    assert slugs_in_output(text) == [
        "topic-007",
        "topic-000",
        "topic-001",
        "topic-002",
        "topic-003",
    ]
    # the five complete entries far exceed 4096 chars and are not truncated
    assert len(text) > 4096
    index_lines = (mem / "_index.md").read_text(encoding="utf-8").splitlines()
    body = text.split("\n\n", 1)[1].splitlines()
    assert body[:-1] == [next(line for line in index_lines if f"[[{slug}]]" in line) for slug in slugs_in_output(text)]
    assert body[-1] == (
        f"[... truncated: 5 of 8 index lines shown; "
        f"full index: {(mem / '_index.md').resolve()}]"
    )


def test_enabled_long_path_without_char_limit(tmp_path):
    deep = tmp_path
    for i in range(3):
        deep = deep / (f"very-long-directory-name-segment-{i}-" + "a" * 70)
    deep.mkdir(parents=True)
    long_entry = "- [[a]] — " + ("x" * 2000)
    (deep / "_index.md").write_text("# Index\n" + long_entry + "\n- [[b]] — two\n", encoding="utf-8")
    text = build_context(deep, 1)
    assert long_entry in text
    assert "truncated: 1 of 2 index lines shown" in text
    assert "[[b]]" not in text


def test_enabled_index_without_entries(tmp_path):
    mem = tmp_path / "mem"
    mem.mkdir()
    (mem / "_index.md").write_text("# Memory index\n\n## Empty\n", encoding="utf-8")
    text = build_context(mem)
    assert text == HEADER_TEMPLATE.format(memory_dir=mem.resolve()) + "\n\n"


# ---------------------------------------------------------------------------
# Toggle: disabled byte-identical, CLI/env/.env precedence
# ---------------------------------------------------------------------------


def test_disabled_ignores_stats_and_warning_and_matches_legacy_bytes(tmp_path):
    mem = make_memory(
        tmp_path,
        ["alpha", "beta"],
        files={"alpha": "a\n", "beta": "b\n"},
    )
    index = (mem / "_index.md").read_text(encoding="utf-8")
    expected = HEADER_TEMPLATE.format(memory_dir=mem.resolve()) + "\n\n" + index
    bad = tmp_path / "usage.json"
    bad.write_text("{broken", encoding="utf-8")
    err = io.StringIO()
    text = build_context(mem, context_ranking="disabled", usage_stats_file=bad, err=err)
    assert text == expected
    assert err.getvalue() == ""
    assert "# Memory index" in text and "## Topics" in text

    cfg = make_config(tmp_path, memory_dir=mem, context_ranking="disabled", usage_stats_file=bad)
    out, err2 = io.StringIO(), io.StringIO()
    from dreaming.context import run_context

    assert run_context(cfg, out=out, err=err2) == 0
    assert out.getvalue() == expected
    assert err2.getvalue() == ""


def test_context_ranking_config_precedence_and_validation(tmp_path):
    base_env = {
        "DREAMING_API_KEY": "sk-test",
        "DREAMING_BASE_URL": "https://api.example.com",
        "DREAMING_LEAD_MODEL": "m",
        "DREAMING_ANALYZER_MODEL": "m",
        "DREAMING_ORGANIZER_MODEL": "m",
        "DREAMING_READER_MODEL": "m",
    }

    def resolve(cli_map=None, env_extra=None, dotenv=None):
        env = dict(base_env)
        env.update(env_extra or {})
        return resolve_config(cli=cli_map or {}, environ=env, dotenv=dotenv or {}, project_root=tmp_path)

    default = resolve()
    assert default.context_ranking == "enabled" and default.sources["context_ranking"] == "default"
    dot = resolve(dotenv={"DREAMING_CONTEXT_RANKING": "disabled"})
    assert dot.context_ranking == "disabled" and dot.sources["context_ranking"] == "dotenv"
    env = resolve(env_extra={"DREAMING_CONTEXT_RANKING": "disabled"}, dotenv={"DREAMING_CONTEXT_RANKING": "enabled"})
    assert env.context_ranking == "disabled" and env.sources["context_ranking"] == "env"
    cli_cfg = resolve(
        cli_map={"context_ranking": "disabled"},
        env_extra={"DREAMING_CONTEXT_RANKING": "enabled"},
        dotenv={"DREAMING_CONTEXT_RANKING": "enabled"},
    )
    assert cli_cfg.context_ranking == "disabled" and cli_cfg.sources["context_ranking"] == "cli"

    with pytest.raises(ConfigError) as info:
        resolve(env_extra={"DREAMING_CONTEXT_RANKING": "maybe"})
    text = "\n".join(info.value.errors)
    assert "DREAMING_CONTEXT_RANKING" in text and "enabled | disabled" in text


def test_context_cli_and_env_ranking_toggle(tmp_path, monkeypatch, capsys):
    mem = make_memory(
        tmp_path,
        ["first", "second"],
        files={"first": "a\n", "second": "b\n"},
    )
    stats = write_stats(tmp_path / "usage.json", {"second": 5.0})
    monkeypatch.setenv("DREAMING_MEMORY_DIR", str(mem))
    monkeypatch.setenv("DREAMING_USAGE_STATS_FILE", str(stats))

    # env disabled -> legacy output (headings, original order)
    monkeypatch.setenv("DREAMING_CONTEXT_RANKING", "disabled")
    assert cli.main(["context"]) == 0
    legacy = capsys.readouterr().out
    assert "# Memory index" in legacy and "## Topics" in legacy
    assert legacy.index("first") < legacy.index("second")

    # CLI flag overrides env -> ranked output (second first)
    assert cli.main(["context", "--context-ranking", "enabled"]) == 0
    ranked = capsys.readouterr().out
    assert "# Memory index" not in ranked and "## Topics" not in ranked
    assert ranked.index("[[second]]") < ranked.index("[[first]]")

    # env enabled -> ranked output too
    monkeypatch.setenv("DREAMING_CONTEXT_RANKING", "enabled")
    assert cli.main(["context"]) == 0
    assert capsys.readouterr().out == ranked

    # config disabled via CLI overrides env enabled
    assert cli.main(["context", "--context-ranking", "disabled"]) == 0
    assert capsys.readouterr().out == legacy


# ---------------------------------------------------------------------------
# Reader integration
# ---------------------------------------------------------------------------


def test_reader_injects_ranked_context_and_honors_disabled(tmp_path):
    mem = make_memory(
        tmp_path,
        ["alpha", "beta", "gamma"],
        files={"alpha": "a\n", "beta": "b\n", "gamma": "c\n"},
    )
    stats = write_stats(tmp_path / "usage.json", {"gamma": 9.0})
    cfg = make_config(tmp_path, memory_dir=mem, usage_stats_file=stats)
    llm = ScriptedLLM([chat_result(content="ok")])
    err = io.StringIO()
    assert run_reader(cfg, "q", llm=llm, out=io.StringIO(), err=err) == 0
    system = llm.calls[0]["messages"][0]["content"]
    injected = system.split("## Memory index (injected)", 1)[1]
    assert "# Memory index" not in injected and "## Topics" not in injected
    assert injected.index("[[gamma]]") < injected.index("[[alpha]]")
    assert err.getvalue() == ""

    # disabled: legacy order/headings, corrupt stats ignored and no warning
    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    cfg_off = make_config(
        tmp_path, memory_dir=mem, context_ranking="disabled", usage_stats_file=bad
    )
    llm2 = ScriptedLLM([chat_result(content="ok")])
    err2 = io.StringIO()
    assert run_reader(cfg_off, "q", llm=llm2, out=io.StringIO(), err=err2) == 0
    system2 = llm2.calls[0]["messages"][0]["content"]
    injected2 = system2.split("## Memory index (injected)", 1)[1]
    assert "# Memory index" in injected2 and "## Topics" in injected2
    assert injected2.index("[[alpha]]") < injected2.index("[[gamma]]")
    assert err2.getvalue() == ""

    # enabled + corrupt stats: structural fallback + one-line warning to err
    cfg_bad = make_config(tmp_path, memory_dir=mem, usage_stats_file=bad)
    llm3 = ScriptedLLM([chat_result(content="ok")])
    err3 = io.StringIO()
    assert run_reader(cfg_bad, "q", llm=llm3, out=io.StringIO(), err=err3) == 0
    assert "warning: usage stats unreadable" in err3.getvalue()
    assert len(err3.getvalue().splitlines()) == 1

    # --no-inject does not build context and therefore emits no warning
    llm4 = ScriptedLLM([chat_result(content="ok")])
    err4 = io.StringIO()
    assert run_reader(cfg_bad, "q", llm=llm4, inject=False, out=io.StringIO(), err=err4) == 0
    assert "## Memory index (injected)" not in llm4.calls[0]["messages"][0]["content"]
    assert err4.getvalue() == ""

    # direct builder honors the ranking toggle
    system_off = build_reader_system(cfg_off, mem)
    assert "# Memory index" in system_off
    system_on = build_reader_system(cfg, mem)
    assert "# Memory index" not in system_on.split("## Memory index (injected)", 1)[1]


def test_context_and_reader_parsers_accept_context_ranking_flag():
    for command in ("context", "reader"):
        parser = cli.build_parser(command)
        if command == "context":
            ns = parser.parse_args(["--context-ranking", "disabled"])
        else:
            ns = parser.parse_args(["--question", "q", "--context-ranking", "disabled"])
        assert ns.context_ranking == "disabled"
        opts = {opt for action in parser._actions for opt in action.option_strings}
        assert "--context-ranking" in opts
    usage_parser = cli.build_parser("usage")
    usage_opts = {opt for action in usage_parser._actions for opt in action.option_strings}
    assert {"--source", "--window-days", "--out"} <= usage_opts
    assert "usage" in cli.COMMANDS


def test_docs_mention_ranking_and_usage():
    docs = (PROJECT_ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    impl = (PROJECT_ROOT / "docs" / "implementation.md").read_text(encoding="utf-8")
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    for needle in ("DREAMING_CONTEXT_RANKING", "DREAMING_USAGE_STATS_FILE", "usage", "--context-ranking"):
        assert needle in docs, needle
    for needle in ("dreaming.memory_usage/v1", "context 排序", "0.7", "0.3", "half_life_days"):
        assert needle in impl, needle
    for needle in ("usage", "DREAMING_CONTEXT_RANKING", "--context-ranking"):
        assert needle in readme, needle
    assert "DREAMING_CONTEXT_RANKING=enabled" in env_example
    assert "DREAMING_USAGE_STATS_FILE=~/.cache/dreaming/memory_usage.json" in env_example
