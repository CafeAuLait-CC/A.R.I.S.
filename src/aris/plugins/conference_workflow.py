"""A user-entered conference deadline is a reminder template, not an official date feed."""

from aris.plugins.manifest import ReadWorkflowManifest


def conference_deadline_manifest() -> ReadWorkflowManifest:
    zones = {
        "Etc/GMT+12": "AoE · UTC−12",
        "UTC": "UTC",
        "America/Vancouver": "温哥华",
        "America/Los_Angeles": "美国太平洋时间",
        "America/New_York": "美国东部时间",
        "Europe/London": "伦敦",
        "Europe/Paris": "巴黎",
        "Asia/Shanghai": "北京",
        "Asia/Tokyo": "东京",
        "Asia/Singapore": "新加坡",
        "Australia/Sydney": "悉尼",
        "Pacific/Auckland": "奥克兰",
    }
    return ReadWorkflowManifest.model_validate(
        {
            "plugin_id": "plugin.aris.conference_deadline",
            "name": "会议截稿提醒",
            "description": (
                "按会议公布的截止时间和时区填写；核对后只提醒本人，不查询官网或调用模型。"
            ),
            "version": "1.0.0",
            "permissions": ["nova.reminders.create_preview"],
            "provided_tools": ["plugin.aris.conference_deadline.run"],
            "parameters": [
                {"name": "conference", "title": "会议名称", "max_length": 128},
                {
                    "name": "deadline",
                    "title": "当地截止时间",
                    "input_type": "datetime-local",
                    "max_length": 19,
                },
                {
                    "name": "deadline_timezone",
                    "title": "截止时区（按会议公布的信息选择）",
                    "choices": list(zones),
                    "choice_labels": zones,
                },
                {
                    "name": "days_before",
                    "title": "提前几天提醒",
                    "choices": ["0", "1", "3", "7"],
                    "default": "1",
                    "choice_labels": {"0": "截止时提醒", "1": "1 天", "3": "3 天", "7": "7 天"},
                },
            ],
            "steps": [
                {
                    "id": "deadline_reminder",
                    "capability": "nova.reminders.create_preview",
                    "arguments": {
                        "due_at": {
                            "source": "before_deadline",
                            "deadline": "deadline",
                            "timezone": "deadline_timezone",
                            "days_before": "days_before",
                        },
                        "text": {
                            "source": "text_template",
                            "template": (
                                "会议截稿：{conference}\n截止：{deadline}（{deadline_timezone}）"
                            ),
                        },
                    },
                }
            ],
            "max_calls": 1,
        }
    )


def conference_bundle_manifest() -> ReadWorkflowManifest:
    value = conference_deadline_manifest().model_dump(mode="json")
    value.update(
        plugin_id="plugin.aris.conference_bundle",
        name="会议截稿组合提醒",
        description="提前一次及截止时各提醒本人一次；须在所选提前时间之前设置，核对后一次保存。",
        provided_tools=["plugin.aris.conference_bundle.run"],
        max_calls=2,
    )
    lead = next(p for p in value["parameters"] if p["name"] == "days_before")
    lead["choices"] = ["1", "3", "7"]
    lead["choice_labels"] = {"1": "1 天", "3": "3 天", "7": "7 天"}
    early = value["steps"][0]
    early["id"] = "early_reminder"
    deadline = {
        **early,
        "id": "deadline_reminder",
        "arguments": {
            **early["arguments"],
            "due_at": {**early["arguments"]["due_at"], "days_before": 0},
        },
    }
    value["steps"] = [early, deadline]
    return ReadWorkflowManifest.model_validate(value)
