"""FastAPI routes for Class management, Bulk Class Import, People summary, and Exports."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

import class_service
import delete_routes
import delete_service

MAX_ZIP_UPLOAD = 4 * 1024 * 1024 * 1024  # 4 GB default (overridable via max_zip_mb setting)
MAX_BATCH_FILE_SIZE = 100 * 1024 * 1024  # 100 MB per individual image


class FolderPreviewIn(BaseModel):
    folder_path: str
    in_place: bool = False


class StartImportIn(BaseModel):
    job_id: str
    excluded_indexes: list[int] | None = None
    excluded_paths: list[str] | None = None
    auto_read: bool = False


class CancelImportIn(BaseModel):
    job_id: str | None = None
    rollback: bool = True


class ZipUploadInitIn(BaseModel):
    upload_id: str | None = None
    filename: str
    total_size: int
    class_name: str = ""
    target_class_id: int | None = None
    batch_year: str = ""
    notes: str = ""
    keep_subfolders: bool | None = None


class ClassCreateIn(BaseModel):
    name: str
    notes: str = ""
    batch_year: str = ""


class ClassUpdateIn(BaseModel):
    name: str
    notes: str | None = None
    batch_year: str | None = None


class ClassMergeIn(BaseModel):
    source_class_ids: list[int]
    target_class_id: int


class MoveClassIn(BaseModel):
    target_class_id: int
    photo_ids: list[int] | None = None
    from_class_id: int | None = None


class SettingsIn(BaseModel):
    daily_read_limit: int | None = None
    in_place_import: bool | None = None
    reader_mode: str | None = None
    trash_retention_days: int | None = None
    max_zip_mb: int | None = None
    zip_keep_subfolders: bool | None = None


def create_class_router(
    get_db_path: Callable[[], Path],
    get_organized_dir: Callable[[], Path],
    get_raw_dir: Callable[[], Path],
    get_staging_dir: Callable[[], Path],
    import_manager: class_service.BulkImportManager,
    write_audit_fn: Any,
) -> APIRouter:
    router = APIRouter()

    # ---------------- Settings ----------------

    @router.get("/api/settings")
    def api_get_settings():
        db = get_db_path()
        daily_raw = class_service.get_setting(db, "daily_read_limit", "0")
        in_place_raw = class_service.get_setting(db, "in_place_import", "0")
        mode_raw = class_service.get_setting(db, "reader_mode", os.environ.get("PAC_READER_MODE", "auto"))
        ret_raw = class_service.get_setting(db, "trash_retention_days", "30")
        zip_mb_raw = class_service.get_setting(db, "max_zip_mb", "4096")
        keep_sub_raw = class_service.get_setting(db, "zip_keep_subfolders", "0")
        danger_pin_raw = class_service.get_setting(db, "danger_pin_enabled", "0")
        return JSONResponse(
            {
                "daily_read_limit": int(daily_raw or 0),
                "in_place_import": in_place_raw == "1",
                "reader_mode": mode_raw or "auto",
                "trash_retention_days": int(ret_raw or 30),
                "max_zip_mb": int(zip_mb_raw or 4096),
                "zip_keep_subfolders": keep_sub_raw == "1",
                "danger_pin_enabled": danger_pin_raw == "1",
            }
        )

    @router.post("/api/settings")
    def api_save_settings(request: Request, body: SettingsIn):
        db = get_db_path()
        if body.trash_retention_days is not None:
            _, role = delete_routes.resolve_request_actor(request)
            if role != "admin":
                return JSONResponse({"status": "error", "detail": "Admin role required"}, status_code=403)
            class_service.set_setting(db, "trash_retention_days", str(max(0, int(body.trash_retention_days))))
        if body.max_zip_mb is not None:
            _, role = delete_routes.resolve_request_actor(request)
            if role != "admin":
                return JSONResponse({"status": "error", "detail": "Admin role required"}, status_code=403)
            class_service.set_setting(db, "max_zip_mb", str(max(10, min(int(body.max_zip_mb), 65536))))
        if body.zip_keep_subfolders is not None:
            class_service.set_setting(db, "zip_keep_subfolders", "1" if body.zip_keep_subfolders else "0")
        if body.daily_read_limit is not None:
            class_service.set_setting(db, "daily_read_limit", str(max(0, int(body.daily_read_limit))))
        if body.in_place_import is not None:
            class_service.set_setting(db, "in_place_import", "1" if body.in_place_import else "0")
        if body.reader_mode is not None:
            mode = body.reader_mode.strip().lower()
            if mode not in ("auto", "claude", "offline"):
                return JSONResponse({"status": "error", "detail": "Invalid reader_mode"}, status_code=400)
            class_service.set_setting(db, "reader_mode", mode)
        write_audit_fn(db, "update_settings", detail="updated class/reader/trash settings")
        return api_get_settings()

    # ---------------- Classes CRUD & Move ----------------

    @router.get("/api/classes")
    def api_list_classes(q: str = ""):
        classes = class_service.list_classes_with_counts(get_db_path(), query=q)
        return JSONResponse({"classes": classes})

    @router.get("/api/classes/check-name")
    def api_check_class_name(name: str = ""):
        return JSONResponse(class_service.check_class_name_exists(get_db_path(), name))

    @router.post("/api/classes")
    def api_create_class(body: ClassCreateIn):
        db = get_db_path()
        try:
            cls = class_service.create_class(db, body.name, body.notes, batch_year=body.batch_year)
            write_audit_fn(db, "create_class", query_name=cls["name"])
            return JSONResponse({"status": "ok", "class": cls})
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

    @router.put("/api/classes/{class_id}")
    def api_rename_class(class_id: int, body: ClassUpdateIn):
        db = get_db_path()
        try:
            cls = class_service.rename_class(db, class_id, body.name, body.notes, batch_year=body.batch_year)
            write_audit_fn(db, "rename_class", query_id=str(class_id), query_name=cls["name"])
            return JSONResponse({"status": "ok", "class": cls})
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

    @router.post("/api/classes/merge")
    def api_merge_classes(body: ClassMergeIn):
        db = get_db_path()
        try:
            res = class_service.merge_classes(db, body.source_class_ids, body.target_class_id)
            write_audit_fn(
                db,
                "merge_classes",
                query_id=str(body.target_class_id),
                query_name=res["target_class_name"],
                result_count=res["moved_photos"],
                detail=f"merged={','.join(res['merged_classes'])}",
            )
            return JSONResponse({"status": "ok", **res})
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

    @router.delete("/api/classes/{class_id}")
    def api_delete_class(class_id: int):
        db = get_db_path()
        try:
            res = class_service.delete_class_to_unassigned(db, class_id)
            write_audit_fn(
                db,
                "delete_class",
                query_id=str(class_id),
                query_name=res["deleted_class_name"],
                result_count=res["moved_to_unassigned"],
                detail="moved_photos_to_unassigned=1",
            )
            return JSONResponse({"status": "ok", **res})
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

    @router.post("/api/photos/move-class")
    def api_move_photos_class(body: MoveClassIn):
        db = get_db_path()
        try:
            res = class_service.move_photos_to_class(
                db,
                target_class_id=body.target_class_id,
                photo_ids=body.photo_ids,
                from_class_id=body.from_class_id,
            )
            write_audit_fn(
                db,
                "move_photos_class",
                query_id=str(body.target_class_id),
                query_name=res["target_class_name"],
                result_count=res["moved_count"],
                detail=f"photo_ids={len(body.photo_ids) if body.photo_ids else 'all_from_' + str(body.from_class_id)}",
            )
            return JSONResponse({"status": "ok", **res})
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

    # ---------------- Bulk Import by Class ----------------

    @router.post("/api/import-class/folder/preview")
    def api_import_folder_preview(body: FolderPreviewIn):
        try:
            preview = class_service.preview_folder_import(
                db_path=get_db_path(),
                staging_root=get_staging_dir(),
                folder_path=body.folder_path,
                in_place=body.in_place,
            )
            return JSONResponse({"status": "ok", **preview})
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

    @router.post("/api/upload-zip/init")
    def api_zip_upload_init(body: ZipUploadInitIn):
        try:
            res = class_service.init_chunked_zip_upload(
                db_path=get_db_path(),
                staging_root=get_staging_dir(),
                filename=body.filename,
                total_size=body.total_size,
                class_name=body.class_name,
                target_class_id=body.target_class_id,
                batch_year=body.batch_year,
                notes=body.notes,
                keep_subfolders=body.keep_subfolders,
                upload_id=body.upload_id,
            )
            return JSONResponse({"status": "ok", **res})
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

    @router.post("/api/upload-zip/chunk/{upload_id}")
    async def api_zip_upload_chunk(upload_id: str, request: Request, offset: int = 0):
        chunk = await request.body()
        try:
            res = class_service.append_zip_chunk(
                db_path=get_db_path(),
                staging_root=get_staging_dir(),
                upload_id=upload_id,
                offset=offset,
                chunk_bytes=chunk,
            )
            return JSONResponse({"status": "ok", **res})
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

    @router.delete("/api/upload-zip/{upload_id}")
    def api_zip_upload_cancel(upload_id: str):
        class_service.cancel_chunked_zip_upload(get_staging_dir(), upload_id)
        return JSONResponse({"status": "ok"})

    @router.post("/api/upload-zip/scan/{upload_id}")
    def api_zip_upload_scan(upload_id: str):
        try:
            preview = class_service.scan_staged_zip_archive(
                db_path=get_db_path(),
                staging_root=get_staging_dir(),
                upload_id=upload_id,
            )
            return JSONResponse({"status": "ok", **preview})
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)
        except Exception as exc:
            return JSONResponse({"status": "error", "detail": f"ZIP scan failed: {exc}"}, status_code=400)

    @router.post("/api/import-class/zip/preview")
    async def api_import_zip_preview(file: UploadFile = File(...)):
        fname = (file.filename or "").lower()
        if not fname.endswith(".zip"):
            return JSONResponse({"status": "error", "detail": "Please upload a .zip archive."}, status_code=400)
        data = await file.read()
        max_zip = class_service.get_max_zip_bytes(get_db_path())
        if len(data) > max_zip:
            return JSONResponse({"status": "error", "detail": f"ZIP archive exceeds {max_zip // (1024 * 1024)} MB limit."}, status_code=400)
        try:
            preview = class_service.preview_zip_import(
                db_path=get_db_path(),
                staging_root=get_staging_dir(),
                zip_bytes=data,
            )
            return JSONResponse({"status": "ok", **preview})
        except Exception as exc:
            return JSONResponse({"status": "error", "detail": f"Invalid ZIP archive: {exc}"}, status_code=400)

    @router.post("/api/import-class/upload/preview")
    async def api_import_upload_preview(
        files: list[UploadFile] = File(...),
        rel_paths: list[str] = Form(default=[]),
    ):
        staged: list[tuple[str, bytes]] = []
        for idx, f in enumerate(files):
            rel = rel_paths[idx] if idx < len(rel_paths) and rel_paths[idx] else (f.filename or "")
            if not rel:
                continue
            ext = Path(rel).suffix.lower()
            if ext not in class_service.SUPPORTED_IMPORT_EXTENSIONS:
                continue
            data = await f.read()
            if len(data) > MAX_BATCH_FILE_SIZE:
                continue
            staged.append((rel, data))
        preview = class_service.preview_uploaded_files(
            db_path=get_db_path(),
            staging_root=get_staging_dir(),
            uploaded_files=staged,
        )
        return JSONResponse({"status": "ok", **preview})

    @router.post("/api/import-class/start")
    def api_import_start(request: Request, body: StartImportIn):
        actor, _ = delete_routes.resolve_request_actor(request)
        try:
            state = import_manager.start_job(
                body.job_id,
                excluded_indexes=body.excluded_indexes,
                excluded_paths=body.excluded_paths,
                auto_read=body.auto_read,
                actor=actor,
            )
            return JSONResponse({"status": "ok", "job_status": state.get("status", "running"), **{k: v for k, v in state.items() if k != "status"}})
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)
        except RuntimeError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=400)

    @router.post("/api/import-class/cancel")
    def api_import_cancel(body: CancelImportIn):
        try:
            state = import_manager.cancel_job(job_id=body.job_id, rollback=body.rollback)
            return JSONResponse({"status": "ok", **state})
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)
        except RuntimeError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=409)

    @router.post("/api/import-class/resume/{job_id}")
    def api_import_resume(request: Request, job_id: str):
        return api_import_start(request, StartImportIn(job_id=job_id))

    @router.get("/api/import-class/progress")
    def api_import_progress():
        return JSONResponse(import_manager.get_progress())

    # ---------------- Per-Class People List ----------------

    @router.get("/api/classes/{class_id}/people")
    def api_class_people(class_id: int):
        try:
            data = class_service.get_class_people_summary(get_db_path(), class_id)
            return JSONResponse(data)
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)

    # ---------------- Export ZIP & CSV ----------------

    @router.get("/api/classes/{class_id}/export-zip")
    def api_export_class_zip(class_id: int, background_tasks: BackgroundTasks, layout: str = "flat"):
        if layout not in ("flat", "id", "id_name"):
            return JSONResponse({"status": "error", "detail": "Invalid layout (use flat, id, or id_name)"}, status_code=400)
        db = get_db_path()
        try:
            dl_name, zip_path = class_service.build_class_zip_file(
                db_path=db,
                class_id=class_id,
                organized_dir=get_organized_dir(),
                raw_dir=get_raw_dir(),
                layout=layout,
            )
            write_audit_fn(
                db,
                "export_class_zip",
                query_id=str(class_id),
                detail=f"layout={layout}, filename={dl_name}",
            )
            background_tasks.add_task(lambda p=zip_path: p.unlink(missing_ok=True))
            return FileResponse(
                zip_path,
                media_type="application/zip",
                filename=dl_name,
            )
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)

    @router.get("/api/export-csv")
    def api_export_csv(class_id: int | None = None):
        db = get_db_path()
        try:
            dl_name, csv_bytes = class_service.build_csv_export(db, class_id=class_id)
            write_audit_fn(
                db,
                "export_csv",
                query_id=str(class_id or "all"),
                detail=f"filename={dl_name}",
            )
            ascii_name = dl_name.encode("ascii", "ignore").decode("ascii").strip("_. ") or f"pac_photos_{class_id or 'all'}.csv"
            if not ascii_name.endswith(".csv"):
                ascii_name += ".csv"
            disp = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(dl_name)}"
            return Response(
                content=csv_bytes,
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": disp},
            )
        except LookupError as exc:
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=404)

    return router
