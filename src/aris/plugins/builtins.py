"""Reviewed built-in manifests; this is not a discovery path for executable code."""

from collections.abc import Callable
from datetime import datetime

from aris.intelligence.functional import FunctionalReadRuntime, RoleId, ToolName
from aris.plugins.booking_workflow import booking_manifest
from aris.plugins.conference_workflow import (
    conference_bundle_manifest,
    conference_deadline_manifest,
)
from aris.plugins.host import ReadWorkflowHost
from aris.plugins.manifest import ReadWorkflowManifest
from aris.plugins.recurring_reminder_workflow import recurring_reminder_manifest
from aris.plugins.reminder_change_workflow import reminder_change_manifests

WORKFLOW_CAPABILITIES: frozenset[ToolName] = frozenset(
    {
        "vega.hardware.general",
        "lyra.usage.mine",
        "lyra.reports.daily.mine",
        "lyra.reports.weekly.mine",
        "nova.reservations.mine",
        "nova.reminders.create_preview",
        "nova.reservations.choices",
        "nova.reservations.create_preview",
        "nova.quota.mine",
        "nova.reminders.mine",
        "nova.reminders.cancel_preview",
        "nova.reminders.replace_preview",
    }
)


def built_in_manifests() -> tuple[ReadWorkflowManifest, ...]:
    node = {"name": "node_id", "title": "节点"}
    period = {
        "name": "period",
        "title": "时间范围",
        "choices": ["today", "week"],
        "default": "week",
    }
    hardware = {
        "id": "hardware",
        "capability": "vega.hardware.general",
        "arguments": {"node_id": {"source": "parameter", "name": "node_id"}},
    }
    usage = {
        "id": "usage",
        "capability": "lyra.usage.mine",
        "arguments": {
            "node_id": {"source": "parameter", "name": "node_id"},
            "period": {"source": "parameter", "name": "period"},
        },
    }
    reservations = {
        "id": "reservations",
        "capability": "nova.reservations.mine",
        "arguments": {"limit": {"source": "constant", "value": 10}},
    }
    return (
        ReadWorkflowManifest.model_validate(
            {
                "plugin_id": "plugin.aris.node_status",
                "name": "GPU 状态",
                "description": "直接查看所选节点的 GPU 状态；不调用模型，不修改预约。",
                "version": "1.0.0",
                "permissions": ["vega.hardware.general"],
                "provided_tools": ["plugin.aris.node_status.run"],
                "parameters": [node],
                "steps": [hardware],
                "max_calls": 1,
            }
        ),
        ReadWorkflowManifest.model_validate(
            {
                "plugin_id": "plugin.aris.personal_overview",
                "name": "个人概览",
                "description": "查看所选节点的 GPU、本人已记录用量和本人的近期预约；不调用模型。",
                "version": "1.0.0",
                "permissions": [
                    "vega.hardware.general",
                    "lyra.usage.mine",
                    "nova.reservations.mine",
                ],
                "provided_tools": ["plugin.aris.personal_overview.run"],
                "parameters": [node, period],
                "steps": [hardware, usage, reservations],
                "max_calls": 3,
            }
        ),
        ReadWorkflowManifest.model_validate(
            {
                "plugin_id": "plugin.aris.quick_reminder",
                "name": "快速提醒",
                "description": (
                    "填写内容和多久后提醒，核对后才会保存；仅由 Slack bot 私信本人，不调用模型。"
                ),
                "version": "1.0.0",
                "permissions": ["nova.reminders.create_preview"],
                "provided_tools": ["plugin.aris.quick_reminder.run"],
                "parameters": [
                    {"name": "text", "title": "提醒内容"},
                    {
                        "name": "minutes",
                        "title": "多久后提醒（分钟）",
                        "choices": ["5", "15", "30", "60"],
                        "default": "15",
                    },
                ],
                "steps": [
                    {
                        "id": "reminder",
                        "capability": "nova.reminders.create_preview",
                        "arguments": {
                            "text": {"source": "parameter", "name": "text"},
                            "due_at": {"source": "after_minutes", "name": "minutes"},
                        },
                    }
                ],
                "max_calls": 1,
            }
        ),
        conference_deadline_manifest(),
        booking_manifest(),
        ReadWorkflowManifest.model_validate(
            {
                "plugin_id": "plugin.aris.own_quota",
                "name": "本人当前周额度",
                "description": (
                    "查看所选节点的本人当前周额度和已核实占用；"
                    "未知用量及剩余上界保持，不代表预约许可。"
                ),
                "version": "1.0.0",
                "permissions": ["nova.quota.mine"],
                "provided_tools": ["plugin.aris.own_quota.run"],
                "parameters": [node],
                "steps": [
                    {
                        "id": "quota",
                        "capability": "nova.quota.mine",
                        "arguments": {"node_id": {"source": "parameter", "name": "node_id"}},
                    }
                ],
                "max_calls": 1,
            }
        ),
        ReadWorkflowManifest.model_validate(
            {
                "plugin_id": "plugin.aris.own_reminders",
                "name": "本人待办提醒",
                "description": "查看本人尚未结束的提醒，最多20条；不创建、取消或发送提醒。",
                "version": "1.0.0",
                "permissions": ["nova.reminders.mine"],
                "provided_tools": ["plugin.aris.own_reminders.run"],
                "steps": [
                    {
                        "id": "reminders",
                        "capability": "nova.reminders.mine",
                        "arguments": {
                            "state": {"source": "constant", "value": "upcoming"},
                            "limit": {"source": "constant", "value": 20},
                        },
                    }
                ],
                "max_calls": 1,
            }
        ),
        ReadWorkflowManifest.model_validate(
            {
                "plugin_id": "plugin.aris.own_agenda",
                "name": "我的预约日程",
                "description": "按开始时间查看本人当前和未来的预约，最多 10 笔。",
                "version": "1.0.0",
                "permissions": ["nova.reservations.mine"],
                "provided_tools": ["plugin.aris.own_agenda.run"],
                "steps": [
                    {
                        **reservations,
                        "arguments": {
                            "limit": {"source": "constant", "value": 10},
                            "upcoming_only": {"source": "constant", "value": True},
                            "by_start": {"source": "constant", "value": True},
                        },
                    }
                ],
                "max_calls": 1,
            }
        ),
        conference_bundle_manifest(),
        *reminder_change_manifests(),
        recurring_reminder_manifest(),
        *personal_report_manifests(),
    )


def personal_report_manifests() -> tuple[ReadWorkflowManifest, ...]:
    return tuple(
        ReadWorkflowManifest.model_validate(
            {
                "plugin_id": "plugin.aris.personal_saved_" + period,
                "name": "本人已保存" + label,
                "description": "查询明确日期的本人已保存"
                + label
                + "；不调用模型、不重算或扫描原始数据。",
                "version": "1.0.0",
                "permissions": [capability],
                "provided_tools": ["plugin.aris.personal_saved_" + period + ".run"],
                "parameters": [
                    {"name": "node_id", "title": "节点"},
                    {"name": field, "title": title, "input_type": "date", "max_length": 10},
                ],
                "steps": [
                    {
                        "id": "report",
                        "capability": capability,
                        "arguments": {
                            "node_id": {"source": "parameter", "name": "node_id"},
                            field: {"source": "parameter", "name": field},
                        },
                    }
                ],
                "max_calls": 1,
            }
        )
        for period, label, field, title, capability in (
            ("day", "日报", "day", "日期", "lyra.reports.daily.mine"),
            ("week", "周报", "week", "起始周一", "lyra.reports.weekly.mine"),
        )
    )


def build_builtin_host(
    runtime: FunctionalReadRuntime,
    *,
    include_reminders: bool = False,
    include_booking: bool = False,
    clock: Callable[[], datetime] | None = None,
) -> ReadWorkflowHost:
    host = ReadWorkflowHost(runtime, approved_capabilities=WORKFLOW_CAPABILITIES, clock=clock)
    roles: tuple[RoleId, ...] = ("vega", "lyra", "nova")
    available = {tool.name for role in roles for tool in runtime.manifest(role).tools}
    for manifest in built_in_manifests():
        if (
            any(
                capability.startswith("nova.reminders.") and capability.endswith("_preview")
                for capability in manifest.permissions
            )
            and not include_reminders
        ):
            continue
        if "nova.reservations.create_preview" in manifest.permissions and not include_booking:
            continue
        if set(manifest.permissions) <= available:
            host.install(manifest, approved_permissions=frozenset(manifest.permissions))
    return host
