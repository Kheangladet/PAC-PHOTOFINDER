"""Authentication, bcrypt password hashing, sessions, CSRF, lockout, and role enforcement."""

from __future__ import annotations

import datetime
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any

import bcrypt

logger = logging.getLogger("pac-photofinder.auth")

SESSION_COOKIE_NAME = "pac_session"
VALID_ROLES = ("admin", "editor", "viewer")
SESSION_HOURS_DEFAULT = 8
SESSION_DAYS_REMEMBER = 30
MAX_FAILS_BEFORE_LOCK = 5
BASE_LOCKOUT_SECONDS = 300  # 5 minutes
MAX_LOCKOUT_SECONDS = 3600  # 60 minutes

# Pre-computed dummy hash so missing usernames still spend equal bcrypt verification time
_DUMMY_HASH = bcrypt.hashpw(b"pac-timing-guard-dummy-secret", bcrypt.gensalt(rounds=12)).decode("ascii")


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _utc_iso(dt: datetime.datetime | None = None) -> str:
    return (dt or _utc_now()).isoformat(timespec="seconds")


def _parse_iso(val: str) -> datetime.datetime | None:
    if not val:
        return None
    try:
        dt = datetime.datetime.fromisoformat(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except Exception:
        return None


def _connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def normalize_username(username: str) -> str:
    s = unicodedata.normalize("NFC", username or "").strip()
    return re.sub(r"\s+", " ", s).casefold()


def clean_username_display(username: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", username or "").strip())


def hash_password(password: str) -> str:
    if not password or len(password) < 4:
        raise ValueError("Password must be at least 4 characters.")
    if len(password.encode("utf-8")) > 72:
        # Hash long passwords safely with SHA-256 pre-digest (UTF-8 safe for bcrypt 72-byte limit)
        digest = hashlib.sha256(password.encode("utf-8")).hexdigest().encode("ascii")
        return bcrypt.hashpw(digest, bcrypt.gensalt(rounds=12)).decode("ascii")
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


def verify_password(password: str, stored_hash: str) -> bool:
    if not password or not stored_hash:
        bcrypt.checkpw(b"dummy", _DUMMY_HASH.encode("ascii"))
        return False
    raw = password.encode("utf-8")
    target = stored_hash.encode("ascii")
    try:
        if len(raw) > 72:
            raw = hashlib.sha256(raw).hexdigest().encode("ascii")
        return bool(bcrypt.checkpw(raw, target))
    except Exception:
        return False


def validate_password_policy(password: str, min_len: int = 8) -> None:
    if not password or len(password) < min_len:
        raise ValueError(f"Password must be at least {min_len} characters long.")


def hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def needs_setup(db_path: str | Path) -> bool:
    conn = _connect(db_path)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        return int(cnt) == 0
    finally:
        conn.close()


def create_first_admin(db_path: str | Path, username: str, password: str, confirm_password: str) -> dict[str, Any]:
    display = clean_username_display(username)
    norm = normalize_username(display)
    if not display or len(display) < 2:
        raise ValueError("Username must be at least 2 characters.")
    if password != confirm_password:
        raise ValueError("Passwords do not match.")
    validate_password_policy(password, min_len=8)
    pw_hash = hash_password(password)

    conn = _connect(db_path)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if int(cnt) > 0:
            raise PermissionError("Initial admin setup is already completed.")
        now = _utc_iso()
        cur = conn.execute(
            """
            INSERT INTO users (username, username_norm, password_hash, role, is_active, must_change_password, created_at, updated_at)
            VALUES (?, ?, ?, 'admin', 1, 0, ?, ?)
            """,
            (display, norm, pw_hash, now, now),
        )
        uid = int(cur.lastrowid)
        conn.commit()
        return {"id": uid, "username": display, "role": "admin", "is_active": True, "must_change_password": False}
    finally:
        conn.close()


def _check_lockout(conn: sqlite3.Connection, keys: list[str]) -> int:
    """Return remaining lockout seconds (>0) if any key is currently locked out, else 0."""
    now = _utc_now()
    max_wait = 0
    for k in keys:
        row = conn.execute("SELECT locked_until FROM login_attempts WHERE key = ?", (k,)).fetchone()
        if row and row["locked_until"]:
            lu = _parse_iso(str(row["locked_until"]))
            if lu and lu > now:
                wait = int((lu - now).total_seconds()) + 1
                max_wait = max(max_wait, wait)
    return max_wait


def _record_login_failure(conn: sqlite3.Connection, keys: list[str]) -> int:
    """Increment fail counters; lock for increasing 5m * 2^level upon hitting 5 failures."""
    now = _utc_now()
    locked_for = 0
    for k in keys:
        row = conn.execute(
            "SELECT fail_count, lockout_level FROM login_attempts WHERE key = ?",
            (k,),
        ).fetchone()
        fails = (int(row["fail_count"]) if row else 0) + 1
        level = int(row["lockout_level"]) if row else 0
        locked_until = ""
        if fails >= MAX_FAILS_BEFORE_LOCK:
            duration = min(MAX_LOCKOUT_SECONDS, BASE_LOCKOUT_SECONDS * (2 ** level))
            locked_until = _utc_iso(now + datetime.timedelta(seconds=duration))
            locked_for = max(locked_for, duration)
            level = min(level + 1, 6)
            fails = 0
        conn.execute(
            """
            INSERT INTO login_attempts (key, fail_count, lockout_level, locked_until, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                fail_count = excluded.fail_count,
                lockout_level = excluded.lockout_level,
                locked_until = excluded.locked_until,
                updated_at = excluded.updated_at
            """,
            (k, fails, level, locked_until, _utc_iso(now)),
        )
    conn.commit()
    return locked_for


def _clear_login_failures(conn: sqlite3.Connection, keys: list[str]) -> None:
    for k in keys:
        conn.execute("DELETE FROM login_attempts WHERE key = ?", (k,))
    conn.commit()


def authenticate_user(
    db_path: str | Path,
    username: str,
    password: str,
    client_ip: str = "",
) -> dict[str, Any]:
    """Authenticate username/password with generic error and rate lockout."""
    norm = normalize_username(username)
    ip_key = f"ip:{client_ip or 'unknown'}"
    user_key = f"user:{norm or 'empty'}"
    attempt_keys = [user_key, ip_key]

    conn = _connect(db_path)
    try:
        wait_sec = _check_lockout(conn, attempt_keys)
        if wait_sec > 0:
            mins = max(1, (wait_sec + 59) // 60)
            raise PermissionError(f"Too many failed attempts. Please wait {mins} minute(s) before trying again.")

        row = conn.execute("SELECT * FROM users WHERE username_norm = ?", (norm,)).fetchone()
        pw_ok = verify_password(password, row["password_hash"] if row is not None else "")
        if row is None or not int(row["is_active"]) or not pw_ok:
            locked_sec = _record_login_failure(conn, attempt_keys)
            if locked_sec > 0:
                mins = max(1, (locked_sec + 59) // 60)
                raise PermissionError(f"Too many failed attempts. Please wait {mins} minute(s) before trying again.")
            raise ValueError("Wrong username or password.")

        _clear_login_failures(conn, attempt_keys)
        now = _utc_iso()
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now, row["id"]))
        conn.commit()
        return {
            "id": int(row["id"]),
            "username": str(row["username"]),
            "role": str(row["role"]),
            "must_change_password": bool(row["must_change_password"]),
        }
    finally:
        conn.close()


def create_session(
    db_path: str | Path,
    user_id: int,
    remember_me: bool = False,
    ip_address: str = "",
    user_agent: str = "",
) -> dict[str, Any]:
    raw_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    ttl_seconds = (SESSION_DAYS_REMEMBER * 86400) if remember_me else (SESSION_HOURS_DEFAULT * 3600)
    now = _utc_now()
    expires_at = _utc_iso(now + datetime.timedelta(seconds=ttl_seconds))

    conn = _connect(db_path)
    try:
        conn.execute(
            "DELETE FROM user_sessions WHERE expires_at <= ?",
            (_utc_iso(now),),
        )
        conn.execute(
            """
            INSERT INTO user_sessions (
                token_hash, user_id, csrf_token, expires_at, remember_me,
                created_at, last_seen_at, ip_address, user_agent
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                hash_session_token(raw_token),
                int(user_id),
                csrf_token,
                expires_at,
                1 if remember_me else 0,
                _utc_iso(now),
                _utc_iso(now),
                (ip_address or "")[:64],
                (user_agent or "")[:200],
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "raw_token": raw_token,
        "csrf_token": csrf_token,
        "max_age": ttl_seconds,
        "expires_at": expires_at,
        "remember_me": bool(remember_me),
    }


def resolve_session(db_path: str | Path, raw_token: str | None) -> dict[str, Any] | None:
    if not raw_token:
        return None
    token_hash = hash_session_token(raw_token)
    now = _utc_now()
    conn = _connect(db_path)
    try:
        row = conn.execute(
            """
            SELECT s.token_hash, s.csrf_token, s.expires_at,
                   u.id AS user_id, u.username, u.role, u.is_active, u.must_change_password
            FROM user_sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ?
            """,
            (token_hash,),
        ).fetchone()
        if row is None:
            return None
        exp = _parse_iso(str(row["expires_at"]))
        if exp is None or exp <= now or not int(row["is_active"]):
            conn.execute("DELETE FROM user_sessions WHERE token_hash = ?", (token_hash,))
            conn.commit()
            return None
        return {
            "id": int(row["user_id"]),
            "username": str(row["username"]),
            "role": str(row["role"]),
            "must_change_password": bool(row["must_change_password"]),
            "csrf_token": str(row["csrf_token"]),
            "expires_at": str(row["expires_at"]),
        }
    finally:
        conn.close()


def delete_session(db_path: str | Path, raw_token: str | None) -> None:
    if not raw_token:
        return
    conn = _connect(db_path)
    try:
        conn.execute("DELETE FROM user_sessions WHERE token_hash = ?", (hash_session_token(raw_token),))
        conn.commit()
    finally:
        conn.close()


def revoke_user_sessions(db_path: str | Path, user_id: int) -> int:
    conn = _connect(db_path)
    try:
        cur = conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (int(user_id),))
        conn.commit()
        return int(cur.rowcount or 0)
    finally:
        conn.close()


def list_users(db_path: str | Path) -> list[dict[str, Any]]:
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT u.id, u.username, u.role, u.is_active, u.must_change_password,
                   u.created_at, u.updated_at, u.last_login_at,
                   (SELECT COUNT(*) FROM user_sessions s WHERE s.user_id = u.id) AS active_sessions
            FROM users u
            ORDER BY CASE u.role WHEN 'admin' THEN 0 WHEN 'editor' THEN 1 ELSE 2 END, u.username COLLATE NOCASE ASC
            """
        ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "username": str(r["username"]),
                "role": str(r["role"]),
                "is_active": bool(r["is_active"]),
                "must_change_password": bool(r["must_change_password"]),
                "created_at": str(r["created_at"]),
                "updated_at": str(r["updated_at"]),
                "last_login_at": str(r["last_login_at"] or ""),
                "active_sessions": int(r["active_sessions"] or 0),
            }
            for r in rows
        ]
    finally:
        conn.close()


def create_user(db_path: str | Path, username: str, password: str, role: str) -> dict[str, Any]:
    display = clean_username_display(username)
    norm = normalize_username(display)
    r = (role or "").strip().lower()
    if not display or len(display) < 2:
        raise ValueError("Username must be at least 2 characters.")
    if r not in VALID_ROLES:
        raise ValueError("Role must be admin, editor, or viewer.")
    validate_password_policy(password, min_len=8)
    pw_hash = hash_password(password)

    conn = _connect(db_path)
    try:
        if conn.execute("SELECT 1 FROM users WHERE username_norm = ?", (norm,)).fetchone() is not None:
            raise ValueError("A user with that username already exists.")
        now = _utc_iso()
        cur = conn.execute(
            """
            INSERT INTO users (username, username_norm, password_hash, role, is_active, must_change_password, created_at, updated_at)
            VALUES (?, ?, ?, ?, 1, 0, ?, ?)
            """,
            (display, norm, pw_hash, r, now, now),
        )
        conn.commit()
        return {"id": int(cur.lastrowid), "username": display, "role": r, "is_active": True, "must_change_password": False}
    finally:
        conn.close()


def update_user(
    db_path: str | Path,
    user_id: int,
    actor_user_id: int,
    role: str | None = None,
    is_active: bool | None = None,
) -> dict[str, Any]:
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if row is None:
            raise LookupError("User not found.")

        new_role = str(row["role"])
        if role is not None:
            cand = role.strip().lower()
            if cand not in VALID_ROLES:
                raise ValueError("Role must be admin, editor, or viewer.")
            new_role = cand

        new_active = bool(row["is_active"]) if is_active is None else bool(is_active)

        # Prevent removing/disabling the last active admin account
        if row["role"] == "admin" and (new_role != "admin" or not new_active):
            other_admins = conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1 AND id != ?",
                (int(user_id),),
            ).fetchone()[0]
            if int(other_admins) == 0:
                raise ValueError("Cannot demote or disable the only active admin account.")
        if int(user_id) == int(actor_user_id) and not new_active:
            raise ValueError("You cannot disable your own logged-in account.")

        now = _utc_iso()
        conn.execute(
            "UPDATE users SET role = ?, is_active = ?, updated_at = ? WHERE id = ?",
            (new_role, 1 if new_active else 0, now, int(user_id)),
        )
        if not new_active:
            conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (int(user_id),))
        conn.commit()
        return {
            "id": int(user_id),
            "username": str(row["username"]),
            "role": new_role,
            "is_active": new_active,
        }
    finally:
        conn.close()


def admin_reset_password(db_path: str | Path, user_id: int, new_password: str) -> dict[str, Any]:
    validate_password_policy(new_password, min_len=8)
    pw_hash = hash_password(new_password)
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT id, username FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if row is None:
            raise LookupError("User not found.")
        now = _utc_iso()
        conn.execute(
            "UPDATE users SET password_hash = ?, must_change_password = 1, updated_at = ? WHERE id = ?",
            (pw_hash, now, int(user_id)),
        )
        conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (int(user_id),))
        conn.commit()
        return {"id": int(row["id"]), "username": str(row["username"]), "must_change_password": True}
    finally:
        conn.close()


def change_own_password(db_path: str | Path, user_id: int, current_password: str, new_password: str) -> None:
    validate_password_policy(new_password, min_len=8)
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if row is None:
            raise LookupError("User not found.")
        if not verify_password(current_password, str(row["password_hash"])):
            raise ValueError("Current password is incorrect.")
        if current_password == new_password:
            raise ValueError("New password must differ from current password.")
        pw_hash = hash_password(new_password)
        conn.execute(
            "UPDATE users SET password_hash = ?, must_change_password = 0, updated_at = ? WHERE id = ?",
            (pw_hash, _utc_iso(), int(user_id)),
        )
        conn.commit()
    finally:
        conn.close()


def verify_danger_pin_if_enabled(db_path: str | Path, supplied_pin: str) -> None:
    """If admin danger PIN is enabled in settings, verify supplied_pin matches stored bcrypt hash."""
    conn = _connect(db_path)
    try:
        en = conn.execute("SELECT value FROM app_settings WHERE key = 'danger_pin_enabled'").fetchone()
        h = conn.execute("SELECT value FROM app_settings WHERE key = 'danger_pin_hash'").fetchone()
        enabled = bool(en and en["value"] == "1" and h and h["value"])
        pin_hash = str(h["value"]) if h else ""
    finally:
        conn.close()

    if not enabled:
        return
    if not verify_password(supplied_pin or "", pin_hash):
        raise PermissionError("Danger action second password (PIN) is required or incorrect.")


def set_danger_pin(db_path: str | Path, enabled: bool, pin: str = "") -> None:
    conn = _connect(db_path)
    try:
        now = _utc_iso()
        if enabled:
            if not pin or len(pin) < 4:
                raise ValueError("Danger PIN / second password must be at least 4 characters.")
            hashed = hash_password(pin)
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES ('danger_pin_hash', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (hashed, now),
            )
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES ('danger_pin_enabled', '1', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = '1', updated_at = excluded.updated_at",
                (now,),
            )
        else:
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES ('danger_pin_enabled', '0', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = '0', updated_at = excluded.updated_at",
                (now,),
            )
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at) VALUES ('danger_pin_hash', '', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = '', updated_at = excluded.updated_at",
                (now,),
            )
        conn.commit()
    finally:
        conn.close()


def check_role_allowed(role: str, method: str, path: str) -> bool:
    """Enforce server-side RBAC on API routes for admin / editor / viewer."""
    r = (role or "viewer").lower()
    m = method.upper()
    if r == "admin":
        return True

    # Auth endpoints available to any authenticated user (except admin-only user management)
    if path.startswith("/api/auth/"):
        return True

    if r == "editor":
        # Admin-only endpoints denied to editor
        admin_only_prefixes = (
            "/api/users",
            "/api/settings/danger-pin",
            "/api/photos/delete-all",
            "/api/trash/empty",
            "/api/trash/purge",
            "/api/restore",
            "/api/backup",
            "/api/audit-log",
        )
        if any(path.startswith(p) for p in admin_only_prefixes):
            return False
        return True

    # Viewer: read-only GET + face-match search (no mutations anywhere)
    if m in ("GET", "HEAD", "OPTIONS"):
        if path.startswith("/api/users") or path == "/api/audit-log" or path == "/api/backup":
            return False
        return True
    if m == "POST" and path == "/api/photos/match":
        return True
    return False
