"""A reviewed booking form only prepares an original Nova preview."""

from aris.plugins.manifest import ReadWorkflowManifest


def booking_manifest() -> ReadWorkflowManifest:
    return ReadWorkflowManifest.model_validate(
        {
            "plugin_id": "plugin.aris.quick_booking",
            "name": "预约 GPU",
            "description": "选择设备、时段和用途，生成建议后核对确认；不自动创建预约。",
            "version": "1.0.0",
            "permissions": ["nova.reservations.choices", "nova.reservations.create_preview"],
            "provided_tools": ["plugin.aris.quick_booking.run"],
            "parameters": [
                {"name": "gpu_uuid", "title": "GPU", "input_type": "reservation-device"},
                {"name": "start", "title": "开始时间", "input_type": "datetime-local"},
                {"name": "end", "title": "结束时间", "input_type": "datetime-local"},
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
                {"name": "purpose", "title": "用途"},
            ],
            "steps": [
                {"id": "devices", "capability": "nova.reservations.choices"},
                {
                    "id": "booking",
                    "capability": "nova.reservations.create_preview",
                    "depends_on": ["devices"],
                    "arguments": {
                        "gpu_uuid": {"source": "parameter", "name": "gpu_uuid"},
                        "start_at": {
                            "source": "local_time",
                            "name": "start",
                            "timezone": "timezone",
                        },
                        "end_at": {"source": "local_time", "name": "end", "timezone": "timezone"},
                        "purpose": {"source": "parameter", "name": "purpose"},
                    },
                },
            ],
            "max_calls": 2,
        }
    )
