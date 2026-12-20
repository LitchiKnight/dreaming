"""Self-contained, offline HTML dashboard for dreaming monitoring (FR-M3).

The dashboard is a single static HTML file with inline CSS, a small inline script
(expand/collapse only) and inline SVG charts.  It makes no network requests and
references no external resources.  Every string that originates from run records
(paths, warnings, problems, failure reasons, ...) is HTML-escaped server-side before
it is inserted; no untrusted text ever reaches an attribute or a script.

The generated file is written atomically with mode 0600.
"""

from __future__ import annotations

import html
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .fsutil import atomic_write_text, parse_iso_utc
from .status import (
    DASHBOARD_MAX_ROWS,
    DASHBOARD_WINDOW_DAYS,
    DETAIL_ITEMS_MAX,
    DETAIL_TEXT_MAX,
    FAILURE_REASON_MAX,
    safe_float,
    safe_int,
)

CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:"
)

_COLOR_TOKENS = "#2563eb"
_COLOR_EST = "#94a3b8"
_COLOR_ACTUAL = "#0d9488"
_COLOR_PROCESSED = "#16a34a"
_COLOR_FAILURES = "#dc2626"


def _e(value: Any) -> str:
    """Strict HTML escape for text and attribute values."""
    return html.escape("" if value is None else str(value), quote=True)


def _trunc(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def _fmt_int(value: Any) -> str:
    return f"{safe_int(value, 0):,}"


def _fmt_usd(value: Any) -> str:
    amount = safe_float(value, 0.0)
    if amount == 0:
        return "$0.0000"
    if amount < 0.01:
        return f"${amount:.4f}"
    return f"${amount:.2f}"


def _fmt_seconds(value: Any) -> str:
    seconds = max(0.0, safe_float(value, 0.0))
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(int(round(seconds)), 60)
    return f"{minutes}m {secs:02d}s"


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return parse_iso_utc(value)
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Inline SVG charts (numbers only, no untrusted strings)
# ---------------------------------------------------------------------------


def _bar_chart(
    title: str,
    *,
    dates: list[str],
    series: list[tuple[str, str, list[float]]],
    value_fmt,
    aria_label: str,
    has_data: bool,
) -> str:
    if not has_data:
        return (
            f'<figure class="chart"><figcaption>{_e(title)}</figcaption>'
            '<p class="empty">最近 30 天没有数据</p></figure>'
        )
    width = 900
    height = 230
    pad_l = 64
    pad_r = 16
    pad_t = 22
    pad_b = 40
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    max_val = 0.0
    for _name, _color, values in series:
        for value in values:
            if value > max_val:
                max_val = value
    if max_val <= 0:
        max_val = 1.0
    count = max(1, len(dates))
    group_w = plot_w / count
    series_count = max(1, len(series))
    bar_w = max(1.0, min(18.0, (group_w * 0.72) / series_count))

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" class="chart-svg" role="img" '
        f'aria-label="{_e(aria_label)}">'
    ]
    baseline_y = pad_t + plot_h
    parts.append(
        f'<line x1="{pad_l}" y1="{baseline_y}" x2="{width - pad_r}" y2="{baseline_y}" '
        'stroke="#cbd5e1" stroke-width="1"/>'
    )
    parts.append(
        f'<text x="{pad_l - 8}" y="{pad_t + 10}" text-anchor="end" class="axis-label">'
        f"{_e(value_fmt(max_val))}</text>"
    )
    parts.append(
        f'<text x="{pad_l - 8}" y="{baseline_y}" text-anchor="end" class="axis-label">0</text>'
    )
    step = max(1, count // 6)
    for index, date_label in enumerate(dates):
        gx = pad_l + index * group_w
        for s_index, (_name, color, values) in enumerate(series):
            value = values[index] if index < len(values) else 0.0
            bar_h = 0.0 if max_val <= 0 else max(0.0, (value / max_val) * plot_h)
            x = gx + (group_w - bar_w * series_count) / 2 + s_index * bar_w
            y = baseline_y - bar_h
            parts.append(
                f'<rect x="{x:.2f}" y="{y:.2f}" width="{max(0.6, bar_w - 1):.2f}" '
                f'height="{bar_h:.2f}" fill="{color}" rx="1"/>'
            )
        if index == 0 or index == count - 1 or index % step == 0:
            parts.append(
                f'<text x="{gx + group_w / 2:.1f}" y="{height - 14}" text-anchor="middle" '
                f'class="axis-label">{_e(date_label)}</text>'
            )
    legend_x = width - pad_r - 150 * series_count
    for l_index, (name, color, _values) in enumerate(series):
        lx = max(pad_l, legend_x) + l_index * 150
        parts.append(
            f'<rect x="{lx}" y="4" width="10" height="10" fill="{color}" rx="1"/>'
        )
        parts.append(
            f'<text x="{lx + 14}" y="13" class="legend-label">{_e(name)}</text>'
        )
    parts.append("</svg>")
    return (
        f'<figure class="chart"><figcaption>{_e(title)}</figcaption>'
        + "".join(parts)
        + "</figure>"
    )


def _daily_buckets(runs: list[dict[str, Any]], now_dt: datetime):
    last_day = now_dt.date()
    first_day = last_day - timedelta(days=DASHBOARD_WINDOW_DAYS - 1)
    day_list = [first_day + timedelta(days=i) for i in range(DASHBOARD_WINDOW_DAYS)]
    index_by_day = {day.isoformat(): i for i, day in enumerate(day_list)}
    size = len(day_list)
    tokens = [0.0] * size
    est = [0.0] * size
    actual = [0.0] * size
    processed = [0.0] * size
    failures = [0.0] * size
    cutoff = datetime(first_day.year, first_day.month, first_day.day, tzinfo=UTC)
    has_data = False
    for row in runs:
        dt = _parse_ts(row.get("ts"))
        if dt is None or dt < cutoff:
            continue
        index = index_by_day.get(dt.date().isoformat())
        if index is None:
            continue
        has_data = True
        tokens[index] += safe_float(row.get("tokens_total"), 0.0)
        est[index] += safe_float(row.get("cost_estimate_usd"), 0.0)
        actual[index] += safe_float(row.get("cost_actual_usd"), 0.0)
        processed[index] += safe_float(row.get("processed"), 0.0)
        failures[index] += safe_float(row.get("failures"), 0.0)
    return [day.isoformat() for day in day_list], tokens, est, actual, processed, failures, has_data


# ---------------------------------------------------------------------------
# HTML sections
# ---------------------------------------------------------------------------


def _latest_nightly_info(model: dict[str, Any]) -> dict[str, Any]:
    state = model.get("nightly_state") or {}
    runs = model.get("runs_all") or []
    latest_row = next((row for row in runs if row.get("kind") == "nightly"), None)
    alerts = model.get("alerts") or {}
    status = alerts.get("latest_status") or "unknown"
    if latest_row is not None:
        return {
            "status": status,
            "time": latest_row.get("ts"),
            "finished": latest_row.get("ended_at"),
            "exit_code": latest_row.get("exit_code"),
            "records_dir": latest_row.get("records_dir"),
        }
    if state.get("last_status") is not None:
        return {
            "status": status,
            "time": state.get("last_attempt_at") or state.get("last_run"),
            "finished": state.get("last_finished_at"),
            "exit_code": state.get("last_exit_code"),
            "records_dir": state.get("last_records_dir"),
        }
    return {
        "status": "unknown",
        "time": None,
        "finished": None,
        "exit_code": None,
        "records_dir": None,
    }


def _render_header(model: dict[str, Any]) -> str:
    state = model.get("nightly_state") or {}
    memory = model.get("memory") or {}
    versions = model.get("versions") or {}
    latest = _latest_nightly_info(model)
    status = str(latest.get("status") or "unknown")
    badge_class = {
        "ok": "badge-ok",
        "nothing": "badge-nothing",
        "failed": "badge-failed",
    }.get(status, "badge-unknown")
    rows = [
        ("状态", f'<span class="badge {badge_class}">{_e(status)}</span>'),
        ("时间 (UTC)", _e(latest.get("time") or "—")),
        ("完成时间 (UTC)", _e(latest.get("finished") or "—")),
        (
            "退出码",
            _e(latest.get("exit_code") if latest.get("exit_code") is not None else "—"),
        ),
        ("records 目录", _e(latest.get("records_dir") or "—")),
        ("state last_run", _e(state.get("last_run") or "—")),
        ("state last_status", _e(state.get("last_status") or "—")),
    ]
    nightly_html = "".join(
        f"<tr><th>{_e(label)}</th><td>{value}</td></tr>" for label, value in rows
    )
    memory_rows = [
        ("记忆目录", _e(memory.get("dir") or "—")),
        ("记忆文件数", _e(_fmt_int(memory.get("files")))),
        ("_index.md 条目数", _e(_fmt_int(memory.get("index_entries")))),
        ("索引一致性", "一致" if memory.get("index_consistent") else "不一致 / 无索引"),
        ("版本总数", _e(_fmt_int(versions.get("total")))),
        ("最新版本 id", _e(versions.get("latest_id") or "—")),
    ]
    memory_html = "".join(
        f"<tr><th>{_e(label)}</th><td>{value}</td></tr>" for label, value in memory_rows
    )
    ctx = model.get("context_refresh") or {}
    if ctx.get("recorded"):
        ctx_status = str(ctx.get("status") or "unknown")
        ctx_badge = {
            "ok": "badge-ok",
            "failed": "badge-failed",
        }.get(ctx_status, "badge-unknown")
        ctx_status_html = f'<span class="badge {ctx_badge}">{_e(ctx_status)}</span>'
        entries = (
            f"{ctx.get('entries_shown') if ctx.get('entries_shown') is not None else '—'}"
            f"/{ctx.get('entries_total') if ctx.get('entries_total') is not None else '—'}"
        )
    else:
        ctx_status_html = '<span class="badge badge-unknown">未记录</span>'
        entries = "—"
    ctx_rows = [
        ("状态", ctx_status_html),
        ("更新时间 (UTC)", _e(ctx.get("updated_at") or "—")),
        (
            "退出码",
            _e(ctx.get("exit_code") if ctx.get("exit_code") is not None else "—"),
        ),
        ("条目 (显示/总数)", _e(entries)),
        ("输出文件", _e(ctx.get("output_path") or "—")),
        ("错误", _e(ctx.get("error") or "—")),
    ]
    ctx_html = "".join(
        f"<tr><th>{_e(label)}</th><td>{value}</td></tr>" for label, value in ctx_rows
    )
    return f"""
<header class="page-header">
  <h1>dreaming 每晚监测看板</h1>
  <p class="meta">生成时间 (UTC)：<code>{_e(model.get("generated_at") or "—")}</code></p>
  <div class="header-grid">
    <section class="panel">
      <h2>最新 nightly 状态</h2>
      <table class="kv">{nightly_html}</table>
    </section>
    <section class="panel">
      <h2>记忆与版本概览</h2>
      <table class="kv">{memory_html}</table>
    </section>
    <section class="panel">
      <h2>最近 context 刷新</h2>
      <table class="kv">{ctx_html}</table>
    </section>
  </div>
</header>
"""


def _summary_card(label: str, summary: dict[str, Any]) -> str:
    items = [
        ("运行次数", _fmt_int(summary.get("runs_total"))),
        ("成功", _fmt_int(summary.get("ok"))),
        ("失败", _fmt_int(summary.get("failed"))),
        ("nothing", _fmt_int(summary.get("nothing"))),
        ("处理 transcripts", _fmt_int(summary.get("processed_total"))),
        ("失败总数", _fmt_int(summary.get("failures_total"))),
        ("总 tokens", _fmt_int(summary.get("tokens_total"))),
        ("总预估费用", _fmt_usd(summary.get("cost_estimate_usd"))),
        ("总实际费用", _fmt_usd(summary.get("cost_actual_usd"))),
        ("最近成功 (UTC)", _e(summary.get("last_success_at") or "—")),
    ]
    cells = "".join(
        f'<div class="stat"><div class="stat-label">{_e(name)}</div>'
        f'<div class="stat-value">{value}</div></div>'
        for name, value in items
    )
    return f'<div class="summary-card"><h3>{_e(label)}</h3><div class="stat-grid">{cells}</div></div>'


def _render_summaries(model: dict[str, Any]) -> str:
    summary = model.get("summary") or {}
    cards = _summary_card("最近 7 天", summary.get("last_7d") or {}) + _summary_card(
        "最近 30 天", summary.get("last_30d") or {}
    )
    return f'<section class="section"><h2>汇总</h2><div class="summary-grid">{cards}</div></section>'


def _render_charts(model: dict[str, Any], now_dt: datetime) -> str:
    runs = model.get("runs_all") or []
    dates, tokens, est, actual, processed, failures, has_data = _daily_buckets(runs, now_dt)
    charts = [
        _bar_chart(
            "最近 30 天每日 tokens",
            dates=dates,
            series=[("tokens", _COLOR_TOKENS, tokens)],
            value_fmt=lambda v: f"{int(round(v)):,}",
            aria_label="每日 tokens 柱状图",
            has_data=has_data,
        ),
        _bar_chart(
            "最近 30 天每日费用：预估 vs 实际 (USD)",
            dates=dates,
            series=[
                ("预估", _COLOR_EST, est),
                ("实际", _COLOR_ACTUAL, actual),
            ],
            value_fmt=lambda v: f"${v:.2f}",
            aria_label="每日费用预估与实际对比柱状图",
            has_data=has_data,
        ),
        _bar_chart(
            "最近 30 天每日处理 vs 失败数",
            dates=dates,
            series=[
                ("处理", _COLOR_PROCESSED, processed),
                ("失败", _COLOR_FAILURES, failures),
            ],
            value_fmt=lambda v: f"{int(round(v))}",
            aria_label="每日处理与失败数对比柱状图",
            has_data=has_data,
        ),
    ]
    return (
        '<section class="section"><h2>最近 30 天图表</h2>'
        f'<div class="chart-grid">{"".join(charts)}</div></section>'
    )


def _render_detail(row: dict[str, Any]) -> str:
    warnings = row.get("warnings") if isinstance(row.get("warnings"), list) else []
    problems = row.get("problems") if isinstance(row.get("problems"), list) else []
    warnings_count = safe_int(row.get("warnings_count"), len(warnings))
    problems_count = safe_int(row.get("problems_count"), len(problems))
    failure = row.get("failure_summary")
    if not warnings_count and not problems_count and not failure:
        return "—"
    blocks: list[str] = ["<details class=\"run-detail\"><summary>详情</summary><div class=\"detail-body\">"]
    if failure:
        blocks.append(
            f"<p><strong>失败原因：</strong>{_e(_trunc(failure, FAILURE_REASON_MAX))}</p>"
        )
    blocks.append(
        f"<p><strong>Warnings ({warnings_count}):</strong></p>"
    )
    if warnings:
        items = "".join(
            f"<li>{_e(_trunc(item, DETAIL_TEXT_MAX))}</li>" for item in warnings[:DETAIL_ITEMS_MAX]
        )
        more = warnings_count - min(len(warnings), DETAIL_ITEMS_MAX)
        if more > 0:
            items += f"<li>… 还有 {more} 条未显示</li>"
        blocks.append(f"<ul class=\"detail-list\">{items}</ul>")
    else:
        blocks.append("<p class=\"muted\">无</p>")
    blocks.append(f"<p><strong>Problems ({problems_count}):</strong></p>")
    if problems:
        items = "".join(
            f"<li>{_e(_trunc(item, DETAIL_TEXT_MAX))}</li>" for item in problems[:DETAIL_ITEMS_MAX]
        )
        more = problems_count - min(len(problems), DETAIL_ITEMS_MAX)
        if more > 0:
            items += f"<li>… 还有 {more} 条未显示</li>"
        blocks.append(f"<ul class=\"detail-list\">{items}</ul>")
    else:
        blocks.append("<p class=\"muted\">无</p>")
    blocks.append("</div></details>")
    return "".join(blocks)


def _render_runs_table(model: dict[str, Any], now_dt: datetime) -> str:
    runs = model.get("runs_all") or []
    if not runs:
        return (
            '<section class="section"><h2>运行记录</h2>'
            '<div class="empty-state"><h3>还没有运行记录</h3>'
            "<p>运行 <code>python3 run_dream.py nightly</code> 后，这里会显示每晚的状态、"
            "费用和记忆变化。</p></div></section>"
        )
    cutoff = now_dt - timedelta(days=DASHBOARD_WINDOW_DAYS)
    recent: list[dict[str, Any]] = []
    for row in runs:
        dt = _parse_ts(row.get("ts"))
        if dt is not None and dt >= cutoff:
            recent.append(row)
    table_runs = recent[:DASHBOARD_MAX_ROWS]
    if not table_runs:
        return (
            '<section class="section"><h2>运行记录</h2>'
            '<div class="empty-state"><p>最近 30 天没有运行记录。</p></div></section>'
        )

    headers = [
        "时间 (UTC)",
        "kind",
        "status",
        "exit",
        "窗口 since (UTC)",
        "候选/预期/处理/失败",
        "耗时",
        "tokens",
        "预估 $",
        "实际 $",
        "记忆 files (前→后)",
        "记忆 index (前→后)",
        "versions",
        "warnings/problems",
        "详情",
    ]
    head_html = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body_rows: list[str] = []
    for row in table_runs:
        status = str(row.get("status") or "")
        exit_code = safe_int(row.get("exit_code"), 0)
        problems_count = safe_int(row.get("problems_count"), 0)
        row_bad = status == "failed" or exit_code != 0 or problems_count > 0
        row_class = ' class="run-row bad"' if row_bad else ' class="run-row"'
        window = row.get("window_since") or "—"
        if row.get("since_source"):
            window = f"{window} ({row.get('since_source')})"
        cells = [
            _e(row.get("ts") or "—"),
            _e(row.get("kind") or "—"),
            f'<span class="status status-{_e(status)}">{_e(status or "—")}</span>',
            _e(exit_code),
            _e(window),
            f"{_e(row.get('candidates', 0))}/{_e(row.get('expected_inputs', 0))}/"
            f"{_e(row.get('processed', 0))}/{_e(row.get('failures', 0))}",
            _e(_fmt_seconds(row.get("duration_s"))),
            _e(_fmt_int(row.get("tokens_total"))),
            _e(_fmt_usd(row.get("cost_estimate_usd"))),
            _e(_fmt_usd(row.get("cost_actual_usd"))),
            f"{_e(row.get('memory_files_before', 0))}→{_e(row.get('memory_files_after', 0))}",
            f"{_e(row.get('index_entries_before', 0))}→{_e(row.get('index_entries_after', 0))}",
            _e(row.get("versions_captured", 0)),
            f"{_e(row.get('warnings_count', 0))}/{_e(row.get('problems_count', 0))}",
            _render_detail(row),
        ]
        body_rows.append(
            f"<tr{row_class}>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"
        )
    table_html = (
        '<div class="table-wrap"><table class="runs"><thead><tr>'
        + head_html
        + "</tr></thead><tbody>"
        + "".join(body_rows)
        + "</tbody></table></div>"
    )
    controls = (
        '<div class="table-controls">'
        '<button type="button" id="expand-all">全部展开</button>'
        '<button type="button" id="collapse-all">全部收起</button>'
        "</div>"
    )
    return (
        '<section class="section"><h2>运行记录（最近 30 天，最多 50 条）</h2>'
        + controls
        + table_html
        + "</section>"
    )


def _render_issues(model: dict[str, Any]) -> str:
    issues = model.get("issues") or []
    if not issues:
        return ""
    items = "".join(f"<li>{_e(_trunc(item, DETAIL_TEXT_MAX))}</li>" for item in issues)
    return (
        '<section class="section issues"><h2>数据读取提示</h2>'
        f'<ul>{items}</ul></section>'
    )


_CSS = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { margin: 0; padding: 24px; background: #f8fafc; color: #0f172a;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
  "Hiragino Sans GB", "Microsoft YaHei", sans-serif; line-height: 1.5; }
h1 { margin: 0 0 4px; font-size: 26px; }
h2 { font-size: 18px; margin: 0 0 12px; }
h3 { font-size: 15px; margin: 0 0 10px; }
code { background: #e2e8f0; padding: 1px 4px; border-radius: 3px; font-size: 90%; }
.meta { margin: 0 0 18px; color: #475569; font-size: 13px; }
.page-header { margin-bottom: 20px; }
.header-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 16px; }
.panel, .summary-card, .section { background: #ffffff; border: 1px solid #e2e8f0;
  border-radius: 8px; padding: 16px; }
.section { margin-bottom: 18px; }
.kv { border-collapse: collapse; width: 100%; font-size: 13px; }
.kv th { text-align: left; color: #475569; font-weight: 500; padding: 3px 12px 3px 0;
  white-space: nowrap; vertical-align: top; }
.kv td { padding: 3px 0; word-break: break-all; }
.badge { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px;
  font-weight: 600; }
.badge-ok { background: #dcfce7; color: #166534; }
.badge-nothing { background: #e0f2fe; color: #075985; }
.badge-failed { background: #fee2e2; color: #991b1b; }
.badge-unknown { background: #e2e8f0; color: #334155; }
.summary-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 16px; }
.stat-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 8px; }
.stat { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 8px 10px; }
.stat-label { color: #64748b; font-size: 12px; }
.stat-value { font-size: 16px; font-weight: 600; margin-top: 2px; word-break: break-all; }
.chart-grid { display: grid; grid-template-columns: 1fr; gap: 16px; }
.chart { margin: 0; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 10px; }
.chart figcaption { font-size: 13px; font-weight: 600; margin-bottom: 6px; }
.chart-svg { width: 100%; height: auto; display: block; }
.axis-label { font-size: 10px; fill: #64748b; }
.legend-label { font-size: 11px; fill: #334155; }
.empty { color: #64748b; font-size: 13px; margin: 8px 0; }
.empty-state { padding: 24px; text-align: center; color: #334155; background: #f8fafc;
  border: 1px dashed #cbd5e1; border-radius: 6px; }
.table-controls { margin-bottom: 8px; }
.table-controls button { margin-right: 6px; padding: 4px 10px; border: 1px solid #cbd5e1;
  background: #ffffff; border-radius: 5px; cursor: pointer; font-size: 12px; }
.table-wrap { overflow-x: auto; }
table.runs { border-collapse: collapse; width: 100%; font-size: 12px; }
table.runs th, table.runs td { border-bottom: 1px solid #e2e8f0; padding: 5px 6px;
  text-align: left; vertical-align: top; }
table.runs th { background: #f1f5f9; white-space: nowrap; }
tr.run-row.bad { background: #fef2f2; }
tr.run-row.bad td:first-child { box-shadow: inset 3px 0 0 #dc2626; }
.status-success { color: #166534; font-weight: 600; }
.status-nothing { color: #075985; font-weight: 600; }
.status-failed { color: #991b1b; font-weight: 600; }
.run-detail summary { cursor: pointer; color: #2563eb; white-space: nowrap; }
.detail-body { min-width: 280px; max-width: 520px; }
.detail-list { margin: 4px 0 8px; padding-left: 18px; word-break: break-word; }
.muted { color: #64748b; margin: 2px 0 8px; }
.issues { border-color: #f59e0b; background: #fffbeb; }
"""

_JS = """
(function () {
  function setAll(open) {
    var nodes = document.querySelectorAll('details.run-detail');
    for (var i = 0; i < nodes.length; i++) { nodes[i].open = open; }
  }
  var btnOpen = document.getElementById('expand-all');
  var btnClose = document.getElementById('collapse-all');
  if (btnOpen) { btnOpen.addEventListener('click', function () { setAll(true); }); }
  if (btnClose) { btnClose.addEventListener('click', function () { setAll(false); }); }
})();
"""


def render_dashboard(model: dict[str, Any]) -> str:
    """Render the full self-contained HTML document for a status model."""
    generated = model.get("generated_at")
    now_dt = _parse_ts(generated) or datetime.now(UTC)
    body = (
        _render_header(model)
        + _render_summaries(model)
        + _render_charts(model, now_dt)
        + _render_runs_table(model, now_dt)
        + _render_issues(model)
    )
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{CSP}">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>dreaming 每晚监测看板</title>\n"
        f"<style>{_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        f"<main>\n{body}\n</main>\n"
        f"<script>{_JS}</script>\n"
        "</body>\n"
        "</html>\n"
    )


def write_dashboard(model: dict[str, Any], path: Path | str) -> Path:
    """Atomically write the dashboard HTML (mode 0600), creating parent dirs."""
    html_text = render_dashboard(model)
    return atomic_write_text(path, html_text, mode=0o600)
