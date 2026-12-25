"""Member script dependencies bundled into the existing browser asset URL."""

from pathlib import Path

from aris.interfaces.policy import field_script
from aris.interfaces.workbench import script


def script_dependencies() -> str:
    activity = (Path(__file__).with_name("static") / "gpu-activity.js").read_text()
    policy = (Path(__file__).with_name("static") / "policy-workspace.js").read_text()
    own = (Path(__file__).with_name("static") / "own-quota.js").read_text()
    reports = (Path(__file__).with_name("static") / "report-corrections.js").read_text()
    nodes = (Path(__file__).with_name("static") / "node-access.js").read_text()
    maintenance = (Path(__file__).with_name("static") / "maintenance.js").read_text()
    reservation_week = (Path(__file__).with_name("static") / "reservation-week.js").read_text()
    reservation_admin = (Path(__file__).with_name("static") / "reservation-admin.js").read_text()
    chatgpt = (Path(__file__).with_name("static") / "chatgpt.js").read_text()
    usage = (Path(__file__).with_name("static") / "model-usage.js").read_text()
    daily_budget = (Path(__file__).with_name("static") / "daily-model-budget.js").read_text()
    conversation_usage = (Path(__file__).with_name("static") / "conversation-usage.js").read_text()
    catalog = (Path(__file__).with_name("static") / "model-catalog.js").read_text()
    models = (Path(__file__).with_name("static") / "models.js").read_text()
    reminders = (Path(__file__).with_name("static") / "reminders.js").read_text()
    gpu_watches = (Path(__file__).with_name("static") / "gpu-watches.js").read_text()
    subscriptions = (Path(__file__).with_name("static") / "read-subscriptions.js").read_text()
    extensions = (Path(__file__).with_name("static") / "workflow-registry.js").read_text()
    return (
        activity
        + "\n"
        + own
        + "\n"
        + script()
        + "\n"
        + field_script()
        + "\n"
        + policy
        + "\n"
        + reports
        + "\n"
        + nodes
        + "\n"
        + maintenance
        + "\n"
        + reservation_week
        + "\n"
        + reservation_admin
        + "\n"
        + chatgpt
        + "\n"
        + usage
        + "\n"
        + daily_budget
        + "\n"
        + conversation_usage
        + "\n"
        + catalog
        + "\n"
        + models
        + "\n"
        + reminders
        + "\n"
        + gpu_watches
        + "\n"
        + extensions
        + "\n"
        + subscriptions
    )
