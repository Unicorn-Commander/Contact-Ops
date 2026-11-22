"""I1: MCP import_contacts file_uri is confined to IMPORT_STAGING_DIR."""

from __future__ import annotations

import builtins
import os
import stat
import types
import uuid
from pathlib import Path

import pytest

import contact_ops.core.config as config_module
from contact_ops.importers.google_csv import GoogleCSVImporter
from contact_ops.importers.linkedin_csv import LinkedInCSVImporter
from contact_ops.importers.vcard import VCardImporter
from contact_ops.mcp.errors import VALIDATION_FAILED, ToolError
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.tools import imports as imports_tool

FIXTURES = Path(__file__).parent / "fixtures" / "importers"
TENANT = uuid.UUID("00000000-0000-4000-8000-0000000000a1")


@pytest.fixture
def staging(tmp_path, monkeypatch):
    root = tmp_path / "staging"
    root.mkdir()
    (root / "contacts.vcf").write_text((FIXTURES / "sample.vcf").read_text())
    (root / "google.csv").write_text((FIXTURES / "google_contacts.csv").read_text())
    (root / "linkedin.csv").write_text((FIXTURES / "linkedin_connections.csv").read_text())
    sentinel = tmp_path / "secret.vcf"
    sentinel.write_text("BEGIN:VCARD\nVERSION:4.0\nFN:Sentinel Secret\nEND:VCARD\n")
    (root / "escape.vcf").symlink_to(sentinel)
    (root / "linkdir").symlink_to(tmp_path)
    _set_staging(monkeypatch, str(root))
    return types.SimpleNamespace(root=root, sentinel=sentinel)


def _set_staging(monkeypatch, value: str | None) -> None:
    settings = types.SimpleNamespace(IMPORT_STAGING_DIR=value)
    monkeypatch.setattr(config_module, "get_settings", lambda: settings)


@pytest.fixture
def no_reads(monkeypatch):
    """Fail loudly if anything opens or reads a file during the call."""
    calls: list[str] = []

    def boom(name):
        def _raise(*args, **kwargs):
            calls.append(f"{name}{args[:1]!r}")
            raise AssertionError(f"{name} called: {args[:1]!r}")

        return _raise

    monkeypatch.setattr(Path, "read_text", boom("Path.read_text"))
    monkeypatch.setattr(Path, "open", boom("Path.open"))
    monkeypatch.setattr(builtins, "open", boom("open"))
    return calls


def _ctx() -> MCPContext:
    return MCPContext(
        tenant_id=TENANT,
        user_id="staff-user",
        actor_chain={"sub": "staff-user"},
        human_authority=str(TENANT),
        db=None,  # type: ignore[arg-type]  # refused before any DB access
        audit_db=None,  # type: ignore[arg-type]
        request_id="req-1",
        claims={"realm_access": {"roles": ["STAFF"]}, "scope": "person:write person:bulk"},
    )


def _req(file_uri: str, source: str = "vcard") -> imports_tool.ImportContactsInput:
    return imports_tool.ImportContactsInput(source=source, file_uri=file_uri, tenant_id=TENANT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "file_uri",
    [
        "/etc/passwd",
        "/proc/self/environ",
        "../x",
        "../secret.vcf",
        "sub/../../secret.vcf",
        "~/x",
        "~root/.ssh/id_rsa",
        "file:///etc/passwd",
        "file:contacts.vcf",
        "C:\\Windows\\win.ini",
        "..\\secret.vcf",
        "contacts.vcf\x00.txt",
        "escape.vcf",  # symlink pointing out of the staging dir
        "linkdir/secret.vcf",  # directory symlink pointing out
        "missing.vcf",
        ".",
    ],
)
async def test_mcp_import_refuses_unsafe_file_uri_without_reading(
    staging, no_reads, file_uri
) -> None:
    with pytest.raises(ToolError) as exc:
        await imports_tool.import_contacts(_ctx(), _req(file_uri))
    assert exc.value.code == VALIDATION_FAILED
    assert no_reads == []


@pytest.mark.asyncio
async def test_mcp_import_refuses_absolute_path_inside_staging(staging, no_reads) -> None:
    inside = str(staging.root / "contacts.vcf")
    with pytest.raises(ToolError) as exc:
        await imports_tool.import_contacts(_ctx(), _req(inside))
    assert exc.value.code == VALIDATION_FAILED
    assert no_reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["vcard", "google_csv", "linkedin_csv"])
async def test_mcp_file_import_refused_when_staging_unset(monkeypatch, no_reads, source) -> None:
    _set_staging(monkeypatch, None)
    with pytest.raises(ToolError) as exc:
        await imports_tool.import_contacts(_ctx(), _req("contacts.vcf", source))
    assert exc.value.code == VALIDATION_FAILED
    assert "disabled on this server" in str(exc.value)
    assert no_reads == []


def test_sentinel_outside_staging_is_never_returned(staging) -> None:
    for name in ("escape.vcf", "linkdir/secret.vcf", "../secret.vcf"):
        with pytest.raises(ToolError):
            imports_tool._importer(_req(name))
    assert staging.sentinel.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "name", "cls"),
    [
        ("vcard", "contacts.vcf", VCardImporter),
        ("google_csv", "google.csv", GoogleCSVImporter),
        ("linkedin_csv", "linkedin.csv", LinkedInCSVImporter),
    ],
)
async def test_mcp_import_reads_relative_file_inside_staging(staging, source, name, cls) -> None:
    importer = imports_tool._importer(_req(name, source))
    assert isinstance(importer, cls)
    assert importer.path == (staging.root / name).resolve()
    assert importer.content is not None  # read once, at the check
    records = await importer.records()
    assert records


@pytest.mark.asyncio
async def test_mcp_import_reads_nested_relative_file(staging) -> None:
    (staging.root / "batch1").mkdir()
    (staging.root / "batch1" / "c.vcf").write_text((FIXTURES / "sample.vcf").read_text())
    importer = imports_tool._importer(_req("batch1/c.vcf"))
    names = [r.display_name for r in await importer.records()]
    assert "Jane Example" in names
    assert "Sentinel Secret" not in names


# --- CNT49-R5: opened once, O_NOFOLLOW, no hardlinks, importers get bytes ---


def test_hardlink_to_outside_file_is_refused(staging) -> None:
    os.link(staging.sentinel, staging.root / "hard.vcf")
    with pytest.raises(ToolError) as exc:
        imports_tool._importer(_req("hard.vcf"))
    assert exc.value.code == VALIDATION_FAILED


def test_symlink_swapped_in_after_check_is_not_followed(staging, monkeypatch) -> None:
    """The path passes the resolve-check, then is swapped for a symlink out."""
    real = imports_tool._staged_import_path

    def check_then_swap(file_uri):
        checked = real(file_uri)
        target = staging.root / "contacts.vcf"
        target.unlink()
        target.symlink_to(staging.sentinel)
        return checked

    monkeypatch.setattr(imports_tool, "_staged_import_path", check_then_swap)
    with pytest.raises(ToolError) as exc:
        imports_tool._importer(_req("contacts.vcf"))
    assert exc.value.code == VALIDATION_FAILED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "name"),
    [("vcard", "contacts.vcf"), ("google_csv", "google.csv"), ("linkedin_csv", "linkedin.csv")],
)
async def test_importers_never_reopen_the_path(staging, monkeypatch, source, name) -> None:
    importer = imports_tool._importer(_req(name, source))

    def boom(*args, **kwargs):
        raise AssertionError("importer re-opened the path by name")

    monkeypatch.setattr(Path, "read_text", boom)
    monkeypatch.setattr(Path, "open", boom)
    assert await importer.records()


def test_non_regular_file_is_refused(staging) -> None:
    os.mkfifo(staging.root / "pipe.vcf")
    with pytest.raises(ToolError):
        imports_tool._importer(_req("pipe.vcf"))


# --- CNT49-S6: read once, capped at the REST import's 50 MiB ---------------


def test_oversize_staged_file_is_refused(staging, monkeypatch) -> None:
    big = staging.root / "big.vcf"
    with big.open("wb") as handle:  # sparse: no 50 MiB written to disk
        handle.truncate(imports_tool.MAX_STAGED_FILE_BYTES + 1)
    with pytest.raises(ToolError) as exc:
        imports_tool._importer(_req("big.vcf"))
    assert exc.value.code == VALIDATION_FAILED
    assert "50 MiB" in exc.value.message


def test_staged_file_growing_past_cap_after_fstat_is_refused(staging, monkeypatch) -> None:
    monkeypatch.setattr(imports_tool, "MAX_STAGED_FILE_BYTES", 16)
    real_fstat = os.fstat

    def small_fstat(fd):
        info = real_fstat(fd)
        if stat.S_ISREG(info.st_mode):
            # Pretend the file was small at fstat time, then grew.
            return os.stat_result((*info[:6], 1, *info[7:]))
        return info

    monkeypatch.setattr(imports_tool.os, "fstat", small_fstat)
    with pytest.raises(ToolError) as exc:
        imports_tool._importer(_req("contacts.vcf"))
    assert "50 MiB" in exc.value.message


def test_file_at_cap_is_accepted(staging, monkeypatch) -> None:
    size = (staging.root / "contacts.vcf").stat().st_size
    monkeypatch.setattr(imports_tool, "MAX_STAGED_FILE_BYTES", size)
    assert imports_tool._importer(_req("contacts.vcf")).content


@pytest.mark.asyncio
async def test_import_contacts_reads_staged_file_once(staging, monkeypatch) -> None:
    reads: list[str] = []
    real_read = imports_tool._read_staged_file

    def counting_read(path, file_uri):
        reads.append(file_uri)
        return real_read(path, file_uri)

    monkeypatch.setattr(imports_tool, "_read_staged_file", counting_read)
    job_id = uuid.UUID("00000000-0000-4000-8000-0000000000b6")

    async def fake_create(ctx, *, source, source_uri, estimated_records):
        return types.SimpleNamespace(job_id=job_id, estimated_records=estimated_records)

    handed: dict[str, object] = {}

    async def fake_job(**kwargs):
        handed.update(kwargs)

    monkeypatch.setattr(imports_tool, "create_import_job", fake_create)
    monkeypatch.setattr(imports_tool, "_run_import_job", fake_job)
    monkeypatch.setattr(imports_tool, "_TASKS", {})
    out = await imports_tool.import_contacts(_ctx(), _req("contacts.vcf"))
    await imports_tool._TASKS[job_id]
    assert reads == ["contacts.vcf"]
    assert out.estimated_records == len(handed["records"])
    assert isinstance(handed["importer"], VCardImporter)
