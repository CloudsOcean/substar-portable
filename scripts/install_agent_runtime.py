"""Build and install the pinned official DeepSeek Harness Windows runtime.

Run with the Python interpreter that will be copied into the portable package.
This uses upstream release builders; it never substitutes a registry package
for the pinned source or reports readiness from the Python SDK alone.
"""
from __future__ import annotations

import argparse
from email.parser import Parser
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]
PIN_PATH = ROOT / "substar_core" / "agent" / "upstream.json"


def output(command: list[str], cwd: Path) -> str:
    return subprocess.check_output(command, cwd=cwd, text=True, encoding="utf-8").strip()


def validate_checkout(source: Path, pin: dict) -> None:
    if output(["git", "rev-parse", "HEAD"], source) != pin["commit"]:
        raise ValueError("Harness checkout does not match the pinned commit")
    subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=source, check=True)
    package = json.loads((source / "package.json").read_text(encoding="utf-8"))
    if package.get("version") != pin["repository_version"]:
        raise ValueError("Harness repository version does not match the pin")
    if package.get("packageManager") != f"pnpm@{pin['pnpm_version']}":
        raise ValueError("Harness package manager does not match the pin")
    for relative in (
        "scripts/build-exe-for-python-sdk.ts", "scripts/build-python-release.py",
        "pnpm-lock.yaml", "LICENSE", "THIRD_PARTY_NOTICES.md",
    ):
        if not (source / relative).is_file():
            raise ValueError(f"Harness checkout is missing {relative}")


def validate_wheel(path: Path, distribution: str, version: str) -> str:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        metadata_files = [name for name in names if name.endswith(".dist-info/METADATA")]
        if len(metadata_files) != 1:
            raise ValueError(f"{path.name} must contain exactly one distribution metadata file")
        metadata = Parser().parsestr(archive.read(metadata_files[0]).decode("utf-8"))
        if metadata.get("Name") != distribution or metadata.get("Version") != version:
            raise ValueError(f"{path.name} has mismatched distribution metadata")
        if distribution == "deepseek-harness-sdk":
            dependencies = [value.replace(" ", "") for value in metadata.get_all("Requires-Dist", [])]
            if f"deepseek-harness-runtime-bin=={version}" not in dependencies:
                raise ValueError("SDK wheel does not pin the matching runtime wheel")
        if not any(name.endswith(".dist-info/licenses/LICENSE") for name in names):
            raise ValueError(f"{path.name} is missing its upstream license")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "build" / "agent-wheels")
    parser.add_argument("--skip-build", action="store_true", help="Reuse an explicitly prebuilt upstream executable")
    arguments = parser.parse_args()
    if sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"}:
        parser.error("The portable runtime builder currently supports Windows x64 only")
    pin = json.loads(PIN_PATH.read_text(encoding="utf-8"))
    source = arguments.source.resolve()
    destination = arguments.output_dir.resolve()
    validate_checkout(source, pin)
    pnpm = shutil.which("pnpm")
    if not pnpm:
        raise RuntimeError("The pinned pnpm executable is required")
    versions = {
        "node": output(["node", "--version"], source),
        "pnpm": output([pnpm, "--version"], source),
        "uv": " ".join(output(["uv", "--version"], source).split()[:2]),
    }
    expected = {"node": f"v{pin['node_version']}", "pnpm": pin["pnpm_version"], "uv": f"uv {pin['uv_version']}"}
    if versions != expected:
        raise RuntimeError(f"Build tool versions do not match the pin: expected {expected}, got {versions}")
    destination.mkdir(parents=True, exist_ok=True)
    if not arguments.skip_build:
        subprocess.run([pnpm, "install", "--frozen-lockfile"], cwd=source, check=True)
        subprocess.run([
            pnpm, "exec", "tsx", "scripts/build-exe-for-python-sdk.ts",
            "--targets=node24-win-x64", "--build-artifacts",
        ], cwd=source, check=True)
    builder = source / "scripts" / "build-python-release.py"
    subprocess.run([
        sys.executable, str(builder), "--package", "sdk", "--output-dir", str(destination),
    ], cwd=source, check=True)
    subprocess.run([
        sys.executable, str(builder), "--package", "runtime", "--platform", "win-x64",
        "--runtime-exe", str(source / "dist-exe" / "deepseek-harness-sdk-runtime-win-x64.exe"),
        "--output-dir", str(destination),
    ], cwd=source, check=True)
    version = pin["python_version"]
    wheels = [
        (destination / f"deepseek_harness_sdk-{version}-py3-none-any.whl", "deepseek-harness-sdk"),
        (destination / f"deepseek_harness_runtime_bin-{version}-py3-none-win_amd64.whl", "deepseek-harness-runtime-bin"),
    ]
    hashes = {path.name: validate_wheel(path, distribution, version) for path, distribution in wheels}
    subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", *[str(path) for path, _ in wheels]], check=True)
    subprocess.run([sys.executable, "-m", "pip", "check"], check=True)
    environment = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "DSH_RUNTIME_MODE"}}
    subprocess.run([sys.executable, str(ROOT / "scripts" / "verify_agent_runtime.py")], cwd=ROOT, env=environment, check=True)
    provenance = {
        "schema_version": "substar.agent-build.v1", "upstream": pin,
        "platform": "win-x64", "wheel_sha256": hashes,
        "keyless_smoke": "passed", "reused_executable": arguments.skip_build,
    }
    (destination / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(provenance, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
