from __future__ import annotations

import json
import re
import threading

from fuckclassroom.core.atomic import atomic_write_text
from .models import CourseSelectionApiError


_SEARCH_FIELDS = ("lesson_code", "lesson_name", "course_code", "course_name", "teachers", "department", "campus", "time")
_NUMERIC_SORTS = {"lesson_id", "credits", "selected_count", "max_count", "available_count", "total_periods"}
_CATALOG_SORTS = set(_SEARCH_FIELDS) | _NUMERIC_SORTS | {"course_type", "exam_mode"}
_WEEKDAY_NUMBERS = dict(zip("一二三四五六日天", "12345677"))
_WEEKDAY_PATTERN = re.compile(r"(?:星期|周|礼拜)\s*([一二三四五六日天1-7])")


def query_legacy_catalog(course_selection, auto_selection, filters, *, page, page_size, targets, targets_only):
    targets_only = targets_only and bool(targets)
    if targets_only:
        merged: dict[int, dict[str, object]] = {}
        first_result = None
        for target in targets:
            target_filters = dict(filters)
            target_filters["lesson_name"] = target
            result = course_selection.query_whole_school_courses(
                target_filters,
                page=1,
                page_size=100,
            )
            if first_result is None:
                first_result = result
            for course in result["courses"]:
                lesson_id = course.get("lesson_id")
                if isinstance(lesson_id, int):
                    merged[lesson_id] = course
        result = first_result or course_selection.query_whole_school_courses(
            filters,
            page=1,
            page_size=20,
        )
        result["courses"] = list(merged.values())
        total = len(result["courses"])
        result["pagination"] = {
            "page": 1,
            "page_size": total or 1,
            "total": total,
            "pages": 1,
        }
    else:
        result = course_selection.query_whole_school_courses(
            filters,
            page=page,
            page_size=page_size,
        )
    result["courses"] = annotate_courses(result["courses"], targets, queued_ids=auto_selection.active_lesson_ids())
    selection_info = course_selection.get_selection_info("all")
    result["selection_batches"] = selection_info.batches
    result["targets"] = list(targets)
    result["targets_only"] = targets_only
    return result


def annotate_courses(courses, targets, *, queued_ids=None, selected_ids=None):
    rows = []
    for course in courses:
        row = dict(course)
        lesson_name = str(row.get("lesson_name") or "").casefold()
        row["matched_targets"] = [target for target in targets if target.casefold() in lesson_name]
        if queued_ids is not None:
            row["is_queued"] = row.get("lesson_id") in queued_ids
        if selected_ids is not None:
            row["is_selected"] = row.get("lesson_id") in selected_ids
        rows.append(row)
    return rows


def _sort_value(course, field):
    value = course.get(field)
    if field in _NUMERIC_SORTS:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return str(value).casefold() if value else None


def _facet_label(options, name, value):
    value = value.strip()
    return next((str(item["label"]) for item in options.get(name, []) if str(item["value"]) == value), value)


class CatalogSnapshot:
    """Fetch through the legacy catalog client and publish the complete result at once."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._stamp = None
        self._snapshot = self._prepare({"courses": [], "options": {}, "updated_at": None})

    def _current(self):
        # A refresh task from the previous runtime can finish during hot reload.
        # Check the file before serving the in-memory copy, without re-reading it on every page.
        with self._lock:
            try:
                stat = self.path.stat()
                stamp = (stat.st_mtime_ns, stat.st_size)
                if stamp != self._stamp:
                    payload = json.loads(self.path.read_text(encoding="utf-8"))
                    self._snapshot = self._prepare(payload)
                    self._stamp = stamp
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                pass
            return self._snapshot

    @staticmethod
    def _prepare(payload):
        courses = payload["courses"]
        # Build the search text once per refresh and sort ties by lesson ID.
        rows = [
            (
                row,
                " ".join(str(row.get(key) or "") for key in _SEARCH_FIELDS).casefold(),
                frozenset(_WEEKDAY_NUMBERS.get(day, day) for day in _WEEKDAY_PATTERN.findall(row.get("time") or "")),
            )
            for row in sorted(courses, key=lambda row: row["lesson_id"])
        ]
        return {
            "rows": rows,
            "by_id": {row["lesson_id"]: row for row in courses},
            "options": payload["options"],
            "updated_at": payload["updated_at"],
        }

    def get_course(self, lesson_id):
        row = self._current()["by_id"].get(lesson_id)
        return dict(row) if row is not None else None

    def refresh(self, course_selection, progress, semester_id=""):
        if not self._refresh_lock.acquire(blocking=False):
            raise CourseSelectionApiError("全校开课正在刷新")
        try:
            progress(5, "正在读取全校开课")
            filters = {"semester_id": semester_id} if semester_id else {}
            first = course_selection.fetch_catalog_page(filters, page=1, page_size=100)
            filters["semester_id"] = first["semester_id"]
            courses = {row["lesson_id"]: row for row in first["courses"] if isinstance(row.get("lesson_id"), int)}
            pagination = first["pagination"]
            pages = max(1, pagination["pages"], (pagination["total"] + 99) // 100)
            for page in range(2, pages + 1):
                progress(5 + round(90 * (page - 1) / pages), f"正在读取第 {page}/{pages} 页")
                result = course_selection.fetch_catalog_page(filters, page=page, page_size=100)
                if (
                    result["pagination"]["page"] != page
                    or result["pagination"]["total"] != pagination["total"]
                    or result["semester_id"] != filters["semester_id"]
                ):
                    raise CourseSelectionApiError("全校开课分页发生变化，请重新刷新")
                courses.update(
                    (row["lesson_id"], row) for row in result["courses"] if isinstance(row.get("lesson_id"), int)
                )
            if len(courses) != pagination["total"]:
                raise CourseSelectionApiError("全校开课未读取完整，请重新刷新")
            payload = {
                "courses": [
                    {key: value for key, value in row.items() if key != "is_selected"}
                    for row in courses.values()
                ],
                "options": first["options"],
                "updated_at": first["updated_at"],
            }
            atomic_write_text(self.path, json.dumps(payload, ensure_ascii=False))
            progress(100, f"已刷新 {len(courses)} 门全校课程")
            return "/selection/catalog"
        finally:
            self._refresh_lock.release()

    def query(self, *, q, department, campus, weekday, only_available, sort_by, sort_dir, page, page_size):
        snapshot = self._current()
        options = snapshot["options"]
        terms = q.casefold().split()
        department = _facet_label(options, "departments", department)
        campus = _facet_label(options, "campuses", campus)
        weekday = _WEEKDAY_NUMBERS.get(weekday, weekday)
        if weekday and weekday not in "1234567":
            raise ValueError("星期筛选无效")
        if sort_by not in _CATALOG_SORTS:
            raise ValueError("排序字段无效")

        matches = []
        for row, search_text, weekdays in snapshot["rows"]:
            if department and row.get("department") != department:
                continue
            if campus and row.get("campus") != campus and campus not in (row.get("time") or ""):
                continue
            if weekday and weekday not in weekdays:
                continue
            if only_available and not (row.get("available_count") or 0) > 0:
                continue
            if all(term in search_text for term in terms):
                matches.append(row)
        ranked, missing = [], []
        for row in matches:
            key = _sort_value(row, sort_by)
            if key is None:
                missing.append(row)
            else:
                ranked.append((key, row))
        ranked.sort(key=lambda entry: entry[0], reverse=sort_dir == "desc")
        ordered = [row for _, row in ranked] + missing
        start = (page - 1) * page_size
        return {
            "items": ordered[start:start + page_size],
            "total": len(ordered),
            "page": page,
            "page_size": page_size,
            "facets": options,
            "updated_at": snapshot["updated_at"],
        }
