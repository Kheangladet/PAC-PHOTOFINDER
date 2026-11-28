"""FastAPI routes for Safe Delete, Trash (soft delete & restore), Auto-Purge, and Admin Role Security."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import auth_service
import class_service
import delete_service


class TrashSelectedIn(BaseModel):
    photo_ids: list[int]


class TrashClassIn(BaseModel):
    remove_class: bool = False


class RestoreTrashIn(BaseModel):
    photo_ids: list[int] | None = None
    restore_all: bool = False


class ConfirmDeleteAllIn(BaseModel):
    confirm: str = ""
    include_originals: bool = True
    danger_pin: str = ""


class PurgeSelectedIn(BaseModel):
    photo_ids: list[int]
    confirm: str = ""
    include_originals: bool = True
    danger_pin: str = ""


class RoleSwitchIn(BaseModel):
    role: str
    password: str = ""


def resolve_request_actor(request: Request) -> tuple[str, str]:
    """Return (username, role) strictly from server-authenticated session state."""
    pac_user = getattr(request.state, "pac_user", None)
    if pac_user:
        return str(pac_user.get("username") or "user"), str(pac_user.get("role") or "viewer")
    state_actor = getattr(request.state, "pac_actor", None)
    if state_actor:
        return state_actor
    return "anonymous", "viewer"


def _require_admin(request: Request) -> tuple[str, str] | JSONResponse:
    username, role = resolve_request_actor(request)
    if role != "admin":
        return JSONResponse({"status": "error", "detail": "Admin role required"}, status_code=403)
    return username, role


def create_delete_router(
    get_db_path: Callable[[], Path],
    get_organized_dir: Callable[[], Path],
    get_raw_dir: Callable[[], Path],
    get_thumb_dir: Callable[[], Path],
    get_debug_dir: Callable[[], Path],
    delete_manager: delete_service.DeleteJobManager,
    write_audit_fn: Any,
) -> APIRouter:
    router = APIRouter()

    # ---------------- Role / User ----------------

    @router.get("/api/auth/me")
    def api_auth_me(request: Request):
        user = getattr(request.state, "pac_user", None)
        if user:
            return JSONResponse(
                {
                    "id": user.get("id"),
                    "username": user.get("username"),
                    "role": user.get("role"),
                    "is_admin": user.get("role") == "admin",
                    "can_edit": user.get("role") in ("admin", "editor"),
                    "must_change_password": bool(user.get("must_change_password", False)),
                    "csrf_token": user.get("csrf_token", ""),
                },
                headers={"Cache-Control": "no-store"},
            )
        username, role = resolve_request_actor(request)
        return JSONResponse({"username": username, "role": role, "is_admin": role == "admin"})

    @router.post("/api/auth/role")
    def api_switch_role(request: Request, body: RoleSwitchIn):
        return JSONResponse(
            {"status": "error", "detail": "Client-side role switching is disabled; use user accounts."},
            status_code=403,
        )

    # ---------------- Audit Log Viewer ----------------

    @router.get("/api/audit-log")
    def api_audit_log(request: Request, limit: int = 100):
        auth = _require_admin(request)
        if isinstance(auth, JSONResponse):
            return auth
        conn = sqlite3.connect(str(get_db_path()), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT id, ts, action, query_id, query_name, result_count, detail, COALESCE(actor, '') AS actor "
                "FROM audit_log ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
            return JSONResponse({"logs": [dict(r) for r in rows]})
        finally:
            conn.close()

    # ---------------- Delete Summary & Soft Trash ----------------

    @router.get("/api/delete/summary")
    def api_delete_summary(scope: str = "all", class_id: int | None = None, photo_ids: str = ""):
        ids = [int(x) for x in photo_ids.split(",") if x.strip().isdigit()] if photo_ids else None
        summary = delete_service.get_delete_summary(
            get_db_path(), scope=scope, class_id=class_id, photo_ids=ids
        )
        return JSONResponse(summary)

    @router.post("/api/photos/trash-selected")
    def api_trash_selected(request: Request, body: TrashSelectedIn):
        actor, _ = resolve_request_actor(request)
        if not body.photo_ids:
            return JSONResponse({"status": "error", "detail": "No photos selected"}, status_code=400)
        res = delete_service.soft_delete_photos(
            get_db_path(),
            photo_ids=body.photo_ids,
            actor=actor,
            write_audit_fn=write_audit_fn,
        )
        return JSONResponse({"status": "ok", **res})

    @router.post("/api/classes/{class_id}/trash")
    def api_trash_class(request: Request, class_id: int, body: TrashClassIn | None = None):
        actor, _ = resolve_request_actor(request)
        res = delete_service.soft_delete_photos(
            get_db_path(),
            class_id=class_id,
            actor=actor,
            remove_empty_class=bool(body and body.remove_class),
            write_audit_fn=write_audit_fn,
        )
        return JSONResponse({"status": "ok", **res})

    # ---------------- Admin-only Delete All (Backup + Trash) ----------------

    @router.post("/api/photos/delete-all")
    def api_delete_all(request: Request, body: ConfirmDeleteAllIn):
        auth = _require_admin(request)
        if isinstance(auth, JSONResponse):
            return auth
        actor, _ = auth
        db_path = get_db_path()
        summary = delete_service.get_delete_summary(db_path, scope="all")
        try:
            auth_service.verify_danger_pin_if_enabled(db_path, body.danger_pin)
            delete_service.verify_typed_confirmation(body.confirm, summary["photo_count"])
        except PermissionError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

        try:
            state = delete_manager.start_delete_all_to_trash(
                actor=actor,
                include_originals_in_backup=body.include_originals,
            )
            return JSONResponse({"status": "ok", "summary": summary, "job_status": state.get("status", "running"), **{k: v for k, v in state.items() if k != "status"}})
        except RuntimeError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=409)
        except Exception as exc:
            return JSONResponse({"status": "error", "detail": f"Backup/Delete blocked: {exc}"}, status_code=500)

    # ---------------- Trash Listing, Restore, Permanent Purge ----------------

    @router.get("/api/trash")
    def api_list_trash(q: str = "", limit: int = 60, offset: int = 0):
        db_path = get_db_path()
        delete_service.purge_expired_trash(
            db_path=db_path,
            organized_dir=get_organized_dir(),
            raw_dir=get_raw_dir(),
            thumb_dir=get_thumb_dir(),
            debug_dir=get_debug_dir(),
            write_audit_fn=write_audit_fn,
        )
        return JSONResponse(delete_service.list_trash(db_path, q=q, limit=limit, offset=offset))

    @router.post("/api/trash/restore")
    def api_restore_trash(request: Request, body: RestoreTrashIn):
        actor, _ = resolve_request_actor(request)
        res = delete_service.restore_from_trash(
            db_path=get_db_path(),
            photo_ids=body.photo_ids,
            restore_all=body.restore_all,
            actor=actor,
            write_audit_fn=write_audit_fn,
        )
        return JSONResponse({"status": "ok", **res})

    @router.post("/api/trash/purge-expired")
    def api_purge_expired(request: Request, retention_days: int | None = None):
        auth = _require_admin(request)
        if isinstance(auth, JSONResponse):
            return auth
        res = delete_service.purge_expired_trash(
            db_path=get_db_path(),
            organized_dir=get_organized_dir(),
            raw_dir=get_raw_dir(),
            thumb_dir=get_thumb_dir(),
            debug_dir=get_debug_dir(),
            retention_days=retention_days,
            write_audit_fn=write_audit_fn,
        )
        return JSONResponse({"status": "ok", **res})

    @router.post("/api/trash/purge-selected")
    def api_purge_selected(request: Request, body: PurgeSelectedIn):
        auth = _require_admin(request)
        if isinstance(auth, JSONResponse):
            return auth
        actor, _ = auth
        if not body.photo_ids:
            return JSONResponse({"status": "error", "detail": "No photos selected"}, status_code=400)
        db_path = get_db_path()
        try:
            auth_service.verify_danger_pin_if_enabled(db_path, body.danger_pin)
            delete_service.verify_typed_confirmation(body.confirm, len(body.photo_ids))
        except PermissionError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

        try:
            state = delete_manager.start_empty_trash_permanent(
                actor=actor,
                photo_ids=body.photo_ids,
                include_originals_in_backup=body.include_originals,
            )
            return JSONResponse({"status": "ok", "job_status": state.get("status", "running"), **{k: v for k, v in state.items() if k != "status"}})
        except RuntimeError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=409)
        except Exception as exc:
            return JSONResponse({"status": "error", "detail": f"Backup/Purge blocked: {exc}"}, status_code=500)

    @router.delete("/api/trash/{photo_id}")
    def api_purge_single_trash(request: Request, photo_id: int, confirm: str = "DELETE"):
        auth = _require_admin(request)
        if isinstance(auth, JSONResponse):
            return auth
        actor, _ = auth
        try:
            delete_service.verify_typed_confirmation(confirm, 1)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

        db_path = get_db_path()
        conn = delete_service._connect(db_path)
        try:
            rows = conn.execute(
                """
                SELECT p.*, COALESCE(NULLIF(p.deleted_class_name, ''), c.name, 'Unassigned') AS orig_class
                FROM photos p LEFT JOIN classes c ON c.id = p.class_id
                WHERE p.id = ? AND COALESCE(p.deleted_at, '') != ''
                """,
                (photo_id,),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return JSONResponse({"status": "error", "detail": "Photo not found in Trash"}, status_code=404)

        res = delete_service.purge_photos_sync(
            db_path=db_path,
            organized_dir=get_organized_dir(),
            raw_dir=get_raw_dir(),
            thumb_dir=get_thumb_dir(),
            debug_dir=get_debug_dir(),
            rows=rows,
            actor=actor,
            audit_action="purge_trash_single",
            write_audit_fn=write_audit_fn,
        )
        return JSONResponse({"status": "ok", **res})

    @router.post("/api/trash/empty")
    def api_empty_trash(request: Request, body: ConfirmDeleteAllIn):
        auth = _require_admin(request)
        if isinstance(auth, JSONResponse):
            return auth
        actor, _ = auth
        db_path = get_db_path()
        summary = delete_service.get_delete_summary(db_path, scope="trash")
        try:
            auth_service.verify_danger_pin_if_enabled(db_path, body.danger_pin)
            delete_service.verify_typed_confirmation(body.confirm, summary["photo_count"])
        except PermissionError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

        try:
            state = delete_manager.start_empty_trash_permanent(
                actor=actor,
                photo_ids=None,
                include_originals_in_backup=body.include_originals,
            )
            return JSONResponse({"status": "ok", "summary": summary, "job_status": state.get("status", "running"), **{k: v for k, v in state.items() if k != "status"}})
        except RuntimeError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=409)
        except Exception as exc:
            return JSONResponse({"status": "error", "detail": f"Backup/Purge blocked: {exc}"}, status_code=500)

    @router.get("/api/delete/progress")
    def api_delete_progress():
        return JSONResponse(delete_manager.get_progress())

    @router.post("/api/delete/cancel")
    def api_delete_cancel(request: Request):
        auth = _require_admin(request)
        if isinstance(auth, JSONResponse):
            return auth
        return JSONResponse(delete_manager.cancel())

    return router
