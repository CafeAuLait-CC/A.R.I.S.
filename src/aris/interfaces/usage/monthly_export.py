"""Export exact displayed daily totals, keeping absent values blank."""

import csv
import io
from html import escape
from zoneinfo import ZoneInfo

from aris.interfaces.usage.monthly_service import MonthlyUsageSummary
from aris.interfaces.usage.report import hours
from aris.interfaces.usage.service import csv_text

MONTHLY_REPORT_CSP = (
    "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; "
    "base-uri 'none'; form-action 'none'"
)


def monthly_usage_csv(view: MonthlyUsageSummary) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(
        (
            "node",
            "scope",
            "month",
            "timezone",
            "read_at",
            "day",
            "state",
            "coverage",
            "recorded_microseconds",
            "verified_gap_microseconds",
            "session_microseconds",
            "recorded_gpu_hours",
            "verified_gap_gpu_hours",
            "session_gpu_hours",
            "snapshot_id",
            "snapshot_fingerprint",
            "summary_fingerprint",
            "original_report_id",
            "original_report_fingerprint",
            "report_version",
            "publication_id",
            "publication_fingerprint",
        )
    )
    for day in view.days:
        values = (
            day.recorded_microseconds,
            day.retained_gap_microseconds,
            day.session_microseconds,
        )
        version = day.version
        writer.writerow(
            (
                csv_text(view.node_id),
                view.mode,
                view.month.isoformat(),
                csv_text(view.timezone),
                view.read_at.isoformat(),
                day.day.isoformat(),
                day.state,
                day.coverage or "",
                *(value if value is not None else "" for value in values),
                *(hours(value) if value is not None else "" for value in values),
                str(day.snapshot_id) if day.snapshot_id else "",
                day.snapshot_fingerprint or "",
                day.source_summary_fingerprint or "",
                str(day.original.id) if day.original else "",
                day.original.fingerprint if day.original else "",
                version.source if version else "",
                str(version.reference.id) if version and version.reference else "",
                version.reference.fingerprint if version and version.reference else "",
            )
        )
    return ("\ufeff" + stream.getvalue()).encode()


def monthly_usage_html(view: MonthlyUsageSummary) -> bytes:
    """One portable reading/printing copy; no scripts, remote assets or source bodies."""

    def amount(value: int | None) -> str:
        return hours(value) if value is not None else "—"

    coverage = {"complete": "完整", "partial": "部分覆盖", "unknown": "覆盖未知"}
    rows = []
    for day in view.days:
        state = (
            coverage[day.coverage]
            if day.state == "saved" and day.coverage is not None
            else "尚未结束"
            if day.state == "not_closed"
            else "暂无汇总"
        )
        rows.append(
            '<tr><th scope="row">'
            + day.day.isoformat()
            + "</th>"
            + "".join(
                "<td>" + amount(value) + "</td>"
                for value in (
                    day.recorded_microseconds,
                    day.retained_gap_microseconds,
                    day.session_microseconds,
                )
            )
            + '<td class="quality">'
            + state
            + "</td></tr>"
        )
    title = view.month.strftime("%Y年%m月") + " · 每日用量"
    subject = "本人用量" if view.mode == "mine" else "节点用量 · 全部成员"
    read_at = view.read_at.astimezone(ZoneInfo(view.timezone)).strftime("%Y/%m/%d %H:%M:%S")
    html = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{MONTHLY_REPORT_CSP}">
<title>{title}</title><style>
*{{box-sizing:border-box}}body{{margin:0 auto;padding:32px 24px;max-width:920px;
font:14px/1.6 system-ui,sans-serif;color:#182a32;background:#fff}}
h1{{font-size:25px;line-height:1.3;margin:0 0 8px}}p{{margin:8px 0}}
.muted,.quality{{color:#536671}}header{{border-bottom:2px solid #056a7c;padding-bottom:18px}}
.totals{{display:flex;flex-wrap:wrap;gap:20px 44px;margin:22px 0}}
dl{{margin:0}}dt{{color:#536671}}dd{{margin:4px 0 0;font-size:22px;font-weight:650}}
table{{border-collapse:collapse;width:100%;margin:20px 0;font-variant-numeric:tabular-nums}}
th,td{{padding:8px 10px;border-bottom:1px solid #dce4e8;text-align:right}}
thead th{{background:#f2f6f7;font-weight:600}}th:first-child,td.quality{{text-align:left}}
tbody th{{font-weight:400}}footer{{border-top:1px solid #cbd7dd;padding-top:12px;font-size:12px}}
@media(max-width:540px){{body{{padding:24px 12px}}h1{{font-size:22px}}table{{font-size:12px}}
th,td{{padding:7px 4px}}.totals{{gap:14px 28px}}dd{{font-size:19px}}}}
@media print{{body{{max-width:none;padding:0;font-size:11px}}thead{{display:table-header-group}}
tr{{break-inside:avoid}}footer{{font-size:10px}}}}
</style></head><body>
<header><h1>{title}</h1><p>{escape(view.node_id)} · {subject}</p>
<p class="muted">日期按 {escape(view.timezone)} 划分</p></header>
<section class="totals" aria-label="已保存部分合计">
<dl><dt>已保存用量 · GPU 小时</dt><dd>{amount(view.recorded_microseconds)}</dd></dl>
<dl><dt>已核实会话占用 · GPU 小时</dt><dd>{amount(view.session_microseconds)}</dd></dl>
<dl><dt>已保存天数</dt><dd>{view.saved_days} / {len(view.days)}</dd></dl></section>
<p>只合计已保存的用量；暂无汇总和尚未结束的日期不计为零。部分覆盖的日期仍可能缺少用量。</p>
<p class="muted">会话占用包含已记录用量与已核实短空档。
表内数值单位均为 GPU 小时，— 表示暂无可用数值。</p>
<table><thead><tr><th scope="col">日期</th><th scope="col">已记录用量</th>
<th scope="col">核实短空档</th><th scope="col">会话占用</th><th scope="col">状态</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table>
<footer><p>读取于 {read_at} · {escape(view.timezone)}</p>
<p>这是本次读取的保存结果，包含当时已采用的报告修订；以后不会自动更新。不能用作当前剩余额度或预约依据。</p>
</footer></body></html>"""
    return html.encode()
