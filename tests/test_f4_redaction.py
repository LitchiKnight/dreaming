"""F4: high-confidence secret redaction on export and LLM input (fake samples only)."""

from __future__ import annotations

import io
import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from dreaming import cli
from dreaming.config import CONFIG_SPECS, PROJECT_ROOT
from dreaming.exporters.command import export_sessions, run_export
from dreaming.filedb import MemoryStore
from dreaming.llm import UsageLedger
from dreaming.nightly import run_nightly
from dreaming.orchestrator import EXIT_OK, Orchestrator
from dreaming.redaction import REPLACEMENT, RedactionTracker, redact_text
from dreaming.tools import ToolBox

from helpers import ScriptedLLM, chat_result, make_config
from test_nightly import Clock, T1, latest_record_dir, write_cc_source

FAKE_SK = "sk-ant-fake1234567890abcdef"
FAKE_OPENAI = "sk-fake1234567890abcdef"
FAKE_GH = "ghp_fake1234567890abcdef"
FAKE_GH_PAT = "github_pat_fake1234567890abcdef"
FAKE_SLACK = "xoxb-fake1234567890"
FAKE_AWS = "AKIAFAKE1234567890AB"
FAKE_PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIFakePrivateKeyData1234567890\n-----END RSA PRIVATE KEY-----"
FAKE_ASSIGN = "plainAssignSecretValue123"
FAKE_JSON = "jsonSecretValue123"
FAKE_BEARER = "fakeBearerToken123456"
ALL_FAKE_SECRETS = [
    FAKE_SK,
    FAKE_OPENAI,
    FAKE_GH,
    FAKE_GH_PAT,
    FAKE_SLACK,
    FAKE_AWS,
    "MIIFakePrivateKeyData1234567890",
    FAKE_ASSIGN,
    FAKE_JSON,
    FAKE_BEARER,
]


def secret_laden_text() -> str:
    return (
        f"ANTHROPIC_AUTH_TOKEN={FAKE_ASSIGN}\n"
        f"OPENAI_API_KEY={FAKE_OPENAI}\n"
        f"Use {FAKE_SK} for the API and {FAKE_GH} or {FAKE_GH_PAT} for GitHub.\n"
        f"Slack {FAKE_SLACK}; AWS {FAKE_AWS}.\n"
        f'{{"api_key": "{FAKE_JSON}", "note": "keep"}}\n'
        f"Authorization: Bearer {FAKE_BEARER}\n"
        f"{FAKE_PEM}\n"
        "max_tokens: 100\n"
        "tokenizer: not-a-secret\n"
    )


def assert_no_fake_secrets(text: str) -> None:
    for secret in ALL_FAKE_SECRETS:
        assert secret not in text, f"fake secret leaked: {secret[:12]}..."


def test_redact_text_high_confidence_patterns_and_counts():
    raw = secret_laden_text()
    cleaned, count = redact_text(raw)
    assert count == 10  # aws/slack/sk/openai/github/pat/assign/json/bearer/pem
    assert_no_fake_secrets(cleaned)
    assert cleaned.count(REPLACEMENT) >= 10
    # key names / structure preserved
    assert "ANTHROPIC_AUTH_TOKEN=[REDACTED]" in cleaned
    assert "OPENAI_API_KEY=[REDACTED]" in cleaned
    assert '{"api_key": "[REDACTED]", "note": "keep"}' in cleaned
    assert "Authorization: Bearer [REDACTED]" in cleaned
    assert "max_tokens: 100" in cleaned and "tokenizer: not-a-secret" in cleaned
    # idempotent: already-redacted text is not counted/replaced again
    again, count2 = redact_text(cleaned)
    assert again == cleaned and count2 == 0
    # empty values, short non-secrets and unrelated words are untouched
    assert redact_text("DREAMING_API_KEY=\npassword=\nsk-short\n") == (
        "DREAMING_API_KEY=\npassword=\nsk-short\n",
        0,
    )
    assert redact_text("") == ("", 0)


def _write_secret_source(tmp_path: Path) -> tuple[Path, bytes]:
    src = tmp_path / "secret-session.jsonl"
    text = secret_laden_text()
    entries = [
        {
            "type": "user",
            "isSidechain": False,
            "sessionId": "sess-secret",
            "timestamp": "2026-12-19T10:00:00Z",
            "uuid": "u1",
            "message": {"role": "user", "content": text},
        },
        {
            "type": "assistant",
            "isSidechain": False,
            "sessionId": "sess-secret",
            "timestamp": "2026-12-19T10:01:00Z",
            "uuid": "u2",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": f"echo {FAKE_OPENAI}"}},
                ],
            },
        },
        {
            "type": "user",
            "isSidechain": False,
            "sessionId": "sess-secret",
            "timestamp": "2026-12-19T10:02:00Z",
            "uuid": "u3",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "c1", "content": f"token={FAKE_ASSIGN}"}
                ],
            },
        },
    ]
    src.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return src, src.read_bytes()


def test_export_sessions_redacts_written_transcript_and_records_counts(tmp_path):
    src, original_bytes = _write_secret_source(tmp_path)
    original_mtime = src.stat().st_mtime_ns
    out_dir = tmp_path / "exported"
    manifest = export_sessions(
        source_name="claude-code",
        source_path=src,
        out_dir=out_dir,
        now=datetime(2026, 12, 20, tzinfo=UTC),
    )
    assert manifest["secret_redaction"] == "enabled"
    assert manifest["redacted_total"] > 0
    entry = manifest["exported"][0]
    assert entry["redactions"] == manifest["redacted_total"]
    out_file = Path(entry["output"])
    rendered = out_file.read_text(encoding="utf-8")
    assert_no_fake_secrets(rendered)
    assert "[REDACTED]" in rendered
    # transcript format contract unchanged (labels preserved)
    assert rendered.startswith("SESSION sess-secret | title:")
    assert "USER:" in rendered and "TOOL CALL Bash:" in rendered and "TOOL RESULT (Bash):" in rendered
    assert "ANTHROPIC_AUTH_TOKEN=[REDACTED]" in rendered
    assert_no_fake_secrets(json.dumps(manifest))
    assert_no_fake_secrets((out_dir / "export_manifest.json").read_text(encoding="utf-8"))
    # source file is never modified
    assert src.read_bytes() == original_bytes
    assert src.stat().st_mtime_ns == original_mtime

    # disabled preserves the old behavior exactly (secret values exported verbatim)
    out_off = tmp_path / "exported-disabled"
    manifest_off = export_sessions(
        source_name="claude-code",
        source_path=src,
        out_dir=out_off,
        now=datetime(2026, 12, 20, tzinfo=UTC),
        secret_redaction=False,
    )
    assert manifest_off["secret_redaction"] == "disabled"
    assert manifest_off["redacted_total"] == 0
    assert manifest_off["exported"][0]["redactions"] == 0
    rendered_off = Path(manifest_off["exported"][0]["output"]).read_text(encoding="utf-8")
    assert FAKE_OPENAI in rendered_off and FAKE_PEM in rendered_off
    assert "[REDACTED]" not in rendered_off
    assert src.read_bytes() == original_bytes


def test_export_cli_redaction_enabled_disabled_and_terminal_counts(tmp_path, monkeypatch, capsys):
    src, original_bytes = _write_secret_source(tmp_path)
    monkeypatch.delenv("DREAMING_API_KEY", raising=False)
    monkeypatch.setattr("dreaming.config.load_dotenv", lambda path: {})

    # default enabled
    monkeypatch.delenv("DREAMING_EXPORT_SECRET_REDACTION", raising=False)
    out_on = tmp_path / "out-on"
    code = cli.main(["export", "--from", "claude-code", "--source", str(src), "--out", str(out_on)])
    assert code == 0
    cap = capsys.readouterr()
    assert_no_fake_secrets(cap.out)
    assert "Secret redaction (enabled)" in cap.out
    assert "occurrence(s) replaced with [REDACTED]" in cap.out
    exported_text = (out_on / "sess-secret.txt").read_text(encoding="utf-8")
    assert_no_fake_secrets(exported_text)
    manifest = json.loads((out_on / "export_manifest.json").read_text(encoding="utf-8"))
    assert manifest["redacted_total"] > 0 and manifest["exported"][0]["redactions"] > 0
    assert_no_fake_secrets((out_on / "export_manifest.json").read_text(encoding="utf-8"))

    # disabled via env restores old behavior
    monkeypatch.setenv("DREAMING_EXPORT_SECRET_REDACTION", "disabled")
    out_off = tmp_path / "out-off"
    code = cli.main(["export", "--from", "claude-code", "--source", str(src), "--out", str(out_off)])
    assert code == 0
    cap_off = capsys.readouterr()
    assert "Secret redaction (disabled)" in cap_off.out
    exported_off = (out_off / "sess-secret.txt").read_text(encoding="utf-8")
    assert FAKE_OPENAI in exported_off
    manifest_off = json.loads((out_off / "export_manifest.json").read_text(encoding="utf-8"))
    assert manifest_off["secret_redaction"] == "disabled" and manifest_off["redacted_total"] == 0
    assert src.read_bytes() == original_bytes

    # invalid enum value is a configuration error (exit 2)
    monkeypatch.setenv("DREAMING_EXPORT_SECRET_REDACTION", "sometimes")
    code = cli.main(["export", "--from", "claude-code", "--source", str(src), "--out", str(tmp_path / "bad")])
    assert code == 2
    assert "DREAMING_EXPORT_SECRET_REDACTION" in capsys.readouterr().err


def test_nightly_builtin_export_redacts_and_reports_counts(tmp_path):
    src = tmp_path / "cc-source"
    text = f"ANTHROPIC_AUTH_TOKEN={FAKE_ASSIGN} and key {FAKE_SK} plus {FAKE_PEM}"
    path = write_cc_source(
        src, "s1.jsonl", "s1", "2026-12-19T10:00:00Z", text, mtime=T1 - timedelta(days=3)
    )
    original = path.read_bytes()
    transcripts = tmp_path / "t"
    transcripts.mkdir()

    # dry-run shows the redaction mode hint and still writes nothing
    cfg_dry = make_config(
        tmp_path,
        transcripts=transcripts,
        memory_dir=tmp_path / "m-dry",
        records_dir=tmp_path / "r-dry",
        versions_dir=tmp_path / "v-dry",
        nightly_state_file=tmp_path / "cache-dry" / "nightly.json",
        nightly_log_dir=tmp_path / "cache-dry" / "nightly",
        nightly_history_file=tmp_path / "cache-dry" / "history.jsonl",
        dashboard_html=tmp_path / "dash-dry.html",
    )
    out_d, err_d = io.StringIO(), io.StringIO()
    code_d = run_nightly(
        cfg_dry,
        now_fn=Clock(T1),
        from_source="claude-code",
        source_path=str(src),
        dry_run=True,
        out=out_d,
        err=err_d,
    )
    assert code_d == 0, err_d.getvalue()
    assert "Secret redaction: enabled" in out_d.getvalue()
    assert_no_fake_secrets(out_d.getvalue() + err_d.getvalue())
    assert not (tmp_path / "r-dry").exists()

    # real nightly run: exported transcript is redacted and counts are reported
    from test_orchestrator import MemoryRunner, build_script, happy_lead_responses

    cfg = make_config(
        tmp_path,
        transcripts=transcripts,
        memory_dir=tmp_path / "m",
        records_dir=tmp_path / "r",
        versions_dir=tmp_path / "v",
        nightly_state_file=tmp_path / "cache" / "nightly.json",
        nightly_log_dir=tmp_path / "cache" / "nightly",
        nightly_history_file=tmp_path / "cache" / "history.jsonl",
        dashboard_html=tmp_path / "dash.html",
        budget_usd=5,
    )
    exported_path = tmp_path / "r" / "20261219T120000Z" / "transcripts_exported" / "s1.txt"
    script = build_script([str(exported_path.resolve())], cfg.memory_dir)
    runner = MemoryRunner(cfg.memory_dir, ["s1.txt"])
    responses = happy_lead_responses(script, expected=1, processed=1, index_entries=1)
    llm = ScriptedLLM(responses, ledger=UsageLedger(cfg.budget_usd))
    out, err = io.StringIO(), io.StringIO()
    code = run_nightly(
        cfg,
        now_fn=Clock(T1),
        llm=llm,
        ledger=llm.ledger,
        thread_runner=runner,
        from_source="claude-code",
        source_path=str(src),
        out=out,
        err=err,
    )
    assert code == 0, err.getvalue() + out.getvalue()
    rec = latest_record_dir(cfg)
    exported_file = rec / "transcripts_exported" / "s1.txt"
    rendered = exported_file.read_text(encoding="utf-8")
    assert_no_fake_secrets(rendered)
    assert "[REDACTED]" in rendered
    assert "ANTHROPIC_AUTH_TOKEN=[REDACTED]" in rendered
    assert "Export secret redaction (enabled):" in out.getvalue()
    assert_no_fake_secrets(out.getvalue() + err.getvalue())
    manifest = json.loads(
        (rec / "transcripts_exported" / "export_manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["secret_redaction"] == "enabled"
    assert manifest["redacted_total"] > 0
    assert manifest["exported"][0]["redactions"] == manifest["redacted_total"]
    nightly = json.loads((rec / "nightly.json").read_text(encoding="utf-8"))
    assert nightly["export"]["secret_redaction"] == "enabled"
    assert nightly["export"]["redacted_total"] == manifest["redacted_total"]
    assert_no_fake_secrets((rec / "nightly.json").read_text(encoding="utf-8"))
    assert_no_fake_secrets((rec / "report.json").read_text(encoding="utf-8"))
    assert_no_fake_secrets((rec / "report.md").read_text(encoding="utf-8"))
    assert path.read_bytes() == original

    # disabled nightly export restores old behavior (secrets exported verbatim)
    cfg_off = make_config(
        tmp_path,
        transcripts=transcripts,
        memory_dir=tmp_path / "m-off",
        records_dir=tmp_path / "r-off",
        versions_dir=tmp_path / "v-off",
        nightly_state_file=tmp_path / "cache-off" / "nightly.json",
        nightly_log_dir=tmp_path / "cache-off" / "nightly",
        nightly_history_file=tmp_path / "cache-off" / "history.jsonl",
        dashboard_html=tmp_path / "dash-off.html",
        budget_usd=5,
        export_secret_redaction="disabled",
    )
    exported_off = tmp_path / "r-off" / "20261219T120000Z" / "transcripts_exported" / "s1.txt"
    script_off = build_script([str(exported_off.resolve())], cfg_off.memory_dir)
    runner_off = MemoryRunner(cfg_off.memory_dir, ["s1.txt"])
    responses_off = happy_lead_responses(script_off, expected=1, processed=1, index_entries=1)
    llm_off = ScriptedLLM(responses_off, ledger=UsageLedger(cfg_off.budget_usd))
    out_off, err_off = io.StringIO(), io.StringIO()
    code_off = run_nightly(
        cfg_off,
        now_fn=Clock(T1),
        llm=llm_off,
        ledger=llm_off.ledger,
        thread_runner=runner_off,
        from_source="claude-code",
        source_path=str(src),
        out=out_off,
        err=err_off,
    )
    assert code_off == 0, err_off.getvalue() + out_off.getvalue()
    rec_off = latest_record_dir(cfg_off)
    rendered_off = (rec_off / "transcripts_exported" / "s1.txt").read_text(encoding="utf-8")
    assert FAKE_SK in rendered_off and FAKE_ASSIGN in rendered_off
    assert "[REDACTED]" not in rendered_off
    assert "Export secret redaction (disabled):" in out_off.getvalue()
    manifest_off = json.loads(
        (rec_off / "transcripts_exported" / "export_manifest.json").read_text(encoding="utf-8")
    )
    assert manifest_off["secret_redaction"] == "disabled" and manifest_off["redacted_total"] == 0
    nightly_off = json.loads((rec_off / "nightly.json").read_text(encoding="utf-8"))
    assert nightly_off["export"]["secret_redaction"] == "disabled"
    assert nightly_off["export"]["redacted_total"] == 0
    assert path.read_bytes() == original


def test_toolbox_read_and_grep_redact_transcript_text_but_not_memory(tmp_path):
    mem = tmp_path / "mem"
    mem.mkdir()
    (mem / "note.md").write_text(f"memory keeps {FAKE_ASSIGN}\n", encoding="utf-8")
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir()
    transcript = transcripts / "t.txt"
    transcript.write_text(f"USER:\nAPI_KEY={FAKE_ASSIGN}\nhello world\n", encoding="utf-8")
    store = MemoryStore(mem)

    tracker = RedactionTracker(enabled=True)
    toolbox = ToolBox(store, transcripts, secret_redaction=True, redaction_tracker=tracker)
    read_out = toolbox.execute("read", {"path": str(transcript)})
    assert FAKE_ASSIGN not in read_out and "[REDACTED]" in read_out
    grep_out = toolbox.execute("grep", {"pattern": "API_KEY", "path": str(transcripts)})
    assert FAKE_ASSIGN not in grep_out and "[REDACTED]" in grep_out
    stats = tracker.as_dict()
    assert stats["enabled"] is True
    assert stats["occurrences"] == 2
    assert stats["files"] == ["t.txt"]
    # memory reads are not transcript input and stay unchanged
    mem_out = toolbox.execute("read", {"path": str(mem / "note.md")})
    assert FAKE_ASSIGN in mem_out
    assert transcript.read_text(encoding="utf-8").endswith("hello world\n")
    assert (mem / "note.md").read_text(encoding="utf-8").endswith(f"memory keeps {FAKE_ASSIGN}\n")

    plain = ToolBox(store, transcripts, secret_redaction=False)
    assert FAKE_ASSIGN in plain.execute("read", {"path": str(transcript)})
    assert FAKE_ASSIGN in plain.execute("grep", {"pattern": "API_KEY", "path": str(transcripts)})


def _run_agent_redaction_case(root: Path, mode: str):
    root.mkdir()
    transcripts = root / "transcripts"
    transcripts.mkdir()
    transcript = transcripts / "01-secret.txt"
    raw = secret_laden_text()
    transcript.write_text(raw, encoding="utf-8")
    original = transcript.read_bytes()
    cfg = make_config(root, export_secret_redaction=mode)
    script = f"""
const result = await step.agent({{
  agent: "transcript-analyzer",
  brief: "Read the transcript at " + {json.dumps(str(transcript.resolve()))} + " and add its facts.",
}});
return result;
"""
    responses = [
        chat_result(tool_calls=[("start_workflow", {"script": script})]),
        chat_result(tool_calls=[("read", {"path": str(transcript.resolve())})]),
        chat_result(content='{"summary": "analyzed"}'),
        chat_result(
            content=json.dumps(
                {
                    "inputs_expected": 1,
                    "inputs_processed": 1,
                    "failures": [],
                    "organized": False,
                    "index_entries": 0,
                    "changes": [],
                }
            )
        ),
        chat_result(content=f"```js\n{script}\n```"),
    ]
    llm = ScriptedLLM(responses, ledger=UsageLedger(5))
    out, err = io.StringIO(), io.StringIO()
    code = Orchestrator(cfg, llm=llm, ledger=llm.ledger, out=out, err=err).run()
    records_root = Path(cfg.records_dir)
    rec = sorted(p for p in records_root.iterdir() if p.is_dir())[-1]
    report = json.loads((rec / "report.json").read_text(encoding="utf-8"))
    md = (rec / "report.md").read_text(encoding="utf-8")
    return code, llm, report, out.getvalue(), err.getvalue(), md, transcript, original, raw


def test_llm_request_messages_are_redacted_in_memory_without_touching_disk(tmp_path):
    code, llm, report, out, err, md, transcript, original, raw = _run_agent_redaction_case(
        tmp_path / "enabled", "enabled"
    )
    # The analyzer's second request contains the read tool result built from the transcript.
    analyzer_calls = [c for c in llm.calls if c["role"] == "analyzer"]
    assert len(analyzer_calls) >= 2
    tool_messages = [
        m for m in analyzer_calls[1]["messages"] if m.get("role") == "tool"
    ]
    assert tool_messages, "expected a tool result message in the second analyzer request"
    tool_text = tool_messages[-1]["content"]
    assert_no_fake_secrets(tool_text)
    assert "-----BEGIN RSA PRIVATE KEY-----" not in tool_text
    assert "[REDACTED]" in tool_text
    assert "max_tokens: 100" in tool_text  # non-secret context preserved
    # All LLM call messages (requests) are free of the fake secrets.
    for call in llm.calls:
        assert_no_fake_secrets(json.dumps(call["messages"], default=str))
    assert original == transcript.read_bytes()
    assert transcript.read_text(encoding="utf-8") == raw  # disk input not modified
    assert report["redaction"]["enabled"] is True
    assert report["redaction"]["occurrences"] == 10
    assert report["redaction"]["files"] == ["01-secret.txt"]
    assert "Secret redaction (LLM input): enabled; 10 occurrence(s)" in out
    assert "## Secret redaction" in md and "enabled" in md and "10 occurrence(s)" in md
    assert_no_fake_secrets(out + err + md + json.dumps(report))


def test_llm_request_redaction_disabled_restores_old_behavior(tmp_path):
    code, llm, report, out, err, md, transcript, original, raw = _run_agent_redaction_case(
        tmp_path / "disabled", "disabled"
    )
    analyzer_calls = [c for c in llm.calls if c["role"] == "analyzer"]
    tool_text = [m for m in analyzer_calls[1]["messages"] if m.get("role") == "tool"][-1]["content"]
    for secret in (FAKE_SK, FAKE_ASSIGN, FAKE_OPENAI, FAKE_BEARER):
        assert secret in tool_text
    assert "-----BEGIN RSA PRIVATE KEY-----" in tool_text
    assert "MIIFakePrivateKeyData1234567890" in tool_text
    assert "[REDACTED]" not in tool_text
    assert original == transcript.read_bytes()
    assert report["redaction"] == {"enabled": False, "occurrences": 0, "files": []}
    assert "Secret redaction (LLM input): disabled" in out


def test_redaction_config_docs_and_env_example():
    by_key = {spec.key: spec for spec in CONFIG_SPECS}
    spec = by_key["export_secret_redaction"]
    assert spec.env == "DREAMING_EXPORT_SECRET_REDACTION"
    assert spec.kind == "enum" and spec.default == "enabled"
    assert spec.choices == ("enabled", "disabled")
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "DREAMING_EXPORT_SECRET_REDACTION=" in env_example
    docs = (PROJECT_ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    assert "export_secret_redaction" in docs and "DREAMING_EXPORT_SECRET_REDACTION" in docs
    deployment = (PROJECT_ROOT / "docs" / "deployment.md").read_text(encoding="utf-8")
    for needle in ("export_secret_redaction", "[REDACTED]", "DREAMING_EXPORT_SECRET_REDACTION", "限制"):
        assert needle in deployment, needle
    assert "只对**配置的 API key**" not in deployment
    impl = (PROJECT_ROOT / "docs" / "implementation.md").read_text(encoding="utf-8")
    assert "export_secret_redaction" in impl and "[REDACTED]" in impl
    fmt = (PROJECT_ROOT / "docs" / "transcript_format.md").read_text(encoding="utf-8")
    for needle in ("redactions", "redacted_total", "secret_redaction", "[REDACTED]"):
        assert needle in fmt, needle
    exporters = (PROJECT_ROOT / "docs" / "exporters.md").read_text(encoding="utf-8")
    assert "redaction" in exporters.lower()
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    for needle in ("DREAMING_EXPORT_SECRET_REDACTION", "[REDACTED]", "export_secret_redaction"):
        assert needle in readme, needle
