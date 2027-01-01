"""InduVista FastAPI app.

Phase 0-2 deliverables:  /, /health
Phase 3:                 /api/protocol-connectors, /api/channels,
                          /api/devices, /api/register-blocks, /api/tags
Phase 5:                 /api/diagnostics/*
Phase 6 (slice 2):       /api/live, /api/live/groups

Interactive docs at /docs (Swagger UI) and /redoc (ReDoc).
"""

import time
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api import (
    channels,
    devices,
    diagnostics,
    projects,
    engineering_units,
    frames,
    groups,
    live,
    named_sets,
    bi,
    register_blocks,
    reports,
    reports_config,
    tags,
    writes,
)


_APP_STARTED_AT_MONO = time.monotonic()
_APP_STARTED_AT_ISO = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
_HEALTH_CYCLE_COUNT = 0
from app.config import settings
from app.db import get_session

app = FastAPI(
    title=settings.app_name,
    description="Industrial data acquisition and reporting tool.",
    version="0.3.0",
)

# Phase 21 - RBAC middleware. Gates every /api route by HTTP method + path
# against the user's JWT role, in one auditable place. Public routes
# (login, /health, docs) and API-key routes (/api/ingest) are exempted
# inside the middleware's policy table. See app/auth/rbac_middleware.py.
from app.auth.rbac_middleware import RBACMiddleware
app.add_middleware(RBACMiddleware)

# License gate — added AFTER RBAC so it runs OUTERMOST: an expired/missing
# license blocks /api/* before anything else. No-op unless LICENSE_ENFORCE=true.
from app.licensing import LicenseMiddleware, router as license_router
app.add_middleware(LicenseMiddleware)
app.include_router(license_router)


@app.get("/")
def root() -> dict[str, str]:
    return {
        "name": settings.app_name,
        "env": settings.app_env,
        "version": app.version,
        "docs": "/docs",
        "health": "/health",
    }


@app.get("/health")
def health(db: Annotated[Session, Depends(get_session)]) -> dict[str, object]:
    """Liveness + readiness in one endpoint."""
    start = time.perf_counter()
    try:
        db.execute(text("SELECT 1"))
        db_latency_ms = (time.perf_counter() - start) * 1000
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"database unreachable: {exc.__class__.__name__}",
        ) from exc

    try:
        migration_version = db.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar()
    except SQLAlchemyError:
        migration_version = None

    return {
        "status": "ok",
        "app_name": settings.app_name,
        "app_env": settings.app_env,
        "app_timezone": settings.app_timezone,
        "role": settings.node_role,
        "db_latency_ms": round(db_latency_ms, 2),
        "migration_version": migration_version,
        "uptime_sec": round(time.monotonic() - _APP_STARTED_AT_MONO, 1),
        "started_at": _APP_STARTED_AT_ISO,
        "cycle_count": _next_health_cycle(),
    }


def _next_health_cycle() -> int:
    global _HEALTH_CYCLE_COUNT
    _HEALTH_CYCLE_COUNT += 1
    return _HEALTH_CYCLE_COUNT


# Multi-Project (Phase MP) — projects CRUD + archive/restore + active switch
app.include_router(projects.router)

# Phase 3 routers
app.include_router(channels.router)
app.include_router(devices.router)
app.include_router(register_blocks.router)
app.include_router(tags.router)
app.include_router(bi.router)
app.include_router(reports.router)
app.include_router(reports_config.router)

# Phase 5 router
app.include_router(diagnostics.router)
# Phase 6 router
app.include_router(live.router)
# Phase 7 Batch 2 router - Frame Inspector
app.include_router(frames.router)
# Phase 8.1 router - engineering units master
app.include_router(engineering_units.router)
# Phase 8.2 router - groups master
app.include_router(groups.router)
# Phase 8.3 router - named sets master
app.include_router(named_sets.router)
# Phase 8.5 router - tag writes + audit journal
app.include_router(writes.router)
# Phase 12.3 router - pair tags (duty/standby logical tags)
from app.api import pair_tags as _pair_tags
app.include_router(_pair_tags.router)
# Phase 12.2 router - system settings (duty/standby value convention)
from app.api import settings as _settings
app.include_router(_settings.router)

# Phase 13.1 - Trend module
from app.api import trends
app.include_router(trends.router)

# Phase 14.2 router - alarms (rules CRUD, active list, history, ack)
from app.api import alarms as _alarms
from app.api import alarm_severities as _alarm_severities
from app.api import alarm_rule_types as _alarm_rule_types
from app.api import calc as _calc
app.include_router(_alarms.router)
app.include_router(_alarm_severities.router)
app.include_router(_alarm_rule_types.router)
app.include_router(_calc.router)

# Phase 14.11 - bulk import for alarm rules (CSV/XLSX upload)
from app.api import alarms_import as _alarms_import
app.include_router(_alarms_import.router)

# Phase 14.12 - bulk export for alarm rules (CSV/XLSX download)
from app.api import alarms_export as _alarms_export, calc_output_tags, calc_current_values, audit_log
from app.api import calc_schemas
from app.api import calc_input_status
from app.api import calc_flow
from app.api import calc_rename
from app.api import computed_devices
from app.api import computed_tags
from app.api.preview import router as preview_router
from app.utils.audit import ensure_audit_schema
app.include_router(_alarms_export.router)
app.include_router(calc_schemas.router)
app.include_router(calc_input_status.router)
app.include_router(calc_flow.router)
app.include_router(calc_rename.router)
from app.api import opc_sources as _opc_sources
app.include_router(_opc_sources.router)
app.include_router(calc_output_tags.router)
app.include_router(calc_current_values.router)
app.include_router(audit_log.router)
app.include_router(computed_devices.router)
app.include_router(computed_tags.router)
app.include_router(preview_router)

# Phase OPC.1 — external-client ingest endpoint + admin API key management.
# /api/ingest    : authenticated batch sample push (OPC pushers, etc.)
# /api/admin/api-keys : admin CRUD over the api_keys table
# The admin endpoints are currently unauthenticated and rely on private-
# network deployment until Phase 21 (Auth+RBAC) wraps them properly.
from app.api import ingest as _ingest
from app.api import api_keys as _api_keys
app.include_router(_ingest.router)
app.include_router(_api_keys.router)

# Phase 21 — auth routers: login/me/change-password + admin user management.
from app.api import auth as _auth
from app.api import users_admin as _users_admin
app.include_router(_auth.router)
app.include_router(_users_admin.router)

# Phase B-ESIG.1 signatures router
from app.api import signatures as _signatures
app.include_router(_signatures.router)

# Phase RM.1 - Report Manager (generated-file history + download/preview/archive)
from app.api import report_manager as _report_manager
app.include_router(_report_manager.router)

# Phase RM.6 - per-report diagnostics (coverage / timing / tag health)
from app.api import report_diagnostics as _report_diagnostics
app.include_router(_report_diagnostics.router)

@app.on_event("startup")
def _audit_schema_startup() -> None:
    # Phase 16.0g: create audit_log table + hypertable + retention on
    # backend startup. Idempotent. Wrapped so a misconfigured audit DB
    # cannot crash the backend - audit failures degrade gracefully and
    # log loudly so operators notice.
    try:
        ensure_audit_schema()
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(
            "AUDIT SCHEMA SETUP FAILED at startup: %s. "
            "Backend continues, but audit will not be recorded until resolved.",
            e,
        )


@app.on_event("startup")
def _auth_bootstrap_startup() -> None:
    # Phase 21 — create the first admin from INDUVISTA_ADMIN_USER /
    # INDUVISTA_ADMIN_PASSWORD if no admin exists yet. Idempotent and
    # non-fatal (logs and continues on any error).
    from app.auth.bootstrap import bootstrap_admin
    bootstrap_admin()

