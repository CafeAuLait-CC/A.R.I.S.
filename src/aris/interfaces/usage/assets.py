"""Usage markup shared between the standalone reader and the member workbench."""

from pathlib import Path

ASSETS = Path(__file__).with_name("static")
USAGE_DEPENDENCIES = (
    "usage-saved.js",
    "usage-weekly.js",
    "usage-monthly.js",
    "usage-group.js",
    "usage-hardware-chart.js",
    "usage-hardware.js",
    "usage-activity.js",
)


def usage_module() -> str:
    html = (ASSETS / "index.html").read_text()
    content = html.split("<!-- usage-content -->", 1)[1].split("<!-- usage-content-end -->", 1)[0]
    before, standalone = content.split("<!-- standalone-connect -->", 1)
    _, after = standalone.split("<!-- standalone-connect-end -->", 1)
    return before + after


def usage_dependencies() -> str:
    return "\n".join((ASSETS / name).read_text() for name in USAGE_DEPENDENCIES)
