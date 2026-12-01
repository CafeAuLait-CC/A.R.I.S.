"""Check a data-only workflow, print its schema or inspect a built-in example, offline.

Run: ./scripts/uv run python -m aris.apps.ops.workflow validate manifest.json
Use '-' to read at most 16 KiB from standard input. No database or settings are loaded.
"""

import argparse
import json
import sys
from pathlib import Path

from aris.plugins.builtins import built_in_manifests
from aris.plugins.validation import MAX_MANIFEST_BYTES, check_workflow, workflow_schema


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser(
        "validate", help="Check structure and supported capabilities only"
    )
    validate.add_argument(
        "file", nargs="?", default="-", help="A JSON file, or '-' for standard input"
    )
    commands.add_parser("schema", help="Print the public manifest JSON Schema")
    example = commands.add_parser("example", help="Print one built-in data declaration")
    example.add_argument("plugin_id", choices=[m.plugin_id for m in built_in_manifests()])
    args = parser.parse_args(argv)
    if args.command == "schema":
        print(json.dumps(workflow_schema(), ensure_ascii=False))
        return 0
    if args.command == "example":
        manifest = next(m for m in built_in_manifests() if m.plugin_id == args.plugin_id)
        print(manifest.model_dump_json(indent=2))
        return 0
    try:
        if args.file == "-":
            body = sys.stdin.buffer.read(MAX_MANIFEST_BYTES + 1)
        else:
            with Path(args.file).open("rb") as stream:
                body = stream.read(MAX_MANIFEST_BYTES + 1)
    except OSError:
        print(
            json.dumps(
                {
                    "error": {
                        "code": "INPUT_UNAVAILABLE",
                        "message": "Could not read the declaration.",
                    }
                }
            ),
            file=sys.stderr,
        )
        return 3
    result = check_workflow(body)
    print(result.model_dump_json())
    return 0 if result.valid else 2


if __name__ == "__main__":
    raise SystemExit(main())
