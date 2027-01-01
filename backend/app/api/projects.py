"""CRUD + lifecycle endpoints for projects (Multi-Project Phase MP).

A project is a top-level container ("plant/site") that owns its channels,
devices, tags, OPC sources, groups, calc tags, alarm rules, reports and
trends. The UI works on one **active project at a time**; the active
selection is resolved server-side by app.auth.get_active_project_id.

Endpoints:
  GET   /api/projects                list (active only unless include_archived)
  GET   /api/projects/{id}           one project
  POST  /api/projects                create (engineer+)
  PATCH /api/projects/{id}           rename / edit description (engineer+)
  POST  /api/projects/{id}/archive   soft-delete (engineer+); data retained
  POST  /api/projects/{id}/restore   un-archive (engineer+)
  POST  /api/projects/active         set the caller's active project

Archive is reversible: the project and its config are hidden and its devices
stop being polled (workers skip archived projects), but all time-series data
is kept. The Default Project can never be archived.
"""
from __future__ import annotations

import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import CurrentUser, get_current_user, require_role, Role, resolve_active_project_id
from app.db import get_session
from app.utils.audit import audit, AuditEvent

router = APIRouter(prefix="/api", tags=["projects"])


# --------------------------------------------------------------------------- schemas
class ProjectCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    code: str | None = Field(None, max_length=64, description="Stable slug; derived from name if omitted")
    description: str | None = None


class ProjectUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=128)
    description: str | None = None


class ActiveProjectRequest(BaseModel):
    project_id: int


class ProjectResponse(BaseModel):
    id: int
    code: str
    name: str
    description: str | None
    status: str
    is_default: bool


class ProjectListResponse(BaseModel):
    active_project_id: int
    projects: list[ProjectResponse]


_SELECT = "SELECT id, code, name, description, status, is_default FROM projects"


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "project"


def _get(db: Session, project_id: int) -> dict:
    row = db.execute(text(_SELECT + " WHERE id = :id"), {"id": project_id}).mappings().first()
    if not row:
        raise HTTPException(404, f"project {project_id} not found")
    return dict(row)


# --------------------------------------------------------------------------- read
@router.get("/projects", response_model=ProjectListResponse)
def list_projects(
    db: Annotated[Session, Depends(get_session)],
    user: Annotated[CurrentUser, Depends(get_current_user)],
    include_archived: bool = False,
):
    where = "" if include_archived else " WHERE status = 'active'"
    rows = db.execute(
        text(_SELECT + where + " ORDER BY is_default DESC, name")
    ).mappings().all()
    return ProjectListResponse(
        active_project_id=resolve_active_project_id(db, user),
        projects=[dict(r) for r in rows],
    )


@router.get("/projects/{project_id}", response_model=ProjectResponse)
def get_project(
    project_id: int,
    db: Annotated[Session, Depends(get_session)],
    _user: Annotated[CurrentUser, Depends(get_current_user)],
):
    return _get(db, project_id)


# --------------------------------------------------------------------------- create
@router.post("/projects", response_model=ProjectResponse, status_code=201)
def create_project(
    body: ProjectCreate,
    request: Request,
    db: Annotated[Session, Depends(get_session)],
    _user: Annotated[CurrentUser, Depends(require_role(Role.ENGINEER))],
):
    code = (body.code or _slugify(body.name)).strip().lower()
    try:
        new_id = db.execute(
            text("""
                INSERT INTO projects (code, name, description, status, is_default)
                VALUES (:code, :name, :description, 'active', false)
                RETURNING id
            """),
            {"code": code, "name": body.name, "description": body.description},
        ).scalar_one()
        db.commit()
    except IntegrityError as e:
        db.rollback()
        msg = str(getattr(e, "orig", e)).lower()
        if "unique" in msg or "duplicate" in msg:
            raise HTTPException(409, f"A project with code '{code}' already exists.")
        raise HTTPException(400, f"Database constraint violation: {getattr(e, 'orig', e)}")

    audit(AuditEvent(
        action="project.create", target_type="project", target_id=new_id,
        target_label=body.name, summary=f"Created project '{body.name}' (code={code})",
        details=body.model_dump(),
    ), request)
    return _get(db, new_id)


# --------------------------------------------------------------------------- update
@router.patch("/projects/{project_id}", response_model=ProjectResponse)
def update_project(
    project_id: int,
    body: ProjectUpdate,
    request: Request,
    db: Annotated[Session, Depends(get_session)],
    _user: Annotated[CurrentUser, Depends(require_role(Role.ENGINEER))],
):
    existing = _get(db, project_id)
    updates = body.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(400, "no fields to update")

    set_clauses = ", ".join(f"{k} = :{k}" for k in updates)
    db.execute(
        text(f"UPDATE projects SET {set_clauses}, updated_at = now() WHERE id = :id"),
        {**updates, "id": project_id},
    )
    db.commit()
    audit(AuditEvent(
        action="project.update", target_type="project", target_id=project_id,
        target_label=existing["name"], summary=f"Updated project '{existing['name']}'",
        details={"request": updates},
    ), request)
    return _get(db, project_id)


# --------------------------------------------------------------------------- archive / restore
@router.post("/projects/{project_id}/archive", response_model=ProjectResponse)
def archive_project(
    project_id: int,
    request: Request,
    db: Annotated[Session, Depends(get_session)],
    _user: Annotated[CurrentUser, Depends(require_role(Role.ENGINEER))],
):
    existing = _get(db, project_id)
    if existing["is_default"]:
        raise HTTPException(400, "The Default Project cannot be archived.")
    db.execute(
        text("UPDATE projects SET status = 'archived', archived_at = now(), "
             "updated_at = now() WHERE id = :id"),
        {"id": project_id},
    )
    db.commit()
    audit(AuditEvent(
        action="project.archive", target_type="project", target_id=project_id,
        target_label=existing["name"],
        summary=f"Archived project '{existing['name']}' (config hidden, data retained)",
    ), request)
    return _get(db, project_id)


@router.post("/projects/{project_id}/restore", response_model=ProjectResponse)
def restore_project(
    project_id: int,
    request: Request,
    db: Annotated[Session, Depends(get_session)],
    _user: Annotated[CurrentUser, Depends(require_role(Role.ENGINEER))],
):
    existing = _get(db, project_id)
    db.execute(
        text("UPDATE projects SET status = 'active', archived_at = NULL, "
             "updated_at = now() WHERE id = :id"),
        {"id": project_id},
    )
    db.commit()
    audit(AuditEvent(
        action="project.restore", target_type="project", target_id=project_id,
        target_label=existing["name"], summary=f"Restored project '{existing['name']}'",
    ), request)
    return _get(db, project_id)


# --------------------------------------------------------------------------- active switch
@router.post("/projects/active", response_model=ProjectResponse)
def set_active_project(
    body: ActiveProjectRequest,
    db: Annotated[Session, Depends(get_session)],
    user: Annotated[CurrentUser, Depends(get_current_user)],
):
    proj = _get(db, body.project_id)
    if proj["status"] != "active":
        raise HTTPException(400, "Cannot switch to an archived project.")
    db.execute(
        text("UPDATE users SET active_project_id = :pid WHERE id = :uid"),
        {"pid": body.project_id, "uid": user.id},
    )
    db.commit()
    return proj
