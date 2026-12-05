"""Build a private, eager/offline Vega executable; never publish or deploy it."""

import argparse
import ast
import hashlib
import json
import os
import platform
import runpy
import shutil
import subprocess
from pathlib import Path

import certifi

ROOT = Path(__file__).resolve().parents[1]
PEX_VERSION = "2.107.3"
PYTHON_VERSION = "3.12.16"
PBS_RELEASE = "20261201"


def module_sources() -> dict[str, Path]:
    """Follow the actual collector imports, excluding all server modules/assets."""
    pending = ["aris.apps.agent.standalone", "aris.apps.agent.disk_probe"]
    found: dict[str, Path] = {}
    while pending:
        name = pending.pop()
        if name in found or not name.startswith("aris"):
            continue
        path = ROOT / "src" / Path(*name.split("."))
        path = path / "__init__.py" if path.is_dir() else path.with_suffix(".py")
        if not path.is_file():
            continue
        found[name] = path
        parts = name.split(".")
        pending.extend(".".join(parts[:n]) for n in range(1, len(parts)))
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                pending.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.level:
                    raise ValueError("collector packaging requires explicit absolute imports")
                pending.append(node.module)
                pending.extend(node.module + "." + alias.name for alias in node.names)
    allowed = {
        "aris",
        "aris.apps",
        "aris.modules",
        "aris.modules.vega",
        "aris.core",
        "aris.core.contracts",
    }
    schema_modules = {
        "schemas",
        "resource_schemas",
        "live_schemas",
        "disk_schemas",
        "gpu_activity",
        "reports",
    }
    for name in found:
        if name in allowed or name.startswith("aris.apps.agent"):
            continue
        if name.startswith("aris.modules.vega.") and name.split(".")[-1] in schema_modules:
            continue
        raise ValueError(f"unexpected dependency outside Collector: {name}")
    return found


def run(command: list[str], env: dict[str, str]) -> None:
    subprocess.run(command, cwd=ROOT, env=env, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--platform", choices=("linux-x86_64", "macos-aarch64"), default="linux-x86_64"
    )
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    version = runpy.run_path(str(ROOT / "src/aris/apps/agent/version.py"))["COLLECTOR_VERSION"]
    work = ROOT / ".local/build/vega" / args.platform
    source = work / "sources"
    output = (args.output_dir or ROOT / f".local/dist/vega-{version}").absolute()
    output.mkdir(parents=True, exist_ok=True)
    source.mkdir(parents=True, exist_ok=True)
    tool = ROOT / ".local/venvs/vega-build/bin/python"
    if not tool.is_file():
        parser.error(f"install pex=={PEX_VERSION} in .local/venvs/vega-build using scripts/uv")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ARIS_AGENT_", "PEX_"))}
    cache = ROOT / ".local/cache/vega-build"
    env.update(
        PEX_ROOT=str(cache / "pex"),
        SCIE_BASE=str(cache / "scie"),
        XDG_CACHE_HOME=str(cache),
        PIP_CACHE_DIR=str(cache / "pip"),
        PIP_CONFIG_FILE=os.devnull,
        PYTHONNOUSERSITE="1",
        SSL_CERT_FILE=certifi.where(),
        PIP_CERT=certifi.where(),
    )
    actual = subprocess.check_output(
        [str(tool), "-c", "from importlib.metadata import version;print(version('pex'))"],
        env=env,
        text=True,
    ).strip()
    if actual != PEX_VERSION:
        parser.error(f"build requires pex=={PEX_VERSION}")
    # Recreate only this small, known generated source staging directory.
    shutil.rmtree(source)
    source.mkdir()
    files = {}
    for path in module_sources().values():
        rel = path.relative_to(ROOT / "src")
        destination = source / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
        files[str(rel)] = hashlib.sha256(path.read_bytes()).hexdigest()
    info = {
        "collector_version": version,
        "packaged": True,
        "target": args.platform,
        "python": PYTHON_VERSION,
        "python_standalone_release": PBS_RELEASE,
        "packager": f"pex {PEX_VERSION}",
        "offline_runtime": True,
        "git_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "source_modified": bool(
            subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip()
        ),
        "source_files": files,
        "uv_lock_sha256": hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
    }
    (source / "aris/apps/agent/build_info.json").write_text(json.dumps(info, indent=2) + "\n")
    requirements = work / "requirements.txt"
    run(
        [
            str(ROOT / "scripts/uv"),
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--format",
            "requirements-txt",
            "--output-file",
            str(requirements),
        ],
        env,
    )
    linux = args.platform == "linux-x86_64"
    platforms = (
        [
            "manylinux_2_17_x86_64",
            "manylinux2014_x86_64",
            "manylinux_2_12_x86_64",
            "manylinux2010_x86_64",
            "manylinux_2_5_x86_64",
            "manylinux1_x86_64",
            "linux_x86_64",
        ]
        if linux
        else ["macosx_11_0_arm64", "macosx_11_0_universal2"]
    )
    tag_script = (
        "import json;from pex.third_party.packaging.tags import cpython_tags,compatible_tags;"
        f"p={platforms!r};print(json.dumps(list(dict.fromkeys(str(x) for x in "
        "list(cpython_tags((3,12),abis=['cp312'],platforms=p))+list(compatible_tags((3,12),interpreter='cp312',platforms=p))))))"
    )
    tags = json.loads(subprocess.check_output([str(tool), "-c", tag_script], env=env, text=True))
    markers = {
        "implementation_name": "cpython",
        "implementation_version": PYTHON_VERSION,
        "os_name": "posix",
        "platform_machine": "x86_64" if linux else "arm64",
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_system": "Linux" if linux else "Darwin",
        "platform_version": "",
        "python_full_version": PYTHON_VERSION,
        "python_version": "3.12",
        "sys_platform": "linux" if linux else "darwin",
    }
    complete = work / "platform.json"
    complete.write_text(
        json.dumps({"marker_environment": markers, "compatible_tags": tags}, indent=2)
    )
    binary = output / f"vega-collector-{version}-{args.platform}"
    if binary.exists():
        parser.error("output executable already exists; choose a new output directory")
    bundled_pex = work / "bundle.pex"
    run(
        [
            str(tool),
            "-m",
            "pex",
            "--pex-root",
            str(cache / "pex"),
            "--complete-platform",
            str(complete),
            "--no-build",
            "-r",
            str(requirements),
            "-D",
            str(source),
            "-m",
            "aris.apps.agent.standalone",
            "--interpreter-constraint",
            "CPython==3.12.*",
            "--venv",
            "--venv-site-packages-copies",
            "-o",
            str(bundled_pex),
        ],
        env,
    )
    # An explicit lift keeps both runtime caches together. Unlike Pex's configure
    # binding, this command honors the chosen cache before its first Python boot.
    runtime_cache = "{scie.env.ARIS_VEGA_CACHE_DIR={scie.user.cache_dir=~/.cache}/aris-vega}"
    manifest = work / "lift.toml"
    manifest.write_text(
        f"[lift]\nname = {json.dumps(binary.name)}\n"
        f"base = {json.dumps(runtime_cache + '/scie')}\nload_dotenv = false\n"
        '[lift.scie_jump]\nversion = "1.13.0"\n'
        '[[lift.interpreters]]\nid = "python"\nprovider = "PythonBuildStandalone"\n'
        f'version = "{PYTHON_VERSION}"\nrelease = "{PBS_RELEASE}"\n'
        'flavor = "install_only_stripped"\nlazy = false\n'
        '[[lift.files]]\nname = "bundle.pex"\ntype = "blob"\n'
        '[[lift.commands]]\nexe = "#{python:python}"\nargs = ["-I", "{bundle.pex}"]\n'
        '[lift.commands.env]\nremove_re = ["PEX_.*", "PYTHON.*"]\n'
        'remove_exact = ["VIRTUAL_ENV"]\n[lift.commands.env.replace]\n'
        f"PEX_ROOT = {json.dumps(runtime_cache + '/pex')}\n"
        'PEX_IGNORE_RCFILES = "1"\n'
    )
    science = subprocess.check_output(
        [str(tool), "-c", "from pex.scie.science import ensure_science;print(ensure_science())"],
        env=env,
        text=True,
    ).strip()
    scie_output = work / "native"
    scie_output.mkdir(exist_ok=True)
    run(
        [
            science,
            "lift",
            "--platform",
            args.platform,
            "--file",
            f"bundle.pex={bundled_pex}",
            "build",
            "--dest-dir",
            str(scie_output),
            "--no-use-platform-suffix",
            str(manifest),
        ],
        env,
    )
    staged_binary = scie_output / binary.name
    if not staged_binary.is_file():
        parser.error("packager did not create the expected executable")
    with staged_binary.open("rb") as stream:
        magic = stream.read(4)
    if magic not in {b"\x7fELF", b"\xcf\xfa\xed\xfe"}:
        parser.error("packager output is not a native executable")
    local_platform = {
        ("Darwin", "arm64"): "macos-aarch64",
        ("Linux", "x86_64"): "linux-x86_64",
    }.get((platform.system(), platform.machine()))
    if args.platform == local_platform:
        smoke_env = {
            "PATH": "/no-external-python",
            "ARIS_VEGA_CACHE_DIR": str(work / "smoke-runtime"),
        }
        result = subprocess.check_output(
            [str(staged_binary), "--version"], env=smoke_env, text=True, timeout=60
        )
        if result.strip() != f"Vega Collector {version}":
            parser.error("native executable version check failed")
    os.link(staged_binary, binary)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    binary.with_name(binary.name + ".sha256").write_text(f"{digest}  {binary.name}\n")
    binary.with_name(binary.name + ".json").write_text(
        json.dumps({**info, "binary_sha256": digest, "bytes": binary.stat().st_size}, indent=2)
        + "\n"
    )
    print(
        json.dumps(
            {
                "artifact": str(binary),
                "version": version,
                "bytes": binary.stat().st_size,
                "sha256": digest,
            }
        )
    )


if __name__ == "__main__":
    main()
