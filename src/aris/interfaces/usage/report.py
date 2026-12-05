"""Self-contained human-readable export of a fixed recorded-usage query."""

from decimal import Decimal
from html import escape
from pathlib import Path
from string import Template
from zoneinfo import ZoneInfo

from aris.modules.lyra.session_occupancy import SessionOccupancySummary
from aris.modules.lyra.usage_history import UsageHistory, UsageHistoryDay, usage_gpu_summary
from aris.modules.lyra.weekly_report_schemas import WeeklyRecordedSummary


def hours(value: int) -> str:
    amount = Decimal(value) / Decimal(3600000000)
    return f"{amount:,.3f}".rstrip("0").rstrip(".")


def daily_chart(days: tuple[UsageHistoryDay, ...]) -> str:
    width, left, right, top, bottom, height = 760, 40, 8, 12, 26, 180
    plot = height - top - bottom
    maximum = max(1.0, *(day.recorded_microseconds / 3600000000 for day in days))
    slot = (width - left - right) / max(1, len(days))
    lines = []
    for step in range(3):
        y = top + plot * (1 - step / 2)
        label = f"{maximum * step / 2:.2f}".rstrip("0").rstrip(".")
        lines.append(f'<line x1="{left}" x2="{width - right}" y1="{y}" y2="{y}" class="axis"/>')
        lines.append(f'<text x="{left - 7}" y="{y + 3}" text-anchor="end">{label}</text>')
    stride = max(1, (len(days) + 7) // 8)
    for index, day in enumerate(days):
        bar_height = day.recorded_microseconds / 3600000000 / maximum * plot
        x, y = left + (index + 0.18) * slot, top + plot - bar_height
        label = f"{day.date.isoformat()} · {hours(day.recorded_microseconds)} GPU 小时"
        lines.append(
            f'<rect x="{x:.2f}" y="{y:.2f}" width="{slot * 0.64:.2f}" '
            f'height="{bar_height:.2f}" rx="2" class="bar"><title>{escape(label)}</title></rect>'
        )
        if index % stride == 0 or index == len(days) - 1:
            lines.append(
                f'<text x="{left + (index + 0.5) * slot:.2f}" y="{height - 5}" '
                'text-anchor="middle">'
                f"{day.date.strftime('%m-%d')}</text>"
            )
    return (
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="每日已记录 GPU 小时">'
        + "".join(lines)
        + "</svg>"
    )


def history_report(
    report: UsageHistory | WeeklyRecordedSummary,
    labels: dict[str, str],
    *,
    continuous_interval_count: int | None = None,
    continuous_gap_microseconds: int = 0,
    continuous_interruption_count: int = 0,
    session_occupancy: SessionOccupancySummary | None = None,
    gpu_indices: dict[str, int] | None = None,
) -> bytes:
    weekly = isinstance(report, WeeklyRecordedSummary)
    gpus = (
        report.gpus if isinstance(report, WeeklyRecordedSummary) else usage_gpu_summary(report.rows)
    )
    zone = ZoneInfo(report.timezone)
    start = report.start_at.astimezone(zone).strftime("%Y/%m/%d %H:%M:%S")
    end = report.end_at.astimezone(zone).strftime("%Y/%m/%d %H:%M:%S")
    read_at = report.read_at.astimezone(zone).strftime("%Y/%m/%d %H:%M:%S")
    subject = (
        labels.get(str(report.owner_id), "指定用户") if report.owner_id is not None else "节点汇总"
    )
    owner_rows = "".join(
        "<tr><td>"
        + escape(labels.get(str(owner.owner_id), str(owner.owner_id)))
        + f"</td><td>{hours(owner.recorded_microseconds)}</td><td>{owner.gpu_count}</td>"
        + f"<td>{owner.segment_count}</td></tr>"
        for owner in report.owners
    )
    gpu_rows = "".join(
        "<tr><td>"
        + escape(", ".join(gpu.models))
        + "<small>"
        + (
            f"GPU {gpu_indices[gpu.gpu_uuid]}"
            if gpu_indices is not None and gpu.gpu_uuid in gpu_indices
            else "GPU ?"
        )
        + f"</small></td><td>{hours(gpu.recorded_microseconds)}</td>"
        + f"<td>{gpu.owner_count}</td><td>{gpu.segment_count}</td></tr>"
        for gpu in gpus
    )
    empty = (
        '<p class="empty">这个时段没有已记录用量。没有记录不代表 GPU 未被使用。</p>'
        if not report.recorded_microseconds
        else ""
    )
    records_note = (
        "仅保留分段数量，不包含逐段明细"
        if weekly
        else (
            f"来自 {report.segment_count} 个原始记账分段"
            + (
                f" · {continuous_interruption_count} 次短中断，"
                f"{hours(continuous_gap_microseconds)} 小时未计入原始驻留"
                if continuous_interruption_count
                else ""
            )
            if continuous_interval_count is not None
            else "分段数量不是任务数量"
        )
    )
    template = Template((Path(__file__).with_name("static") / "report.html").read_text())
    return template.substitute(
        title="GPU 用量周报（已保存汇总）" if weekly else "GPU 使用报告",
        node=escape(report.node_id),
        subject=escape(subject),
        start=start,
        end=end,
        timezone=escape(report.timezone),
        total=hours(report.recorded_microseconds),
        session_note=(
            "已记录会话占用 "
            + (
                hours(session_occupancy.session_microseconds) + " GPU 小时"
                if session_occupancy.session_microseconds is not None
                else "尚未完全核实"
            )
            + f"；其中已核实短空档 {hours(session_occupancy.retained_microseconds)} 小时"
            + (
                f"，待核实 {hours(session_occupancy.unverified_microseconds)} 小时"
                if session_occupancy.unverified_microseconds
                else ""
            )
            + "。原始进程驻留单独保留，未启用配额扣减。"
            if session_occupancy is not None
            else ""
        ),
        gpu_count=report.gpu_count,
        segment_count=report.segment_count,
        records_label="原记账分段数"
        if weekly
        else "连续使用时段"
        if continuous_interval_count is not None
        else "原始记账分段",
        records_count=continuous_interval_count
        if continuous_interval_count is not None
        else report.segment_count,
        records_note=records_note,
        empty=empty,
        chart=daily_chart(report.days),
        owner_rows=owner_rows,
        gpu_rows=gpu_rows,
        read_at=read_at,
        revision=report.snapshot.revision,
        fingerprint=escape(report.fingerprint),
        detail_note=(
            "这是保存时的每日、用户和 GPU 汇总，不包含逐段起止时间。明细到期后仍可下载汇总。"
            if weekly
            else "按查询时段求交汇总；同一 GPU 可包含多个计量区间，记录段数不是任务数量。"
            "逐段明细可在使用记录页以同一快照导出 CSV。"
        ),
    ).encode("utf-8")
