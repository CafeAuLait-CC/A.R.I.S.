"""Provider directory reads never infer, save configuration or outlive administrator access."""

import asyncio

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, update

from aris.core.access.models import User
from aris.core.contracts import DomainError
from aris.intelligence.model_catalog import (
    MAX_CATALOG_BYTES,
    ModelCatalogService,
    ModelCatalogTransport,
)
from aris.intelligence.model_catalog_schemas import ReadModelCatalog
from aris.intelligence.model_records import ModelConnectionRow, ModelInvocationRow, ModelRunRow
from aris.intelligence.model_schemas import ModelConnection
from tests.test_member_portal_core import members as members
from tests.test_model_workspace import models as models

KEY = "private-catalogue-provider-credential"


@pytest.mark.parametrize(
    "protocol,version",
    [
        ("chat_completions", "2026-10-21"),
        ("openai_responses", "2026-10-21"),
        ("anthropic_messages", "2026-10-21"),
        ("anthropic_messages", "2023-06-01"),
    ],
)
def test_provider_catalogue_only_reads_models_with_protocol_auth_and_projects_safe_fields(
    protocol, version
):
    calls = []

    def respond(request):
        calls.append(request)
        assert request.method == "GET" and request.url.path == "/v1/models"
        assert not request.content and "cookie" not in request.headers
        if protocol == "anthropic_messages":
            assert request.url.params["limit"] == "128"
            assert request.headers["anthropic-version"] == version
        else:
            assert not request.url.params
        if protocol == "anthropic_messages" and version == "2023-06-01":
            assert request.headers["x-api-key"] == KEY and "authorization" not in request.headers
        else:
            assert request.headers["authorization"] == "Bearer " + KEY
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "fixture-alpha", "display_name": "Alpha", "private_metadata": KEY},
                    {"id": "fixture-alpha", "display_name": "Duplicate"},
                    {"id": "fixture-retired", "lifecycle": "retired"},
                ],
                "has_more": True,
                "private_metadata": KEY,
            },
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await ModelCatalogTransport(client).read(
                ModelConnection(
                    protocol=protocol,
                    base_url="https://provider.invalid/v1/",
                    model="current",
                    anthropic_version=version,
                ),
                SecretStr(KEY),
            )

    result = asyncio.run(run())
    assert [(item.id, item.label) for item in result.models] == [("fixture-alpha", "Alpha")]
    assert result.truncated and KEY not in result.model_dump_json() and len(calls) == 1


def test_catalogue_errors_redirects_byte_limits_and_secret_echoes_never_leak_or_retry():
    responses = [
        httpx.Response(status, text=KEY, headers={"Location": "https://other.invalid/models"})
        for status in (302, 401, 403, 404, 429, 500)
    ]
    responses.extend(
        [
            httpx.Response(200, content=b"x" * (MAX_CATALOG_BYTES + 1)),
            httpx.Response(200, json={"data": [{"id": KEY}]}),
            httpx.Response(200, json={"data": [{"id": "valid", "display_name": KEY}]}),
            httpx.Response(200, json={"data": "invalid"}),
        ]
    )

    async def run():
        calls = []
        for response in responses:
            before = len(calls)

            def respond(request, response=response):
                calls.append(request)
                return response

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(respond), follow_redirects=True
            ) as client:
                with pytest.raises(DomainError) as error:
                    await ModelCatalogTransport(client).read(
                        ModelConnection(
                            protocol="chat_completions",
                            base_url="https://provider.invalid/v1",
                            model="current",
                        ),
                        SecretStr(KEY),
                    )
                assert KEY not in str(error.value) and error.value.code.startswith("MODEL_CATALOG_")
                assert len(calls) == before + 1 and calls[-1].url.host == "provider.invalid"
        return calls

    assert len(asyncio.run(run())) == len(responses)


def test_catalogue_authorization_versions_and_disabled_source_leave_usage_unchanged(models):
    m = models
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"data": [{"id": "fixture-beta"}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            service = ModelCatalogService(m.service, ModelCatalogTransport(client))
            query = ReadModelCatalog(connection_id=m.connection.id, expected_version=1)
            for actor, request in (
                (m.member_actor, query),
                (m.actor, query.model_copy(update={"expected_version": 2})),
            ):
                with pytest.raises(DomainError):
                    await service.read(actor, request)
            assert not calls
            result = await service.read(m.actor, query)
            assert result.connection_version == 1 and result.models[0].id == "fixture-beta"
            assert "private-provider-credential" not in result.model_dump_json()
            with m.manager.sessions() as db:
                assert db.scalar(select(func.count()).select_from(ModelRunRow)) == 0
                assert db.scalar(select(func.count()).select_from(ModelInvocationRow)) == 0
                row = db.get(ModelConnectionRow, str(m.connection.id))
                assert row.version == 1 and row.enabled
            with m.manager.sessions.begin() as db:
                db.execute(update(ModelConnectionRow).values(enabled=False))
            with pytest.raises(DomainError) as disabled:
                await service.read(m.actor, query)
            assert disabled.value.code == "MODEL_CONNECTION_DISABLED" and len(calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("change", ["connection", "administrator"])
def test_catalogue_discards_results_after_connection_change_or_revocation(models, change):
    m = models
    calls = []

    def respond(request):
        calls.append(request)
        with m.manager.sessions.begin() as db:
            if change == "connection":
                db.execute(update(ModelConnectionRow).values(version=2))
            else:
                db.execute(update(User).where(User.id == str(m.admin)).values(status="suspended"))
        return httpx.Response(200, json={"data": [{"id": "do-not-return-after-change"}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            service = ModelCatalogService(m.service, ModelCatalogTransport(client))
            with pytest.raises(DomainError) as error:
                await service.read(
                    m.actor, ReadModelCatalog(connection_id=m.connection.id, expected_version=1)
                )
            assert error.value.code == (
                "MODEL_CONNECTION_CHANGED" if change == "connection" else "PERMISSION_DENIED"
            )

    asyncio.run(run())
    assert len(calls) == 1
