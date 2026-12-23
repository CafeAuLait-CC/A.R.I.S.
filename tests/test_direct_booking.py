"""Signed Slack button to real reservation rows, with synthetic Slack and model transport."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from aris.core.access.models import Permission, Role, RolePermission
from aris.core.contracts import DomainError
from aris.core.time import utc
from aris.intelligence.functional import FunctionalReadRuntime
from aris.intelligence.model_executor import ModelExecutor
from aris.intelligence.model_transport import ModelTransport
from aris.interfaces.slack.assistant import SlackAssistant
from aris.interfaces.slack.direct_booking import DirectBookings, Review
from aris.interfaces.slack.service import SlackService
from aris.modules.nova.availability import AvailabilityService
from aris.modules.nova.group_booking import GroupBookingCommand, GroupRequest
from aris.modules.nova.models import Reservation
from aris.modules.nova.reservation_service import ReservationService
from aris.modules.vega.models import GpuDevice, Node
from aris.modules.vega.target_service import VegaTargetService
from tests.test_availability import RULES, calendar
from tests.test_gpu_target_facts import NOW, node_values
from tests.test_member_portal_core import members as members
from tests.test_model_workspace import chat
from tests.test_model_workspace import models as models
from tests.test_reservation_service import KEY, counts
from tests.test_slack_direct import drain, receive, state
from tests.test_slack_idle_reclaim import _click


@pytest.fixture
def group(models, settings):
    sessions = models.manager.sessions
    clock = models.clock
    clock[0] = NOW
    with sessions.begin() as db:
        permission = Permission(id=str(uuid4()), name="reservation.create")
        role = db.scalar(select(Role).where(Role.name == "member"))
        db.add_all([permission, Node(**node_values())])
        db.flush()
        db.add(RolePermission(role_id=role.id, permission_id=permission.id))
        for i in (0, 1):
            db.add(
                GpuDevice(
                    gpu_uuid=f"GPU-{i}",
                    node_id="node-a",
                    index=i,
                    model="Fixture",
                    memory_total_mib=49152,
                    memory_used_mib=0,
                    utilization_percent=0,
                    temperature_c=30,
                    present=True,
                )
            )
    targets = VegaTargetService(sessions, settings, clock=lambda: clock[0])
    rules = RULES.model_copy(update={"min_notice_seconds": 0, "max_concurrent_gpus": 2})
    availability = AvailabilityService(
        sessions,
        targets,
        rules=rules,
        maintenance=tuple(calendar(gpu=f"GPU-{i}") for i in (0, 1)),
        clock=lambda: clock[0],
    )
    service = ReservationService(sessions, availability)
    cmd = GroupBookingCommand(service, targets)
    adapter = DirectBookings(cmd, KEY)
    args = {
        "gpu_uuids": ["GPU-0", "GPU-1"],
        "start_at": "now",
        "duration_minutes": 120,
        "purpose": "训练模型",
    }
    actor = models.member_actor
    owner = models.service.current_owner(actor)

    def review(**kwargs):
        preview = cmd.preview(actor, GroupRequest.model_validate({**args, **kwargs}))
        return Review(preview, "America/Vancouver")

    def rows():
        with sessions() as db:
            return tuple(db.scalars(select(Reservation)))

    def decide(value, confirm=True, run=None):
        return adapter.decide(actor, owner, run or uuid4(), value, confirm)

    return SimpleNamespace(**locals())


def send_turns(g, *turns):
    s = state(g.models)
    s.service.bookings = g.adapter
    calls = []

    def infer(request):
        data = json.loads(request.content)
        calls.append(data)
        if len(calls) < len(turns):
            return httpx.Response(200, json=chat("请补充细节"))
        if len(calls) > len(turns):
            return httpx.Response(200, json=chat("Preview only"))
        body = chat()
        body["choices"] = [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "type": "function",
                            "id": "call1",
                            "function": {
                                "name": "nova_reservations_create_preview",
                                "arguments": json.dumps(g.args),
                            },
                        }
                    ],
                },
            }
        ]
        return httpx.Response(200, json=body)

    async def run():
        await s.client.aclose()
        async with httpx.AsyncClient(transport=httpx.MockTransport(infer)) as client:
            runner = ModelExecutor(
                g.models.service, FunctionalReadRuntime((g.adapter.tool,)), ModelTransport(client)
            )
            s.runtime.executor = runner
            await runner.start()
            try:
                for turn in turns:
                    stamp = int(g.clock[0].timestamp())
                    assert receive(s, stamp, turn)
                    await drain(s)
                    assert not receive(s, stamp, turn)
                    g.clock[0] += timedelta(seconds=1)
            finally:
                await runner.close()

    asyncio.run(run())
    assert len(calls) == len(turns) + 1
    return s, calls


def test_signed_direct_confirmation(group):
    g = group
    s, calls = send_turns(g, "现在两张卡各预约两小时，训练模型")
    assert "literal" in calls[0]["messages"][0]["content"]
    assert len(s.posts) == 1 and not g.rows()
    body = s.posts[0]
    assert "确认时立即开始" in body["text"] and "训练模型" in body["text"]
    buttons = body["blocks"][-1]
    assistant = SlackAssistant(
        g.models.service,
        s.runtime.executor,
        None,
        team_id="TDEMO",
        user_ids=tuple(s.service.users),
        portal_url=s.service.portal_url,
        direct=s.runtime,
    )
    api = SlackService(g.sessions, s.config, None, assistant=assistant)
    ts = "101.000001"
    payload = {
        "type": "block_actions",
        "team": {"id": "TDEMO"},
        "user": {"id": "UMEMBER"},
        "message": {"ts": ts},
        "channel": {"id": "DFIXTURE"},
        "container": {"type": "message", "message_ts": ts, "channel_id": "DFIXTURE"},
        "actions": [{**buttons["elements"][0], "block_id": buttons["block_id"]}],
    }
    with pytest.raises(DomainError):
        _click(api, payload, tamper=True)
    _click(api, {**payload, "user": {"id": "UADMIN"}}).after_ack()
    wrong = {
        **payload,
        "message": {"ts": "5.6"},
        "container": {**payload["container"], "message_ts": "5.6"},
    }
    _click(api, wrong).after_ack()
    assert not g.rows() and len(s.posts) == 1
    ack = _click(api, payload)
    assert not g.rows()
    g.clock[0] += timedelta(seconds=7)
    updates = []

    def update(request):
        updates.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "channel": "DFIXTURE", "ts": ts})

    s.runtime.transport = httpx.MockTransport(update)
    ack.after_ack()
    _click(api, payload).after_ack()
    assert len(g.rows()) == 2
    assert all(
        utc(row.start_at) == g.clock[0] and row.end_at - row.start_at == timedelta(hours=2)
        for row in g.rows()
    )
    assert updates[0] == updates[-1] and "预约成功" in updates[0]["text"] and updates[0]["ts"] == ts
    assert len(updates[0]["blocks"]) == 1


@pytest.mark.parametrize(
    "change", ["second_conflict", "permission", "label", "expired", "concurrency", "min_notice"]
)
def test_group_rolls_back_both_cards(group, change):
    g = group
    review = g.review()
    assert not review.preview.unavailable
    if change == "second_conflict":
        assert "成功" in g.decide(g.review(gpu_uuids=["GPU-1"]))
    if change == "permission":
        with g.sessions.begin() as db:
            db.delete(
                db.scalar(
                    select(RolePermission).where(RolePermission.permission_id == g.permission.id)
                )
            )
    if change == "label":
        with g.sessions.begin() as db:
            db.get(GpuDevice, "GPU-1").index = 4
    if change == "expired":
        g.clock[0] += timedelta(minutes=5)
    if change == "concurrency":
        g.availability.rules = g.rules.model_copy(update={"max_concurrent_gpus": 1})
    if change == "min_notice":
        g.availability.rules = RULES
    before = counts([None, None, g.sessions])
    assert "成功" not in g.decide(review)
    assert counts([None, None, g.sessions]) == before
    assert not any(row.gpu_uuid == "GPU-0" for row in g.rows())


def test_absolute_time_and_dismiss_are_preserved(group):
    g = group
    run = uuid4()
    review = g.review(start_at=NOW + timedelta(hours=1))
    assert "取消" in g.decide(review, False, run)
    with pytest.raises(DomainError):
        g.decide(review, True, run)
    assert not g.rows()
    g.clock[0] += timedelta(seconds=4)
    assert "成功" in g.decide(review)
    assert all(utc(row.start_at) == NOW + timedelta(hours=1) for row in g.rows())


def test_never_reinterpret_past_time_and_reject_duplicates(group):
    g = group
    with pytest.raises(ValidationError):
        g.review(gpu_uuids=["GPU-0", "GPU-0"])
    assert g.review(start_at=NOW - timedelta(seconds=1)).preview.unavailable
    g.availability.rules = RULES
    assert g.review().preview.unavailable
    assert not g.rows()


def test_double_click_is_one_group(group):
    g = group
    with g.sessions() as session:
        if session.get_bind().dialect.name != "postgresql":
            pytest.skip("Requires PostgreSQL command locks")
    run = uuid4()
    review = g.review()
    before = counts([None, None, g.sessions])
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda _: g.decide(review, True, run), range(2)))
    assert replies[0] == replies[1] and "成功" in replies[0]
    assert counts([None, None, g.sessions]) == tuple(value + 2 for value in before)


def test_replaying_a_rejected_group_cannot_book_after_rule_change(group):
    g = group
    preview = g.review()
    run = uuid4()
    g.availability.rules = g.rules.model_copy(update={"max_concurrent_gpus": 1})
    first = g.decide(preview, True, run)
    assert "上限" in first
    g.availability.rules = g.rules
    assert first == g.decide(preview, True, run)
    assert not g.rows()


def test_combined_preview_requires_every_device_and_same_intent(group):
    def evidence(index, **kwargs):
        item = group.review(gpu_uuids=[f"GPU-{index}"], **kwargs)
        return SimpleNamespace(
            tool="nova.reservations.create_preview",
            task=None,
            facts={"slack_group": item.preview.model_dump(mode="json"), "timezone": "UTC"},
        )

    run = SimpleNamespace(
        state="completed",
        purpose="resources",
        source_access=None,
        evidence=[evidence(0), evidence(1)],
    )
    assert Review.capture(run).preview.request.gpu_uuids == ("GPU-0", "GPU-1")
    run.evidence[-1] = evidence(1, duration_minutes=90)
    assert not Review.capture(run)
    run.evidence[-1] = evidence(1, start_at=NOW - timedelta(seconds=1))
    assert not Review.capture(run)
    run.evidence[-1].facts = None
    assert not Review.capture(run)


def test_fixed_start_can_expire_and_cannot_turn_into_now(group):
    g = group
    review = g.review(start_at=NOW + timedelta(seconds=3))
    g.clock[0] += timedelta(seconds=5)
    assert "已过" in g.decide(review)
    assert not g.rows()


def test_immediate_clock_advances_during_confirmation(group):
    g = group
    preview = g.review()

    def ticking():
        g.clock[0] += timedelta(milliseconds=350)
        return g.clock[0]

    g.availability.clock = ticking
    assert "成功" in g.decide(preview)
    assert {utc(r.start_at) for r in g.rows()} == {NOW}
    assert {r.end_at - r.start_at for r in g.rows()} == {timedelta(hours=2)}


@pytest.mark.parametrize(
    "turns",
    [
        ("帮我预约 node-a 的两张 GPU，现在开始，每张 2 小时，用于训练模型。",),
        ("帮我在两个node-a的gpu上分别预约2个小时", "现在开始", "训练模型"),
        ("预约 node-a GPU 0 和 GPU 1，现在开始，时长 120 分钟，用途：训练模型",),
    ],
)
def test_clear_order_books_without_buttons(group, turns):
    s, _ = send_turns(group, *turns)
    assert len(s.posts) == len(turns)
    assert "预约成功" in s.posts[-1]["text"]
    assert "GPU 0" in s.posts[-1]["text"] and "GPU 1" in s.posts[-1]["text"]
    assert len(s.posts[-1]["blocks"]) == 1
    assert len(group.rows()) == 2
    assert len({r.start_at for r in group.rows()}) == 1
    assert all(r.end_at - r.start_at == timedelta(hours=2) for r in group.rows())


def test_absolute_order_one_gpu(group):
    # The workspace fixture uses UTC.
    start = NOW + timedelta(hours=1)
    group.args.update(start_at=start.isoformat(), gpu_uuids=["GPU-1"], purpose="training")
    s, _ = send_turns(
        group, f"Book node-a GPU 1 at {start:%Y-%m-%d %H:%M} for 2 hours for training"
    )
    assert "预约成功" in s.posts[0]["text"] and len(s.posts[0]["blocks"]) == 1
    (row,) = group.rows()
    assert utc(row.start_at) == start and row.gpu_uuid == "GPU-1"


def test_ambiguous_subset_never_chooses_a_gpu(group):
    group.args.update(gpu_uuids=["GPU-0"])
    s, _ = send_turns(group, "帮我预约 node-a 的一张 GPU，现在开始，2 小时，用于训练模型。")
    assert "指定" in s.posts[-1]["text"] and not group.rows()


@pytest.mark.parametrize(
    "request_text",
    [
        "帮我预约 node-a 的两张 GPU，现在开始，每张 2 小时，用于训练模型，先预览",
        "别预约 node-a 的两张 GPU，现在开始，每张 2 小时，用于训练模型",
        "可以预约 node-a 的两张 GPU，现在开始，每张 2 小时，用于训练模型吗？",
        "帮我预约 node-a GPU 0，现在开始，2小时，用于训练模型",
        "帮我预约 node-a 的两张 GPU，现在开始，每张 1 小时，用于训练模型",
        "帮我预约 node-a 的两张 GPU，明天 10:00，每张 2 小时，用于训练模型",
        "帮我预约 node-b 的两张 GPU，现在开始，每张 2 小时，用于训练模型",
        "帮我预约 node-a 的两张 GPU，现在开始，每张 2 小时",
        "帮我预约 node-a 的两张 GPU，现在开始，每张 2 小时，用于推理",
        "帮我预约 node-a 的两张 GPU，每张 2 小时，用于训练模型",
        "帮我预约 node-a 的两张 GPU，现在开始，用于训练模型",
        "帮我预约 node-a 的两张 GPU，现在开始，每张 2 小时，只查询不下单，用于训练模型",
        "确认",
    ],
)
def test_incomplete_instruction_or_different_preview(group, request_text):
    from aris.interfaces.slack.direct_order import explicit_order

    assert explicit_order(((request_text, NOW),), group.review()) is None


def test_preview_request_remains_read_only(group):
    s, _ = send_turns(group, "请先预览预约 node-a 的两张 GPU，现在开始，每张 2 小时，用于训练模型")
    assert not group.rows() and s.posts[-1]["blocks"][-1]["type"] == "actions"


def test_order_expiry_and_command_replay(group):
    from aris.modules.nova.group_booking import DirectOrder

    def execute(sent, run):
        return group.adapter.decide(
            group.actor,
            group.owner,
            run,
            review,
            True,
            order=DirectOrder(sent_at=sent, selection="indices"),
        )

    review = group.review()
    assert "过期" in execute(NOW - timedelta(minutes=6), uuid4())
    assert not group.rows()
    run = uuid4()
    result = execute(NOW, run)
    assert "预约成功" in result
    group.clock[0] += timedelta(minutes=6)
    assert execute(NOW, run) == result
    assert len(group.rows()) == 2


def test_local_window_exact_match(group):
    from zoneinfo import ZoneInfo

    from aris.interfaces.slack.direct_order import explicit_order

    start = NOW + timedelta(hours=1)
    local = start.astimezone(ZoneInfo("America/Vancouver"))
    review = group.review(start_at=start, gpu_uuids=["GPU-1"])
    end = local + timedelta(hours=2)
    request = f"帮我预约 node-a GPU 1 今天 {local:%H:%M} 到 {end:%H:%M}，用于训练模型"
    assert explicit_order(((request, NOW),), review) == "indices"
    assert not explicit_order(((request.replace("今天", "明天"), NOW),), review)
    assert not explicit_order(
        ((request, NOW),), group.review(start_at=start, gpu_uuids=["GPU-1"], duration_minutes=150)
    )
