import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select

from aris.apps.composition.members import MemberRuntimeConfig
from aris.apps.ops import member_ui
from aris.core.access.schemas import ExternalSubject
from aris.core.commands.gateway_schemas import ExternalCommandActor
from aris.core.commands.schemas import CommandExecution
from aris.core.contracts import DomainError
from aris.interfaces.members.workflows import workflow_read
from aris.interfaces.members.workspace import WORKSPACE_MEDIA_TYPE
from aris.plugins.builtins import built_in_manifests
from aris.plugins.host import ReadWorkflowHost
from aris.plugins.registry_models import ReadWorkflowHistoryRow, ReadWorkflowRow
from aris.plugins.registry_schemas import (
    ChangeReadWorkflowState,
    RestoreReadWorkflow,
    SaveReadWorkflow,
    WorkflowHistoryQuery,
)
from aris.plugins.registry_service import GLOBAL, ReadWorkflowRegistry
from tests.test_member_portal_api import (
    MEMBER_TOKEN,
    WORKSPACE_READ_PATH,
    issue,
    login,
    members,
    perform,
    portal,
    post,
    register,
)
from tests.test_read_task_plan import Output, runtime
from tests.test_read_workflow_plugins import definition

__all__ = ["members", "portal"]


def test_launcher_validation_lists_optional_workflow_commands_without_database(monkeypatch, capsys):
    from aris.apps.composition.reservation_booking import PortalBookingConfig
    from tests.test_member_booking import BOOKING

    config = member_ui.LocalMemberConfig(
        environment="test",
        database_url=SecretStr("sqlite+pysqlite:///unavailable-fixture.sqlite3"),
        read_token=SecretStr("fixture-read-key-12345678901234567890"),
        members=MemberRuntimeConfig(
            namespace={"provider": "slack", "namespace": "TDEMO"},
            node_ids=("node-a",),
            user_tokens=(
                {
                    "token": "fixture-member-key-1234567890123456789",
                    "subject": ExternalSubject(
                        provider="slack", namespace="TDEMO", external_id="UADMIN"
                    ),
                },
            ),
            confirmation_key=SecretStr("fixture-confirm-key-1234567890123456789"),
        ),
    )
    monkeypatch.setattr(member_ui, "read_private", lambda *_: config)
    monkeypatch.setattr(member_ui, "build_engine", lambda *_a, **_k: pytest.fail("DB accessed"))
    for enabled, booking, reminders in (
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (True, True, False),
        (False, False, True),
        (True, False, True),
    ):
        config = config.model_copy(
            update={
                "members": config.members.model_copy(
                    update={
                        "workspace_overview": enabled,
                        "reminder_user_ids": ("UADMIN",) if reminders else (),
                        "booking": PortalBookingConfig.model_validate(BOOKING["booking"])
                        if booking
                        else None,
                    }
                )
            }
        )
        assert member_ui.main(["--config", "unused-fixture.json", "--validate"]) == 0
        value = json.loads(capsys.readouterr().out)
        assert value["database_accessed"] is False
        assert value["commands"] == [
            *(
                [
                    "reminder.create_own",
                    "reminder.cancel_own",
                    "reminder.replace_own",
                    *(
                        [
                            "plugin.create_reminder",
                            "plugin.create_reminders",
                            "plugin.cancel_reminder",
                            "plugin.replace_reminder",
                            "plugin.create_read_subscription",
                            "plugin.stop_read_subscription",
                            "plugin.reschedule_read_subscription",
                        ]
                        if enabled
                        else []
                    ),
                ]
                if reminders
                else []
            ),
            "identity.manage_members",
            "identity.edit_own_profile",
            *(
                [
                    "plugin.save_read_workflow",
                    "plugin.change_read_workflow_state",
                    "plugin.restore_read_workflow",
                ]
                if enabled
                else []
            ),
            *(["reservation.create", "reservation.extend"] if booking else []),
            *(["plugin.create_reservation"] if enabled and booking else []),
        ]


def request(manifest=None, revision=0, enabled=True):
    manifest = manifest or definition()
    return SaveReadWorkflow(
        manifest_json=manifest.model_dump_json(),
        expected_revision=revision,
        approved_permissions=manifest.permissions,
        enabled=enabled,
    )


def context(admin, command_id=None):
    return CommandExecution(
        actor_id=admin,
        command_id=command_id or uuid4(),
        request_id="fixture-workflow-registry",
        scope=GLOBAL,
    )


def count(sessions, model):
    with sessions() as db:
        return db.scalar(select(func.count()).select_from(model))


@pytest.mark.parametrize("portal", [True], indirect=True)
def test_workflow_lifecycle_uses_original_confirmation_and_preserves_history_and_member_scope(
    portal,
):
    app, graph, manager, admin = portal
    service = ReadWorkflowRegistry(manager.sessions, manager.administration.namespace)
    manifest = built_in_manifests()[0].model_copy(
        update={
            "plugin_id": "plugin.fixture.status",
            "provided_tools": ("plugin.fixture.status.run",),
            "name": "Synthetic node status",
        }
    )
    saved = request(manifest)
    user = register(manager, admin)
    issue(manager, admin, user)
    with TestClient(app) as client:
        login(client)
        assert client.get("/internal/members/session").json()["workflow_management_available"]
        submitted = post(
            client,
            "/internal/commands",
            {"command": "plugin.save_read_workflow", "parameters": saved.model_dump(mode="json")},
            "registry-save",
        )
        assert (
            submitted.status_code == 202
            and submitted.json()["outcome"]["state"] == "awaiting_confirmation"
        )
        assert count(manager.sessions, ReadWorkflowRow) == 0
        result = perform(
            client,
            graph,
            "plugin.save_read_workflow",
            saved.model_dump(mode="json"),
            "registry-save",
        )
        assert result["outcome"]["result"]["revision"] == 1
        identifier = UUID(result["command_id"])
        with manager.sessions.begin() as db:
            assert service.change(db, context(admin, identifier), saved).revision == 1
        assert count(manager.sessions, ReadWorkflowHistoryRow) == 1
        payload = {
            "intent": "read_workflow",
            "request": {
                "plugin_id": manifest.plugin_id,
                "version": manifest.version,
                "fingerprint": manifest.fingerprint,
                "parameters": {"node_id": "node-a"},
            },
        }
        facts = post(client, WORKSPACE_READ_PATH, payload, accept=WORKSPACE_MEDIA_TYPE)
        assert facts.status_code == 200 and facts.json()["tasks"][0]["state"] == "available"
        updated = manifest.model_copy(
            update={"version": "1.1.0", "name": "Updated synthetic status"}
        )
        result = perform(
            client,
            graph,
            "plugin.save_read_workflow",
            request(updated, 1).model_dump(mode="json"),
            "registry-update",
        )
        assert result["outcome"]["result"]["revision"] == 2
        assert (
            post(client, WORKSPACE_READ_PATH, payload, accept=WORKSPACE_MEDIA_TYPE).status_code
            == 409
        )
        for revision, state in ((2, "disabled"), (3, "enabled"), (4, "removed")):
            change = ChangeReadWorkflowState(
                plugin_id=manifest.plugin_id, expected_revision=revision, state=state
            )
            result = perform(
                client,
                graph,
                "plugin.change_read_workflow_state",
                change.model_dump(mode="json"),
                "registry-" + state,
            )
            assert result["outcome"]["result"]["state"] == state
        catalog = post(
            client,
            WORKSPACE_READ_PATH,
            {"intent": "read_workflow_catalog"},
            accept=WORKSPACE_MEDIA_TYPE,
        ).json()
        assert all(
            item["manifest"]["plugin_id"] != manifest.plugin_id for item in catalog["workflows"]
        )
        result = perform(
            client,
            graph,
            "plugin.save_read_workflow",
            request(updated, 5).model_dump(mode="json"),
            "registry-reinstall",
        )
        assert result["outcome"]["result"]["revision"] == 6
        history = post(
            client,
            WORKSPACE_READ_PATH,
            {
                "intent": "read_workflow_history",
                "request": {"plugin_id": manifest.plugin_id, "limit": 2},
            },
            accept=WORKSPACE_MEDIA_TYPE,
        ).json()
        assert [item["workflow"]["revision"] for item in history["entries"]] == [6, 5] and history[
            "next_before_revision"
        ] == 5
        assert post(client, "/internal/members/logout", {}).status_code == 200
        login(client, MEMBER_TOKEN)
        assert not client.get("/internal/members/session").json()["workflow_management_available"]
        assert (
            post(
                client,
                WORKSPACE_READ_PATH,
                {"intent": "read_workflow_management"},
                accept=WORKSPACE_MEDIA_TYPE,
            ).status_code
            == 403
        )
        assert (
            post(
                client,
                WORKSPACE_READ_PATH,
                {"intent": "read_workflow_history", "request": {"plugin_id": manifest.plugin_id}},
                accept=WORKSPACE_MEDIA_TYPE,
            ).status_code
            == 403
        )
        for command, parameters in (
            ("plugin.save_read_workflow", request(updated, 6).model_dump(mode="json")),
            (
                "plugin.change_read_workflow_state",
                {"plugin_id": manifest.plugin_id, "expected_revision": 6, "state": "removed"},
            ),
        ):
            assert (
                post(
                    client,
                    "/internal/commands",
                    {"command": command, "parameters": parameters},
                    "member-" + command,
                ).status_code
                == 403
            )
        payload["request"].update(version=updated.version, fingerprint=updated.fingerprint)
        facts = post(client, WORKSPACE_READ_PATH, payload, accept=WORKSPACE_MEDIA_TYPE)
        assert facts.status_code == 200 and facts.json()["tasks"][0]["state"] == "available"
        assert count(manager.sessions, ReadWorkflowHistoryRow) == 6


def test_workflow_registration_rejects_authority_changes_and_discards_results_after_disable(
    members,
):
    manager, admin, subject, _ = members
    service = ReadWorkflowRegistry(manager.sessions, manager.administration.namespace)
    actor = ExternalCommandActor(subject=subject, request_id="fixture-registry-runtime")
    saved = request()
    with manager.sessions.begin() as db:
        first = service.change(db, context(admin), saved)
    for invalid in (
        request(built_in_manifests()[0]),
        request(
            definition(
                permissions=["identity.write"],
                steps=[{"id": "bad", "capability": "identity.write"}],
            )
        ),
        request(definition(version="1.0.0", name="same-version-new-content"), 1),
    ):
        with pytest.raises(DomainError):
            with manager.sessions.begin() as db:
                service.change(db, context(admin), invalid)
    with pytest.raises(DomainError) as namespace:
        service.management(
            actor.model_copy(
                update={"subject": subject.model_copy(update={"namespace": "different"})}
            )
        )
    assert namespace.value.code == "PERMISSION_DENIED"
    seen = []

    def read(current, query):
        seen.append(current.subject)
        with manager.sessions.begin() as db:
            service.change(
                db,
                context(admin),
                ChangeReadWorkflowState(
                    plugin_id=first.manifest.plugin_id, expected_revision=1, state="disabled"
                ),
            )
        return Output(value="captured own fact")

    host = ReadWorkflowHost(runtime(read), approved_capabilities=frozenset({"lyra.usage.mine"}))
    payload = {
        "intent": "read_workflow",
        "request": {
            "plugin_id": first.manifest.plugin_id,
            "version": first.manifest.version,
            "fingerprint": first.fingerprint,
        },
    }
    with pytest.raises(DomainError) as changed:
        workflow_read(host, actor, payload, registry=service)
    assert changed.value.code == "PLUGIN_CHANGED" and seen == [subject]
    assert service.active(actor) == ()
    history = service.history(actor, WorkflowHistoryQuery(plugin_id=first.manifest.plugin_id))
    assert [item.workflow.state for item in history.entries] == ["disabled", "enabled"]


def test_postgres_workflow_updates_serialize_and_failed_commands_leave_no_partial_registry(
    members, database_url
):
    if not database_url.startswith("postgresql"):
        pytest.skip("requires PostgreSQL registry arbitration")
    manager, admin, subject, _ = members
    service = ReadWorkflowRegistry(manager.sessions, manager.administration.namespace)
    with manager.sessions.begin() as db:
        service.change(db, context(admin), request())
    barrier = Barrier(2)

    def update(version):
        barrier.wait()
        try:
            with manager.sessions.begin() as db:
                value = service.change(db, context(admin), request(definition(version=version), 1))
            return value.revision
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(update, "1.1.0"), pool.submit(update, "1.2.0")
        assert {a.result(timeout=10), b.result(timeout=10)} == {2, "PLUGIN_CHANGED"}
    actor = ExternalCommandActor(subject=subject, request_id="fixture-registry-rollback")
    current = service.current(actor, "plugin.fixture.usage")
    with pytest.raises(RuntimeError, match="abort fixture"):
        with manager.sessions.begin() as db:
            service.change(
                db,
                context(admin),
                ChangeReadWorkflowState(
                    plugin_id=current.manifest.plugin_id, expected_revision=2, state="disabled"
                ),
            )
            raise RuntimeError("abort fixture")
    assert service.current(actor, current.manifest.plugin_id) == current
    assert count(manager.sessions, ReadWorkflowHistoryRow) == 2
    original = (
        service.history(actor, WorkflowHistoryQuery(plugin_id=current.manifest.plugin_id))
        .entries[-1]
        .workflow
    )
    restore = RestoreReadWorkflow(
        plugin_id=current.manifest.plugin_id,
        expected_revision=2,
        source_revision=1,
        source_fingerprint=original.fingerprint,
        version="2.0.0",
        approved_permissions=original.manifest.permissions,
        enabled=True,
    )
    barrier = Barrier(2)

    def restore_or_edit(restoring):
        barrier.wait()
        try:
            with manager.sessions.begin() as db:
                value = service.change(
                    db,
                    context(admin),
                    restore if restoring else request(definition(version="3.0.0"), 2),
                )
            return value.revision
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(restore_or_edit, True), pool.submit(restore_or_edit, False)
        assert {a.result(timeout=10), b.result(timeout=10)} == {3, "PLUGIN_CHANGED"}
    assert count(manager.sessions, ReadWorkflowHistoryRow) == 3


@pytest.mark.parametrize("portal", [True], indirect=True)
def test_historical_restore_is_confirmed_version_bound_exact_and_preserves_old_history(
    portal, monkeypatch
):
    from aris.core.audit import AuditEntry
    from aris.plugins.manifest import ReadWorkflowManifest
    from aris.plugins.registry_repo import ReadWorkflowRepository

    app, graph, manager, admin = portal
    service = ReadWorkflowRegistry(
        manager.sessions, manager.administration.namespace, clock=graph.worker.commands.clock
    )
    raw = built_in_manifests()[1].model_dump(mode="json")
    raw.update(
        plugin_id="plugin.fixture.restore",
        name="Historical resource overview",
        provided_tools=["plugin.fixture.restore.run"],
        max_calls=6,
        timeout_seconds=7,
    )
    raw["parameters"][0]["default"] = "node-a"
    raw["steps"][1]["depends_on"] = [raw["steps"][0]["id"]]
    original = ReadWorkflowManifest.model_validate(raw)
    updated = original.model_copy(
        update={"name": "Current resource overview", "version": "2.0.0", "timeout_seconds": 8}
    )
    with manager.sessions.begin() as db:
        first = service.change(db, context(admin), request(original))
        service.change(db, context(admin), request(updated, 1))
    restore = RestoreReadWorkflow(
        plugin_id=original.plugin_id,
        expected_revision=2,
        source_revision=1,
        source_fingerprint=first.fingerprint,
        version="2.0.1",
        approved_permissions=original.permissions,
        enabled=False,
    )
    before = {}
    with manager.sessions() as db:
        before = {
            v.command_id: v.canonical_result for v in db.scalars(select(ReadWorkflowHistoryRow))
        }
    for changes, code in (
        ({"source_fingerprint": "0" * 64}, "PLUGIN_CHANGED"),
        ({"expected_revision": 1}, "PLUGIN_CHANGED"),
        ({"version": "2.0.0"}, "PLUGIN_CHANGED"),
        ({"approved_permissions": original.permissions[:1]}, "VALIDATION_ERROR"),
    ):
        with pytest.raises(DomainError) as denied, manager.sessions.begin() as db:
            service.change(db, context(admin), restore.model_copy(update=changes))
        assert denied.value.code == code
    with monkeypatch.context() as patch:
        patch.setattr(ReadWorkflowRepository, "revision", lambda *args: None)
        with pytest.raises(DomainError) as missing, manager.sessions.begin() as db:
            service.change(db, context(admin), restore)
        assert missing.value.code == "PLUGIN_CHANGED"
    with pytest.raises(DomainError) as corrupt, manager.sessions.begin() as db:
        history_row = db.scalar(
            select(ReadWorkflowHistoryRow).where(ReadWorkflowHistoryRow.revision == 1)
        )
        history_row.result_fingerprint = "0" * 64
        service.change(db, context(admin), restore)
    assert corrupt.value.code == "PLUGIN_UNAVAILABLE"
    user = register(manager, admin)
    issue(manager, admin, user)
    with TestClient(app) as client:
        login(client)
        payload = {
            "command": "plugin.restore_read_workflow",
            "parameters": restore.model_dump(mode="json"),
        }
        submitted = post(client, "/internal/commands", payload, "historical-restore")
        assert (
            submitted.status_code == 202
            and submitted.json()["outcome"]["state"] == "awaiting_confirmation"
        )
        assert count(manager.sessions, ReadWorkflowHistoryRow) == 2
        result = perform(
            client, graph, payload["command"], payload["parameters"], "historical-restore"
        )
        value = result["outcome"]["result"]
        assert value["revision"] == 3 and value["state"] == "disabled"
        assert value["manifest"] == original.model_copy(update={"version": "2.0.1"}).model_dump(
            mode="json"
        )
        with manager.sessions() as db:
            for row in db.scalars(select(ReadWorkflowHistoryRow)):
                if row.command_id in before:
                    assert row.canonical_result == before[row.command_id]
            audits = list(
                db.scalars(select(AuditEntry).where(AuditEntry.target == original.plugin_id))
            )
            assert any(
                a.changes.get("restored_from_revision") == 1
                and a.changes.get("restored_from_fingerprint") == first.fingerprint
                for a in audits
            )
        perform(
            client,
            graph,
            "plugin.change_read_workflow_state",
            ChangeReadWorkflowState(
                plugin_id=original.plugin_id, expected_revision=3, state="removed"
            ).model_dump(mode="json"),
            "restore-remove",
        )
        replay = post(client, "/internal/commands", payload, "historical-restore")
        assert (
            replay.status_code == 200
            and replay.json()["outcome"]["command_id"] == result["command_id"]
            and replay.json()["outcome"]["result"]["revision"] == 3
        )
        reinstallation = restore.model_copy(update={"expected_revision": 4, "version": "2.0.2"})
        result = perform(
            client,
            graph,
            payload["command"],
            reinstallation.model_dump(mode="json"),
            "restore-removed",
        )
        assert (
            result["outcome"]["result"]["state"] == "disabled"
            and result["outcome"]["result"]["revision"] == 5
        )
        login(client, MEMBER_TOKEN)
        denied = post(client, "/internal/commands", payload, "member-history-restore")
        assert denied.status_code == 403
    assert count(manager.sessions, ReadWorkflowHistoryRow) == 5
