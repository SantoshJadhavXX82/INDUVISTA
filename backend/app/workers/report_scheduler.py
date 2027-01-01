"""Report trigger engine (worker).

Makes configured report triggers actually fire:
  1. loads enabled report definitions + their linked triggers,
  2. for TIMED triggers, computes the due instant (report_schedule.due_instant)
     and fires if it is newer than the last-fired instant we recorded,
  3. for TAG triggers, reads the latest tag value and fires on the configured
     edge (to_nonzero / rising / any_change),
  4. renders the report (services.report_render) for its tag set,
  5. delivers the PDF to every linked destination (folder today; printer/share
     are stubbed with a clear log line),
  6. writes a report_records row (ok or error) and updates trigger state.

Mirrors the alarm_evaluator worker shape: SessionLocal, responsive sleep,
signal handlers, per-cycle reload, per-item try/except with rollback.

Disabled unless ENABLE_REPORT_SCHEDULER is true (default true). Tick interval
from REPORT_SCHEDULER_INTERVAL_SEC (default 30s).
"""
from __future__ import annotations
import os
import sys
import signal
import time
import logging
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any, Optional

from sqlalchemy import text
from app.db import SessionLocal
from app.services.report_defaults import get_default_style
from app.services.report_render import render_report
from app.services.report_formats import render_html, build_report_data, to_json, to_xml
from app.services.report_aggregate import resolve_report_context
from app.utils.timezone import get_app_timezone
from app.utils.integrity import sha256_file
from app.utils.signing import sign_digest
from app.services.report_revisions import effective_definition, document_header
from app.services.report_jobs import record_job
from app.workers.report_schedule import due_instant, tag_condition_fires

log = logging.getLogger("report_scheduler")

ENABLED = os.getenv("ENABLE_REPORT_SCHEDULER", "true").lower() in ("1", "true", "yes")
TICK_SEC = float(os.getenv("REPORT_SCHEDULER_INTERVAL_SEC", "30"))
APP_TZ = os.getenv("APP_TIMEZONE", "Asia/Kolkata")
WARMUP_SEC = float(os.getenv("REPORT_SCHEDULER_WARMUP_SEC", "5.0"))
# Skip a timed catch-up older than this many minutes (avoid a flood of stale
# reports after a long downtime; one catch-up is enough). 0 = always catch up.
MAX_CATCHUP_MIN = float(os.getenv("REPORT_SCHEDULER_MAX_CATCHUP_MIN", "1440"))

_should_stop = False
_SLEEP_CHUNK_SEC = 0.2


def _install_sig_handlers() -> None:
    def _handler(signum, frame):
        global _should_stop
        if not _should_stop:
            log.info("report_scheduler: signal %s received, shutting down", signum)
            _should_stop = True
    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)


def _responsive_sleep(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and not _should_stop:
        remaining = deadline - time.monotonic()
        time.sleep(min(_SLEEP_CHUNK_SEC, remaining))


# --------------------------------------------------------------------------- DB
def _load_jobs(db) -> list[dict[str, Any]]:
    """One row per (enabled report x linked enabled trigger), with the trigger
    fields and any saved state. Tag set is resolved per report from its
    template if present, else all tags referenced (kept simple: pull tag_ids
    from report_trigger link's report; here we read an optional tag_ids column
    if your definitions store one, else empty -> caller may supply)."""
    sql = text("""
        SELECT d.id AS report_id, d.name AS report_name, d.category,
               t.id AS trigger_id, t.trigger_type, t.period,
               t.at_minute, t.at_time_min, t.day_of_month, t.month_of_year,
               t.day_of_week, t.interval_minutes, t.cron_expr, t.run_at,
               t.tag_id, t.tag_edge, t.tag_op, t.tag_value, t.tag_expr,
               s.last_fired_at, s.last_seen_value
        FROM report_definitions d
        JOIN report_trigger_links l ON l.report_id = d.id
        JOIN report_triggers t      ON t.id = l.trigger_id
        LEFT JOIN report_trigger_state s
               ON s.report_id = d.id AND s.trigger_id = t.id
        WHERE d.enabled = true AND t.enabled = true
          -- Multi-Project: archived projects do not fire reports.
          AND d.project_id NOT IN (SELECT id FROM projects WHERE status = 'archived')
    """)
    return [dict(r._mapping) for r in db.execute(sql)]


def _report_tag_ids(db, report_id: int) -> list[int]:
    """Tag ids to render for a report. Strategy: use the report's destination
    /render convention — here we read distinct tag ids the report references via
    a (future) report_tags table if present; otherwise return [] and let the
    template use whatever live context is built. Kept minimal + safe."""
    try:
        rows = db.execute(text(
            "SELECT tag_id FROM report_tags WHERE report_id = :rid ORDER BY position"
        ), {"rid": report_id}).fetchall()
        return [r[0] for r in rows]
    except Exception:
        db.rollback()
        return []  # no report_tags table -> template-driven / empty context


def _latest_value(db, tag_id: int) -> Optional[float]:
    row = db.execute(text(
        "SELECT value_double FROM latest_tag_values WHERE tag_id = :tid"
    ), {"tid": tag_id}).fetchone()
    return float(row[0]) if row and row[0] is not None else None


def _destinations(db, report_id: int) -> list[dict[str, Any]]:
    rows = db.execute(text("""
        SELECT dl.fmt, dest.default_fmts, dest.dest_type, dest.target, dest.name
        FROM report_destination_links dl
        JOIN report_destinations dest ON dest.id = dl.destination_id
        WHERE dl.report_id = :rid AND dest.enabled = true
    """), {"rid": report_id})
    return [dict(r._mapping) for r in rows]


def _upsert_state(db, report_id: int, trigger_id: int,
                  last_fired_at: Optional[datetime] = None,
                  last_seen_value: Optional[float] = None) -> None:
    db.execute(text("""
        INSERT INTO report_trigger_state
            (report_id, trigger_id, last_fired_at, last_seen_value, updated_at)
        VALUES (:rid, :tid, :lfa, :lsv, now())
        ON CONFLICT (report_id, trigger_id) DO UPDATE SET
            last_fired_at = COALESCE(EXCLUDED.last_fired_at,
                                     report_trigger_state.last_fired_at),
            last_seen_value = COALESCE(EXCLUDED.last_seen_value,
                                       report_trigger_state.last_seen_value),
            updated_at = now()
    """), {"rid": report_id, "tid": trigger_id,
           "lfa": last_fired_at, "lsv": last_seen_value})


class _UnsupportedFormat(Exception):
    """Raised for a format that has no serializer yet (e.g. csv)."""


def _render_one(fmt: str, dm, ctx: dict[str, Any], default_style: dict | None = None) -> "tuple[bytes, str]":
    """Render the report context to ONE output format → (bytes, ext).

    Mirrors api/reports_config.render_definition's format dispatch so scheduled
    and on-demand renders are byte-for-byte consistent. Raises _UnsupportedFormat
    for formats with no serializer; raises a normal Exception for genuine render
    failures (e.g. pdf/html requested with no template).
    """
    page = dm.get("page_size") or "A4"
    orient = dm.get("orientation") or "portrait"
    tmpl = (dm.get("template_html") or "")
    # blocks mode: compile the block list to HTML and supply tables/charts,
    # mirroring api/reports_config.render_definition so scheduled output matches.
    mode = (dm.get("template_mode") or "html")
    blocks = dm.get("template_blocks") or None
    if mode == "blocks" and blocks:
        from app.services.report_blocks import compile_blocks, build_block_context
        tmpl = compile_blocks(blocks, page, orient, default_style)
        _bc = build_block_context(blocks, ctx.get("tags_list") or [])
        ctx["tables"] = _bc["tables"]
        ctx["charts"] = _bc["charts"]
        ctx["stats"] = _bc["stats"]
    if fmt == "pdf":
        if not tmpl.strip():
            raise ValueError("pdf requested but report has no template")
        return render_report(tmpl, ctx, page, orient), "pdf"
    if fmt == "html":
        if not tmpl.strip():
            raise ValueError("html requested but report has no template")
        return render_html(tmpl, ctx, page, orient).encode("utf-8"), "html"
    if fmt == "json":
        return to_json(build_report_data(ctx)), "json"
    if fmt == "xml":
        return to_xml(build_report_data(ctx)), "xml"
    raise _UnsupportedFormat(f"format '{fmt}' is not supported for scheduled delivery yet")


def _record(db, job: dict[str, Any], trigger_kind: str, snapshot_at: datetime,
            *, fmt: str, status: str,
            file_path: Optional[str] = None, byte_size: Optional[int] = None,
            error: Optional[str] = None) -> None:
    """Insert one report_records row — one per delivered/attempted format."""
    checksum = sha256_file(file_path) if (status == "ok" and file_path) else None
    sig = sign_digest(checksum) if checksum else None
    db.execute(text("""
        INSERT INTO report_records
            (report_id, report_name, category, trigger_id, trigger_kind,
             snapshot_at, period_start, period_end, fmt, file_path, byte_size,
             status, error, checksum,
             signature, sig_algorithm, sig_key_fingerprint, signed_at)
        VALUES (:rid, :rn, :cat, :tid, :tk, :snap, :ps, :pe, :fmt, :fp, :sz,
                :st, :err, :chk,
                :sig, :sigalg, :sigfp,
                CASE WHEN :sig IS NULL THEN NULL ELSE now() END)
    """), {"rid": job["report_id"], "rn": job["report_name"],
           "cat": job.get("category"), "tid": job.get("trigger_id"),
           "tk": trigger_kind, "snap": snapshot_at,
           "ps": job.get("_period_start"), "pe": job.get("_period_end"),
           "fmt": fmt, "fp": file_path, "sz": byte_size, "st": status,
           "err": error, "chk": checksum,
           "sig": (sig["signature"] if sig else None),
           "sigalg": (sig["algorithm"] if sig else None),
           "sigfp": (sig["key_fingerprint"] if sig else None)})


# --------------------------------------------------------------- render+deliver
def _fire(db, job: dict[str, Any], tz: ZoneInfo, snapshot_at: datetime,
          trigger_kind: str) -> None:
    """Render the report and deliver to all destinations; write report_records."""
    report_id = job["report_id"]
    report_name = job["report_name"]
    tag_ids = _report_tag_ids(db, report_id)
    dests = _destinations(db, report_id)
    if not dests:
        # Still render+record once to the default archive so misconfig is visible.
        dests = [{"fmt": None, "default_fmts": "pdf", "dest_type": "folder",
                  "target": "/var/lib/induvista/reports", "name": "Local Archive (default)"}]

    # Phase B4b: record this fire as one trigger-level job (status rolled up
    # from the per-format report_records below).
    started_at = datetime.now(tz)
    active_rev_id = None
    catastrophic = False
    cat_err: Optional[str] = None
    # Per-stage telemetry (resolve/data/render/deliver). Collection is additive
    # and the write (in finally) is wrapped so it can never break generation.
    stages: list[dict[str, Any]] = []
    _stage = "resolve"
    rnd_n = rnd_bytes = rnd_ms = rnd_err = 0
    dlv_n = dlv_bytes = dlv_ms = dlv_err = 0
    _t_resolve = time.monotonic()

    try:
        # build the definition + context, render once, deliver to each dest.
        # Phase B3b: snapshot if the report has an active revision, else live.
        dm = effective_definition(db, report_id)
        if dm is None:
            raise RuntimeError(f"report {report_id} not found")
        active_rev_id = db.execute(text(
            "SELECT active_revision_id FROM report_definitions WHERE id = :rid"),
            {"rid": report_id}).scalar()
        stages.append({"seq": 1, "stage": "resolve", "status": "ok", "n": 1,
                       "bytes": None, "ms": int((time.monotonic() - _t_resolve) * 1000),
                       "detail": (f"revision {active_rev_id}" if active_rev_id else "live")})
        _stage = "data"
        _t_data = time.monotonic()
        ctx, window = resolve_report_context(db, report_id, tz.key, snapshot_at, tag_ids)
        stages.append({"seq": 2, "stage": "data", "status": "ok", "n": len(tag_ids),
                       "bytes": None, "ms": int((time.monotonic() - _t_data) * 1000),
                       "detail": f"{len(tag_ids)} tag(s)"})
        _stage = "render"
        # Carry the computed window so _record persists it on every row.
        job["_period_start"] = window[0] if window else None
        job["_period_end"] = window[1] if window else None
        # Templates reference the report's own metadata; the context builders
        # do not set these, so inject them (mirrors the on-demand endpoint).
        ctx["report"]["name"] = dm.get("name") or report_name
        ctx["report"]["category"] = dm.get("category")
        ctx["report"]["report_type"] = dm.get("report_type")
        # Phase C: document identity (B2 fields) + sign-off provenance.
        _hdr = document_header(db, report_id)
        ctx["report"].update(_hdr["identity"])
        ctx["signoff"] = _hdr["revision"]

        stamp = snapshot_at.strftime("%Y%m%d_%H%M%S")
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in report_name)
        rendered: dict[str, tuple[bytes, str]] = {}   # fmt -> (bytes, ext), rendered once

        for d in dests:
            # Effective format set for THIS destination: the per-report override
            # (the link's fmt) wins; else the destination's own default set;
            # else pdf. Tokens normalized (lowercase, no blanks).
            override = (d.get("fmt") or "").strip()
            default = (d.get("default_fmts") or "pdf").strip()
            fmt_set = [f.strip().lower() for f in (override or default).split(",") if f.strip()] or ["pdf"]

            for fmt in fmt_set:
                # Render each format at most once across all destinations.
                try:
                    if fmt not in rendered:
                        _tr = time.monotonic()
                        rendered[fmt] = _render_one(fmt, dm, ctx, get_default_style(db))
                        rnd_ms += int((time.monotonic() - _tr) * 1000)
                        rnd_n += 1
                        rnd_bytes += len(rendered[fmt][0])
                    payload, ext = rendered[fmt]
                except _UnsupportedFormat as exc:
                    # e.g. csv — no serializer yet. Log + skip without a record,
                    # matching the on-demand endpoint (which also can't emit it).
                    log.info("report '%s': %s; skipping for dest '%s'",
                             report_name, exc, d.get("name"))
                    continue
                except Exception as exc:
                    rnd_err += 1
                    log.exception("report '%s': render %s failed", report_name, fmt)
                    _record(db, job, trigger_kind, snapshot_at, fmt=fmt,
                            status="error", error=str(exc)[:500])
                    continue

                # Deliver with the format-correct file extension.
                try:
                    _td = time.monotonic()
                    out_dir = Path(d["target"]); out_dir.mkdir(parents=True, exist_ok=True)
                    out_path = out_dir / f"{safe}_{stamp}.{ext}"
                    dtype = d.get("dest_type")
                    if dtype in ("folder", "network_drive"):
                        out_path.write_bytes(payload)
                    elif dtype == "printer":
                        out_path.write_bytes(payload)  # spool stub: write then (future) lp/IPP
                        log.info("report '%s': printer delivery stubbed (wrote %s)",
                                 report_name, out_path)
                    else:
                        log.warning("report '%s': unknown dest_type '%s'", report_name, dtype)
                        _record(db, job, trigger_kind, snapshot_at, fmt=fmt,
                                status="error", error=f"unknown dest_type '{dtype}'")
                        continue
                    dlv_ms += int((time.monotonic() - _td) * 1000)
                    dlv_n += 1
                    dlv_bytes += len(payload)
                except Exception as exc:
                    dlv_err += 1
                    log.exception("report '%s': deliver %s to '%s' failed",
                                  report_name, fmt, d.get("name"))
                    _record(db, job, trigger_kind, snapshot_at, fmt=fmt,
                            status="error", error=str(exc)[:500])
                    continue

                _record(db, job, trigger_kind, snapshot_at, fmt=fmt, status="ok",
                        file_path=str(out_path), byte_size=len(payload))
                log.info("report '%s' fired (%s) -> %s [%s] (%d bytes)",
                         report_name, trigger_kind, out_path, fmt, len(payload))

        stages.append({"seq": 3, "stage": "render",
                       "status": ("ok" if not rnd_err else ("partial" if rnd_n else "error")),
                       "n": rnd_n, "bytes": (rnd_bytes or None), "ms": (rnd_ms or None),
                       "detail": (f"{rnd_err} render error(s)" if rnd_err else None)})
        stages.append({"seq": 4, "stage": "deliver",
                       "status": ("ok" if not dlv_err else ("partial" if dlv_n else "error")),
                       "n": dlv_n, "bytes": (dlv_bytes or None), "ms": (dlv_ms or None),
                       "detail": (f"{dlv_err} deliver error(s)" if dlv_err else None)})

    except Exception as e:
        log.exception("report '%s' render/deliver failed", report_name)
        catastrophic = True
        cat_err = str(e)[:500]
        _seq = {"resolve": 1, "data": 2, "render": 3, "deliver": 4}.get(_stage, 0)
        stages.append({"seq": _seq, "stage": _stage, "status": "error",
                       "n": 0, "bytes": None, "ms": None, "detail": cat_err})
        db.execute(text("""
            INSERT INTO report_records
                (report_id, report_name, category, trigger_id, trigger_kind,
                 snapshot_at, period_start, period_end, fmt, status, error)
            VALUES (:rid, :rn, :cat, :tid, :tk, :snap, :ps, :pe, 'pdf', 'error', :err)
        """), {"rid": report_id, "rn": report_name, "cat": job.get("category"),
               "tid": job["trigger_id"], "tk": trigger_kind,
               "snap": snapshot_at, "ps": job.get("_period_start"),
               "pe": job.get("_period_end"), "err": str(e)[:500]})
    finally:
        # Roll up this fire's per-format records into one job row. Counts come
        # from the report_records just written (same transaction), matched by
        # (report_id, snapshot_at) which uniquely identifies this fire.
        rows = db.execute(text(
            "SELECT status, count(*) AS n FROM report_records "
            "WHERE report_id = :rid AND snapshot_at = :snap GROUP BY status"
        ), {"rid": report_id, "snap": snapshot_at}).mappings().all()
        n_ok = sum(r["n"] for r in rows if r["status"] == "ok")
        n_err = sum(r["n"] for r in rows if r["status"] == "error")
        if n_ok and not n_err and not catastrophic:
            job_status = "succeeded"
        elif n_ok:
            job_status = "partial"
        else:
            job_status = "failed"
        fmt_rows = db.execute(text(
            "SELECT DISTINCT fmt FROM report_records "
            "WHERE report_id = :rid AND snapshot_at = :snap"
        ), {"rid": report_id, "snap": snapshot_at}).all()
        fmts = ",".join(sorted(f[0] for f in fmt_rows if f[0])) or None
        job_id = record_job(db, report_id=report_id, report_name=report_name,
                   trigger_kind=trigger_kind, revision_id=active_rev_id, formats=fmts,
                   status=job_status, snapshot_at=snapshot_at,
                   period_start=job.get("_period_start"),
                   period_end=job.get("_period_end"),
                   error=(cat_err if catastrophic else None),
                   started_at=started_at, finished_at=datetime.now(tz))
        try:
            from app.services.report_jobs import record_stages
            record_stages(db, job_id, stages)
        except Exception:
            log.exception("report '%s': failed to record stage telemetry", report_name)


# ------------------------------------------------------------------------- loop
def _tick(db, tz: ZoneInfo) -> int:
    now = datetime.now(tz)
    fired = 0
    for job in _load_jobs(db):
        try:
            if job["trigger_type"] == "timed":
                due = due_instant(job, now, job.get("last_fired_at"))
                if due is None:
                    continue
                lfa = job.get("last_fired_at")
                if lfa is not None and due <= lfa:
                    continue  # already fired this instant
                # optional stale-catchup guard
                if MAX_CATCHUP_MIN > 0 and job.get("run_at") is None:
                    age_min = (now - due).total_seconds() / 60.0
                    if age_min > MAX_CATCHUP_MIN:
                        # Missed-report detection: a scheduled occurrence came due
                        # while the scheduler was down/behind and is now too stale to
                        # run. Record it as a 'missed' job so it shows in the run
                        # history (GET /jobs) — but do NOT generate or backfill it.
                        log.warning("report '%s': MISSED due instant %s (%.0fm old > %.0fm); recording, not generating",
                                    job["report_name"], due, age_min, MAX_CATCHUP_MIN)
                        try:
                            record_job(db, report_id=job["report_id"],
                                       report_name=job["report_name"],
                                       trigger_kind="timed", revision_id=None,
                                       formats=None, status="missed", snapshot_at=due,
                                       period_start=None, period_end=None,
                                       error=(f"Missed: due {due.isoformat()} was "
                                              f"{age_min:.0f}m stale (> {MAX_CATCHUP_MIN:.0f}m "
                                              f"catch-up window); not generated."),
                                       started_at=None, finished_at=None)
                        except Exception:
                            log.exception("report '%s': failed to record missed job",
                                          job["report_name"])
                        _upsert_state(db, job["report_id"], job["trigger_id"],
                                      last_fired_at=due)
                        db.commit()
                        continue
                _fire(db, job, tz, snapshot_at=due, trigger_kind="timed")
                _upsert_state(db, job["report_id"], job["trigger_id"],
                              last_fired_at=due)
                db.commit()
                fired += 1

            elif job["trigger_type"] == "tag":
                tag_id = job.get("tag_id")
                if not tag_id:
                    continue
                cur = _latest_value(db, tag_id)
                last = job.get("last_seen_value")
                if tag_condition_fires(job, last, cur):
                    _fire(db, job, tz, snapshot_at=now, trigger_kind="tag")
                    fired += 1
                # always record the latest value so edges are detected next tick
                _upsert_state(db, job["report_id"], job["trigger_id"],
                              last_seen_value=cur)
                db.commit()
        except Exception:
            log.exception("trigger handling failed for report %s trigger %s",
                          job.get("report_id"), job.get("trigger_id"))
            db.rollback()
    return fired


def _resolve_tz() -> ZoneInfo:
    """Current plant timezone (DB-backed, 60s-cached) with UTC fallback."""
    try:
        return ZoneInfo(get_app_timezone())
    except Exception:
        return ZoneInfo("UTC")


def run() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not ENABLED:
        log.info("report_scheduler disabled (ENABLE_REPORT_SCHEDULER=false); idling.")
        # stay alive so the container doesn't crash-loop, but do nothing
        _install_sig_handlers()
        while not _should_stop:
            _responsive_sleep(60)
        return

    _install_sig_handlers()
    log.info("report_scheduler starting (tick=%.0fs, tz=%s, max_catchup=%.0fm)",
             TICK_SEC, get_app_timezone(), MAX_CATCHUP_MIN)

    if WARMUP_SEC > 0:
        _responsive_sleep(WARMUP_SEC)
        if _should_stop:
            return

    cycles = 0
    while not _should_stop:
        cycle_start = time.monotonic()
        try:
            with SessionLocal() as db:
                n = _tick(db, _resolve_tz())
                if n:
                    log.info("tick fired %d report(s)", n)
        except Exception:
            log.exception("scheduler cycle failed")
        cycles += 1
        elapsed = time.monotonic() - cycle_start
        if elapsed < TICK_SEC:
            _responsive_sleep(TICK_SEC - elapsed)

    log.info("report_scheduler: stopped cleanly after %d cycles", cycles)


if __name__ == "__main__":
    try:
        run()
    except Exception:
        log.exception("report_scheduler crashed")
        sys.exit(1)
