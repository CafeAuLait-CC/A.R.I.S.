"""Exports of authorized retained day totals; no invented process intervals."""

import csv
import io
from datetime import UTC
from html import escape

from aris.interfaces.usage.report import hours
from aris.interfaces.usage.saved_report import COVERAGE
from aris.interfaces.usage.service import csv_text
from aris.modules.lyra.saved_daily_summary import SavedDailySummary


def daily_summary_csv(
    view: SavedDailySummary, labels: dict[str, str], gpu_indices: dict[str, int]
) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(
        stream,
        fieldnames=(
            "record_type",
            "snapshot_id",
            "node",
            "scope",
            "timezone",
            "day_start_utc",
            "day_end_utc",
            "coverage",
            "verified_usage_microseconds",
            "verified_retained_gap_microseconds",
            "verified_session_microseconds",
            "total_usage_microseconds",
            "gpu",
            "gpu_uuid",
            "owner_id",
            "display_name",
            "usage_microseconds",
            "source_summary_fingerprint",
            "view_fingerprint",
        ),
    )
    writer.writeheader()
    context = {
        "snapshot_id": str(view.snapshot_id),
        "node": csv_text(view.query.node_id),
        "scope": view.scope,
        "timezone": csv_text(view.query.timezone),
        "day_start_utc": view.query.start_at.astimezone(UTC).isoformat(),
        "day_end_utc": view.query.end_at.astimezone(UTC).isoformat(),
        "coverage": view.coverage,
        "source_summary_fingerprint": view.source_summary_fingerprint,
        "view_fingerprint": view.fingerprint,
    }
    writer.writerow(
        {
            **context,
            "record_type": "day_summary",
            "verified_usage_microseconds": view.verified_usage_microseconds,
            "verified_retained_gap_microseconds": view.verified_retained_gap_microseconds
            if view.verified_retained_gap_microseconds is not None
            else "",
            "verified_session_microseconds": view.verified_session_microseconds
            if view.verified_session_microseconds is not None
            else "",
            "total_usage_microseconds": view.total_usage_microseconds
            if view.total_usage_microseconds is not None
            else "",
        }
    )
    for row in view.durations:
        owner = str(row.owner_id)
        writer.writerow(
            {
                **context,
                "record_type": "gpu_user_summary",
                "gpu": f"GPU {gpu_indices[row.gpu_uuid]}"
                if row.gpu_uuid in gpu_indices
                else "GPU ?",
                "gpu_uuid": csv_text(row.gpu_uuid),
                "owner_id": owner,
                "display_name": csv_text(labels.get(owner, "Unknown")),
                "usage_microseconds": row.microseconds,
            }
        )
    return ("\ufeff" + stream.getvalue()).encode()


def daily_summary_html(
    view: SavedDailySummary, labels: dict[str, str], gpu_indices: dict[str, int]
) -> bytes:
    rows = "".join(
        "<tr><td>"
        + escape(f"GPU {gpu_indices[row.gpu_uuid]}" if row.gpu_uuid in gpu_indices else "GPU ?")
        + "</td><td>"
        + escape(labels.get(str(row.owner_id), "Unknown"))
        + "</td><td>"
        + hours(row.microseconds)
        + "</td></tr>"
        for row in view.durations
    )
    if not rows:
        rows = '<tr><td colspan="3">这份日汇总没有已核实的使用。</td></tr>'
    sessions = (
        "尚未评估"
        if view.verified_session_microseconds is None
        else hours(view.verified_session_microseconds) + " GPU 小时"
    )
    total = (
        "未知"
        if view.total_usage_microseconds is None
        else hours(view.total_usage_microseconds) + " GPU 小时"
    )
    gaps = (
        "尚未评估"
        if view.verified_retained_gap_microseconds is None
        else hours(view.verified_retained_gap_microseconds) + " GPU 小时"
    )
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>ARIS GPU 用量日汇总</title><style>body{max-width:60rem;margin:2rem auto;"
        "padding:0 1rem;font:16px/1.55 system-ui;color:#17263a}"
        "table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:.6rem;"
        "border-bottom:1px solid #ced5df}tr{break-inside:avoid}"
        "@media print{body{margin:0}}</style></head><body><main><h1>GPU 用量日汇总</h1>"
        f"<p>{escape(view.query.node_id)} · "
        f"{'本人统计' if view.scope == 'mine' else '节点统计'} · {COVERAGE[view.coverage]}</p>"
        f"<p>{view.query.start_at.astimezone(UTC).isoformat()} – "
        f"{view.query.end_at.astimezone(UTC).isoformat()} · "
        f"{escape(view.query.timezone)}</p>"
        f"<p>已核实驻留 {hours(view.verified_usage_microseconds)} GPU 小时 · "
        f"已核实会话占用 {sessions}</p>"
        f"<p>核实短空档 {gaps} · 完整用量 {total}</p>"
        "<table><thead><tr><th>GPU</th><th>用户</th>"
        "<th>已核实驻留（GPU 小时）</th></tr></thead><tbody>" + rows + "</tbody></table>"
        "<p>这是保存时的每日合并结果，按 GPU 和用户合计；不包含逐进程起止明细，不用于配额扣减。</p>"
        + ("<p>部分短空档仍待核实。</p>" if view.session_evidence_state == "partial" else "")
        + "</main></body></html>"
    ).encode()
