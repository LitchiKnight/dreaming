"""The five local file tools exposed to analyzer / organizer agents, with a realpath
sandbox enforced in Python.

- reads are allowed inside the memory directory and the transcript directory (read-only);
- writes are allowed only inside the memory directory;
- path traversal (``..``), absolute paths outside the allowed roots and symlink escapes
  are refused, and the error text is returned to the model instead of raising.
"""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path
from typing import Any

from .filedb import MemoryStore
from .redaction import RedactionTracker

TOOL_NAMES = ("read", "write", "edit", "glob", "grep")

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": (
                "Read a text file with line numbers. Use offset (1-based first line) and "
                "limit (max lines, default 2000) to page through long files. Allowed in "
                "the memory directory and the transcript directory (read-only)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path (absolute, or relative to the memory directory)."},
                    "offset": {"type": "integer", "description": "1-based first line to read (default 1)."},
                    "limit": {"type": "integer", "description": "Maximum number of lines to return (default 2000)."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write",
            "description": (
                "Create or replace a whole file inside the memory directory (parent folders "
                "are created). Never used for transcripts."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path inside the memory directory."},
                    "content": {"type": "string", "description": "Full new file content."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit",
            "description": (
                "Replace an exact string in a file inside the memory directory. old_string "
                "must match exactly once unless replace_all is true."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path inside the memory directory."},
                    "old_string": {"type": "string", "description": "Exact text to replace."},
                    "new_string": {"type": "string", "description": "Replacement text."},
                    "replace_all": {"type": "boolean", "description": "Replace every occurrence (default false)."},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "glob",
            "description": (
                "List files matching a glob pattern (supports *, ?, [..] and **), for example "
                "'**/*.md' or 'tidewick*'. Returns absolute paths."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Glob pattern relative to the search root."},
                    "path": {"type": "string", "description": "Directory to search (default: the memory directory)."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": (
                "Search file contents with a regular expression. Returns matching lines as "
                "'path:line: text'. Useful to find related memory files and facts."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regular expression to search for."},
                    "path": {"type": "string", "description": "File or directory to search (default: the memory directory)."},
                    "glob": {"type": "string", "description": "Only search files matching this glob on the file name (e.g. '*.md')."},
                    "ignore_case": {"type": "boolean", "description": "Case-insensitive search (default false)."},
                    "context": {"type": "integer", "description": "Lines of context before and after each match (default 0)."},
                    "head_limit": {"type": "integer", "description": "Maximum number of matching lines to return (default 200)."},
                },
                "required": ["pattern"],
            },
        },
    },
]

READER_TOOL_NAMES = ("read", "glob", "grep")

READER_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": (
                "Read a text file from the memory directory with line numbers. Use offset "
                "(1-based first line) and limit (max lines, default 2000) to page through "
                "long files. Read-only access to the memory directory only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path (absolute, or relative to the memory directory)."},
                    "offset": {"type": "integer", "description": "1-based first line to read (default 1)."},
                    "limit": {"type": "integer", "description": "Maximum number of lines to return (default 2000)."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "glob",
            "description": (
                "List files in the memory directory matching a glob pattern (supports *, ?, "
                "[..] and **), for example '**/*.md' or 'tidewick*'. Returns absolute paths."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Glob pattern relative to the search root."},
                    "path": {"type": "string", "description": "Directory to search (default: the memory directory)."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": (
                "Search memory file contents with a regular expression. Returns matching "
                "lines as 'path:line: text'. Read-only, memory directory only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regular expression to search for."},
                    "path": {"type": "string", "description": "File or directory to search (default: the memory directory)."},
                    "glob": {"type": "string", "description": "Only search files matching this glob on the file name (e.g. '*.md')."},
                    "ignore_case": {"type": "boolean", "description": "Case-insensitive search (default false)."},
                    "context": {"type": "integer", "description": "Lines of context before and after each match (default 0)."},
                    "head_limit": {"type": "integer", "description": "Maximum number of matching lines to return (default 200)."},
                },
                "required": ["pattern"],
            },
        },
    },
]


class ToolError(Exception):
    """A tool-level error returned to the model as text."""


def _within(child: Path, root: Path) -> bool:
    return child == root or root in child.parents


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class PathSandbox:
    def __init__(self, memory_dir: Path | str, transcripts_dir: Path | str | None = None):
        self.memory_root = Path(os.path.realpath(str(memory_dir)))
        self.transcripts_root = (
            Path(os.path.realpath(str(transcripts_dir))) if transcripts_dir is not None else None
        )

    def allows(self, real: Path) -> bool:
        """True when a realpath is inside one of this sandbox's roots."""
        if _within(real, self.memory_root):
            return True
        return self.transcripts_root is not None and _within(real, self.transcripts_root)

    def resolve(self, raw_path: Any, *, write: bool = False) -> tuple[Path, str]:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ToolError("path must be a non-empty string.")
        if "\x00" in raw_path:
            raise ToolError("path contains a NUL byte.")
        p = Path(raw_path.strip())
        if ".." in p.parts:
            where = (
                f"the memory directory ({self.memory_root}) or the transcript directory"
                if self.transcripts_root is not None
                else f"the memory directory ({self.memory_root})"
            )
            raise ToolError(
                f"path traversal ('..') is not allowed: {raw_path!r}. Use a path inside {where}."
            )
        if not p.is_absolute():
            p = self.memory_root / p
        real = Path(os.path.realpath(str(p)))
        if _within(real, self.memory_root):
            area = "memory"
        elif self.transcripts_root is not None and _within(real, self.transcripts_root):
            area = "transcripts"
        else:
            if self.transcripts_root is not None:
                allowed = (
                    f"(memory: {self.memory_root}; transcripts, read-only: {self.transcripts_root})"
                )
            else:
                allowed = f"(memory, read-only: {self.memory_root})"
            raise ToolError(
                f"access denied: {raw_path!r} resolves to {real}, which is outside the "
                f"allowed directories {allowed}."
            )
        if write:
            if area == "transcripts":
                raise ToolError(
                    f"access denied: the transcript directory is read-only ({self.transcripts_root})."
                )
            if real == self.memory_root:
                raise ToolError("access denied: cannot write to the memory directory itself; give a file path.")
        return real, area


class ToolBox:
    def __init__(
        self,
        store: MemoryStore,
        transcripts_dir: Path | str | None = None,
        *,
        read_only: bool = False,
        allowed_tools: tuple[str, ...] | None = None,
        secret_redaction: bool = False,
        redaction_tracker: RedactionTracker | None = None,
    ):
        self.store = store
        self.sandbox = PathSandbox(store.root, transcripts_dir)
        self.read_only = read_only
        self.secret_redaction = bool(secret_redaction)
        self.redaction_tracker = (
            redaction_tracker
            if redaction_tracker is not None
            else RedactionTracker(enabled=self.secret_redaction)
        )
        if allowed_tools is None:
            if read_only:
                allowed_tools = ("read", "glob", "grep")
            elif transcripts_dir is None:
                allowed_tools = ("read", "glob", "grep")
            else:
                allowed_tools = TOOL_NAMES
        if read_only or transcripts_dir is None:
            allowed_tools = tuple(n for n in allowed_tools if n in ("read", "glob", "grep"))
        self.allowed_tools = tuple(allowed_tools)

    def execute(self, name: str, args: Any, *, context: dict[str, Any] | None = None) -> str:
        """Run a tool by name; always returns text (errors are returned, never raised)."""
        try:
            if not isinstance(args, dict):
                raise ToolError(f"arguments for tool {name!r} must be a JSON object.")
            if name not in self.allowed_tools:
                if name in TOOL_NAMES:
                    raise ToolError(
                        f"tool {name!r} is not available in this session; available tools: "
                        f"{', '.join(self.allowed_tools)}."
                    )
                raise ToolError(
                    f"unknown tool {name!r}; available tools: {', '.join(self.allowed_tools)}."
                )
            with self.store.lock:
                if name == "read":
                    return self._read(args)
                if name == "write":
                    return self._write(args, context=context)
                if name == "edit":
                    return self._edit(args, context=context)
                if name == "glob":
                    return self._glob(args)
                if name == "grep":
                    return self._grep(args)
                raise ToolError(
                    f"unknown tool {name!r}; available tools: {', '.join(self.allowed_tools)}."
                )
        except ToolError as exc:
            return f"Error: {exc}"
        except Exception as exc:  # never let a tool crash an agent thread
            return f"Error: {type(exc).__name__}: {exc}"

    # -- read ---------------------------------------------------------------------

    def _read(self, args: dict[str, Any]) -> str:
        real, area = self.sandbox.resolve(args.get("path"), write=False)
        if not real.exists():
            raise ToolError(f"file not found: {real}")
        if real.is_dir():
            raise ToolError(f"path is a directory, not a file: {real}")
        offset = args.get("offset", 1)
        limit = args.get("limit", 2000)
        if offset is None:
            offset = 1
        if limit is None:
            limit = 2000
        if not _is_int(offset) or offset < 1:
            raise ToolError("offset must be an integer >= 1.")
        if not _is_int(limit) or limit < 1:
            raise ToolError("limit must be an integer >= 1.")
        limit = min(limit, 5000)
        text = real.read_text(encoding="utf-8", errors="replace")
        if area == "transcripts" and self.secret_redaction:
            text, _hits = self.redaction_tracker.redact(text, source=real.name)
        lines = text.splitlines()
        total = len(lines)
        if total == 0:
            return f"(empty file: {real})"
        if offset > total:
            raise ToolError(f"offset {offset} is past the end of the file ({total} lines): {real}")
        start = offset - 1
        end = min(start + limit, total)
        out = [f"{i + 1:6d}\t{lines[i]}" for i in range(start, end)]
        result = "\n".join(out)
        if end < total:
            result += (
                f"\n... (showing lines {offset}-{end} of {total}; call read again with "
                f"offset={end + 1} to continue)"
            )
        return result

    # -- write --------------------------------------------------------------------

    def _write(self, args: dict[str, Any], *, context: dict[str, Any] | None = None) -> str:
        real, _area = self.sandbox.resolve(args.get("path"), write=True)
        content = args.get("content")
        if not isinstance(content, str):
            raise ToolError("content must be a string.")
        if real.exists() and real.is_dir():
            raise ToolError(f"cannot write: {real} is a directory.")
        existed = real.exists()
        old_text: str | None = None
        if existed:
            try:
                old_text = real.read_text(encoding="utf-8", errors="replace")
            except OSError:
                old_text = None
        self.store.ensure_version_baseline()
        self.store.atomic_write(real, content)
        self.store.record_change(
            real,
            "write" if existed else "create",
            old_text if existed else None,
            content,
            context=context,
        )
        return f"Wrote {len(content.encode('utf-8'))} bytes to {real}"

    # -- edit ---------------------------------------------------------------------

    def _edit(self, args: dict[str, Any], *, context: dict[str, Any] | None = None) -> str:
        real, _area = self.sandbox.resolve(args.get("path"), write=True)
        old = args.get("old_string")
        new = args.get("new_string")
        replace_all = bool(args.get("replace_all", False))
        if not isinstance(old, str) or old == "":
            raise ToolError("old_string must be a non-empty string.")
        if not isinstance(new, str):
            raise ToolError("new_string must be a string.")
        if not real.exists():
            raise ToolError(f"file not found: {real} (use write to create a new file).")
        if real.is_dir():
            raise ToolError(f"path is a directory: {real}")
        text = real.read_text(encoding="utf-8", errors="replace")
        count = text.count(old)
        if count == 0:
            raise ToolError(
                f"old_string not found in {real}. Read the file again and copy the exact text."
            )
        if count > 1 and not replace_all:
            raise ToolError(
                f"old_string occurs {count} times in {real}; include more surrounding text "
                "so it matches exactly once, or pass replace_all: true."
            )
        updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        self.store.ensure_version_baseline()
        self.store.atomic_write(real, updated)
        self.store.record_change(real, "edit", text, updated, context=context)
        replaced = count if replace_all else 1
        return f"Replaced {replaced} occurrence(s) in {real}"

    # -- glob ---------------------------------------------------------------------

    def _glob(self, args: dict[str, Any]) -> str:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern.strip():
            raise ToolError("pattern must be a non-empty string.")
        pattern = pattern.strip()
        pat_path = Path(pattern)
        if pat_path.is_absolute() or ".." in pat_path.parts:
            raise ToolError(f"glob pattern must be relative and must not contain '..': {pattern!r}")
        raw_base = args.get("path")
        if raw_base is None:
            base = self.sandbox.memory_root
        else:
            base, _area = self.sandbox.resolve(raw_base, write=False)
        if not base.exists():
            raise ToolError(f"search path does not exist: {base}")
        if not base.is_dir():
            raise ToolError(f"glob path must be a directory: {base}")
        matches: list[str] = []
        try:
            candidates = sorted(base.glob(pattern))
        except (ValueError, NotImplementedError) as exc:
            raise ToolError(f"invalid glob pattern {pattern!r}: {exc}") from exc
        for match in candidates:
            try:
                real = Path(os.path.realpath(str(match)))
            except OSError:
                continue
            if not self.sandbox.allows(real):
                continue
            if real.is_dir():
                matches.append(str(real) + "/")
            elif real.is_file():
                matches.append(str(real))
            if len(matches) >= 1000:
                break
        if not matches:
            return f"No paths matched {pattern!r} under {base}."
        return "\n".join(matches)

    # -- grep ---------------------------------------------------------------------

    def _grep(self, args: dict[str, Any]) -> str:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or pattern == "":
            raise ToolError("pattern must be a non-empty string.")
        ignore_case = bool(args.get("ignore_case", False))
        context = args.get("context", 0)
        head_limit = args.get("head_limit", 200)
        if context is None:
            context = 0
        if head_limit is None:
            head_limit = 200
        if not _is_int(context) or context < 0:
            raise ToolError("context must be an integer >= 0.")
        if not _is_int(head_limit) or head_limit < 1:
            raise ToolError("head_limit must be an integer >= 1.")
        context = min(context, 10)
        head_limit = min(head_limit, 500)
        try:
            regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as exc:
            raise ToolError(f"invalid regular expression {pattern!r}: {exc}") from exc

        raw_base = args.get("path")
        if raw_base is None:
            base = self.sandbox.memory_root
        else:
            base, _area = self.sandbox.resolve(raw_base, write=False)
        if not base.exists():
            raise ToolError(f"search path does not exist: {base}")

        glob_filter = args.get("glob")
        if glob_filter is not None and (not isinstance(glob_filter, str) or not glob_filter.strip()):
            raise ToolError("glob must be a non-empty string when given.")
        if glob_filter:
            glob_filter = glob_filter.strip()

        files: list[Path] = []
        if base.is_file():
            files = [base]
        else:
            for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith(".dreaming-"))
                for fname in sorted(filenames):
                    if fname.startswith(".dreaming-"):
                        continue
                    candidate = Path(dirpath) / fname
                    if glob_filter:
                        rel = candidate.relative_to(base).as_posix()
                        if not (
                            fnmatch.fnmatch(fname, glob_filter)
                            or fnmatch.fnmatch(rel, glob_filter)
                        ):
                            continue
                    files.append(candidate)

        output_lines: list[str] = []
        matches = 0
        truncated = False
        for path in files:
            try:
                real = Path(os.path.realpath(str(path)))
            except OSError:
                continue
            if not self.sandbox.allows(real):
                continue
            try:
                raw = real.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:8192]:
                continue
            text = raw.decode("utf-8", errors="replace")
            lines = text.splitlines()
            hit_indices = [i for i, line in enumerate(lines) if regex.search(line)]
            if not hit_indices:
                continue
            is_transcript = (
                self.sandbox.transcripts_root is not None
                and _within(real, self.sandbox.transcripts_root)
                and not _within(real, self.sandbox.memory_root)
            )
            emitted: set[int] = set()
            for idx in hit_indices:
                if matches >= head_limit:
                    truncated = True
                    break
                lo = max(0, idx - context)
                hi = min(len(lines) - 1, idx + context)
                for j in range(lo, hi + 1):
                    if j in emitted:
                        continue
                    emitted.add(j)
                    marker = ":" if j == idx else "-"
                    line_text = lines[j]
                    if is_transcript and self.secret_redaction:
                        line_text, _hits = self.redaction_tracker.redact(
                            line_text, source=real.name
                        )
                    output_lines.append(f"{real}:{j + 1}{marker} {line_text}")
                matches += 1
            if truncated:
                break
        if not output_lines:
            return f"No matches for pattern {pattern!r} under {base}."
        result = "\n".join(output_lines)
        if truncated:
            result += f"\n... (stopped at head_limit={head_limit} matching lines)"
        return result
