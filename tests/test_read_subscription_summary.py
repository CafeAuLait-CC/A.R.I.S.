"""Scheduled notices retain uncertainty, source calendars and precise own quota units."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from aris.intelligence.functional import TOOL_ROLES, ReadToolFact
from aris.intelligence.read_plan import ReadTaskResult
from aris.interfaces.members.general_hardware import GeneralGpu, GeneralNode
from aris.interfaces.reservations.schemas import LabeledMinePage
from aris.interfaces.usage.personal import PersonalUsageSummary
from aris.modules.nova.own_policy_usage import OwnPolicyUsage
from aris.modules.nova.policy_approval_schemas import approval_fingerprint
from aris.modules.nova.policy_schemas import LimitedQuota, UnlimitedQuota
from aris.modules.nova.policy_simulation import ExactGpuSeconds
from aris.modules.nova.policy_units import PolicyTimeWindow
from aris.modules.nova.recorded_quota_balance import RecordedQuotaBalance
from aris.modules.reminders.schemas import ReminderPage, ReminderView
from aris.plugins.host import ReadWorkflowResult
from aris.plugins.subscription_summary import subscription_summary

NOW = datetime(2026, 12, 14, 20, tzinfo=UTC)


def summary(tool, value):
    fact = ReadToolFact(
        role_id=TOOL_ROLES[tool],
        tool=tool,
        request_id="fixture-summary",
        facts=value.model_dump(mode="json"),
    )
    result = ReadWorkflowResult(
        plugin_id="plugin.fixture.summary",
        version="1.0.0",
        fingerprint="a" * 64,
        request_id="fixture-summary",
        read_at=NOW,
        state="completed",
        attempted_calls=1,
        returned_fact_bytes=1,
        tasks=(
            ReadTaskResult(
                task_id="result", role_id=fact.role_id, tool=tool, state="available", fact=fact
            ),
        ),
    )
    return subscription_summary("Fixture query", result, NOW, "America/Vancouver")


def test_stale_idle_is_unknown_and_known_usage_keeps_its_own_timezone():
    node = GeneralNode(
        node_id="node-a",
        status="OFFLINE",
        telemetry_status="STALE",
        gpus=(
            GeneralGpu(
                index=0,
                name="Fixture GPU",
                state="idle",
                memory_used_mib=0,
                memory_total_mib=1,
                utilization_percent=0,
                temperature_c=30,
            ),
        ),
    )
    notice = summary("vega.hardware.general", node)
    assert "离线" in notice.summary and "未知" in notice.summary and "空闲" not in notice.summary
    usage = PersonalUsageSummary(
        node_id="node-a",
        period="week",
        timezone="Pacific/Auckland",
        start_at=NOW - timedelta(days=1),
        end_at=NOW,
        read_at=NOW,
        ledger_revision=1,
        recorded_microseconds=3600_000_000,
        gpu_count=1,
        segment_count=1,
    )
    notice = summary("lyra.usage.mine", usage)
    assert "1.000 GPU 小时" in notice.summary and "Pacific/Auckland" in notice.summary
    assert any("不能据此推断完整用量" in text for text in notice.context)


@pytest.mark.parametrize("unlimited", [False, True])
def test_own_quota_uses_exact_fraction_and_never_invents_full_remaining(unlimited):
    # Construct only to calculate the public checksum, then validate the actual DTO.
    draft = OwnPolicyUsage.model_construct(
        owner_id=uuid4(),
        node_id="node-a",
        source_name="fixture",
        source_version=1,
        selection_revision=1,
        quota_role="member",
        assessed_at=NOW,
        period=PolicyTimeWindow(start_at=NOW - timedelta(days=1), end_at=NOW + timedelta(days=6)),
        limit=UnlimitedQuota(kind="unlimited")
        if unlimited
        else LimitedQuota(kind="limited", gpu_seconds=168 * 3600),
        recorded_weighted_gpu_seconds=ExactGpuSeconds(numerator=10800, denominator=2),
        state="unlimited" if unlimited else "recorded_below_limit",
        fingerprint="0" * 64,
    )
    data = draft.model_dump(mode="json")
    data["fingerprint"] = approval_fingerprint(
        "own_selected_policy_usage", draft, exclude={"fingerprint"}
    )
    quota = OwnPolicyUsage.model_validate(data)
    notice = summary("nova.quota.mine", quota)
    assert "1.500 GPU 小时" in notice.summary and "本周试运行额度" in notice.summary
    assert ("剩余额度待核实" in notice.summary) is not unlimited
    assert ("不限额" if unlimited else "168.000 GPU 小时") in notice.summary
    assert "166.500" not in notice.summary


def test_reservation_summary_names_gpu_without_uuid_and_keeps_page_scope():
    def reservation(status, start):
        return {
            "id": str(uuid4()),
            "gpu_uuid": "GPU-private-fixture",
            "start_at": start,
            "end_at": start + timedelta(minutes=10),
            "status": status,
            "purpose": "Synthetic only",
            "policy_version": None,
            "created_at": NOW - timedelta(days=1),
            "updated_at": NOW,
            "version": 1,
        }

    page = LabeledMinePage.model_validate(
        {
            "page": {
                "reservations": [
                    reservation("confirmed", NOW + timedelta(minutes=20)),
                    reservation("cancelled", NOW + timedelta(minutes=5)),
                    reservation("active", NOW - timedelta(minutes=2)),
                ],
                "next_cursor": None,
            },
            "labels": [
                {
                    "gpu_uuid": "GPU-private-fixture",
                    "node_id": "node-a",
                    "index": 1,
                    "model": "Fixture GPU",
                }
            ],
        }
    )
    notice = summary("nova.reservations.mine", page)
    assert "本页未结束 2 笔" in notice.summary and "node-a GPU 1" in notice.summary
    assert "GPU-private-fixture" not in notice.summary


@pytest.mark.parametrize(
    ("used", "possible", "expected"),
    [
        (1, None, "最多剩余 168.000 GPU 小时"),
        (1, 4, "预计剩余 167.998 – 168.000 GPU 小时"),
        (3600, 3600, "预计剩余 167.000 GPU 小时"),
        (605000, None, "本周额度已用完"),
    ],
)
def test_quota_schedule_uses_conservative_balance_without_inventing_permission(
    used, possible, expected
):
    owner = uuid4()
    limit = 168 * 3600

    def seconds(value):
        return ExactGpuSeconds(numerator=value, denominator=1)

    balance = RecordedQuotaBalance.model_construct(
        owner_id=owner,
        node_id="node-a",
        limit_gpu_seconds=limit,
        minimum_used_gpu_seconds=seconds(used),
        remaining_upper_bound_gpu_seconds=seconds(max(0, limit - used)),
        verified_short_gaps_included=True,
        model_weight_basis="uniform_session",
        residency_evidence_fingerprint="a" * 64,
        period_coverage_fingerprint="b" * 64,
        captured_usage_upper_bound_gpu_seconds=seconds(possible) if possible else None,
        captured_remaining_lower_bound_gpu_seconds=seconds(limit - possible) if possible else None,
        captured_uncertainty_gpu_microseconds=(possible - used) * 1000000 if possible else None,
        captured_bound_reason="CAPTURED_SOURCES_ALIGNED" if possible else "SOURCE_REVIEW_REQUIRED",
        fingerprint="0" * 64,
    )
    balance = balance.model_copy(update={"fingerprint": balance.content_fingerprint()})
    value = OwnPolicyUsage.model_construct(
        owner_id=owner,
        node_id="node-a",
        source_name="fixture",
        source_version=1,
        selection_revision=1,
        quota_role="member",
        assessed_at=NOW,
        mode="enforced",
        assessment_scope="own_formal_policy_usage",
        period=PolicyTimeWindow(start_at=NOW - timedelta(days=1), end_at=NOW + timedelta(days=6)),
        limit=LimitedQuota(kind="limited", gpu_seconds=limit),
        recorded_weighted_gpu_seconds=seconds(0),
        recorded_balance=balance,
        state="recorded_limit_reached" if used >= limit else "recorded_below_limit",
        fingerprint="0" * 64,
    )
    data = value.model_dump(mode="json")
    data["fingerprint"] = approval_fingerprint(
        "own_selected_policy_usage", value, exclude={"fingerprint"}
    )
    notice = summary("nova.quota.mine", OwnPolicyUsage.model_validate(data))
    assert expected in notice.summary and "已核实使用" in notice.summary
    assert "试运行" not in notice.summary
    assert any("可预约结论" in text for text in notice.context)


def test_personal_digest_limits_dates_and_omits_text_and_ids():
    rows = tuple(
        ReminderView(
            id=uuid4(),
            text="private note",
            due_at=NOW + timedelta(minutes=i),
            state="scheduled",
            version=1,
            created_at=NOW,
            updated_at=NOW,
        )
        for i in range(1, 21)
    )
    page = ReminderPage(reminders=rows, next_cursor=rows[-1].id, read_at=NOW)
    notice = summary("nova.reminders.mine", page)
    assert "至少 20 条" in notice.summary and "12/14" in notice.summary
    assert notice.summary.count("12/14") == 3
    assert "private note" not in notice.model_dump_json()
    assert all(str(row.id) not in notice.model_dump_json() for row in rows)
    empty = ReminderPage(reminders=(), next_cursor=None, read_at=NOW)
    assert "暂无待办" in summary("nova.reminders.mine", empty).summary
