"""Downloads of a weekly report assembled from saved daily totals."""

import csv
import io
import json
from html import escape

from aris.interfaces.usage.report import hours
from aris.interfaces.usage.saved_report import COVERAGE, STATES
from aris.interfaces.usage.service import csv_text
from aris.modules.nova.coverage_schedule_reader import WeeklyCoverageReportView


def weekly_daily_csv(
    view: WeeklyCoverageReportView, labels: dict[str, str], gpu_labels: dict[str, str]
) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    shared = any(row.shared_owner_ids for row in view.durations)
    shared_headers = ("shared_owner_ids", "shared_display_names") if shared else ()
    padding = ("",) * len(shared_headers)
    writer.writerow(
        (
            "record_type",
            "report_id",
            "node",
            "scope",
            "week",
            "timezone",
            "coverage",
            "verified_usage_microseconds",
            "total_usage_microseconds",
            "date",
            "gpu",
            "gpu_uuid",
            "state",
            "owner_id",
            "display_name",
            "microseconds",
            "verified_retained_gap_microseconds",
            "verified_session_microseconds",
            *shared_headers,
        )
    )
    context = (str(view.id), csv_text(view.node_id), view.scope, view.week, view.timezone)
    writer.writerow(
        (
            "summary",
            *context,
            view.coverage,
            view.verified_usage_microseconds,
            view.total_usage_microseconds,
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            view.verified_retained_gap_microseconds,
            view.verified_session_microseconds,
            *padding,
        )
    )
    for day in view.days:
        writer.writerow(
            (
                "day",
                *context,
                day.coverage,
                "",
                "",
                day.day,
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
                *padding,
            )
        )
    for row in view.durations:
        owner = str(row.owner_id or "")
        additional = padding
        if row.shared_owner_ids:
            ids = [str(value) for value in row.shared_owner_ids]
            additional = (
                json.dumps(ids),
                json.dumps([labels.get(value, "名称未知") for value in ids], ensure_ascii=False),
            )
        writer.writerow(
            (
                "duration",
                *context,
                "",
                "",
                "",
                "",
                csv_text(gpu_labels.get(row.gpu_uuid, row.gpu_uuid)),
                csv_text(row.gpu_uuid),
                row.state,
                owner,
                csv_text(labels.get(owner, "Unknown")) if owner else "",
                row.microseconds,
                "",
                "",
                *additional,
            )
        )
    return ("\ufeff" + stream.getvalue()).encode("utf-8")


def weekly_daily_html(
    view: WeeklyCoverageReportView, labels: dict[str, str], gpu_labels: dict[str, str]
) -> bytes:
    dates = "".join(
        f"<li>{day.day.isoformat()} · {COVERAGE[day.coverage]}</li>" for day in view.days
    )
    rows = "".join(
        "<tr><td>"
        + escape(gpu_labels.get(row.gpu_uuid, row.gpu_uuid))
        + "</td><td>"
        + (
            "、".join(
                escape(labels.get(str(owner), "名称未知")) for owner in row.credited_owner_ids
            )
            or "—"
        )
        + f"</td><td>{STATES[row.state]}</td><td>{hours(row.microseconds)}</td></tr>"
        for row in view.durations
    )
    if not rows:
        rows = '<tr><td colspan="4">该视图没有可展示的用量。</td></tr>'
    shared_note = (
        "<p>节点占用按每张 GPU 的已核实时段累计。"
        "共享时段每行列出一次，每位已核实成员各计该行时长。</p>"
        if any(row.shared_owner_ids for row in view.durations)
        else ""
    )
    total = (
        "未知" if view.total_usage_microseconds is None else hours(view.total_usage_microseconds)
    )
    session = (
        f"<p>已核实会话占用 {hours(view.verified_session_microseconds)} GPU 小时，"
        f"其中短空档 {hours(view.verified_retained_gap_microseconds)} GPU 小时</p>"
        if view.verified_session_microseconds is not None
        and view.verified_retained_gap_microseconds is not None
        else ""
    )
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>ARIS GPU 用量周报</title>"
        "<style>body{margin:2rem auto;padding:0 1rem;max-width:60rem;"
        "font:16px/1.55 system-ui;color:#17263a}table{width:100%;border-collapse:collapse;"
        "overflow-wrap:anywhere}th,td{padding:.55rem;text-align:left;"
        "border-bottom:1px solid #ced5df}"
        "ul{padding-left:1.3em}tr{break-inside:avoid}@media print{body{margin:0;padding:0}}"
        "</style></head><body><main><h1>GPU 用量周报</h1>"
        f"<p>{escape(view.node_id)} · {'本人统计' if view.scope == 'mine' else '节点统计'}</p>"
        f"<p>{view.week.isoformat()} 起 · {escape(view.timezone)} · {COVERAGE[view.coverage]}</p>"
        f"<p>已核实用量 {hours(view.verified_usage_microseconds)} GPU 小时 · 总用量 {total}</p>"
        f"{session}"
        f"<h2>每日覆盖</h2><ul>{dates}</ul>"
        f"<h2>按 GPU 汇总</h2>{shared_note}<table><thead><tr>"
        "<th>GPU</th><th>已核实成员</th><th>状态</th><th>GPU 小时</th></tr></thead>"
        f"<tbody>{rows}</tbody></table></main></body></html>"
    ).encode()
