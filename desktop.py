from __future__ import annotations

import http.client
import re
import socket
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, ValidationError

from .models import CourseSelectionApiError, SELECTION_INFO_VIEWS
from .automation import ACTIVE_STATUSES, STATUS_LABELS
from .helpers import _is_sensitive_key
from .models import JW_INTERNAL_HOST
from .proxy import Hy2ProxyError
from fuckclassroom.plugins.rpc import PluginRpcError, PluginRpcInvalidParams
from .catalog_view import CatalogSnapshot, annotate_courses
from .operations import (
    queue_catalog_course,
    queue_info_course,
    load_selection_view,
    selection_info_url,
    selection_timetable,
    start_info_refresh,
    start_login,
)
from .services import SelectionTaskTracker, _clean_worker_error
from .settings_hooks import apply_settings

API_PREFIX = "/api/v1/plugins/course_selection"


def public_session(status):
    message = str(status.message or "")
    if status.is_valid is False and "无效：" in message:
        message = message.partition("无效：")[0] + "无效，请重新登录"
    message = (
        message.replace("WebVPN/", "")
        .replace("当前使用WebVPN，", "")
        .replace("当前使用 WebVPN，", "")
    )
    return {
        "is_saved": status.is_saved,
        "is_valid": status.is_valid,
        "saved_at": status.saved_at,
        "checked_at": status.checked_at,
        "message": message,
    }


def _public_data(value):
    if isinstance(value, list):
        return [_public_data(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _public_data(item)
            for key, item in value.items()
            if not _is_sensitive_key(key) and not key.lower().endswith("url")
        }
    return value


def _public_job(job):
    payload = _public_data(job)
    status = job.get("status")
    if status in {"waiting_batch", "waiting_capacity", "waiting_session", "retrying", "failed"}:
        # The scheduler can retain upstream error details in these states.
        payload["message"] = STATUS_LABELS[status]
    return payload


def _probe_proxy(port, *, upstream=False):
    if not upstream:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.set_tunnel(JW_INTERNAL_HOST, port=443)
        connection.connect()
    finally:
        connection.close()


def hy2_status(proxy, *, check=False):
    status = proxy.get_status()
    start_failed = False
    if check and status.enabled:
        try:
            proxy.ensure_started()
        except Hy2ProxyError:
            start_failed = True
        status = proxy.get_status()

    port = urlsplit(status.proxy_url).port if status.running else None
    healthy = False
    # Build and process errors can include configuration values or proxy URLs.
    message = status.message.partition("：")[0]
    if start_failed:
        message = "Hy2 代理启动失败"
    elif port is not None:
        try:
            _probe_proxy(port, upstream=check)
        except (OSError, http.client.HTTPException):
            message = "Hy2 无法连接本科教务" if check else "Hy2 本地代理端口不可用"
        else:
            healthy = True
            if check:
                message = "Hy2 可连接本科教务"
    return {
        "enabled": status.enabled,
        "running": status.running,
        "healthy": healthy,
        "port": port,
        "message": message,
        "building": status.building,
    }


def _scheduler_state(auto_selection):
    state = auto_selection.get_state()
    jobs = state["jobs"]
    return jobs, {
        "running": state["running"],
        "total": len(jobs),
        "active": sum(job.get("status") in ACTIVE_STATUSES for job in jobs),
    }


def selection_overview(services):
    selection = services.get("course_selection")
    with selection.defer_hy2_start():
        session = public_session(selection.get_session_status())
    info = selection.get_selection_info("all")
    _, scheduler = _scheduler_state(services.get("auto_selection"))
    return {
        "session": session,
        "hy2": hy2_status(services.get("hy2_proxy")),
        "batches": _public_data(info.batches),
        "current_batch": _public_data(info.current_batch),
        "info": {
            "updated_at": info.updated_at,
            "views": [
                {"key": key, "label": label, "count": len(info.sections.get(key, []))}
                for key, label in SELECTION_INFO_VIEWS.items()
            ],
        },
        "auto_selection": scheduler,
    }


def _task_tracker(services) -> SelectionTaskTracker:
    tracker = services.maybe("course_selection_task_tracker")
    if tracker is None:
        tracker = SelectionTaskTracker()
        services.add("course_selection_task_tracker", tracker)
    return tracker


def _clean_task_error(error: object) -> str | None:
    if not error:
        return None
    cleaned = _clean_worker_error(str(error))
    if re.search(r"(?:https?://|webvpn|guet\.edu\.cn)", cleaned, re.IGNORECASE):
        return "教务系统请求失败，请检查网络和登录状态后重试"
    return cleaned or None


def _task_payload(task, services=None):
    if services is not None:
        _task_tracker(services).record(task.id)
    return {"ok": True, "task": {
        "id": task.id, "title": task.title, "status": task.status, "progress": task.progress,
        "created_at": task.created_at, "updated_at": task.updated_at,
    }}


def _verify_selection(selection, progress):
    progress(5, "正在验证本科教务会话")
    try:
        status = selection.verify_saved_session(auto_relogin=True)
    except CourseSelectionApiError as exc:
        raise RuntimeError("本科教务会话验证失败") from exc
    if status.is_valid is not True:
        raise RuntimeError(public_session(status)["message"])
    progress(100, public_session(status)["message"])
    return "/accounts#selection-session"


class SelectionRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                raise HTTPException(422, "选课请求参数无效") from exc
            except (CourseSelectionApiError, RuntimeError, OSError) as exc:
                raise HTTPException(409, "选课服务暂不可用，请检查会话后重试") from exc

        return handle


class LoginOptions(BaseModel):
    force_interactive: bool = True


class RefreshOptions(BaseModel):
    view: str = Field(default="major-plan", max_length=32)
    batch_key: str = Field(default="", max_length=100)


class CatalogRefreshOptions(BaseModel):
    semester_id: str = Field(default="", pattern=r"^(?:\d{1,12})?$")


class QueueOptions(BaseModel):
    lesson_id: int = Field(gt=0)
    batch_key: str | None = Field(default=None, max_length=100)


class LessonActionOptions(BaseModel):
    lesson_id: int = Field(gt=0)
    view: str = Field(default="major-plan", max_length=32)


class Hy2Options(BaseModel):
    enabled: bool


def _refresh_info(services, body):
    if body.view not in SELECTION_INFO_VIEWS:
        raise ValueError("选课信息页面不存在")
    return _task_payload(start_info_refresh(
        services.get("course_selection"), services.get("task_manager"),
        body.view, body.batch_key.strip(),
    ), services)


def build_desktop_router(context):
    services = context.services
    selection = services.get("course_selection")
    auto = services.get("auto_selection")
    tasks = services.get("task_manager")
    proxy = services.get("hy2_proxy")
    settings = services.get("settings_store")
    catalog = CatalogSnapshot(selection.session_dir / "catalog_desktop.json")
    router = APIRouter(prefix=API_PREFIX, route_class=SelectionRoute)

    @router.get("/overview")
    def overview():
        return selection_overview(services)

    @router.post("/auth/login")
    def login(body: LoginOptions | None = None):
        return _task_payload(start_login(
            selection, tasks, force_interactive=True if body is None else body.force_interactive,
        ), services)

    @router.post("/auth/verify")
    def verify():
        return _task_payload(
            tasks.start("验证本科教务会话", lambda progress: _verify_selection(selection, progress)),
            services,
        )

    @router.post("/auth/logout")
    def logout():
        selection.clear_session()
        with selection.defer_hy2_start():
            return {"ok": True, "status": public_session(selection.get_session_status())}

    @router.post("/info/refresh")
    def refresh_info(body: RefreshOptions | None = None):
        try:
            return _refresh_info(services, body or RefreshOptions())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/captures")
    def captures():
        return [{"name": row.name, "request_count": row.request_count, "updated_at": row.updated_at}
                for row in selection.list_captures()]

    @router.get("/captures/{name}")
    def capture_detail(name: str):
        if not name or len(name) > 128 or not any(item.name == name for item in selection.list_captures()):
            raise HTTPException(404, "抓取记录不存在")
        try:
            return {"content": selection.read_capture_markdown(name)}
        except (OSError, ValueError) as exc:
            raise HTTPException(404, "无法读取抓取记录") from exc

    @router.post("/captures")
    def capture(duration_seconds: int = Query(180, ge=30, le=900)):
        def run(progress):
            selection.capture_interfaces_for_web(progress=progress, duration_seconds=duration_seconds)
            return "/selection/captures"
        return _task_payload(tasks.start("抓取选课接口", run), services)

    @router.get("/tasks/{task_id}")
    def task_status(task_id: str):
        if not _task_tracker(services).contains(task_id):
            raise HTTPException(404, "选课任务不存在")
        job = tasks.as_dict(task_id)
        if not job:
            raise HTTPException(404, "选课任务不存在")
        status = str(job.get("status") or "")
        return {
            "id": job["id"],
            "title": job.get("title") or "",
            "status": status,
            "progress": job.get("progress", 0),
            "message": _clean_task_error(job.get("message")) or "",
            "error": _clean_task_error(job.get("error")) if status == "failed" else None,
        }

    @router.get("/operations/{task_id}")
    def operation(task_id: str):
        job = tasks.as_dict(task_id)
        if not job or job["title"] not in {"选择缓存课程", "退选缓存课程"}:
            raise HTTPException(404, "选课任务不存在")
        return {"status": job["status"], "error": _clean_task_error(job.get("error"))}

    @router.get("/counts")
    def live_counts():
        return _public_data(selection.get_live_selection_counts())

    @router.post("/info/select")
    def select_lesson(body: LessonActionOptions):
        if body.view not in SELECTION_INFO_VIEWS:
            raise HTTPException(400, "选课信息页面不存在")
        result_url = selection_info_url(body.view)
        task = tasks.start(
            "选择缓存课程",
            lambda progress: selection.select_cached_lesson_for_web(
                body.lesson_id, progress=progress, result_url=result_url,
            ),
        )
        return _task_payload(task, services)

    @router.post("/info/drop")
    def drop_lesson(body: LessonActionOptions):
        if body.view not in SELECTION_INFO_VIEWS:
            raise HTTPException(400, "选课信息页面不存在")
        result_url = selection_info_url(body.view)
        task = tasks.start(
            "退选缓存课程",
            lambda progress: selection.drop_cached_lesson_for_web(
                body.lesson_id, progress=progress, result_url=result_url,
            ),
        )
        return _task_payload(task, services)

    @router.get("/info/{view_key}")
    def info_view(view_key: str):
        if view_key not in SELECTION_INFO_VIEWS:
            raise HTTPException(404, "选课信息页面不存在")
        info, course_sections = load_selection_view(selection, view_key)
        with selection.defer_hy2_start():
            session = public_session(selection.get_session_status())
        return {
            "session": session,
            "info": _public_data({
                "active_view": info.active_view, "title": info.title, "updated_at": info.updated_at,
                "student_id": info.student_id, "turn_id": info.turn_id, "courses": info.courses,
                "batches": info.batches, "current_batch": info.current_batch,
            }),
            "course_sections": _public_data(course_sections),
            "timetable": _public_data(selection_timetable(info.courses)),
            "views": SELECTION_INFO_VIEWS,
            "auto_lesson_ids": sorted(auto.active_lesson_ids()),
        }

    def selected_lesson_ids():
        selected = selection.get_selection_info("selected").courses
        return {row.get("lesson_id") for row in selected if isinstance(row, dict)}

    @router.get("/catalog")
    def query_catalog(
        q: str = Query("", max_length=200),
        department: str = Query("", max_length=100),
        campus: str = Query("", max_length=100),
        weekday: str = Query("", max_length=1),
        only_available: bool = False,
        sort_by: str = Query("", max_length=32),
        sort_dir: Literal["asc", "desc"] = "asc",
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=200),
    ):
        try:
            result = catalog.query(
                q=q, department=department, campus=campus, weekday=weekday,
                only_available=only_available, sort_by=sort_by or "lesson_id",
                sort_dir=sort_dir, page=page, page_size=page_size,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if result["items"]:
            result["items"] = annotate_courses(
                result["items"], settings.load().catalog_lesson_name_targets,
                selected_ids=selected_lesson_ids(),
            )
        return _public_data(result)

    @router.post("/catalog/refresh")
    def refresh_catalog(body: CatalogRefreshOptions | None = None):
        semester = body.semester_id if body else ""

        def work(progress):
            try:
                return catalog.refresh(selection, progress, semester)
            except CourseSelectionApiError as exc:
                # Do not publish worker exceptions that may contain upstream values.
                raise RuntimeError("全校开课刷新失败，请检查教务会话后重试") from exc

        return _task_payload(tasks.start("刷新全校开课", work), services)

    @router.get("/auto-selection")
    def list_jobs():
        jobs, scheduler = _scheduler_state(auto)
        return {"jobs": [_public_job(job) for job in jobs], "scheduler": scheduler}

    @router.post("/auto-selection")
    def enqueue(body: QueueOptions):
        try:
            if body.batch_key is None:
                job, created = queue_info_course(selection, auto, body.lesson_id)
            else:
                course = catalog.get_course(body.lesson_id)
                if course is not None:
                    course["is_selected"] = body.lesson_id in selected_lesson_ids()
                job, created = queue_catalog_course(
                    selection, auto, body.lesson_id, body.batch_key, catalog_course=course,
                )
        except ValueError as exc:
            raise HTTPException(400, "无法加入定时选课，请检查课程和选课批次") from exc
        return {"ok": True, "created": created, "job": _public_job(job.to_dict(display=True))}

    def change_job(operation, job_id):
        try:
            job = operation(job_id)
        except KeyError as exc:
            raise HTTPException(404, "定时选课任务不存在") from exc
        except ValueError as exc:
            raise HTTPException(409, "请先停止定时选课任务") from exc
        return {"ok": True, "job": _public_job(job.to_dict(display=True))} if job else {"ok": True}

    @router.post("/auto-selection/{job_id}/start")
    def start_job(job_id: str):
        return change_job(auto.resume, job_id)

    @router.post("/auto-selection/{job_id}/stop")
    def stop_job(job_id: str):
        return change_job(auto.cancel, job_id)

    @router.delete("/auto-selection/{job_id}")
    def delete_job(job_id: str):
        return change_job(auto.delete, job_id)

    @router.get("/hy2/status")
    def proxy_status():
        return hy2_status(proxy)

    @router.post("/hy2/check")
    def proxy_check():
        return hy2_status(proxy, check=True)

    return router


def register_rpc(context):
    services = context.services
    registry = services.maybe("plugin_rpc")
    if registry is None:
        return

    def status(_call, _params):
        try:
            return selection_overview(services)
        except (CourseSelectionApiError, RuntimeError, OSError) as exc:
            raise PluginRpcError("选课服务暂不可用") from exc

    def refresh(_call, params):
        try:
            return _refresh_info(services, RefreshOptions.model_validate(dict(params)))
        except (ValidationError, ValueError) as exc:
            raise PluginRpcInvalidParams("选课页面或批次无效") from exc

    def toggle_hy2(_call, params):
        try:
            body = Hy2Options.model_validate(dict(params), strict=True)
        except ValidationError as exc:
            raise PluginRpcInvalidParams("enabled 必须是布尔值") from exc
        form = {"hy2_enabled": "1" if body.enabled else "0"}
        try:
            settings = services.get("settings_store").update_from_form(form)
            apply_settings(context, settings, form)
            return hy2_status(services.get("hy2_proxy"))
        except (RuntimeError, OSError) as exc:
            raise PluginRpcError("无法更新 Hy2 设置") from exc

    registry.register("course_selection.status", status)
    registry.register("course_selection.refresh_info", refresh)
    registry.register("course_selection.toggle_hy2", toggle_hy2)
