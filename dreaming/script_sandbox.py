"""Node.js subprocess sandbox for executing model-written workflow scripts.

The script runs in a separate Node process started with ``--permission`` (no file
system writes, no child processes, no workers, no native addons), ``--allow-fs-read``
limited to the bridge file itself, ``--disallow-code-generation-from-strings`` and a
128 MB old-space cap. Communication with the Python engine is line-delimited JSON on
stdout/stdin. The environment passed to Node contains no API key.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

DEFAULT_BRIDGE_PATH = Path(__file__).resolve().parent / "js" / "engine_bridge.mjs"
MAX_SCRIPT_BYTES = 500_000
DEFAULT_MAX_MEMORY_MB = 128


class SandboxError(RuntimeError):
    """The sandbox could not be started (missing Node, unsupported version, ...)."""


NODE_FALLBACK_PATHS = ("/opt/homebrew/bin/node", "/usr/local/bin/node", "/usr/bin/node")


def resolve_node_bin(node_bin: str | None = None) -> str:
    """Resolve the Node.js binary: configured value, then PATH, then common locations.

    ``node_bin`` comes from the unified configuration (``DREAMING_NODE_BIN`` /
    ``.env`` / default None). This module never reads environment variables itself.
    """
    if node_bin:
        if Path(node_bin).exists():
            candidates = [node_bin]
        else:
            located = shutil.which(node_bin)
            candidates = [located] if located else [node_bin]
    else:
        candidates = []
        which = shutil.which("node")
        if which:
            candidates.append(which)
        for fallback in NODE_FALLBACK_PATHS:
            if fallback not in candidates:
                candidates.append(fallback)
    candidate = next((c for c in candidates if c and Path(c).exists()), None)
    if not candidate:
        raise SandboxError(
            "Node.js (v22 or newer) is required to run workflow scripts, but no node binary "
            "was found. Install Node.js or set DREAMING_NODE_BIN (see docs/configuration.md)."
        )
    try:
        proc = subprocess.run(
            [candidate, "--version"], capture_output=True, text=True, timeout=15, check=False
        )
    except OSError as exc:
        raise SandboxError(f"Could not execute Node.js at {candidate}: {exc}") from exc
    version = (proc.stdout or "").strip()
    try:
        major = int(version.lstrip("v").split(".")[0])
    except (ValueError, IndexError):
        major = 0
    if proc.returncode != 0 or major < 22:
        raise SandboxError(
            f"Node.js v22 or newer is required (found {version or 'unknown'} at {candidate})."
        )
    return candidate


@dataclass
class SandboxOutcome:
    kind: str  # "done" | "exited" | "timeout" | "error"
    done: dict[str, Any] | None = None
    returncode: int | None = None
    stderr: str = ""
    started: bool = False
    duration_s: float = 0.0
    events: list[dict[str, Any]] = field(default_factory=list)


class ScriptSandbox:
    """One Node subprocess running one workflow script."""

    def __init__(
        self,
        script: str,
        *,
        node_bin: str | None = None,
        bridge_path: Path | str | None = None,
        max_memory_mb: int = DEFAULT_MAX_MEMORY_MB,
        on_request: Callable[[int, str, str], None] | None = None,
    ):
        self.script = script
        self.node_bin = resolve_node_bin(node_bin)
        self.bridge_path = Path(os.path.realpath(str(bridge_path or DEFAULT_BRIDGE_PATH)))
        if not self.bridge_path.exists():
            raise SandboxError(f"Workflow bridge file not found: {self.bridge_path}")
        self.max_memory_mb = max_memory_mb
        self.on_request = on_request

        self.proc: subprocess.Popen[str] | None = None
        self._write_lock = threading.Lock()
        self._done_event = threading.Event()
        self._done_payload: dict[str, Any] | None = None
        self._started = False
        self._events: list[dict[str, Any]] = []
        self._stderr_parts: list[str] = []
        self._stderr_len = 0
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._started_at = 0.0
        self._closed = False
        self._protocol_errors: list[str] = []

    # -- lifecycle ----------------------------------------------------------------

    def start(self) -> None:
        if len(self.script) > MAX_SCRIPT_BYTES:
            raise SandboxError("workflow script is too large")
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": "C.UTF-8",
        }
        cmd = [
            self.node_bin,
            "--permission",
            f"--allow-fs-read={self.bridge_path}",
            "--disallow-code-generation-from-strings",
            f"--max-old-space-size={self.max_memory_mb}",
            str(self.bridge_path),
        ]
        self._started_at = time.monotonic()
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                cwd=str(Path(tempfile.gettempdir()).resolve()),
                close_fds=True,
                start_new_session=True,
            )
        except OSError as exc:
            raise SandboxError(f"Could not start the Node sandbox: {exc}") from exc

        self._stdout_thread = threading.Thread(target=self._read_stdout, name="sandbox-stdout", daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, name="sandbox-stderr", daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()
        self._write_raw({"type": "init", "script": self.script})

    def _write_raw(self, payload: dict[str, Any]) -> bool:
        if self.proc is None or self.proc.poll() is not None or self.proc.stdin is None:
            return False
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError):
                return False

    def send_response(self, request_id: int, result: Any) -> None:
        self._write_raw({"type": "response", "id": request_id, "result": result})

    def send_error(self, request_id: int, message: str) -> None:
        self._write_raw({"type": "response", "id": request_id, "error": message})

    # -- background readers -------------------------------------------------------

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            for raw_line in self.proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    self._protocol_errors.append(line[:300])
                    continue
                if not isinstance(msg, dict):
                    continue
                kind = msg.get("type")
                if kind == "req":
                    req_id = msg.get("id")
                    method = msg.get("method")
                    params = msg.get("params")
                    if self.on_request is not None and isinstance(req_id, int):
                        try:
                            self.on_request(req_id, str(method or ""), params if isinstance(params, str) else "")
                        except Exception as exc:  # handler must never kill the reader
                            self.send_error(req_id, f"engine error: {exc}")
                    else:
                        self._protocol_errors.append(f"unhandled request {msg!r}"[:300])
                elif kind == "started":
                    self._started = True
                    self._events.append({"event": "started"})
                elif kind == "done":
                    self._done_payload = msg
                    self._done_event.set()
                else:
                    self._events.append(msg)
        except (OSError, ValueError):
            pass

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        try:
            while True:
                chunk = self.proc.stderr.read(4096)
                if not chunk:
                    break
                if self._stderr_len < 8000:
                    self._stderr_parts.append(chunk)
                    self._stderr_len += len(chunk)
        except (OSError, ValueError):
            pass

    # -- waiting / killing --------------------------------------------------------

    @property
    def started(self) -> bool:
        return self._started

    @property
    def stderr_text(self) -> str:
        return "".join(self._stderr_parts).strip()

    def wait(self, timeout_s: float) -> SandboxOutcome:
        deadline = time.monotonic() + max(0.0, timeout_s)
        timed_out = False
        while True:
            if self._done_event.is_set() and self._done_payload is not None:
                break
            if self.proc is not None and self.proc.poll() is not None:
                # give the reader a moment to drain anything left on stdout
                if self._stdout_thread is not None:
                    self._stdout_thread.join(timeout=1.0)
                if self._done_payload is not None:
                    break
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            self._done_event.wait(min(0.05, remaining))

        if timed_out:
            self.kill()
            self._join_readers(1.0)
            return SandboxOutcome(
                kind="timeout",
                returncode=self.proc.returncode if self.proc else None,
                stderr=self.stderr_text,
                started=self._started,
                duration_s=time.monotonic() - self._started_at,
                events=list(self._events),
            )

        # wait for the bridge process to finish after "done"
        if self.proc is not None:
            if self.proc.stdin is not None:
                try:
                    self.proc.stdin.close()
                except (OSError, ValueError):
                    pass
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self.kill()
        self._join_readers(1.0)

        if self._done_payload is not None:
            payload = self._done_payload
            return SandboxOutcome(
                kind="done",
                done=payload,
                returncode=self.proc.returncode if self.proc else None,
                stderr=self.stderr_text,
                started=bool(payload.get("started", self._started)),
                duration_s=time.monotonic() - self._started_at,
                events=list(self._events),
            )
        return SandboxOutcome(
            kind="exited",
            returncode=self.proc.returncode if self.proc else None,
            stderr=self.stderr_text,
            started=self._started,
            duration_s=time.monotonic() - self._started_at,
            events=list(self._events),
        )

    def _join_readers(self, timeout_s: float) -> None:
        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=timeout_s)

    def kill(self) -> None:
        proc = self.proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), 9)
                except (ProcessLookupError, PermissionError, OSError):
                    proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
        self._closed = True

    def close(self) -> None:
        self.kill()
        try:
            if self.proc is not None and self.proc.stdin is not None:
                self.proc.stdin.close()
        except (OSError, ValueError):
            pass
        for stream in (getattr(self.proc, "stdout", None), getattr(self.proc, "stderr", None)):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass
