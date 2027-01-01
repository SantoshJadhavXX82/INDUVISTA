"""Report Manager API — chronological history of generated report files.

Phase RM.1. Backs the Report Manager screen: a date-grouped list of every
file the report engine has written (one row per `report_records` row), with
authenticated download / inline preview and a reversible soft-archive.

Data source
-----------
`report_records` already logs every rendered+delivered file:
    generated_at, report_name, category, trigger_kind, fmt, file_path,
    byte_size, status ('ok'|'error'), error, and (Phase RM.1) archived_at.
This router is read-mostly over that table; it adds NO new write path for
report generation — that stays in workers/report_scheduler.py.

Time zone
---------
Rows are stored in UTC. Grouping into calendar days uses the display
timezone (settings.app_timezone) via `AT TIME ZONE`, consistent with the
project rule that app_timezone is display-only and never coerces stored
timestamps.

File serving & safety
---------------------
`report_records.file_path` is written by the scheduler (system-controlled,
not user input); the only user input here is the numeric record_id, from
which we look the path up. Before streaming we still:
  * resolve the real path and require it to be an existing regular file
    (a row can be 'ok' while the file was later moved/deleted -> 410),
  * optionally constrain it to an allow-list of roots
    (REPORT_MANAGER_ALLOWED_ROOTS, os.pathsep-separated). If unset, the
    recorded path is served as-is (with the existence/realpath check) and
    a one-time warning is logged so operators can lock it down.
Reads are viewer-gated by RBAC; archive/unarchive are writes (engineer).
"""
from __future__ import annotations

import logging
import mimetypes
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.utils.timezone import get_app_timezone
from app.auth import get_active_project_id
from app.db import get_session
from app.utils.integrity import sha256_file
from app.utils import signing

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/report-manager", tags=["report-manager"])

# --------------------------------------------------------------------------- tz
def _app_tz() -> ZoneInfo:
    try:
        return ZoneInfo(get_app_timezone())
    except Exception:
        return ZoneInfo("UTC")


# ----------------------------------------------------------------- file safety
_MIME_BY_EXT = {
    ".pdf": "application/pdf",
    ".csv": "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".xml": "application/xml",
    ".json": "application/json",
    ".html": "text/html",
}

_allowed_roots_warned = False


def _allowed_roots() -> list[Path]:
    raw = os.getenv("REPORT_MANAGER_ALLOWED_ROOTS", "").strip()
    if not raw:
        return []
    out: list[Path] = []
    for part in raw.split(os.pathsep):
        part = part.strip()
        if part:
            try:
                out.append(Path(part).resolve())
            except Exception:
                continue
    return out


def _resolve_report_file(file_path: Optional[str]) -> Path:
    """Resolve a recorded file_path to a safe, existing file or raise.

    404 if no path recorded; 410 if the path is recorded but the file is no
    longer on disk; 403 if an allow-list is configured and the file is
    outside it.
    """
    global _allowed_roots_warned
    if not file_path:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No file recorded for this report.")

    try:
        resolved = Path(file_path).resolve()
    except Exception:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invalid file path.")

    roots = _allowed_roots()
    if roots:
        if not any(_is_within(resolved, root) for root in roots):
            log.warning("report-manager: refused path outside allow-list: %s", resolved)
            raise HTTPException(status.HTTP_403_FORBIDDEN, "File is outside the allowed report roots.")
    elif not _allowed_roots_warned:
        _allowed_roots_warned = True
        log.warning(
            "report-manager: REPORT_MANAGER_ALLOWED_ROOTS is not set; serving "
            "recorded report paths as-is (existence-checked). Set it to lock "
            "downloads to specific folders."
        )

    if not resolved.is_file():
        raise HTTPException(status.HTTP_410_GONE, "The file is no longer available on disk.")
    return resolved


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _media_type(p: Path) -> str:
    ext = p.suffix.lower()
    if ext in _MIME_BY_EXT:
        return _MIME_BY_EXT[ext]
    guessed, _ = mimetypes.guess_type(str(p))
    return guessed or "application/octet-stream"


# ------------------------------------------------------------------- humanize
_TRIGGER_LABELS = {
    "timed": "Schedule",
    "tag": "Tag trigger",
    "manual": "Manual",
    "on_demand": "On-demand",
}


def _triggered_by(trigger_kind: Optional[str]) -> str:
    if not trigger_kind:
        return "—"
    return _TRIGGER_LABELS.get(trigger_kind, trigger_kind.replace("_", " ").title())


def _trigger_label(trigger_name: Optional[str], trigger_kind: Optional[str]) -> str:
    """Folder label for grouping in Report Manager: the specific trigger's
    name if known, else a bucket for on-demand or orphaned/legacy rows."""
    if trigger_name:
        return trigger_name
    if trigger_kind in ("manual", "on_demand"):
        return "On demand"
    return "Unattributed"


def _status_label(record_status: Optional[str], file_exists: bool) -> str:
    if record_status == "error":
        return "FAILED"
    if not file_exists:
        return "MISSING"
    return "SUCCESS"


# ----------------------------------------------------------------- response
class FileRow(BaseModel):
    record_id: int
    generated_at: datetime          # UTC, aware
    file_name: str
    report_name: str
    report_type: Optional[str]      # report_records.category
    fmt: str                        # uppercased
    byte_size: Optional[int]
    triggered_by: str
    trigger_id: Optional[int]
    trigger_label: str
    status: str                     # SUCCESS | FAILED | MISSING
    file_exists: bool
    archived: bool
    error: Optional[str]
    checksum: Optional[str]
    signed: bool
    sig_algorithm: Optional[str]
    sig_key_fingerprint: Optional[str]


class DateGroup(BaseModel):
    date: str                       # local YYYY-MM-DD
    total_files: int
    total_storage_bytes: int
    rows: list[FileRow]


class FilesResponse(BaseModel):
    timezone: str
    range: str
    total_files: int
    total_storage_bytes: int
    truncated: bool
    groups: list[DateGroup]


# --------------------------------------------------------------------- list
def _window_utc(rng: str, start: Optional[str], end: Optional[str]) -> tuple[Optional[datetime], Optional[datetime]]:
    """Return (start_utc, end_utc) bounds for the requested range, computed in
    the display timezone then converted to UTC. None means unbounded."""
    tz = _app_tz()
    now_local = datetime.now(tz)
    midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)

    if rng == "today":
        return midnight.astimezone(timezone.utc), None
    if rng == "7_days":
        return (midnight - timedelta(days=6)).astimezone(timezone.utc), None
    if rng == "30_days":
        return (midnight - timedelta(days=29)).astimezone(timezone.utc), None
    if rng == "custom":
        s = u = None
        if start:
            try:
                s = datetime.fromisoformat(start).replace(tzinfo=tz).astimezone(timezone.utc)
            except ValueError:
                raise HTTPException(422, "Invalid 'start' date (expected YYYY-MM-DD).")
        if end:
            try:
                # inclusive end day -> next local midnight
                e_local = datetime.fromisoformat(end).replace(tzinfo=tz) + timedelta(days=1)
                u = e_local.astimezone(timezone.utc)
            except ValueError:
                raise HTTPException(422, "Invalid 'end' date (expected YYYY-MM-DD).")
        return s, u
    # default: last 30 days
    return (midnight - timedelta(days=29)).astimezone(timezone.utc), None


@router.get("/files", response_model=FilesResponse)
def list_files(
    db: Annotated[Session, Depends(get_session)],
    project_id: Annotated[int, Depends(get_active_project_id)],
    range: str = Query("30_days", pattern="^(today|7_days|30_days|custom)$"),
    start: Optional[str] = Query(None, description="YYYY-MM-DD (custom range)"),
    end: Optional[str] = Query(None, description="YYYY-MM-DD (custom range)"),
    search: Optional[str] = Query(None, description="matches file name + report name"),
    status_filter: str = Query("all", alias="status", pattern="^(all|success|failed)$"),
    fmt: Optional[str] = Query(None, description="filter by format e.g. pdf"),
    include_archived: bool = Query(False),
    limit: int = Query(1000, ge=1, le=5000),
) -> FilesResponse:
    """Date-grouped list of generated report files (newest first)."""
    tz = _app_tz()
    start_utc, end_utc = _window_utc(range, start, end)

    # Multi-Project: only show generated files for the active project's reports.
    where = ["report_id IN (SELECT id FROM report_definitions WHERE project_id = :pid)"]
    params: dict[str, Any] = {"tz": get_app_timezone(), "lim": limit + 1, "pid": project_id}
    if start_utc is not None:
        where.append("generated_at >= :start_utc")
        params["start_utc"] = start_utc
    if end_utc is not None:
        where.append("generated_at < :end_utc")
        params["end_utc"] = end_utc
    if not include_archived:
        where.append("archived_at IS NULL")
    if status_filter == "success":
        where.append("status = 'ok'")
    elif status_filter == "failed":
        where.append("status = 'error'")
    if fmt:
        where.append("lower(fmt) = lower(:fmt)")
        params["fmt"] = fmt
    if search:
        where.append("(file_path ILIKE :q OR report_name ILIKE :q)")
        params["q"] = f"%{search}%"

    sql = text(f"""
        SELECT id, report_name, category, trigger_kind, trigger_id, fmt,
               file_path, byte_size, status, error, checksum,
               sig_algorithm, sig_key_fingerprint, (signature IS NOT NULL) AS signed, generated_at,
               (SELECT t2.name FROM report_triggers t2 WHERE t2.id = report_records.trigger_id) AS trigger_name,
               (archived_at IS NOT NULL) AS archived,
               to_char(generated_at AT TIME ZONE :tz, 'YYYY-MM-DD') AS local_date
        FROM report_records
        WHERE {' AND '.join(where)}
        ORDER BY generated_at DESC
        LIMIT :lim
    """)
    rows = db.execute(sql, params).mappings().all()

    truncated = len(rows) > limit
    rows = rows[:limit]

    groups: list[DateGroup] = []
    index: dict[str, DateGroup] = {}
    grand_files = 0
    grand_bytes = 0
    for r in rows:
        fp = r["file_path"]
        file_name = Path(fp).name if fp else f"(report #{r['id']})"
        file_exists = bool(fp) and Path(fp).is_file()
        size = r["byte_size"] or 0
        row = FileRow(
            record_id=r["id"],
            generated_at=r["generated_at"],
            file_name=file_name,
            report_name=r["report_name"],
            report_type=r["category"],
            fmt=(r["fmt"] or "").upper(),
            byte_size=r["byte_size"],
            triggered_by=_triggered_by(r["trigger_kind"]),
            trigger_id=r["trigger_id"],
            trigger_label=_trigger_label(r["trigger_name"], r["trigger_kind"]),
            status=_status_label(r["status"], file_exists),
            file_exists=file_exists,
            archived=bool(r["archived"]),
            error=r["error"],
            checksum=r["checksum"],
            signed=bool(r["signed"]),
            sig_algorithm=r["sig_algorithm"],
            sig_key_fingerprint=r["sig_key_fingerprint"],
        )
        g = index.get(r["local_date"])
        if g is None:
            g = DateGroup(date=r["local_date"], total_files=0, total_storage_bytes=0, rows=[])
            index[r["local_date"]] = g
            groups.append(g)
        g.rows.append(row)
        g.total_files += 1
        g.total_storage_bytes += size
        grand_files += 1
        grand_bytes += size

    return FilesResponse(
        timezone=get_app_timezone(),
        range=range,
        total_files=grand_files,
        total_storage_bytes=grand_bytes,
        truncated=truncated,
        groups=groups,
    )


# --------------------------------------------------------------- download/preview
def _record(db: Session, record_id: int) -> Any:
    row = db.execute(
        text("SELECT id, file_path, fmt FROM report_records WHERE id = :id"),
        {"id": record_id},
    ).mappings().first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Report record not found.")
    return row


@router.get("/files/{record_id}/download")
def download_file(record_id: int, db: Annotated[Session, Depends(get_session)]):
    row = _record(db, record_id)
    path = _resolve_report_file(row["file_path"])
    return FileResponse(
        path=str(path),
        media_type=_media_type(path),
        filename=path.name,
        headers={"Content-Disposition": f'attachment; filename="{path.name}"'},
    )


@router.get("/files/{record_id}/preview")
def preview_file(record_id: int, db: Annotated[Session, Depends(get_session)]):
    row = _record(db, record_id)
    path = _resolve_report_file(row["file_path"])
    # inline so PDFs/HTML render in the browser tab instead of downloading.
    return FileResponse(
        path=str(path),
        media_type=_media_type(path),
        headers={"Content-Disposition": f'inline; filename="{path.name}"'},
    )


# -------------------------------------------------------------------- verify
class VerifyResponse(BaseModel):
    record_id: int
    status: str                     # verified | mismatch | file_missing | no_checksum
    stored_checksum: Optional[str]
    computed_checksum: Optional[str]
    signature_status: str           # valid | invalid | unsigned | unknown
    key_fingerprint: Optional[str]

@router.get("/files/{record_id}/verify", response_model=VerifyResponse)
def verify_file(record_id: int, db: Annotated[Session, Depends(get_session)]):
    """Re-hash the file on disk and compare it to the stored checksum."""
    row = db.execute(
        text("SELECT id, file_path, checksum, signature, sig_key_fingerprint "
             "FROM report_records WHERE id = :id"),
        {"id": record_id},
    ).mappings().first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Report record not found.")
    stored = row["checksum"]
    signature = row["signature"]
    fp = row["sig_key_fingerprint"]
    try:
        path = _resolve_report_file(row["file_path"])
    except HTTPException as e:
        if e.status_code in (status.HTTP_410_GONE, status.HTTP_404_NOT_FOUND):
            return VerifyResponse(record_id=record_id, status="file_missing",
                                  stored_checksum=stored, computed_checksum=None,
                                  signature_status="unknown", key_fingerprint=fp)
        raise
    computed = sha256_file(str(path))
    if not stored:
        result = "no_checksum"
    elif computed == stored:
        result = "verified"
    else:
        result = "mismatch"
    # Verify the signature against the freshly computed digest: a valid
    # signature proves the on-disk file is exactly what was signed.
    if not signature:
        sig_status = "unsigned"
    elif signing.verify_digest(computed, signature):
        sig_status = "valid"
    else:
        sig_status = "invalid"
    return VerifyResponse(record_id=record_id, status=result,
                          stored_checksum=stored, computed_checksum=computed,
                          signature_status=sig_status, key_fingerprint=fp)


# -------------------------------------------------------------- signing key
class SigningKeyResponse(BaseModel):
    available: bool
    algorithm: Optional[str]
    key_fingerprint: Optional[str]
    public_key_pem: Optional[str]

@router.get("/signing-key", response_model=SigningKeyResponse)
def get_signing_key():
    """Public key + fingerprint so a report signature can be verified anywhere."""
    ok = signing.signing_available()
    return SigningKeyResponse(
        available=ok,
        algorithm=(signing.ALGORITHM if ok else None),
        key_fingerprint=signing.key_fingerprint(),
        public_key_pem=signing.public_key_pem(),
    )


# ------------------------------------------------------------------- archive
class ArchiveResponse(BaseModel):
    record_id: int
    archived: bool


@router.post("/files/{record_id}/archive", response_model=ArchiveResponse)
def archive_file(record_id: int, db: Annotated[Session, Depends(get_session)]):
    """Soft-hide a record (does NOT delete the file or the history row)."""
    res = db.execute(
        text("UPDATE report_records SET archived_at = now() "
             "WHERE id = :id AND archived_at IS NULL RETURNING id"),
        {"id": record_id},
    ).first()
    if res is None:
        # Either it doesn't exist or it's already archived; disambiguate.
        exists = db.execute(text("SELECT 1 FROM report_records WHERE id = :id"),
                            {"id": record_id}).first()
        db.commit()
        if exists is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Report record not found.")
        return ArchiveResponse(record_id=record_id, archived=True)
    db.commit()
    return ArchiveResponse(record_id=record_id, archived=True)


@router.post("/files/{record_id}/unarchive", response_model=ArchiveResponse)
def unarchive_file(record_id: int, db: Annotated[Session, Depends(get_session)]):
    res = db.execute(
        text("UPDATE report_records SET archived_at = NULL "
             "WHERE id = :id RETURNING id"),
        {"id": record_id},
    ).first()
    db.commit()
    if res is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Report record not found.")
    return ArchiveResponse(record_id=record_id, archived=False)
