from alembic import context

from aris.core import audit, events  # noqa: F401
from aris.core.access import models as access_models  # noqa: F401
from aris.core.access import password_models as access_password_models  # noqa: F401
from aris.core.access import session_models as access_session_models  # noqa: F401
from aris.core.commands import models as command_models  # noqa: F401
from aris.core.config import Settings
from aris.core.db import Base, build_engine
from aris.core.notifications import models as notification_models  # noqa: F401
from aris.core.relay import models as relay_models  # noqa: F401
from aris.core.scheduler import models as scheduler_models  # noqa: F401
from aris.intelligence import model_records  # noqa: F401
from aris.interfaces.slack import direct_models  # noqa: F401
from aris.interfaces.slack import models as slack_models  # noqa: F401
from aris.modules.gpu_watches import models as gpu_watch_models  # noqa: F401
from aris.modules.lyra import (
    acceptance_retirement_models,  # noqa: F401
    build_lifecycle_models,  # noqa: F401
    closed_ledger_models,  # noqa: F401
    coverage_day_retirement_models,  # noqa: F401
    coverage_fragment_models,  # noqa: F401
    coverage_stream_models,  # noqa: F401
    daily_aggregate_models,  # noqa: F401
    daily_rollup_models,  # noqa: F401
    day_detail_models,  # noqa: F401
    derivation_retirement_models,  # noqa: F401
    empty_position_models,  # noqa: F401
    entry_retirement_models,  # noqa: F401
    gpu_presence_models,  # noqa: F401
    method_closure_models,  # noqa: F401
    operation_retirement_models,  # noqa: F401
    pipeline_retirement_models,  # noqa: F401
    reporting_gap_history_models,  # noqa: F401
    sampling_history_models,  # noqa: F401
    segment_retirement_models,  # noqa: F401
    trace_capsule_models,  # noqa: F401
    trace_retirement_models,  # noqa: F401
    week_retention_work_models,  # noqa: F401
    weekly_report_models,  # noqa: F401
    window_retirement_models,  # noqa: F401
)
from aris.modules.lyra import models as lyra_models  # noqa: F401
from aris.modules.nova import (
    coverage_schedule_models,  # noqa: F401
    maintenance_models,  # noqa: F401
    policy_enforcement_models,  # noqa: F401
    quota_settings_models,  # noqa: F401
    report_correction_models,  # noqa: F401
    weekly_plan_models,  # noqa: F401
)
from aris.modules.nova import models as nova_models  # noqa: F401
from aris.modules.reminders import models as reminder_models  # noqa: F401
from aris.modules.vega import models  # noqa: F401
from aris.plugins import registry_models, subscription_models  # noqa: F401

target_metadata = Base.metadata

if context.is_offline_mode():
    context.configure(
        url=Settings().database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = build_engine(Settings().database_url)
    try:
        with engine.connect() as connection:
            sqlite = connection.dialect.name == "sqlite"
            if sqlite:
                # pysqlite's legacy mode does not BEGIN for DDL. Make a failed
                # multi-revision downgrade roll back added/dropped columns too.
                connection.exec_driver_sql("BEGIN")
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_type=True,
                transactional_ddl=True,
                include_object=lambda obj, name, kind, reflected, compare_to: (
                    not (
                        sqlite
                        and kind == "index"
                        and name
                        in {
                            "ix_agent_receipt_block_message_ids",
                            "ix_completed_build_seal_manifests",
                        }
                    )
                ),
            )
            with context.begin_transaction():
                context.run_migrations()
            if sqlite:
                connection.commit()
    finally:
        engine.dispose()
