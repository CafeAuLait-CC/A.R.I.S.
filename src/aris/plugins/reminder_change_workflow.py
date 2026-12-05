"""Members select their own pending reminder; templates only prepare a reviewed change."""

from aris.plugins.manifest import ReadWorkflowManifest


def reminder_change_manifests() -> tuple[ReadWorkflowManifest, ...]:
    result = []
    for operation in ("cancel", "replace"):
        cancelling = operation == "cancel"
        id = "plugin.aris.cancel_reminder" if cancelling else "plugin.aris.delay_reminder"
        capability = (
            "nova.reminders.cancel_preview" if cancelling else "nova.reminders.replace_preview"
        )
        parameters = [
            {"name": "reminder_id", "title": "提醒", "input_type": "own-reminder", "max_length": 36}
        ]
        arguments = {"id": {"source": "parameter", "name": "reminder_id"}}
        if not cancelling:
            parameters.append(
                {
                    "name": "minutes",
                    "title": "从现在起延后多久",
                    "choices": ["5", "15", "30", "60"],
                    "default": "15",
                    "choice_labels": {
                        "5": "5 分钟",
                        "15": "15 分钟",
                        "30": "30 分钟",
                        "60": "1 小时",
                    },
                }
            )
            arguments["due_at"] = {"source": "after_minutes", "name": "minutes"}
        result.append(
            ReadWorkflowManifest.model_validate(
                {
                    "plugin_id": id,
                    "name": "取消本人提醒" if cancelling else "推迟本人提醒",
                    "description": "选择本人待办，准备取消或停止重复提醒；核对确认后保存。"
                    if cancelling
                    else "选择本人待办，保留内容和重复规则并推迟时间；确认后保存，旧记录保留。",
                    "version": "1.0.0",
                    "permissions": ["nova.reminders.mine", capability],
                    "provided_tools": [id + ".run"],
                    "parameters": parameters,
                    "steps": [
                        {
                            "id": "reminders",
                            "capability": "nova.reminders.mine",
                            "arguments": {
                                "state": {"source": "constant", "value": "upcoming"},
                                "limit": {"source": "constant", "value": 20},
                            },
                        },
                        {
                            "id": "change",
                            "capability": capability,
                            "arguments": arguments,
                            "depends_on": ["reminders"],
                        },
                    ],
                    "max_calls": 2,
                }
            )
        )
    return tuple(result)
