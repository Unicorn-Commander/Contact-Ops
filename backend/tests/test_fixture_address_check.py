"""The CI address check: fixture data in tracked files is invented only."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "check_fixture_addresses", REPO_ROOT / "scripts" / "check_fixture_addresses.py"
)
assert _SPEC is not None and _SPEC.loader is not None
check = importlib.util.module_from_spec(_SPEC)
sys.modules["check_fixture_addresses"] = check
_SPEC.loader.exec_module(check)

ALLOW = check.parse_allowlist(
    "domain magicunicorn.tech\n"
    "address tests/test_x.py REMOVED\n"
    "path frontend/package-lock.json\n"
)


def _found(text: str, path: str = "tests/test_y.py") -> list[str]:
    return [f.address for f in check.scan_text(path, text, ALLOW)]


@pytest.mark.parametrize(
    "address",
    [
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
    ],
)
def test_real_looking_addresses_fail(address: str) -> None:
    assert _found(f'email = "{address}"') == [address]


@pytest.mark.parametrize(
    "address",
    [
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
        "REMOVED",
    ],
)
def test_reserved_and_company_addresses_pass(address: str) -> None:
    assert _found(f"to: {address}") == []


def test_exact_address_entry_is_scoped_to_its_file() -> None:
    line = 'normalize_email("REMOVED")'
    assert _found(line, path="tests/test_x.py") == []
    assert _found(line, path="tests/test_other.py") == ["REMOVED"]


def test_freemail_domain_cannot_be_allowed_by_domain() -> None:
    with pytest.raises(check.AllowlistError):
        check.parse_allowlist("domain gmail.com\n")
    with pytest.raises(check.AllowlistError):
        check.parse_allowlist("domain icloud.com\n")


def test_asset_names_and_git_remotes_are_not_addresses() -> None:
    assert _found('<img src="REMOVED"> REMOVED:a/b.git') == []


def test_repository_is_clean() -> None:
    """Every tracked file passes the allow-list that CI uses."""
    if not (REPO_ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "check_fixture_addresses.py")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
