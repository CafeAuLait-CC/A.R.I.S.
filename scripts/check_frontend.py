"""Parse shipped browser scripts in both URL layouts without executing them."""

import json
import shutil
import subprocess
from pathlib import Path

from aris.interfaces.members.assets import script_dependencies
from aris.interfaces.usage.assets import ASSETS as USAGE_ASSETS
from aris.interfaces.usage.assets import usage_dependencies
from aris.interfaces.web_paths import INTERNAL_PATHS, PUBLIC_PATHS
from aris.interfaces.workbench import page_shell
from aris.plugins.builtins import built_in_manifests

ROOT = Path(__file__).resolve().parents[1]
local_node = ROOT / ".local/bin/node"
node = str(local_node) if local_node.is_file() else shutil.which("node")
if node is None:
    raise SystemExit("JavaScript checks require Node.js; keep any new install in .local/bin.")

scripts = []
for path in sorted((ROOT / "src/aris").rglob("static/*.js")):
    source = path.read_text()
    for name, layout in (("internal", INTERNAL_PATHS), ("public", PUBLIC_PATHS)):
        scripts.append(
            {"name": f"{path.relative_to(ROOT)} ({name})", "source": layout.render(source)}
        )
if not scripts:
    raise SystemExit("No browser scripts found")

parser = """
const fs = require('node:fs'), vm = require('node:vm');
const scripts = JSON.parse(fs.readFileSync(0, 'utf8'));
for (const script of scripts) new vm.Script(script.source, {filename: script.name});
console.log(`JavaScript syntax: ${scripts.length} rendered scripts passed`);
"""
subprocess.run([node, "-e", parser], input=json.dumps(scripts), text=True, check=True)

assets = ROOT / "src/aris/interfaces/members/static"
layouts = [
    {
        "html": layout.render(page_shell((assets / "index.html").read_text())),
        "workbench": layout.render(script_dependencies()),
        "source": layout.render((assets / "members.js").read_text()),
        "usage_html": layout.render((USAGE_ASSETS / "index.html").read_text()),
        "usage_source": layout.render(usage_dependencies()),
        "usage_controller": layout.render((USAGE_ASSETS / "usage.js").read_text()),
        "workflow_manifests": [value.model_dump(mode="json") for value in built_in_manifests()],
        "account": layout.account,
        "commands": layout.commands,
        "cancel": layout.cancel,
    }
    for layout in (INTERNAL_PATHS, PUBLIC_PATHS)
]
for check in sorted((ROOT / "tests/frontend").glob("*.mjs")):
    subprocess.run([node, str(check)], input=json.dumps(layouts), text=True, check=True)
