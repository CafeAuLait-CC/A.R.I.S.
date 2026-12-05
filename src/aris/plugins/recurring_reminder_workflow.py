"""One reviewed recurring reminder reuses the original wall-clock scheduling domain."""

from aris.plugins.manifest import ReadWorkflowManifest


def recurring_reminder_manifest() -> ReadWorkflowManifest:
    return ReadWorkflowManifest.model_validate(
        {
            "plugin_id": "plugin.aris.recurring_reminder",
            "name": "周期提醒",
            "description": "明确首次时间、时区和重复频率，核对确认后保存；重复直到本人停止。",
            "version": "1.0.0",
            "compatible_sdk": 2,
            "entry": "declarative_read_v2",
            "permissions": ["nova.reminders.create_preview"],
            "provided_tools": ["plugin.aris.recurring_reminder.run"],
            "parameters": [
                {"name": "text", "title": "提醒内容"},
                {"name": "first", "title": "首次提醒时间", "input_type": "datetime-local"},
                {
                    "name": "frequency",
                    "title": "重复频率",
                    "choices": ["daily", "weekdays", "weekly"],
                    "default": "daily",
                    "choice_labels": {"daily": "每天", "weekdays": "工作日", "weekly": "每周"},
                },
                {
                    "name": "timezone",
                    "title": "时区",
                    "choices": [
                        "America/Vancouver",
                        "UTC",
                        "America/Phoenix",
                        "America/New_York",
                        "Asia/Shanghai",
                        "Asia/Tokyo",
                        "Europe/London",
                    ],
                    "default": "America/Vancouver",
                },
            ],
            "steps": [
                {
                    "id": "reminder",
                    "capability": "nova.reminders.create_preview",
                    "arguments": {
                        "text": {"source": "parameter", "name": "text"},
                        "due_at": {"source": "local_time", "name": "first", "timezone": "timezone"},
                        "repeat": {
                            "source": "repeat_rule",
                            "frequency": "frequency",
                            "timezone": "timezone",
                        },
                    },
                }
            ],
            "max_calls": 1,
        }
    )
