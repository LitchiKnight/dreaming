"""Deterministic orchestrator (PRD FR-5.4): input validation, work request, follow the
lead / workflow runs, print-workflow request, engine-record reconciliation, placeholder
cleanup, records/report writing and exit codes."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, TextIO

from .agents import (
    REGISTERED_AGENTS,
    AgentRunner,
    ThreadOutcome,
    extract_json_object,
)
from .config import Config, redact_secret
from .engine import RunResult, WorkflowEngine
from .estimate import estimate_files, print_estimate
from .filedb import MemoryStore
from .fsutil import atomic_write_bytes
from .lead import ASK_FOR_WORKFLOW, ASK_TO_RUN_AGAIN, LeadSession
from .llm import BudgetExceededError, LLMClient, LLMError, UsageLedger
from .pricing import is_peak
from .promptlib import ANALYZER_NAME, ORGANIZER_NAME, build_work_request
from .records import RunRecords, capture_git_state
from .redaction import RedactionTracker
from .report import (
    print_effective_config,
    print_summary,
    render_markdown,
)
from .versions import VersionStore

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2
EXIT_INPUT = 3
EXIT_BUDGET = 4

TRANSCRIPT_SUFFIXES = {".json", ".jsonl", ".md", ".txt", ".log"}
SAFE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
NAME_RULE = 'ASCII letters, digits, ".", "_" and "-", starting with a letter, a digit or "_"'
MAX_FILES = 500
FENCE = "```"


class InputError(ValueError):
    """Invalid or missing transcript input."""


@dataclass
class TranscriptFile:
    path: Path
    name: str
    size: int


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def restore_memory_from_snapshot(
    snapshot_dir: Path | str, memory_dir: Path | str, *, existed_before: bool
) -> dict[str, int]:
    """Restore ``memory_dir`` to the exact file tree in ``snapshot_dir``.

    Files not present in the snapshot are removed, files present are restored (or
    rewritten only when their bytes differ), empty subdirectories are pruned, and if the
    memory directory did not exist before the run (``existed_before`` is False) and is
    empty afterwards the directory itself is removed too. Returns counts.
    """
    snapshot = Path(snapshot_dir)
    target_root = Path(memory_dir)
    wanted: dict[str, Path] = {}
    if snapshot.is_dir():
        for path in sorted(snapshot.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            if path.name.startswith(".dreaming-"):
                continue
            wanted[path.relative_to(snapshot).as_posix()] = path
    removed = 0
    restored = 0
    if target_root.exists():
        for dirpath, dirnames, filenames in os.walk(target_root, topdown=False, followlinks=False):
            dpath = Path(dirpath)
            for name in filenames:
                path = dpath / name
                try:
                    rel = path.relative_to(target_root).as_posix()
                except ValueError:
                    continue
                if rel not in wanted:
                    try:
                        path.unlink()
                        removed += 1
                    except OSError:
                        pass
            for dirname in list(dirnames):
                child = dpath / dirname
                try:
                    if child.is_dir() and not child.is_symlink() and not any(child.iterdir()):
                        child.rmdir()
                except OSError:
                    pass
    if wanted:
        target_root.mkdir(parents=True, exist_ok=True)
        for rel, source in wanted.items():
            target = target_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                same = target.exists() and target.read_bytes() == source.read_bytes()
            except OSError:
                same = False
            if same:
                continue
            data = source.read_bytes()
            try:
                mode = (target.stat().st_mode & 0o777) if target.exists() else (source.stat().st_mode & 0o777)
            except OSError:
                mode = 0o600
            atomic_write_bytes(target, data, mode=mode)
            restored += 1
    if not existed_before and target_root.exists():
        try:
            if target_root.is_dir() and not any(target_root.iterdir()):
                target_root.rmdir()
        except OSError:
            pass
    return {"restored": restored, "removed": removed}


# ---------------------------------------------------------------------------
# Input validation (step 1)
# ---------------------------------------------------------------------------


def discover_transcripts(folder: Path | str) -> tuple[list[TranscriptFile], list[dict[str, str]]]:
    folder = Path(folder)
    if not folder.exists():
        raise InputError(f"Transcripts directory does not exist: {folder}")
    if not folder.is_dir():
        raise InputError(f"Transcripts path is not a directory: {folder}")
    files: list[TranscriptFile] = []
    skipped: list[dict[str, str]] = []
    unsafe: list[str] = []
    for entry in sorted(folder.iterdir(), key=lambda p: p.name):
        if entry.is_dir():
            skipped.append({"name": entry.name, "reason": "a folder"})
            continue
        if entry.name == "export_manifest.json":
            skipped.append({"name": entry.name, "reason": "exporter manifest"})
            continue
        if entry.suffix.lower() not in TRANSCRIPT_SUFFIXES:
            skipped.append(
                {"name": entry.name, "reason": f"not one of {' '.join(sorted(TRANSCRIPT_SUFFIXES))}"}
            )
            continue
        if not SAFE_NAME.fullmatch(entry.name):
            unsafe.append(entry.name)
            continue
        try:
            size = entry.stat().st_size
        except OSError as exc:
            skipped.append({"name": entry.name, "reason": f"unreadable: {exc}"})
            continue
        if size == 0:
            skipped.append({"name": entry.name, "reason": "empty"})
            continue
        files.append(TranscriptFile(path=entry.resolve(), name=entry.name, size=size))
    if unsafe:
        shown = ", ".join(repr(name) for name in unsafe[:5])
        more = f" and {len(unsafe) - 5} more" if len(unsafe) > 5 else ""
        raise InputError(
            f"Rename {len(unsafe)} transcript file(s) in {folder}: {shown}{more}. A transcript's "
            f"file name goes into the message the lead agent reads, so it may use only {NAME_RULE}."
        )
    if not files:
        raise InputError(
            f"No transcript files found in {folder}. Accepted extensions: "
            f"{', '.join(sorted(TRANSCRIPT_SUFFIXES))} (non-empty files)."
        )
    if len(files) > MAX_FILES:
        raise InputError(
            f"{len(files)} transcript files is more than one run handles ({MAX_FILES}); split them "
            f"into batches of at most {MAX_FILES} and run again into the same memory directory."
        )
    return files, skipped


# ---------------------------------------------------------------------------
# Lead reply parsing / workflow extraction
# ---------------------------------------------------------------------------


def as_count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
        return int(value.strip())
    return None


def parse_lead_report(text: str | None) -> tuple[dict[str, Any] | None, str | None]:
    obj = extract_json_object(text)
    if obj is None:
        return None, "lead final reply did not contain a JSON object"
    if as_count(obj.get("inputs_processed")) is None:
        return None, "lead JSON report has no integer 'inputs_processed' field"
    return obj, None


def nothing_processed_reason(report: dict[str, Any] | None) -> str:
    report = report if isinstance(report, dict) else {}
    failures = report.get("failures")
    if isinstance(failures, list) and failures:
        first = failures[0]
        reason = first.get("reason") if isinstance(first, dict) else first
        text = str(reason or "").strip()
        if text:
            return text
    return "no reason given"


def extract_code_block(text: str | None) -> str:
    match = re.search(FENCE + r"[^\n]*\n(.*?)" + FENCE, text or "", flags=re.DOTALL)
    return match.group(1).strip() if match else ""


# ---------------------------------------------------------------------------
# Reconciliation with engine thread records (step 5)
# ---------------------------------------------------------------------------


def _organizer_from_threads(threads: list[dict[str, Any]]) -> tuple[bool, dict[str, Any] | None, str | None]:
    organizer_threads = [t for t in threads if t.get("agent") == ORGANIZER_NAME]
    if not organizer_threads:
        return False, None, "memory-organizer thread did not run"
    for thread in reversed(organizer_threads):
        if thread.get("status") != "ok":
            continue
        result = thread.get("result")
        if (
            isinstance(result, dict)
            and isinstance(result.get("index_entries"), int)
            and not isinstance(result.get("index_entries"), bool)
            and isinstance(result.get("changes"), list)
        ):
            return (
                True,
                {
                    "index_entries": result["index_entries"],
                    "changes": [str(c) for c in result["changes"]],
                },
                None,
            )
        return False, None, "memory-organizer result is missing integer index_entries / changes list"
    last = organizer_threads[-1]
    return False, None, str(last.get("reason") or "memory-organizer failed")


def reconcile(
    *,
    expected_inputs: list[dict[str, Any]],
    counted_run: RunResult | None,
    report: dict[str, Any] | None,
    index_entries_actual: int | None = None,
    index_present: bool | None = None,
    missing_from_index: list[str] | None = None,
    dangling_index_entries: list[str] | None = None,
    memory_files: int | None = None,
) -> dict[str, Any]:
    """Reconcile engine thread records with the lead's JSON report.

    A self-reported ``index_entries`` difference against the real ``_index.md`` entry count
    is downgraded to a non-fatal warning (recorded in ``warnings``) only when all structural
    checks pass (see ``structure``): every analyzer succeeded, the organizer completed and
    the lead reported ``organized: true``, the lead's failures match the engine and are
    empty, and ``_index.md`` exists with a one-to-one mapping to the memory files. All other
    differences, and index differences under any structural problem, stay fatal.
    """
    expected_by_name = {item["name"]: item for item in expected_inputs}
    expected_by_path = {item["path"]: item for item in expected_inputs}

    def map_input(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        if value in expected_by_path:
            return expected_by_path[value]["name"]
        if value in expected_by_name:
            return value
        base = Path(value).name
        if base in expected_by_name:
            return base
        return None

    threads = list(counted_run.threads) if counted_run is not None else []
    analyzer_threads = [t for t in threads if t.get("agent") == ANALYZER_NAME]

    def thread_input_name(thread: dict[str, Any]) -> str | None:
        name = map_input(thread.get("input"))
        if name:
            return name
        return map_input(thread.get("input_file"))

    ok_names: set[str] = set()
    unattributed_ok = 0
    for thread in analyzer_threads:
        if thread.get("status") == "ok":
            name = thread_input_name(thread)
            if name:
                ok_names.add(name)
            else:
                unattributed_ok += 1

    analyzed_names = [name for name in expected_by_name if name in ok_names]
    missing_inputs = [name for name in expected_by_name if name not in ok_names]

    engine_failures: list[dict[str, Any]] = []
    for name in missing_inputs:
        item = expected_by_name[name]
        failed = [t for t in analyzer_threads if thread_input_name(t) == name and t.get("status") != "ok"]
        reason = str(failed[-1].get("reason") or "analyzer failed") if failed else "no analyzer thread ran for this input"
        engine_failures.append({"input": item["path"], "input_file": name, "reason": reason})
    for thread in analyzer_threads:
        if thread.get("status") == "ok":
            continue
        if thread_input_name(thread) is None:
            engine_failures.append(
                {
                    "input": thread.get("input") or thread.get("input_file"),
                    "input_file": None,
                    "reason": str(thread.get("reason") or "analyzer failed"),
                }
            )

    organizer_ok, organizer_result, organizer_reason = _organizer_from_threads(threads)

    mismatches: list[str] = []
    index_diffs: list[tuple[str, str]] = []
    lead_info: dict[str, Any] = {
        "inputs_expected": None,
        "inputs_processed": None,
        "failures": [],
        "organized": None,
        "index_entries": None,
    }
    lead_organized: bool | None = None
    failures_valid = False
    lead_keys: set[str] = set()
    engine_keys = {(f["input_file"] or f["input"] or "<unknown>") for f in engine_failures}

    if report is None:
        mismatches.append("lead final reply did not contain a parseable JSON report")
    else:
        lead_expected = as_count(report.get("inputs_expected"))
        lead_processed = as_count(report.get("inputs_processed"))
        organized_raw = report.get("organized")
        lead_organized = organized_raw if isinstance(organized_raw, bool) else None
        lead_index_entries = as_count(report.get("index_entries"))
        failures_raw = report.get("failures")
        lead_failures: list[dict[str, Any]] = []
        if isinstance(failures_raw, list):
            for entry in failures_raw:
                if isinstance(entry, dict):
                    raw_input = entry.get("input")
                    reason = entry.get("reason")
                else:
                    raw_input, reason = None, entry
                mapped = map_input(raw_input)
                lead_failures.append(
                    {
                        "input": raw_input,
                        "input_file": mapped,
                        "reason": str(reason or ""),
                    }
                )
        lead_info = {
            "inputs_expected": lead_expected,
            "inputs_processed": lead_processed,
            "failures": lead_failures,
            "organized": lead_organized,
            "index_entries": lead_index_entries,
            "changes": report.get("changes") if isinstance(report.get("changes"), list) else [],
        }

        if lead_expected is None:
            mismatches.append("lead report is missing an integer inputs_expected")
        elif lead_expected != len(expected_inputs):
            mismatches.append(
                f"lead reported inputs_expected={lead_expected} but {len(expected_inputs)} transcripts were given"
            )
        if lead_processed != len(analyzed_names):
            mismatches.append(
                f"lead reported inputs_processed={lead_processed} but engine analyzer thread records show {len(analyzed_names)} analyzed"
            )
        if lead_organized is None:
            mismatches.append("lead report is missing a boolean organized")
        elif lead_organized != organizer_ok:
            mismatches.append(
                f"lead reported organized={str(lead_organized).lower()} but engine organizer thread ok={str(organizer_ok).lower()}"
            )
        failures_valid = isinstance(failures_raw, list)
        if not failures_valid:
            mismatches.append("lead report is missing a failures list")
        else:
            lead_keys = {
                (f["input_file"] or f["input"] or "<unknown>") for f in lead_failures
            }
            if lead_keys != engine_keys:
                mismatches.append(
                    f"engine analyzer failures {sorted(engine_keys)} differ from lead-reported failures {sorted(lead_keys)}"
                )
        if organizer_ok and organizer_result is not None:
            organizer_count = organizer_result["index_entries"]
            # lead vs organizer is always fatal (not a self-report-vs-file difference).
            if lead_index_entries is not None and lead_index_entries != organizer_count:
                mismatches.append(
                    f"lead reported index_entries={lead_index_entries} but the organizer returned {organizer_count}"
                )
            if index_entries_actual is not None and lead_index_entries is not None and lead_index_entries != index_entries_actual:
                index_diffs.append(
                    (
                        f"lead reported index_entries={lead_index_entries} but _index.md currently lists {index_entries_actual} entries",
                        f"lead self-reported index_entries={lead_index_entries} but _index.md lists {index_entries_actual} entries; structure checks passed, using actual {index_entries_actual}",
                    )
                )
            if index_entries_actual is not None and organizer_count != index_entries_actual:
                index_diffs.append(
                    (
                        f"organizer returned index_entries={organizer_count} but _index.md currently lists {index_entries_actual} entries",
                        f"organizer self-reported index_entries={organizer_count} but _index.md lists {index_entries_actual} entries; structure checks passed, using actual {index_entries_actual}",
                    )
                )

    structure = {
        "analyzers_ok": (
            len(analyzed_names) == len(expected_inputs)
            and not missing_inputs
            and not engine_failures
        ),
        "organizer_ok": bool(organizer_ok and lead_organized is True),
        "lead_failures_match_engine_and_empty": bool(
            report is not None and failures_valid and lead_keys == engine_keys and not lead_keys
        ),
        "index_present": index_present is True,
        "index_matches_memory_files": bool(
            index_present is True
            and missing_from_index == []
            and dangling_index_entries == []
            and memory_files is not None
            and index_entries_actual is not None
            and memory_files == index_entries_actual
        ),
    }
    structure_ok = all(structure.values())

    fatal_mismatches = list(mismatches)
    warnings: list[str] = []
    for raw_diff, warning_text in index_diffs:
        mismatches.append(raw_diff)
        if structure_ok:
            warnings.append(warning_text)
        else:
            fatal_mismatches.append(raw_diff)

    consistent = report is not None and not fatal_mismatches
    return {
        "expected_inputs": len(expected_inputs),
        "analyzed_count": len(analyzed_names),
        "analyzed_inputs": analyzed_names,
        "unattributed_ok_threads": unattributed_ok,
        "missing_inputs": missing_inputs,
        "engine_failures": engine_failures,
        "organizer_ok": organizer_ok,
        "organizer_result": organizer_result,
        "organizer_reason": organizer_reason,
        "index_entries_actual": index_entries_actual,
        "lead": lead_info,
        "structure": structure,
        "structure_ok": structure_ok,
        "mismatches": mismatches,
        "fatal_mismatches": fatal_mismatches,
        "warnings": warnings,
        "consistent": consistent,
    }


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


class Orchestrator:
    def __init__(
        self,
        config: Config,
        *,
        llm: Any | None = None,
        ledger: UsageLedger | None = None,
        thread_runner: Callable[..., ThreadOutcome] | None = None,
        node_bin: str | None = None,
        bridge_path: Path | str | None = None,
        now_fn: Callable[[], datetime] | None = None,
        out: TextIO | None = None,
        err: TextIO | None = None,
        records: RunRecords | None = None,
        preselected_files: list[TranscriptFile] | None = None,
        pre_skipped: list[dict[str, str]] | None = None,
        transcripts_dir: Path | str | None = None,
    ):
        self.config = config
        self.out = out or sys.stdout
        self.err = err or sys.stderr
        self._now = now_fn or (lambda: datetime.now(UTC))
        self._injected_llm = llm
        self._injected_ledger = ledger
        self._thread_runner = thread_runner
        self._node_bin = node_bin
        self._bridge_path = bridge_path
        # Reuse hooks for nightly: an externally created records directory, a
        # pre-selected candidate subset and its input root directory.
        self._provided_records = records
        self._preselected_files = preselected_files
        self._pre_skipped = pre_skipped
        self._transcripts_dir = Path(transcripts_dir).resolve() if transcripts_dir is not None else None
        # Observable results for callers (nightly writes nightly.json / state from these).
        self.records: RunRecords | None = None
        self.estimate: dict[str, Any] | None = None
        self.exit_code: int | None = None
        self._rollback_ctx: dict[str, Any] | None = None

    def _new_records(self, started: datetime) -> RunRecords:
        if self._provided_records is not None:
            return self._provided_records
        return RunRecords(self.config.records_dir, started)

    def _rollback_memory(self, reason_text: str) -> dict[str, Any]:
        """Restore ``memory_store/`` to the pre-run snapshot after a fatal failure (exit 1).

        Records a ``pre-rollback`` and a ``rollback`` snapshot in the version store
        (audit trail, visible in ``versions list``) and returns the report's ``rollback``
        section. Never raises.
        """
        ctx = self._rollback_ctx
        if ctx is None:
            return {"performed": False, "reason": None, "restored_from": None}
        reason = " ".join(redact_secret(reason_text or "run failed (exit 1)", self.config.api_key).split())
        if len(reason) > 500:
            reason = reason[:497] + "..."
        version_store = ctx["version_store"]
        memory_dir = ctx["memory_dir"]
        run_id = ctx["run_id"]
        pre_id = None
        rollback_id = None
        error: str | None = None
        try:
            pre_rec = version_store.snapshot_tree(
                memory_dir,
                action="pre-rollback",
                reason=f"memory state produced by failed run {run_id} before automatic rollback",
                run_id=run_id,
                agent="orchestrator",
            )
            pre_id = pre_rec.get("id")
        except Exception as exc:  # noqa: BLE001 - rollback reporting must not raise
            error = f"pre-rollback snapshot failed: {type(exc).__name__}: {exc}"
        stats = {"restored": 0, "removed": 0}
        restore_ok = True
        try:
            stats = restore_memory_from_snapshot(
                ctx["snapshot"], memory_dir, existed_before=bool(ctx["existed_before"])
            )
        except Exception as exc:  # noqa: BLE001
            restore_ok = False
            message = f"restore failed: {type(exc).__name__}: {exc}"
            error = f"{error}; {message}" if error else message
        try:
            rollback_rec = version_store.snapshot_tree(
                memory_dir,
                action="rollback",
                reason=f"automatic rollback after failed run {run_id}: {reason}",
                run_id=run_id,
                agent="orchestrator",
            )
            rollback_id = rollback_rec.get("id")
        except Exception as exc:  # noqa: BLE001
            message = f"rollback snapshot failed: {type(exc).__name__}: {exc}"
            error = f"{error}; {message}" if error else message
        info: dict[str, Any] = {
            "performed": restore_ok,
            "reason": reason,
            "restored_from": str(ctx["snapshot"]),
            "files_restored": int(stats.get("restored", 0)),
            "files_removed": int(stats.get("removed", 0)),
            "pre_rollback_version_id": pre_id,
            "version_id": rollback_id,
        }
        if error:
            info["error"] = error
        return info

    def run(self) -> int:
        try:
            return self._run_inner()
        except BaseException:
            if self._rollback_ctx is not None:
                try:
                    self._rollback_memory("unexpected exception during run")
                except Exception:  # noqa: BLE001 - never mask the original exception
                    pass
                self._rollback_ctx = None
            raise

    def _run_inner(self) -> int:
        config = self.config
        out = self.out
        started = self._now()
        started_iso = _iso(started)
        print_effective_config(config, out)

        # Step 1: validate inputs before creating records or the memory directory.
        if self._preselected_files is not None:
            files = list(self._preselected_files)
            skipped = list(self._pre_skipped or [])
            if not files:
                print(
                    "Error: No transcript files found in the selected input set.",
                    file=self.err,
                )
                return EXIT_INPUT
            if len(files) > MAX_FILES:
                print(
                    f"Error: {len(files)} transcript files is more than one run handles "
                    f"({MAX_FILES}); split them into batches of at most {MAX_FILES} and run again.",
                    file=self.err,
                )
                return EXIT_INPUT
        else:
            try:
                files, skipped = discover_transcripts(config.transcripts)
            except InputError as exc:
                print(f"Error: {exc}", file=self.err)
                return EXIT_INPUT
        input_dir = self._transcripts_dir if self._transcripts_dir is not None else config.transcripts

        # Pre-run cost estimate gate: after input validation (exit 3) and before
        # creating records / the memory directory / any LLM call.
        estimate = estimate_files(files, config, started)
        self.estimate = estimate
        print_estimate(estimate, out)
        if not estimate["within_budget"]:
            over = float(estimate["cost_usd"]["total"]) - float(config.budget_usd)
            print(
                f"Error: estimated cost ${estimate['cost_usd']['total']:.4f} exceeds budget "
                f"${config.budget_usd:.2f} by ${over:.4f}; stopping before creating records, "
                "the memory directory or calling the LLM.",
                file=self.err,
            )
            self.exit_code = EXIT_BUDGET
            return EXIT_BUDGET

        git_info = capture_git_state(config.project_root)
        records = self._new_records(started)
        self.records = records
        memory_dir = config.memory_dir
        memory_dir_existed = memory_dir.exists()
        version_store = VersionStore(
            config.versions_dir,
            memory_dir=memory_dir,
            retention_days=config.version_retention_days,
            now_fn=self._now,
        )
        store = MemoryStore(memory_dir, version_store=version_store)
        store.version_run_id = records.run_id
        before_version_count = version_store.record_count()
        store.ensure_version_baseline()
        files_before = len(store.memory_files_excluding_index()) + (1 if (memory_dir / "_index.md").exists() else 0)
        records.snapshot_memory("memory_before", memory_dir)
        memory_dir.mkdir(parents=True, exist_ok=True)
        self._rollback_ctx = {
            "records": records,
            "memory_dir": memory_dir,
            "existed_before": memory_dir_existed,
            "version_store": version_store,
            "run_id": records.run_id,
            "snapshot": records.dir / "memory_before",
        }

        inputs = [{"path": str(f.path), "name": f.name, "size": f.size} for f in files]
        total_bytes = sum(f.size for f in files)
        transcripts_record = {
            "dir": str(input_dir),
            "count": len(files),
            "total_bytes": total_bytes,
            "files": inputs,
            "skipped": skipped,
        }
        records.write_json("transcripts.json", transcripts_record)
        transcripts_copy = records.dir / "transcripts"
        transcripts_copy.mkdir(parents=True, exist_ok=True)
        for f in files:
            try:
                shutil.copy2(f.path, transcripts_copy / f.name)
            except OSError:
                pass
        records.write_json(
            "run_config.json",
            {
                "run_id": records.run_id,
                "started_at": started_iso,
                "git": git_info,
                "config": config.record_dict(),
                "config_sources": dict(config.sources),
            },
        )

        work_text = build_work_request(
            config, memory_dir, [item["path"] for item in inputs]
        )
        records.write_text("work_request.txt", work_text)

        print(
            f"Transcripts: {len(files)} file(s), {total_bytes:,} bytes from {input_dir}",
            file=out,
        )
        for item in skipped:
            print(f"  skipped {item['name']}: {item['reason']}", file=out)
        print(f"Work request sent to lead ({len(work_text)} chars); records: {records.dir}", file=out)

        # LLM client / ledger / agent runner / engine
        ledger = self._injected_ledger
        llm = self._injected_llm
        if ledger is None:
            ledger = getattr(llm, "ledger", None) if llm is not None else None
        if ledger is None:
            ledger = UsageLedger(config.budget_usd)
        if llm is None:
            llm = LLMClient(config, ledger)

        redaction_tracker = RedactionTracker(
            enabled=config.export_secret_redaction == "enabled"
        )
        if self._thread_runner is not None:
            thread_runner = self._thread_runner
        else:
            runner = AgentRunner(
                config,
                store,
                input_dir,
                llm,
                inputs=inputs,
                run_id=records.run_id,
                redaction_tracker=redaction_tracker,
            )
            thread_runner = runner.run_thread

        engine = WorkflowEngine(
            thread_runner=thread_runner,
            max_concurrency=config.max_concurrency,
            timeout_s=config.run_timeout_s,
            registered_agents=REGISTERED_AGENTS,
            node_bin=self._node_bin if self._node_bin is not None else config.node_bin,
            bridge_path=self._bridge_path,
            usage_provider=getattr(ledger, "thread_usage", None),
            ledger=ledger,
            inputs=inputs,
        )
        lead = LeadSession(config, llm, engine)

        budget_exceeded = False
        lead_error: str | None = None
        report_obj: dict[str, Any] | None = None
        parse_err: str | None = None
        report_raw = ""
        retry_info: dict[str, Any] = {
            "performed": False,
            "reason": None,
            "sent_message": None,
            "first_report": None,
            "second_processed": None,
        }
        printed_reply = ""
        printed_code = ""
        workflow_print_error: str | None = None

        try:
            turn = lead.send_work_request(work_text)
            report_raw = turn.final_text
            report_obj, parse_err = parse_lead_report(report_raw)
            if report_obj is not None and as_count(report_obj.get("inputs_processed")) == 0:
                retry_info["performed"] = True
                retry_info["reason"] = nothing_processed_reason(report_obj)
                retry_info["first_report"] = report_obj
                retry_info["sent_message"] = ASK_TO_RUN_AGAIN
                print(
                    "The lead agent's report counts no transcript as processed. Asking it once "
                    "to start the run again.",
                    file=out,
                )
                turn2 = lead.send_retry(ASK_TO_RUN_AGAIN)
                report_raw = turn2.final_text
                report_obj, parse_err = parse_lead_report(report_raw)
                if report_obj is not None:
                    retry_info["second_processed"] = as_count(report_obj.get("inputs_processed"))
        except BudgetExceededError as exc:
            budget_exceeded = True
            lead_error = f"budget exceeded: {exc}"
        except LLMError as exc:
            lead_error = str(exc)
        except Exception as exc:  # keep records even on an unexpected lead failure
            lead_error = f"{type(exc).__name__}: {exc}"

        if not budget_exceeded and not lead_error and any(r.budget_exceeded for r in lead.attempted_runs):
            budget_exceeded = True
            lead_error = "estimated cost reached the budget during the workflow run; no new LLM requests were sent"
        if getattr(ledger, "budget_hit", False):
            budget_exceeded = True

        # Step 4: ask the lead to print the workflow it last started a run with.
        if lead.attempted_runs and not budget_exceeded and lead_error is None:
            try:
                wf_turn = lead.send_print_workflow()
                printed_reply = wf_turn.final_text
                printed_code = extract_code_block(printed_reply)
            except BudgetExceededError as exc:
                budget_exceeded = True
                workflow_print_error = f"budget exceeded: {exc}"
            except LLMError as exc:
                workflow_print_error = str(exc)
        elif lead.attempted_runs:
            workflow_print_error = "not requested because the lead turn failed or the budget was exceeded"

        # Save lead conversation and scripts.
        records.write_json("lead_conversation.json", lead.export_conversation())
        records.write_text("lead_final_reply.txt", report_raw)
        records.write_text("lead_printed_workflow.txt", printed_code)
        records.write_text("lead_print_reply.txt", printed_reply)

        attempted_runs = list(lead.attempted_runs)
        started_runs = list(lead.all_runs)
        counted_run: RunResult | None = started_runs[-1] if started_runs else None

        all_threads: list[dict[str, Any]] = []
        run_summaries: list[dict[str, Any]] = []
        for run in attempted_runs:
            data = run.as_dict(include_script=False)
            threads = data.pop("threads", [])
            for thread in threads:
                thread.setdefault("run_id", run.run_id)
                all_threads.append(thread)
            run_summaries.append(data)
        records.write_json("threads.json", all_threads)
        records.write_json(
            "workflow_scripts.json",
            [
                {
                    "run_id": run.run_id,
                    "ok": run.ok,
                    "started": run.started,
                    "error": run.error,
                    "timed_out": run.timed_out,
                    "budget_exceeded": run.budget_exceeded,
                    "max_concurrency": run.max_concurrency,
                    "duration_s": round(run.duration_s, 3),
                    "script": run.script,
                }
                for run in attempted_runs
            ],
        )
        counted_script = counted_run.script if counted_run is not None else (
            attempted_runs[-1].script if attempted_runs else ""
        )
        records.write_text("workflow_script.js", counted_script)

        # Step 6: placeholder cleanup (only one-line MOVED TO stubs whose target exists).
        deleted, left = store.sweep_placeholders()

        # Step 5: reconcile engine thread records with the lead's JSON report.
        consistency = store.index_consistency()
        index_entries_actual = (
            consistency["index_entries_actual"] if consistency["index_present"] else None
        )
        reconciliation = reconcile(
            expected_inputs=inputs,
            counted_run=counted_run,
            report=report_obj,
            index_entries_actual=index_entries_actual,
            index_present=consistency["index_present"],
            missing_from_index=consistency["missing_from_index"],
            dangling_index_entries=consistency["dangling_index_entries"],
            memory_files=consistency["memory_files"],
        )
        warnings = list(reconciliation.get("warnings") or [])

        records.snapshot_memory("memory_after", memory_dir)

        memory_files = consistency["memory_files"]
        files_after = memory_files + (1 if consistency["index_present"] else 0)
        memory_stats = {
            "dir": str(memory_dir),
            "files_before": files_before,
            "files_after": files_after,
            "memory_files": memory_files,
            "files": consistency["files"],
            "index_present": consistency["index_present"],
            "index_entries_actual": index_entries_actual,
            "missing_from_index": consistency["missing_from_index"],
            "dangling_index_entries": consistency["dangling_index_entries"],
        }

        printed_matches: bool | None = None
        if printed_code:
            printed_matches = printed_code.strip() == (counted_script or "").strip()

        organizer_result = reconciliation["organizer_result"] or {}
        organizer_section = {
            "ok": reconciliation["organizer_ok"],
            "index_entries": organizer_result.get("index_entries"),
            "changes": organizer_result.get("changes", []),
            "reason": reconciliation["organizer_reason"],
        }

        # Problems and exit code.
        problems: list[str] = []
        exit_code: int
        if budget_exceeded:
            problems.append(lead_error or workflow_print_error or "estimated cost reached the budget")
            exit_code = EXIT_BUDGET
        else:
            if lead_error:
                problems.append(f"lead session error: {lead_error}")
            if counted_run is None:
                problems.append("the lead agent did not start a workflow run")
            elif not counted_run.ok:
                problems.append(f"workflow run failed: {counted_run.error or 'unknown error'}")
            elif counted_run.timed_out:
                problems.append(f"workflow run timed out: {counted_run.error}")
            if report_obj is None:
                problems.append(parse_err or "lead final reply did not contain a parseable JSON report")
            elif as_count(report_obj.get("inputs_processed")) == 0:
                problems.append(
                    "lead reported 0 transcripts processed"
                    + (f" ({retry_info.get('reason')})" if retry_info.get("reason") else "")
                )
            if reconciliation["analyzed_count"] < len(inputs) or reconciliation["missing_inputs"]:
                problems.append(
                    f"only {reconciliation['analyzed_count']} of {len(inputs)} transcripts were analyzed by analyzer threads"
                    + (
                        f"; missing: {', '.join(reconciliation['missing_inputs'])}"
                        if reconciliation["missing_inputs"]
                        else ""
                    )
                )
            if reconciliation["engine_failures"]:
                problems.append(
                    f"{len(reconciliation['engine_failures'])} analyzer failure(s): "
                    + "; ".join(
                        f"{f['input_file'] or f['input']}: {f['reason']}"
                        for f in reconciliation["engine_failures"]
                    )
                )
            if not reconciliation["organizer_ok"]:
                problems.append(
                    "memory-organizer did not complete"
                    + (f": {reconciliation['organizer_reason']}" if reconciliation["organizer_reason"] else "")
                )
            if report_obj is not None and not reconciliation["consistent"]:
                fatal_mismatches = reconciliation.get("fatal_mismatches", reconciliation["mismatches"])
                problems.append("reconciliation mismatches: " + "; ".join(fatal_mismatches))
            if workflow_print_error:
                problems.append(f"could not ask lead to print the workflow: {workflow_print_error}")
            exit_code = EXIT_OK if not problems else EXIT_FAILURE

        rollback_info: dict[str, Any] = {
            "performed": False,
            "reason": None,
            "restored_from": None,
        }
        if exit_code == EXIT_FAILURE:
            rollback_info = self._rollback_memory(
                "; ".join(problems) if problems else "run failed (exit 1)"
            )
        self._rollback_ctx = None

        ended = self._now()
        duration = (ended - started).total_seconds()
        status = "success" if exit_code == EXIT_OK else ("budget_exceeded" if exit_code == EXIT_BUDGET else "failed")
        try:
            all_version_records = version_store.read_records()
        except Exception:
            all_version_records = []
        new_version_records = all_version_records[before_version_count:]
        prune_result = version_store.prune_expired(now=ended)
        versions_section = {
            "captured": len(new_version_records),
            "pruned_versions": int(prune_result.get("pruned_versions", 0)),
            "pruned_blobs": int(prune_result.get("pruned_blobs", 0)),
            "first_id": new_version_records[0].get("id") if new_version_records else None,
            "last_id": new_version_records[-1].get("id") if new_version_records else None,
        }
        usage_snapshot = ledger.snapshot()
        usage_snapshot["budget_usd"] = config.budget_usd
        usage_snapshot["budget_exceeded"] = bool(budget_exceeded or usage_snapshot.get("budget_exceeded"))

        lead_turns_summary = [
            {
                "user_text": t.user_text,
                "final_text": t.final_text,
                "run_ids": [r.run_id for r in t.runs],
                "turns": t.turns,
            }
            for t in lead.turns
        ]

        report: dict[str, Any] = {
            "schema": "dreaming.report/v1",
            "run_id": records.run_id,
            "status": status,
            "exit_code": exit_code,
            "started_at": started_iso,
            "ended_at": _iso(ended),
            "duration_s": round(duration, 3),
            "records_dir": str(records.dir),
            "config": config.display_dict(),
            "config_sources": dict(config.sources),
            "git": git_info,
            "pricing": {
                "peak_at_start": is_peak(started),
                "note": (
                    "Cost is estimated per response at its request time with the DeepSeek list "
                    "prices; peak = 01:00-04:00 and 06:00-10:00 UTC Monday-Friday."
                ),
            },
            "transcripts": transcripts_record,
            "work_request": work_text,
            "lead": {
                "report": report_obj,
                "report_parsed": report_obj is not None,
                "parse_error": parse_err,
                "raw_final_reply": report_raw,
                "retry": retry_info,
                "turns": lead_turns_summary,
                "print": {
                    "printed": bool(printed_code),
                    "code": printed_code,
                    "reply": printed_reply,
                    "error": workflow_print_error,
                },
                "error": lead_error,
            },
            "engine": {
                "ok": counted_run.ok if counted_run is not None else False,
                "started": counted_run.started if counted_run is not None else False,
                "error": counted_run.error if counted_run is not None else None,
                "timed_out": counted_run.timed_out if counted_run is not None else False,
                "budget_exceeded": any(r.budget_exceeded for r in attempted_runs),
                "counted_run_id": counted_run.run_id if counted_run is not None else None,
                "started_runs": len(started_runs),
                "attempted_runs": len(attempted_runs),
                "max_concurrency_limit": config.max_concurrency,
                "max_concurrency_observed": counted_run.max_concurrency if counted_run is not None else 0,
                "runs": run_summaries,
                "threads": all_threads,
            },
            "reconciliation": reconciliation,
            "organizer": organizer_section,
            "placeholders": {"deleted": deleted, "left": left},
            "memory": memory_stats,
            "workflow": {
                "script": counted_script,
                "printed": printed_code,
                "print_reply": printed_reply,
                "printed_matches_script": printed_matches,
            },
            "estimate": estimate,
            "redaction": redaction_tracker.as_dict(),
            "versions": versions_section,
            "usage": usage_snapshot,
            "warnings": warnings,
            "problems": problems,
            "rollback": rollback_info,
        }

        records.write_json(
            "run_config.json",
            {
                "run_id": records.run_id,
                "started_at": started_iso,
                "ended_at": _iso(ended),
                "git": git_info,
                "config": config.record_dict(),
                "config_sources": dict(config.sources),
            },
        )
        records.write_json("report.json", report)
        records.write_text("report.md", render_markdown(report))
        print_summary(report, out)
        self.exit_code = exit_code
        return exit_code


def run_pipeline(config: Config, **kwargs: Any) -> int:
    return Orchestrator(config, **kwargs).run()
