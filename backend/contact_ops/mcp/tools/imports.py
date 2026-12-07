"""Import job MCP tools."""
# ruff: noqa: I001

from __future__ import annotations

import asyncio
import os
import re
import stat
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import cast

import sqlalchemy as sa
from pydantic import BaseModel, Field, model_validator

from contact_ops.importers.base import (
    CanonicalImportRecord,
    Importer,
    ProvenanceContext,
    SourceKind,
)
from contact_ops.importers.google_csv import GoogleCSVImporter
from contact_ops.importers.job_runner import (
    _TASKS,
    cancel_job,
    create_import_job,
    get_job_status,
    import_jobs_table,
)
from contact_ops.importers.linkedin_csv import LinkedInCSVImporter
from contact_ops.importers.mcp_writer import MCPImporterWriter
from contact_ops.importers.vcard import VCardImporter
from contact_ops.mcp.registry import MCPContext
from contact_ops.mcp.errors import VALIDATION_FAILED, ToolError
from contact_ops.mcp.rbac import (
    require_role,
    require_scopes,
    require_tenant_role_or_platform,
)
from contact_ops.mcp.tools.common import ToolOutput, register


class ImportContactsInput(BaseModel):
    source: SourceKind
    file_uri: str | None = None
    url: str | None = None
    tenant_id: uuid.UUID
    dedup_threshold: float = Field(default=0.85, ge=0, le=1)
    dry_run: bool = True
    batch_size: int = Field(default=50, ge=1, le=500)

    @model_validator(mode="after")
    def validate_location(self) -> ImportContactsInput:
        if self.source in {"vcard", "google_csv", "linkedin_csv"} and not self.file_uri:
            raise ValueError("file_uri is required for file-based imports")
        return self


class ImportContactsOutput(ToolOutput):
    job_id: uuid.UUID
    estimated_records: int | None = None


class ImportJobStatusInput(BaseModel):
    job_id: uuid.UUID


class ImportJobStatusOutput(ToolOutput):
    status: str
    progress: float
    stats: dict[str, int]
    started_at: str | None = None
    completed_at: str | None = None
    error_log: list[str]


class CancelImportJobOutput(ToolOutput):
    job_id: uuid.UUID
    cancelled: bool


async def import_contacts(ctx: MCPContext, req: ImportContactsInput) -> ImportContactsOutput:
    require_scopes(ctx, ("person:write", "person:bulk"))
    # CNT59-R2-5: a body tenant_id other than the caller's needs ADMIN (403
    # TENANT_MISMATCH otherwise). Even an ADMIN imports only into the tenant
    # its session is bound to, so the equality check below stays.
    require_tenant_role_or_platform(ctx, req.tenant_id, "STAFF")
    if req.tenant_id != ctx.tenant_id:
        raise ToolError(VALIDATION_FAILED, "tenant_id must match caller tenant")
    # The staged file is read and parsed exactly ONCE here; the job gets the
    # importer and the parsed records, never the path (no second read).
    importer = _importer(req)
    records = await importer.records()
    estimated = len(records)
    handle = await create_import_job(
        ctx,
        source=req.source,
        source_uri=importer.source_uri,
        estimated_records=estimated,
    )
    _TASKS[handle.job_id] = asyncio.create_task(
        _run_import_job(
            req=req,
            importer=importer,
            records=records,
            job_id=handle.job_id,
            user_id=ctx.user_id,
            actor_chain=ctx.actor_chain,
            human_authority=ctx.human_authority,
            request_id=ctx.request_id,
            claims=ctx.claims,
        )
    )
    return ImportContactsOutput(job_id=handle.job_id, estimated_records=handle.estimated_records)


async def get_import_job_status(
    ctx: MCPContext, req: ImportJobStatusInput
) -> ImportJobStatusOutput:
    require_role(ctx, "STAFF")
    status = await get_job_status(ctx, req.job_id)
    if status is None:
        raise ToolError(VALIDATION_FAILED, "import job not found")
    return ImportJobStatusOutput(
        status=status.status,
        progress=status.progress,
        stats=status.stats,
        started_at=status.started_at.isoformat() if status.started_at else None,
        completed_at=status.completed_at.isoformat() if status.completed_at else None,
        error_log=status.error_log,
    )


async def cancel_import_job(ctx: MCPContext, req: ImportJobStatusInput) -> CancelImportJobOutput:
    require_role(ctx, "STAFF")
    return CancelImportJobOutput(job_id=req.job_id, cancelled=await cancel_job(ctx, req.job_id))


_FILE_SOURCES = frozenset({"vcard", "google_csv", "linkedin_csv"})
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_FILE_IMPORTS_DISABLED = (
    "file imports through MCP are disabled on this server; upload through the import API"
)
_URL_REFUSED = (
    "url is not accepted: import_contacts takes no per-call CardDAV credentials and never "
    "sends the server's own CardDAV account to a caller-supplied url"
)
_ENV_ACCOUNT_REFUSED = (
    "imports from the server's own CardDAV account run only from the operator CLI"
)
# Same cap as the REST uploads (services.vcard_import.MAX_VCARD_SIZE_BYTES,
# services.csv_import.MAX_CSV_SIZE_BYTES).
MAX_STAGED_FILE_BYTES = 50 * 1024 * 1024
_FILE_TOO_LARGE = "file_uri exceeds 50 MiB; upload through the import API"
_FILE_URI_REFUSED = (
    "file_uri must be a relative file name inside the server's import staging directory"
)


def _staged_import_path(file_uri: str | None) -> Path:
    """Map an MCP ``file_uri`` to a real file inside IMPORT_STAGING_DIR.

    The single gate for every file-based MCP import: nothing is opened or read
    here, and no importer is built from an unchecked path. Refused: an unset
    staging dir, a scheme, an absolute path, ``~``, ``..``, NUL, and anything
    (symlinks included) that resolves outside the resolved staging dir.
    """
    from contact_ops.core.config import get_settings

    staging = get_settings().IMPORT_STAGING_DIR
    if not staging:
        raise ToolError(VALIDATION_FAILED, _FILE_IMPORTS_DISABLED)
    name = file_uri or ""
    if (
        not name.strip()
        or "\x00" in name
        or _SCHEME_RE.match(name)
        or name.startswith(("~", "/", "\\"))
        or PurePosixPath(name).is_absolute()
        or PureWindowsPath(name).is_absolute()
        or PureWindowsPath(name).drive
        or ".." in re.split(r"[\\/]", name)
    ):
        raise ToolError(VALIDATION_FAILED, _FILE_URI_REFUSED)
    try:
        root = Path(staging).resolve(strict=True)
        candidate = (root / name).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolError(VALIDATION_FAILED, _FILE_URI_REFUSED) from exc
    if not candidate.is_relative_to(root) or candidate == root or not candidate.is_file():
        raise ToolError(VALIDATION_FAILED, _FILE_URI_REFUSED)
    return candidate


def _read_staged_file(path: Path, file_uri: str) -> str:
    """Open the checked staging file ONCE and return its text.

    Closes the check-then-reopen window: every path component is opened
    relative to the staging dir fd with O_NOFOLLOW (a component swapped for a
    symlink after the check fails), the final fd must be a regular file with
    st_nlink == 1 (a hardlink to an outside file is refused) on the staging
    dir's device, and it must be the same inode the resolve-check saw. The
    importers get the text, never the path, so nothing re-opens it by name.
    """
    from contact_ops.core.config import get_settings

    root = Path(cast(str, get_settings().IMPORT_STAGING_DIR)).resolve(strict=True)
    parts = PurePosixPath(file_uri.replace("\\", "/")).parts
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fds: list[int] = []
    try:
        try:
            fds.append(os.open(root, flags | os.O_DIRECTORY))
            for part in parts[:-1]:
                fds.append(os.open(part, flags | os.O_DIRECTORY, dir_fd=fds[-1]))
            fds.append(os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=fds[-1]))
        except OSError as exc:
            raise ToolError(VALIDATION_FAILED, _FILE_URI_REFUSED) from exc
        info = os.fstat(fds[-1])
        checked = os.stat(path, follow_symlinks=False)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_dev != os.fstat(fds[0]).st_dev
            or (info.st_dev, info.st_ino) != (checked.st_dev, checked.st_ino)
        ):
            raise ToolError(VALIDATION_FAILED, _FILE_URI_REFUSED)
        if info.st_size > MAX_STAGED_FILE_BYTES:
            raise ToolError(VALIDATION_FAILED, _FILE_TOO_LARGE)
        with os.fdopen(fds.pop(), "rb") as handle:
            # Bounded read: a file that grows after fstat is still capped.
            data = handle.read(MAX_STAGED_FILE_BYTES + 1)
        if len(data) > MAX_STAGED_FILE_BYTES:
            raise ToolError(VALIDATION_FAILED, _FILE_TOO_LARGE)
    finally:
        for fd in fds:
            os.close(fd)
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ToolError(VALIDATION_FAILED, "file_uri is not UTF-8 text") from exc


def _importer(req: ImportContactsInput):
    if req.source in _FILE_SOURCES:
        path = _staged_import_path(req.file_uri)
        text = _read_staged_file(path, cast(str, req.file_uri))
        if req.source == "vcard":
            return VCardImporter(path=path, content=text, batch_size=req.batch_size)
        if req.source == "google_csv":
            return GoogleCSVImporter(path=path, content=text, batch_size=req.batch_size)
        return LinkedInCSVImporter(path=path, content=text, batch_size=req.batch_size)
    if req.url is not None:
        # A caller URL would be sent the server's ambient CardDAV account
        # (NEXTCLOUD_CARDDAV_* / ICLOUD_*), and this tool takes no per-call
        # credentials, so a url is refused outright (no DNS, no request).
        raise ToolError(VALIDATION_FAILED, _URL_REFUSED)
    # With no url the importers read the OPERATOR's env account
    # (NEXTCLOUD_CARDDAV_* / ICLOUD_*). The MCP role claim can carry a tenant
    # membership role, so no role check here proves platform authority: the
    # env-account import is refused over MCP for everyone and stays on the
    # operator CLI (cli/import_contacts.py). Nothing is built or sent.
    raise ToolError(VALIDATION_FAILED, _ENV_ACCOUNT_REFUSED)


async def _run_import_job(
    *,
    req: ImportContactsInput,
    importer: Importer,
    records: list[CanonicalImportRecord],
    job_id: uuid.UUID,
    user_id: str,
    actor_chain: dict[str, object],
    human_authority: str,
    request_id: str,
    claims: dict[str, object],
) -> None:
    from contact_ops.core.config import get_settings
    from contact_ops.core.database import (
        async_session_maker,
        audit_session_maker,
        bind_session_context,
    )

    settings = get_settings()
    # uc_uid source: claims["uc_uid"] (normalized at JWT validation), with the
    # background-job's user_id as the fallback for the import worker.
    uc_uid = str(claims.get("uc_uid") or user_id)
    async with async_session_maker() as db, audit_session_maker() as audit_db:
        await bind_session_context(db, str(req.tenant_id), uc_uid, settings)
        await bind_session_context(audit_db, str(req.tenant_id), uc_uid, settings)
        await db.execute(
            import_jobs_table.update()
            .where(import_jobs_table.c.id == job_id)
            .values(status="running", progress=0)
        )
        await db.commit()
        # P0: `SET LOCAL app.tenant_id` is transaction-scoped — the status commit
        # above ended the transaction and CLEARED the RLS GUC. Without re-binding,
        # every importer read/write below runs with NO tenant context under
        # enforced RLS (rows invisible / WITH-CHECK violations). Re-bind both
        # sessions before the importer touches data.
        await bind_session_context(db, str(req.tenant_id), uc_uid, settings)
        await bind_session_context(audit_db, str(req.tenant_id), uc_uid, settings)
        try:
            ctx = MCPContext(
                tenant_id=req.tenant_id,
                user_id=user_id,
                actor_chain=actor_chain,
                human_authority=human_authority,
                db=db,
                audit_db=audit_db,
                request_id=request_id,
                claims=claims,
            )
            writer = MCPImporterWriter(
                ctx=ctx,
                provenance=ProvenanceContext(
                    source_kind=req.source,
                    source_uri=importer.source_uri,
                    tenant_id=req.tenant_id,
                ),
                dry_run=req.dry_run,
                dedup_threshold=req.dedup_threshold,
            )
            result = await writer.write_records(records)
            stats = {
                "created": result.stats.created,
                "merged": result.stats.merged,
                "candidates": result.stats.candidates_logged,
                "errors": result.stats.errors,
                "skipped": result.stats.skipped,
            }
            await db.execute(
                import_jobs_table.update()
                .where(import_jobs_table.c.id == job_id)
                .values(
                    status="completed" if result.stats.errors == 0 else "failed",
                    progress=1,
                    stats=stats,
                    error_log=result.errors,
                    completed_at=sa.func.now(),
                )
            )
            await db.commit()
            # The writer already committed each record's audit or reported
            # AUDIT_PENDING for durable outbox retry. No audit writes remain;
            # a redundant commit must not turn this durable result into failure.
        except asyncio.CancelledError:
            await db.rollback()
            await audit_db.rollback()
            raise
        except Exception as exc:  # noqa: BLE001 - job status must preserve failure detail.
            await db.rollback()
            await audit_db.rollback()
            # The rollbacks above cleared SET LOCAL app.tenant_id (txn-scoped).
            # import_jobs has FORCE ROW LEVEL SECURITY, so the failed-status
            # UPDATE would match 0 rows under a non-privileged role (the job
            # would be stuck 'running'). Re-bind before writing the failure.
            await bind_session_context(db, str(req.tenant_id), uc_uid, settings)
            await bind_session_context(audit_db, str(req.tenant_id), uc_uid, settings)
            await db.execute(
                import_jobs_table.update()
                .where(import_jobs_table.c.id == job_id)
                .values(status="failed", error_log=[str(exc)], completed_at=sa.func.now())
            )
            await db.commit()


for _name, _input, _output, _handler, _read_only in [
    ("import_contacts", ImportContactsInput, ImportContactsOutput, import_contacts, False),
    (
        "get_import_job_status",
        ImportJobStatusInput,
        ImportJobStatusOutput,
        get_import_job_status,
        True,
    ),
    ("cancel_import_job", ImportJobStatusInput, CancelImportJobOutput, cancel_import_job, False),
]:
    register(
        name=_name,
        description=f"{_name.replace('_', ' ')} for background contact imports.",
        input_model=cast(type[BaseModel], _input),
        output_model=cast(type[BaseModel], _output),
        handler=_handler,
        required_role="STAFF",
        required_scopes=("person:write", "person:bulk") if _name == "import_contacts" else (),
        annotations={
            "readOnlyHint": bool(_read_only),
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        idempotency="none",
    )
