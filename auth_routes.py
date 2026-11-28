"""FastAPI routes for authentication, first-time setup, sessions, user management, and danger PIN."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import auth_service


class SetupAdminIn(BaseModel):
    username: str
    password: str
    confirm_password: str


class LoginIn(BaseModel):
    username: str
    password: str
    remember_me: bool = False


class ChangePasswordIn(BaseModel):
    current_password: str
    new_password: str


class UserCreateIn(BaseModel):
    username: str
    password: str
    role: str = "viewer"


class UserUpdateIn(BaseModel):
    role: str | None = None
    is_active: bool | None = None


class ResetPasswordIn(BaseModel):
    new_password: str


class DangerPinIn(BaseModel):
    enabled: bool
    pin: str = ""


def _is_https(request: Request) -> bool:
    xf = request.headers.get("x-forwarded-proto", "").lower()
    return request.url.scheme == "https" or xf == "https"


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if fwd:
        return fwd
    return request.client.host if request.client else ""


def create_auth_router(
    get_db_path: Callable[[], Path],
    write_audit_fn: Any,
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/auth/status")
    def api_auth_status(request: Request):
        db = get_db_path()
        setup_needed = auth_service.needs_setup(db)
        user = getattr(request.state, "pac_user", None)
        if not user:
            return JSONResponse(
                {
                    "authenticated": False,
                    "needs_setup": setup_needed,
                },
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(
            {
                "authenticated": True,
                "needs_setup": False,
                "id": user["id"],
                "username": user["username"],
                "role": user["role"],
                "is_admin": user["role"] == "admin",
                "can_edit": user["role"] in ("admin", "editor"),
                "must_change_password": bool(user.get("must_change_password", False)),
                "csrf_token": user.get("csrf_token", ""),
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/api/auth/setup")
    def api_auth_setup(request: Request, body: SetupAdminIn):
        db = get_db_path()
        try:
            user = auth_service.create_first_admin(db, body.username, body.password, body.confirm_password)
        except PermissionError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

        sess = auth_service.create_session(
            db,
            user_id=user["id"],
            remember_me=False,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("user-agent", ""),
        )
        write_audit_fn(db, "setup_admin", query_name=user["username"], detail="role=admin", actor=user["username"])
        resp = JSONResponse(
            {
                "status": "ok",
                "authenticated": True,
                "username": user["username"],
                "role": user["role"],
                "csrf_token": sess["csrf_token"],
            },
            headers={"Cache-Control": "no-store"},
        )
        resp.set_cookie(
            auth_service.SESSION_COOKIE_NAME,
            sess["raw_token"],
            httponly=True,
            samesite="lax",
            secure=_is_https(request),
            max_age=sess["max_age"],
            path="/",
        )
        return resp

    @router.post("/api/auth/login")
    def api_auth_login(request: Request, body: LoginIn):
        db = get_db_path()
        if auth_service.needs_setup(db):
            return JSONResponse({"status": "error", "detail": "Create the admin account first."}, status_code=400)
        ip = _client_ip(request)
        try:
            user = auth_service.authenticate_user(db, body.username, body.password, client_ip=ip)
        except PermissionError as exc:
            write_audit_fn(db, "login_locked", query_name=body.username.strip()[:40], detail=f"ip={ip}", actor=body.username.strip()[:40])
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=429, headers={"Cache-Control": "no-store"})
        except ValueError as exc:
            write_audit_fn(db, "login_failed", query_name=body.username.strip()[:40], detail=f"ip={ip}", actor=body.username.strip()[:40])
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=401, headers={"Cache-Control": "no-store"})

        sess = auth_service.create_session(
            db,
            user_id=user["id"],
            remember_me=body.remember_me,
            ip_address=ip,
            user_agent=request.headers.get("user-agent", ""),
        )
        write_audit_fn(
            db,
            "login_success",
            query_name=user["username"],
            detail=f"role={user['role']}, remember={int(body.remember_me)}, ip={ip}",
            actor=user["username"],
        )
        resp = JSONResponse(
            {
                "status": "ok",
                "authenticated": True,
                "id": user["id"],
                "username": user["username"],
                "role": user["role"],
                "is_admin": user["role"] == "admin",
                "can_edit": user["role"] in ("admin", "editor"),
                "must_change_password": user["must_change_password"],
                "csrf_token": sess["csrf_token"],
            },
            headers={"Cache-Control": "no-store"},
        )
        resp.set_cookie(
            auth_service.SESSION_COOKIE_NAME,
            sess["raw_token"],
            httponly=True,
            samesite="lax",
            secure=_is_https(request),
            max_age=sess["max_age"],
            path="/",
        )
        return resp

    @router.post("/api/auth/logout")
    def api_auth_logout(request: Request):
        db = get_db_path()
        user = getattr(request.state, "pac_user", None)
        raw_tok = request.cookies.get(auth_service.SESSION_COOKIE_NAME)
        auth_service.delete_session(db, raw_tok)
        if user:
            write_audit_fn(db, "logout", query_name=user["username"], actor=user["username"])
        resp = JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})
        resp.delete_cookie(auth_service.SESSION_COOKIE_NAME, path="/")
        return resp

    @router.post("/api/auth/logout-all")
    def api_auth_logout_all(request: Request):
        db = get_db_path()
        user = getattr(request.state, "pac_user", None)
        if not user or not user.get("id"):
            return JSONResponse({"status": "error", "detail": "Authentication required"}, status_code=401)
        revoked = auth_service.revoke_user_sessions(db, user["id"])
        write_audit_fn(db, "logout_all", query_name=user["username"], result_count=revoked, actor=user["username"])
        resp = JSONResponse({"status": "ok", "revoked": revoked}, headers={"Cache-Control": "no-store"})
        resp.delete_cookie(auth_service.SESSION_COOKIE_NAME, path="/")
        return resp

    @router.post("/api/auth/change-password")
    def api_auth_change_password(request: Request, body: ChangePasswordIn):
        db = get_db_path()
        user = getattr(request.state, "pac_user", None)
        if not user or not user.get("id"):
            return JSONResponse({"status": "error", "detail": "Authentication required"}, status_code=401)
        try:
            auth_service.change_own_password(db, user["id"], body.current_password, body.new_password)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)
        write_audit_fn(db, "password_changed", query_name=user["username"], actor=user["username"])
        return JSONResponse({"status": "ok", "must_change_password": False})

    # ---------------- Admin User Management ----------------

    @router.get("/api/users")
    def api_list_users():
        return JSONResponse({"users": auth_service.list_users(get_db_path())})

    @router.post("/api/users")
    def api_create_user(request: Request, body: UserCreateIn):
        db = get_db_path()
        actor = getattr(request.state, "pac_user", {}).get("username", "admin")
        try:
            u = auth_service.create_user(db, body.username, body.password, body.role)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)
        write_audit_fn(db, "user_created", query_name=u["username"], detail=f"role={u['role']}", actor=actor)
        return JSONResponse({"status": "ok", "user": u})

    @router.put("/api/users/{user_id}")
    def api_update_user(user_id: int, request: Request, body: UserUpdateIn):
        db = get_db_path()
        actor_u = getattr(request.state, "pac_user", {})
        actor_id = int(actor_u.get("id") or 0)
        actor_name = str(actor_u.get("username") or "admin")
        try:
            u = auth_service.update_user(db, user_id, actor_id, role=body.role, is_active=body.is_active)
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)
        write_audit_fn(
            db,
            "user_updated",
            query_id=str(user_id),
            query_name=u["username"],
            detail=f"role={u['role']}, active={int(u['is_active'])}",
            actor=actor_name,
        )
        return JSONResponse({"status": "ok", "user": u})

    @router.post("/api/users/{user_id}/reset-password")
    def api_reset_password(user_id: int, request: Request, body: ResetPasswordIn):
        db = get_db_path()
        actor_name = str(getattr(request.state, "pac_user", {}).get("username") or "admin")
        try:
            res = auth_service.admin_reset_password(db, user_id, body.new_password)
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)
        write_audit_fn(db, "password_reset", query_id=str(user_id), query_name=res["username"], actor=actor_name)
        return JSONResponse({"status": "ok", **res})

    @router.post("/api/users/{user_id}/revoke-sessions")
    def api_revoke_user_sessions(user_id: int, request: Request):
        db = get_db_path()
        actor_name = str(getattr(request.state, "pac_user", {}).get("username") or "admin")
        cnt = auth_service.revoke_user_sessions(db, user_id)
        write_audit_fn(db, "user_sessions_revoked", query_id=str(user_id), result_count=cnt, actor=actor_name)
        return JSONResponse({"status": "ok", "revoked": cnt})

    # ---------------- Admin Danger Action Second Password (PIN) ----------------

    @router.post("/api/settings/danger-pin")
    def api_set_danger_pin(request: Request, body: DangerPinIn):
        db = get_db_path()
        actor_name = str(getattr(request.state, "pac_user", {}).get("username") or "admin")
        try:
            auth_service.set_danger_pin(db, body.enabled, body.pin)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)
        write_audit_fn(db, "danger_pin_updated", detail=f"enabled={int(body.enabled)}", actor=actor_name)
        return JSONResponse({"status": "ok", "danger_pin_enabled": bool(body.enabled)})

    return router
