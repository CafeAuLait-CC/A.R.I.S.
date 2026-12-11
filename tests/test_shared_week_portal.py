from fastapi.testclient import TestClient

from aris.apps.api.main import create_app
from aris.apps.composition.members import MemberRuntimeConfig, build_member_components
from aris.interfaces.members.report_corrections import CORRECTION_MEDIA_TYPE
from aris.interfaces.slack.config import SlackSettings
from aris.interfaces.web_paths import PUBLIC_PATHS
from aris.modules.lyra.shared_day_seal_repo import SharedDaySealRepository
from aris.modules.nova.report_correction_schemas import ReportCorrectionChoice
from aris.modules.nova.shared_week_candidates import SharedWeekCandidateService
from tests.test_member_portal_core import ADMIN_TOKEN, MEMBER_TOKEN
from tests.test_sealed_week_reader import closed_shared_week as closed_shared_week
from tests.test_sealed_week_reader import members as members


def test_portal_reviews_shared_week_before_publication(closed_shared_week, settings):
    s = closed_shared_week
    config = MemberRuntimeConfig(
        namespace=s.sources.namespace,
        node_ids=("node-a",),
        origin="http://testserver",
        user_tokens=tuple(
            {
                "subject": {**s.sources.namespace.model_dump(), "external_id": identity},
                "token": credential,
            }
            for identity, credential in (("UADMIN", ADMIN_TOKEN), ("UMEMBER", MEMBER_TOKEN))
        ),
        confirmation_key="fixture-shared-publication-confirmation-key-12345678",
        coverage_plan_ids=(s.plan.id,),
        report_correction_plans=(s.plan,),
        personal_node_snapshots=True,
        worker_limits={
            "lock_timeout_ms": 500,
            "statement_timeout_ms": 3000,
            "transaction_timeout_ms": 12000,
            "lease_seconds": 30,
            "max_attempts": 3,
            "retry_base_seconds": 1,
        },
    )
    slack = SlackSettings(_env_file=None, signing_secret="", bot_token="", team_id="")
    components = build_member_components(
        s.manager.sessions, settings, slack, config, clock=s.sources.clock
    )
    app = create_app(
        settings,
        slack,
        member_portal=components.portal,
        member_paths=PUBLIC_PATHS,
        usage_history=components.portal.usage,
        user_commands=components.portal.commands,
    )
    scope = {"plan_id": str(s.plan.id), "original": s.reference.model_dump(mode="json")}
    with TestClient(app) as client:

        def sign_in(credential):
            client.cookies.clear()
            response = client.post(
                "/account/login",
                json={"credential": credential, "remember": False},
                headers={"Origin": config.origin},
            )
            assert response.is_success, response.text
            return {
                "Origin": config.origin,
                "Accept": CORRECTION_MEDIA_TYPE,
                "X-CSRF-Token": client.get("/account/session").json()["csrf_token"],
            }

        def read(action, query):
            return client.post(
                "/account/general", json={"action": action, "query": query}, headers=headers
            )

        headers = sign_in(ADMIN_TOKEN)
        assert read("status", scope).json()["shared_candidate_fingerprint"] is None
        with s.manager.sessions.begin() as db:
            SharedDaySealRepository(db).add(s.proof, s.actor, s.now)
        projection = s.reader.read(s.actor, s.plan.id, s.reference, s.reference)
        SharedWeekCandidateService(s.sources).review(
            s.actor, s.plan.id, s.reference, s.reference, projection.fingerprint
        )
        assert (
            read("status", scope).json()["shared_candidate_fingerprint"] == projection.fingerprint
        )
        selection = {
            **scope,
            "action": "use_shared_candidate",
            "expected_current": None,
            "candidate_fingerprint": projection.fingerprint,
        }
        preview = read("prepare_publication", selection)
        assert preview.is_success, preview.text
        assert preview.json()["parameters"] == ReportCorrectionChoice.model_validate(
            selection
        ).model_dump(mode="json")
        assert preview.json()["title"] == "确认共享 GPU 用量"
        explanation = " ".join(preview.json()["lines"])
        assert str(s.period.report.days[2].day) in explanation and "+12.000 GPU 秒" in explanation
        assert "恢复" not in explanation
        assert read("status", scope).json()["current"] is None

        headers = sign_in(MEMBER_TOKEN)
        assert read("status", scope).status_code == 403
        assert read("prepare_publication", selection).status_code == 403
