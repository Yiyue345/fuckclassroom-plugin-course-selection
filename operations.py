from __future__ import annotations

from collections.abc import Callable

from .assistant import CourseSelectionAssistant
from .models import SELECTION_INFO_VIEWS
from .helpers import _group_plan_courses


def _resolve_catalog_queue_batch(
    batches: list[dict[str, object]],
    batch_key: str,
) -> dict[str, object] | None:
    if batch_key == "pending":
        return None
    try:
        student_id_text, turn_id_text = batch_key.split(":", 1)
        student_id = int(student_id_text)
        turn_id = int(turn_id_text)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("请选择有效的定时选课批次") from exc

    batch = next(
        (
            item
            for item in batches
            if str(item.get("student_id") or "") == str(student_id)
            and str(item.get("turn_id") or "") == str(turn_id)
        ),
        None,
    )
    if batch is None:
        raise ValueError("所选定时选课批次已不可用，请刷新后重试")
    return dict(batch)


def _login_and_refresh_selection_info(
    course_selection: CourseSelectionAssistant,
    progress: Callable[[int, str], None],
    *,
    force_interactive: bool = True,
) -> str:
    def login_progress(value: int, message: str) -> None:
        progress(round(value * 0.7), message)

    def refresh_progress(value: int, message: str) -> None:
        progress(70 + round(value * 0.3), message)

    result_url = course_selection.login_for_web(
        progress=login_progress,
        force_interactive=force_interactive,
    )
    return course_selection.refresh_selection_info_for_web(
        progress=refresh_progress,
        result_url=result_url,
    )


def _run_for_result(operation, result_url: str) -> str:
    operation()
    return result_url


def start_login(course_selection, task_manager, *, force_interactive=True):
    return task_manager.start(
        "本科教务登录",
        lambda progress: _run_for_result(
            lambda: _login_and_refresh_selection_info(
                course_selection, progress, force_interactive=force_interactive,
            ),
            "/accounts#selection-session",
        ),
    )


def selection_info_url(view):
    return f"/selection/info/{view}" if view in SELECTION_INFO_VIEWS and view != "major-plan" else "/selection/info"


def start_info_refresh(course_selection, task_manager, view, batch_key):
    student_id = turn_id = None
    if batch_key:
        try:
            raw_student_id, raw_turn_id = batch_key.split(":", 1)
            student_id, turn_id = int(raw_student_id), int(raw_turn_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("选课批次无效，请重新选择") from exc
    result_url = selection_info_url(view)
    return task_manager.start(
        "切换选课批次" if batch_key else "刷新选课信息",
        lambda progress: course_selection.refresh_selection_info_for_web(
            progress=progress,
            result_url=result_url,
            student_id=student_id,
            turn_id=turn_id,
        ),
    )


def load_selection_view(course_selection, view):
    info = course_selection.get_selection_info(view)
    course_sections = (
        _group_plan_courses(info.courses)
        if info.active_view == "major-plan"
        else [{"label": "", "courses": info.courses}]
    )
    return info, course_sections


def selection_timetable(courses):
    return [
        {key: row.get(key) for key in ("lesson_id", "course_name", "time", "campus")}
        for row in courses
        if isinstance(row, dict) and row.get("time") not in (None, "", "未公布")
    ]


def queue_catalog_course(course_selection, auto_selection, lesson_id, batch_key, *, catalog_course=None):
    course = catalog_course if catalog_course is not None else course_selection.get_cached_catalog_course(lesson_id)
    batch = _resolve_catalog_queue_batch(course_selection.get_selection_info("all").batches, batch_key)
    return auto_selection.add_job(lesson_id, course, batch)


def queue_info_course(course_selection, auto_selection, lesson_id):
    info = course_selection.get_selection_info("all")
    if info.current_batch is None:
        raise ValueError("尚未缓存选课批次，请先刷新课程")
    course = next(
        (
            item
            for courses in info.sections.values()
            for item in courses
            if isinstance(item, dict) and item.get("lesson_id") == lesson_id
        ),
        None,
    )
    if course is None:
        raise ValueError("缓存中找不到这门课，请先刷新课程")
    return auto_selection.add_job(lesson_id, course, info.current_batch)

