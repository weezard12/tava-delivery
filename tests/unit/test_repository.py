"""Repository rules that are easy to break by accident."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from teva_delivery.core.config import Settings

ROOT = Path(__file__).resolve().parents[2]


def test_the_agent_guides_are_the_same_file() -> None:
    assert (ROOT / "AGENTS.md").read_bytes() == (ROOT / "CLAUDE.md").read_bytes()


def test_every_document_the_readme_links_exists() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for line in readme.splitlines():
        if "](docs/" in line:
            target = line.split("](", 1)[1].split(")", 1)[0]
            assert (ROOT / target).is_file(), target


def test_the_mock_store_script_matches_the_deploy() -> None:
    """deploy/setup-mock-konimbo.sh writes the URL the deploy job looks for, and parses."""
    script = (ROOT / "deploy" / "setup-mock-konimbo.sh").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "checks.yml").read_text(encoding="utf-8")
    compose = (ROOT / "deploy" / "compose.konimbo-mock.yml").read_text(encoding="utf-8")
    url = re.search(r"^MOCK_URL=(\S+)$", script, re.MULTILINE)
    assert url is not None
    pattern = re.search(r"grep -Eq '\^TEVA_KONIMBO_MOCK_URL=([^']+)' deploy/runtime.env", workflow)
    assert pattern is not None
    assert re.match(pattern.group(1), url.group(1))
    assert '"TEVA_KONIMBO_MOCK_URL=$MOCK_URL"' in script
    # The token reaches the mock store from the line the script writes, cut after its name.
    token = re.search(
        r'index\(\$0, "(TEVA_KONIMBO_MOCK_TOKEN=)"\) == 1 \{ print substr\(\$0, (\d+)\)', workflow
    )
    assert token is not None
    assert int(token.group(2)) == len(token.group(1)) + 1
    assert "konimbo-mock:" in compose
    assert "MOCK=teva-delivery-production-konimbo-mock-1" in script
    if shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    subprocess.run(["bash", "-n", str(ROOT / "deploy" / "setup-mock-konimbo.sh")], check=True)


def test_the_cargo_script_writes_settings_the_service_reads() -> None:
    """deploy/setup-cargo.sh names only real Cargo settings, the same container, and parses."""
    script = (ROOT / "deploy" / "setup-cargo.sh").read_text(encoding="utf-8")
    names = set(re.findall(r"\bTEVA_(CARGO_[A-Z_]+)\b", script))
    assert {"CARGO_TOKEN", "CARGO_WRITES", "CARGO_CUSTOMER_CODE_EXPRESS"} <= names
    for name in names:
        assert name.lower() in Settings.model_fields, name
    konimbo = (ROOT / "deploy" / "setup-konimbo-modes.sh").read_text(encoding="utf-8")
    service = re.search(r"^SERVICE=(\S+)$", konimbo, re.MULTILINE)
    assert service is not None and service.group(0) in script
    if shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    subprocess.run(["bash", "-n", str(ROOT / "deploy" / "setup-cargo.sh")], check=True)
