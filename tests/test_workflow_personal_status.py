"""Data-only personal shortcuts retain the original owner and service guards."""

from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from aris.apps.composition.functional_reads import build_functional_reads
from aris.core.access.admin_schemas import AdministrationBatch, AdministrationContext, BindRole
from aris.core.access.schemas import ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.contracts import DomainError
from aris.core.notifications.models import NotificationOutbox
from aris.core.scheduler.models import ScheduledJobRow
from aris.modules.nova.current_policy_usage import CurrentUsageNode
from aris.modules.nova.own_policy_usage import OwnPolicyUsageService
from aris.modules.reminders.models import ReminderRow
from aris.modules.reminders.schemas import GLOBAL
from aris.plugins.builtins import build_builtin_host
from aris.plugins.host import RunReadWorkflow
from tests.test_member_portal_core import members as members
from tests.test_personal_reminders import create
from tests.test_personal_reminders import reminders as reminders


def test_personal_shortcuts_keep_original_unknown_quota_own_reminders_and_revocation(reminders):
    r = reminders
    quota = OwnPolicyUsageService(
        r.manager.sessions,
        r.manager.administration.namespace,
        "fixture-policy",
        (
            CurrentUsageNode(
                node_id="node-a",
                expected_timing_fingerprint="c" * 64,
                expected_posting_configuration_fingerprint="d" * 64,
            ),
        ),
        SimpleNamespace(model_totals=lambda *_: pytest.fail("No selected policy reads usage")),
        clock=lambda: r.clock[0],
    )
    actor = ExternalCommandActor(
        subject=ExternalSubject(provider="slack", namespace="TDEMO", external_id="UMEMBER"),
        request_id="fixture-personal-shortcuts",
    )
    mine = create(r, r.member, body="Only this member sees this reminder")
    create(r, r.admin, body="Administrator private reminder")
    host = build_builtin_host(
        build_functional_reads(quota=quota, reminders=r.service), clock=lambda: r.clock[0]
    )
    catalog = {item.manifest.plugin_id: item for item in host.catalog().workflows}
    assert set(catalog) == {"plugin.aris.own_quota", "plugin.aris.own_reminders"}

    def run(identifier, parameters=None):
        item = catalog["plugin.aris." + identifier]
        return host.execute(
            actor,
            RunReadWorkflow(
                plugin_id=item.manifest.plugin_id,
                version=item.manifest.version,
                fingerprint=item.fingerprint,
                parameters=parameters or {},
            ),
        )

    def counts():
        with r.manager.sessions() as db:
            return tuple(
                db.scalar(select(func.count()).select_from(model))
                for model in (ReminderRow, ScheduledJobRow, NotificationOutbox)
            )

    before = counts()
    result = run("own_quota", {"node_id": "node-a"})
    assert result.state == "completed" and result.attempted_calls == 1
    facts = result.tasks[0].fact.facts
    assert facts == quota.read_external(actor, "node-a").model_dump(mode="json")
    assert facts["state"] == "not_selected" and facts["remaining_gpu_seconds"] is None
    assert facts["recorded_weighted_gpu_seconds"] is None and not facts["admission_authorized"]
    result = run("own_reminders")
    assert result.state == "completed" and result.attempted_calls == 1
    assert [row["id"] for row in result.tasks[0].fact.facts["reminders"]] == [str(mine.id)]
    assert "Administrator private reminder" not in result.model_dump_json()
    assert counts() == before
    with pytest.raises(DomainError, match="parameter"):
        run("own_reminders", {"owner_id": str(r.admin)})
    assert not build_builtin_host(build_functional_reads()).catalog().workflows
    quota_only = build_builtin_host(build_functional_reads(quota=quota))
    assert [item.manifest.plugin_id for item in quota_only.catalog().workflows] == [
        "plugin.aris.own_quota"
    ]
    r.manager.administration.apply(
        AdministrationContext(actor_id=r.admin, request_id="revoke-shortcut", reason="Fixture"),
        AdministrationBatch(
            changes=(
                BindRole(
                    user_id=r.member, role_name="fixture-reminder", scope=GLOBAL, present=False
                ),
            )
        ),
    )
    result = run("own_reminders")
    assert result.state == "unavailable" and result.tasks[0].state == "access_denied"
    assert result.tasks[0].fact is None and counts() == before
