from __future__ import annotations

import json
from pathlib import Path
import subprocess
import zipfile

import pytest

from scripts.install_agent_runtime import PIN_PATH, ROOT, validate_checkout, validate_wheel


def test_checkout_requires_exact_clean_upstream(tmp_path):
    source = tmp_path / "upstream"
    source.mkdir()
    pin = json.loads(PIN_PATH.read_text(encoding="utf-8"))
    (source / "package.json").write_text(json.dumps({
        "version": pin["repository_version"], "packageManager": f"pnpm@{pin['pnpm_version']}",
    }), encoding="utf-8")
    for relative in ("scripts/build-exe-for-python-sdk.ts", "scripts/build-python-release.py", "pnpm-lock.yaml", "LICENSE", "THIRD_PARTY_NOTICES.md"):
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=source, check=True)
    subprocess.run(["git", "add", "."], cwd=source, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture"], cwd=source, check=True)
    pin["commit"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    validate_checkout(source, pin)
    with pytest.raises(ValueError, match="pinned commit"):
        validate_checkout(source, {**pin, "commit": "0" * 40})
    (source / "pnpm-lock.yaml").write_text("changed\n", encoding="utf-8")
    with pytest.raises(subprocess.CalledProcessError):
        validate_checkout(source, pin)


def test_wheels_require_matching_version_runtime_pin_and_license(tmp_path):
    wheel = tmp_path / "sdk.whl"
    version = json.loads(PIN_PATH.read_text(encoding="utf-8"))["python_version"]

    def write(*, metadata_version=version, runtime_version=version, license_file=True):
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("deepseek_harness_sdk.dist-info/METADATA", (
                "Metadata-Version: 2.4\nName: deepseek-harness-sdk\n"
                f"Version: {metadata_version}\nRequires-Dist: deepseek-harness-runtime-bin=={runtime_version}\n"
            ))
            if license_file:
                archive.writestr("deepseek_harness_sdk.dist-info/licenses/LICENSE", "MIT fixture\n")

    write()
    assert len(validate_wheel(wheel, "deepseek-harness-sdk", version)) == 64
    write(metadata_version="0.0.0.dev0")
    with pytest.raises(ValueError, match="metadata"):
        validate_wheel(wheel, "deepseek-harness-sdk", version)
    write(runtime_version="0.0.0.dev0")
    with pytest.raises(ValueError, match="matching runtime"):
        validate_wheel(wheel, "deepseek-harness-sdk", version)
    write(license_file=False)
    with pytest.raises(ValueError, match="license"):
        validate_wheel(wheel, "deepseek-harness-sdk", version)


def test_windows_pipeline_installs_and_checks_runtime_before_archiving():
    workflows = list((ROOT / ".github" / "workflows").glob("*windows*.yml"))
    assert len(workflows) == 2
    for workflow in workflows:
        text = workflow.read_text(encoding="utf-8")
        assert text.index("uses: ./.github/actions/build-agent-runtime") < text.index("Prepare transparent portable runtime")
    build = (ROOT / "scripts" / "build-windows.ps1").read_text(encoding="utf-8")
    assert build.index("Packaged DeepSeek Harness Agent runtime smoke test failed.") < build.index("Compress-Archive")
