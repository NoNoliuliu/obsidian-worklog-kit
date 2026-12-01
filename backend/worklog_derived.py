"""Single source for every value derived from nodes and tasks.

Project ledger fields, overview sync blocks, integrity audits, brief and the
store's own task/project updates all call these functions, so a rule change
lands everywhere at once.
"""
from __future__ import annotations

from typing import Any, Iterable

SUMMARY_SCOPE_ALL = {"全部", "all"}


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).lower() not in {"false", "0", "no", "否", "none", ""}


def node_recency(item: dict[str, Any]) -> tuple[str, str, int, str]:
    return (
        str(item.get("occurred_at") or ""), str(item.get("created_at") or ""),
        int(item.get("revision") or 0), str(item.get("node_id") or ""),
    )


def latest_node(nodes: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    """Newest node by occurrence; used for task latest_node_id and last_activity_at."""
    return max(nodes, key=node_recency, default=None)


VISIBILITY_LEVELS = ("正常", "不进周报", "只留档", "已排除")
WRITABLE_VISIBILITY = ("正常", "不进周报", "只留档")  # 已排除 only through undo


def node_visibility(meta: dict[str, Any]) -> str:
    """One display level per node; legacy excluded/muted/include_in_report flags still read.

    excluded wins over everything, so a node excluded by any tool can never resurface.
    """
    if _as_bool(meta.get("excluded", False)):
        return "已排除"
    value = str(meta.get("visibility") or "").strip()
    if value in VISIBILITY_LEVELS:
        return value
    if _as_bool(meta.get("muted", False)):
        return "只留档"
    if not _as_bool(meta.get("include_in_report", True)):
        return "不进周报"
    return "正常"


def visibility_flags(level: str) -> dict[str, bool]:
    """Legacy flags written alongside ``visibility`` so older readers stay correct."""
    return {"excluded": level == "已排除", "muted": level == "只留档", "include_in_report": level == "正常"}


def in_summary(node: dict[str, Any]) -> bool:
    """Whether a node may drive a project headline."""
    return node_visibility(node) in {"正常", "不进周报"}


def in_report(node: dict[str, Any]) -> bool:
    return node_visibility(node) == "正常"


def headline_node(nodes: Iterable[dict[str, Any]], project: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Node behind a project's latest_summary/next_action.

    Main-track (主线) nodes only by default, so branch work never displaces the
    headline; a project without any main-track node falls back to every node.
    ``summary_scope: 全部`` on the project restores newest-of-everything.
    """
    candidates = [item for item in nodes if in_summary(item)]
    scope = str((project or {}).get("summary_scope") or "主线").strip()
    if scope not in SUMMARY_SCOPE_ALL:
        main = [item for item in candidates if (item.get("track_type") or "主线") == "主线"]
        candidates = main or candidates
    return latest_node(candidates)


def open_task_count(tasks: Iterable[dict[str, Any]]) -> int:
    return sum(item.get("status") != "已完成" for item in tasks)


def project_summary_fields(project: dict[str, Any], nodes: list[dict[str, Any]],
                           tasks: list[dict[str, Any]]) -> dict[str, Any]:
    headline = headline_node(nodes, project)
    newest = latest_node(nodes)
    return {
        "latest_summary": (headline or {}).get("summary", ""),
        "next_action": (headline or {}).get("next_action", ""),
        "last_activity_at": (newest or {}).get("occurred_at", ""),
        "open_task_count": open_task_count(tasks),
        "task_count": len(tasks),
    }


def desired_project_status(project: dict[str, Any], tasks: Iterable[dict[str, Any]], *,
                           allow_reopen: bool = False) -> str | None:
    """Status a bounded project should move to, or None to leave it alone.

    Promotes to 已完成 once every required task is done.  A completed project is
    only reopened when the caller says so (a finished required task reopened, or
    a new open required task added).
    """
    if project.get("project_mode") != "bounded" or project.get("project_status") == "暂停":
        return None
    required = [item for item in tasks if item.get("required")]
    if not required:
        return None
    desired = "已完成" if all(item.get("status") == "已完成" for item in required) else "进行中"
    if project.get("project_status") == "已完成" and desired != "已完成" and not allow_reopen:
        return None
    return desired if project.get("project_status") != desired else None
