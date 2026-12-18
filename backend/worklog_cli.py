from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from datetime import date, datetime, timedelta
from typing import Any

from settings import load_settings
from worklog_core import ACTIVE_TOOLS, WorklogError, WorklogStore, display_tool, progress_line
from worklog_guard import SCHEMAS, classify_intent, intent_warnings, plan_intent, unacknowledged
from worklog_knowledge import select_pitfalls

BRIEF_PITFALL_LIMIT = 2
BRIEF_PITFALL_NOTE_CHARS = 120
BRIEF_PITFALL_TOTAL_CHARS = 360
from worklog_structure import WORK_DOMAINS


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8")


PROJECT_COMPACT_FIELDS = (
    "name", "aliases", "project_status", "work_domain", "work_category",
    "last_activity_at", "latest_summary", "next_action", "open_task_count",
)

CONTEXT_PROJECT_FIELDS = (
    "name", "aliases", "project_status", "work_domain", "work_category",
    "last_activity_at", "latest_summary", "next_action", "open_task_count",
)
CONTEXT_TASK_FIELDS = (
    "task_id", "title", "status", "next_action", "latest_node_id", "required",
)
CONTEXT_TASK_LINK_FIELDS = ("primary_task", "linked_references")  # only shown when present
# 推进工具: last tool, date and progress of each item, e.g. "项目A｜宣传文案｜Antigravity｜12-16｜第二稿待改".
CONTEXT_TASK_TOOL_FIELDS = ("last_tool", "progress_line")  # only shown when the task has a node
CONTEXT_NODE_FIELDS = (
    "node_id", "task_id", "occurred_at", "kind", "status", "summary",
    "next_action", "source", "related_path",
)

READ_ONLY_COMMANDS = {
    "projects", "brief", "changes", "context", "tasks", "search", "graph", "preview", "audit-integrity",
    "audit-project-materials", "audit-structure", "node", "move-project", "rename-project", "recover-project-maintenance",
    "schema", "dashboard", "retro", "audit-duplicates",
}
NEEDS_CONFIRMATION_EXIT = 3
UNDO_WINDOW = timedelta(hours=24)

PROJECT_SUMMARY_CHARS = 80
CONTEXT_MAX_CHARS = 12000
FULL_CONTEXT_MAX_CHARS = 18000
OPEN_TASK_STATUSES = {"待开始", "进行中", "等待中", "阻塞", "待确认"}
# 会批量改状态的旧命令直接停用，在初始化存储前拒绝。
RETIRED_COMMANDS = {
    "complete-project": "已删除：会批量关闭全部未完成任务。结项请用 close-project（有遗留任务时显式加 --allow-open）。",
    "close-superseded-tasks": "已删除：请逐个 task-update 并说明依据。",
    "close-superseded-nodes": "已删除：节点更正请用 revise-node-json，误归档请用 undo。",
    "record": "已删除：请改用 record-intent-json（schema --command record-intent-json 查字段）。",
    "record-json": "已删除：请改用 record-intent-json（schema --command record-intent-json 查字段）。",
    "add-task": "已删除：新任务请用 record-intent-json 的 intent_type=新任务。",
    "exclude-node-json": "已删除：误归档请用 undo --node-id … --reason …（自动取当前哈希）。",
    "list-candidates": "已删除：请改用 method --action list [--project 项目]。",
    "propose-method-json": "已删除：请改用 method --action propose（标准输入 JSON）。",
    "confirm-method": "已删除：请改用 method --action confirm --candidate-id … --expected-hash …。",
    "revise-method-json": "已删除：请改用 method --action revise（标准输入 JSON）。",
    "refresh-method-index": "已删除：请改用 method --action refresh-index。",
    "normalize-existing-projects": "已删除：一次性历史迁移命令，已不再需要。",
    "humanize-storage": "已删除：一次性历史迁移命令，已不再需要。",
    "setup-panorama": "已删除：视图刷新请用 repair-integrity --views-only。",
    "import-history": "已删除：一次性历史周报导入命令，已不再需要。",
    "capture": "已删除：收件箱已取消。已确认的业务事实直接 record-intent-json；项目踩坑直接 record-issue-json。",
    "inbox": "已删除：收件箱已取消。",
    "triage": "已删除：收件箱已取消。",
}

# `-h` lists only these; maintenance and experience commands stay callable and are documented in the skill references.
DAILY_COMMANDS = (
    "brief", "context", "changes", "projects", "tasks", "search", "record-intent-json", "revise-node-json",
    "undo", "task-update", "update-project", "add-project", "preview", "export",
)

_TIMING_CONTEXT: dict[str, Any] | None = None
_COMMAND_STORE: WorklogStore | None = None


def emit(payload, code: int = 0, *, compact: bool = False) -> int:
    if _COMMAND_STORE is not None and not _COMMAND_STORE.read_only and isinstance(payload, dict):
        warnings = [*payload.get("warnings", []), *_COMMAND_STORE.write_warnings()]
        if warnings:
            payload = {**payload, "warnings": warnings}
            for warning in warnings:
                print(f"警告 [{warning['code']}] {warning.get('project', '')}：{warning['message']}", file=sys.stderr)
    if _TIMING_CONTEXT is not None and isinstance(payload, dict):
        payload = dict(payload)
        store = _TIMING_CONTEXT["store"]
        store.flush_node_index()
        store.flush_entity_index()
        payload["timing"] = {
            "total_seconds": round(time.perf_counter() - _TIMING_CONTEXT["started"], 4),
            "stages": store.timing_report(),
        }
    options = {"ensure_ascii": False, "default": str}
    if compact:
        options["separators"] = (",", ":")
    else:
        options["indent"] = 2
    print(json.dumps(payload, **options))
    return code


BATCH_LIMIT = 20


def require_tool_source(items: list[Any]) -> None:
    """record-intent-json must say which tool moved the work (推进工具); no silent 手工记录 default."""
    missing = [index for index, item in enumerate(items)
               if isinstance(item, dict) and not str(item.get("source") or "").strip()]
    if missing:
        where = "" if len(items) == 1 else f"第 {'、'.join(str(i) for i in missing)} 条（从 0 计）"
        raise WorklogError(f"{where}缺少 source：填写当前推进工具名（{'、'.join(ACTIVE_TOOLS)}）；"
                           "用户口述、非 AI 完成的工作填“手工记录”")


def run_intent_batch(store: WorklogStore, items: list[Any], *, dry_run: bool) -> int:
    """Several record intents in one call: all pre-checked first, written only if none is blocked."""
    if not items or len(items) > BATCH_LIMIT or not all(isinstance(item, dict) for item in items):
        raise WorklogError(f"批量记录须为 1–{BATCH_LIMIT} 个 JSON 对象组成的数组")
    require_tool_source(items)
    nodes = store.list_nodes(effective_only=False)
    projects = store.list_projects()
    tasks = store.list_tasks()
    checks = []
    for index, item in enumerate(items):
        ref = str(item.get("project_id") or item.get("project") or "").strip()
        project = store.get_project(ref) if ref else None
        findings = classify_intent(item, project=project, nodes=nodes, projects=projects, tasks=tasks)
        checks.append({"index": index, "findings": findings, "blocking": unacknowledged(findings, item),
                       "warnings": intent_warnings(project)})
    # Two items of the same batch can also be one item written into two projects.
    from worklog_crossdup import match_evidence
    for later in range(len(items)):
        for earlier in range(later):
            left, right = items[earlier], items[later]
            if any(str(x.get("visibility") or "") in {"只留档", "不进周报"} or x.get("muted") is True
                   for x in (left, right)):
                continue
            left_ref = str(left.get("project_id") or left.get("project") or "").strip()
            right_ref = str(right.get("project_id") or right.get("project") or "").strip()
            if not left_ref or left_ref == right_ref:
                continue
            evidence = match_evidence(str(left.get("summary") or ""), str(right.get("summary") or ""))
            if not evidence:
                continue
            finding = {"code": "possible_cross_project_duplicate",
                       "message": "同一批次中另一条记录疑似同一事项、写入了不同项目",
                       "evidence": {"match": "batch", "other_index": earlier, **evidence}}
            checks[later]["findings"].append(finding)
            checks[later]["blocking"] = unacknowledged(checks[later]["findings"], right)
            break
    blocked = [{"index": c["index"], "findings": c["blocking"]} for c in checks if c["blocking"]]
    warnings = [{**w, "index": c["index"]} for c in checks for w in c["warnings"]]
    if dry_run:
        return emit({"ok": True, "dry_run": True, "needs_confirmation": bool(blocked),
                     "plans": [{"index": i, "plan": plan_intent(store, item), "findings": checks[i]["findings"]}
                               for i, item in enumerate(items)],
                     **({"warnings": warnings} if warnings else {})})
    if blocked:
        return emit({"ok": False, "needs_confirmation": True, "blocked": blocked,
                     **({"warnings": warnings} if warnings else {}),
                     "error": "预检未通过，整批未写入。向用户说明后，在对应条目中加入 acknowledged_flags 重新提交整批。"},
                    NEEDS_CONFIRMATION_EXIT)
    results = []
    for index, item in enumerate(items):
        try:
            with store.timed_stage("command_record_intent"):
                results.append({"index": index, "result": store.record_intent(item)})
        except WorklogError as exc:
            # Earlier items are already written; idempotency_key makes a corrected re-run safe.
            return emit({"ok": False, "written": results, "failed_index": index, "error": str(exc),
                         **({"warnings": warnings} if warnings else {})}, 2)
    return emit({"ok": True, "results": results, **({"warnings": warnings} if warnings else {})})


METHOD_ACTIONS = ("read", "list", "propose", "confirm", "revise", "refresh-index")


def run_method_action(store: WorklogStore, args: argparse.Namespace) -> dict[str, Any]:
    """One entry for the method library (formerly six separate commands)."""
    action = args.action
    if action == "read":
        if not args.method_id:
            raise WorklogError("method --action read 需要 --method-id")
        matches = [m for m in store.list_methods(status="") if m.get("method_id") == args.method_id]
        if len(matches) != 1:
            raise WorklogError("正式方法不存在或ID不唯一")
        return {"method": matches[0]}
    if action == "list":
        return {"candidates": store.list_candidates(args.project)}
    if action == "propose":
        return {"candidate": store.propose_method(json.load(sys.stdin))}
    if action == "confirm":
        if not args.candidate_id:
            raise WorklogError("method --action confirm 需要 --candidate-id")
        return {"method": store.confirm_method(args.candidate_id, args.expected_hash)}
    if action == "revise":
        return {"method": store.revise_method(json.load(sys.stdin))}
    return {"index": store.refresh_method_index()}


def command_is_read_only(args: argparse.Namespace) -> bool:
    if args.command in {"record-intent-json", "undo"}:
        return bool(args.dry_run)
    if args.command == "method":
        return args.action in {"read", "list"}
    return args.command in READ_ONLY_COMMANDS and not (
        args.command == "audit-project-materials" and args.write_report
    ) and not (
        args.command == "recover-project-maintenance" and args.execute
    )


def compact_json_output(args: argparse.Namespace) -> bool:
    """Keep compact field selection separate from optional pretty serialization."""
    return bool(getattr(args, "compact", False) and not getattr(args, "pretty", False))


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("必须为大于 0 的整数")
    return parsed


def _project_activity_date(project: dict[str, Any]) -> date | None:
    for key in ("last_activity_at", "updated_at", "created_at"):
        raw = str(project.get(key) or "").strip()
        if not raw:
            continue
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
        except ValueError:
            try:
                return date.fromisoformat(raw[:10])
            except ValueError:
                continue
    return None


def _project_activity_value(project: dict[str, Any]) -> str:
    for key in ("last_activity_at", "updated_at", "created_at"):
        raw = str(project.get(key) or "").strip()
        if raw:
            return raw
    return ""


def _clip(value: Any, limit: int) -> Any:
    text = str(value or "")
    if limit <= 0 or len(text) <= limit:
        return value
    return text[:limit].rstrip() + "…"


TASK_UPDATES_PER_PROJECT = 3
TASK_UPDATE_DEFAULT_DAYS = 7
BRIEF_ITEM_LIMIT = 20


def recent_item_lines(
    projects: list[dict[str, Any]], tasks: list[dict[str, Any]], nodes: list[dict[str, Any]], *,
    since: date, today: date | None = None, limit: int = BRIEF_ITEM_LIMIT,
) -> tuple[list[str], int]:
    """One line per item moved inside the window, newest first: 项目｜事项｜工具｜日期｜进度.

    Answers "which tool did I last push this in" when one project's items are handled in
    different AI tools. Archived-only (只留档) notes are skipped, as in recent_task_updates.
    """
    names = {item.get("project_id"): item.get("name") for item in projects}
    node_by_id = {node.get("node_id"): node for node in nodes}
    rows = []
    for task in tasks:
        node = node_by_id.get(task.get("latest_node_id"))
        if not node or node.get("muted") or task.get("project_id") not in names:
            continue
        occurred = str(node.get("occurred_at") or "")
        if occurred[:10] < since.isoformat():
            continue
        rows.append((occurred, progress_line(names[task.get("project_id")], task.get("title"),
                                             display_tool(node.get("source")), occurred, node.get("summary"),
                                             today=today)))
    rows.sort(key=lambda row: row[0], reverse=True)
    return [line for _, line in rows[:limit]], max(len(rows) - limit, 0)


def recent_task_updates(
    tasks: list[dict[str, Any]], nodes: list[dict[str, Any]], *, since: date | None,
    summary_chars: int = 120,
) -> dict[str, list[dict[str, Any]]]:
    """Latest effective node per task inside the window, grouped by project, newest first.

    A project's ``latest_summary`` reflects only its single newest node; with several
    tasks moving in parallel the other updates would otherwise be invisible in compact views.
    """
    node_by_id = {node.get("node_id"): node for node in nodes}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for task in tasks:
        node = node_by_id.get(task.get("latest_node_id"))
        if not node or node.get("muted"):
            continue
        occurred = str(node.get("occurred_at") or "")
        if since is not None and occurred[:10] < since.isoformat():
            continue
        grouped.setdefault(str(task.get("project_id") or ""), []).append({
            "task": task.get("title"),
            "status": task.get("status"),
            "tool": display_tool(node.get("source")),
            "occurred_at": occurred,
            "summary": _clip(node.get("summary"), summary_chars) if summary_chars > 0 else node.get("summary"),
            "next_action": _clip(node.get("next_action"), summary_chars) if summary_chars > 0 else node.get("next_action"),
        })
    for updates in grouped.values():
        updates.sort(key=lambda item: item["occurred_at"], reverse=True)
    return grouped


def list_changes(
    projects: list[dict[str, Any]], tasks: list[dict[str, Any]], nodes: list[dict[str, Any]], *,
    since: date, summary_chars: int = 80, include_hidden: bool = False,
) -> list[dict[str, Any]]:
    """Read-only: one row per task with effective nodes inside the window, newest first."""
    visible = {item.get("project_id"): item for item in projects
               if include_hidden or item.get("display_in_views", True)}
    task_by_id = {task.get("task_id"): task for task in tasks}
    rows: dict[str, dict[str, Any]] = {}
    for node in nodes:
        occurred = str(node.get("occurred_at") or "")
        if occurred[:10] < since.isoformat() or node.get("project_id") not in visible:
            continue
        key = str(node.get("task_id") or f"project:{node.get('project_id')}")
        row = rows.get(key)
        if row is None:
            task = task_by_id.get(node.get("task_id"), {})
            row = rows[key] = {
                "project": visible[node.get("project_id")].get("name"), "task_id": node.get("task_id") or "",
                "title": task.get("title") or ("（项目级记录）" if not node.get("task_id") else ""),
                "status": task.get("status") or "",
                "occurred_at": "", "kind": "", "tool": "", "summary": "", "nodes_in_window": 0,
            }
        row["nodes_in_window"] += 1
        if occurred > row["occurred_at"]:
            row.update(occurred_at=occurred, kind=node.get("kind") or "", tool=display_tool(node.get("source")),
                       summary=_clip(node.get("summary"), summary_chars) if summary_chars > 0 else node.get("summary"))
    return sorted(rows.values(), key=lambda item: item["occurred_at"], reverse=True)


def _attach_task_updates(item: dict[str, Any], updates: list[dict[str, Any]]) -> None:
    # One updated task is usually what latest_summary shows; parallel movement, or a single
    # branch update that the main-track headline does not show, adds information.
    headline = str(item.get("latest_summary") or "")[:30]
    if len(updates) >= 2 or (updates and str(updates[0].get("summary") or "")[:30] != headline):
        item["recent_task_updates"] = updates[:TASK_UPDATES_PER_PROJECT]
        if len(updates) > TASK_UPDATES_PER_PROJECT:
            item["more_task_updates"] = len(updates) - TASK_UPDATES_PER_PROJECT


def select_projects(
    projects: list[dict[str, Any]], *, statuses: list[str] | None = None,
    since_days: int | None = None, visible_only: bool = False,
    sort_by: str = "", limit: int | None = None, compact: bool = False,
    today: date | None = None, summary_chars: int = 0,
    task_updates: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Filter project output while retaining counts that expose intentional truncation."""
    statuses = statuses or []
    selected = list(projects)
    if visible_only:
        selected = [item for item in selected if item.get("display_in_views", True)]
    if statuses:
        allowed = set(statuses)
        selected = [item for item in selected if item.get("project_status") in allowed]
    if since_days is not None:
        cutoff = (today or date.today()) - timedelta(days=since_days)
        selected = [item for item in selected if (_project_activity_date(item) or date.min) >= cutoff]

    if sort_by == "last_activity":
        selected.sort(
            key=lambda item: (_project_activity_value(item), str(item.get("name") or "")),
            reverse=True,
        )
    elif sort_by == "name":
        selected.sort(key=lambda item: str(item.get("name") or "").casefold())

    matched = len(selected)
    if limit is not None:
        selected = selected[:limit]
    if compact:
        ids = [item.get("project_id") for item in selected]
        selected = [{key: item.get(key) for key in PROJECT_COMPACT_FIELDS} for item in selected]
        if summary_chars > 0:
            for item in selected:
                item["latest_summary"] = _clip(item.get("latest_summary"), summary_chars)
                item["next_action"] = _clip(item.get("next_action"), summary_chars)
        if task_updates:
            for project_id, item in zip(ids, selected):
                _attach_task_updates(item, task_updates.get(str(project_id or ""), []))

    meta = {
        "total": len(projects),
        "matched": matched,
        "returned": len(selected),
        "truncated": len(selected) < matched,
        "filters": {
            "status": statuses,
            "since_days": since_days,
            "visible_only": visible_only,
        },
        "sort_by": sort_by or "source",
        "compact": compact,
    }
    if compact and summary_chars > 0:
        meta["summary_chars"] = summary_chars
    return selected, meta


def compact_project_context(context: dict[str, Any], summary_chars: int = 500) -> dict[str, Any]:
    """Return enough stable identifiers for AI continuation without large page bodies."""
    def select(item: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
        result = {key: item.get(key) for key in fields}
        if "summary" in result:
            result["summary"] = _clip(result["summary"], summary_chars)
        return result

    def lane(item: dict[str, Any]) -> dict[str, Any]:
        node_ids = list(item.get("nodes") or [])
        result = {key: value for key, value in item.items() if key != "nodes"}
        result["node_count"] = len(node_ids)
        result["latest_node_id"] = node_ids[-1] if node_ids else ""
        return result

    open_tasks = context.get("open_tasks", [])
    completed_tasks = context.get("completed_tasks", [])
    recent_nodes = context.get("recent_nodes", [])
    issues = context.get("issues", [])
    methods = context.get("available_methods", [])
    pitfalls, pitfalls_more = select_pitfalls(issues)
    return {
        "project": select(context.get("project", {}), CONTEXT_PROJECT_FIELDS),
        "open_tasks": [{**select(item, CONTEXT_TASK_FIELDS),
                        **{key: item[key] for key in CONTEXT_TASK_TOOL_FIELDS + CONTEXT_TASK_LINK_FIELDS
                           if item.get(key)}}
                       for item in open_tasks],
        "recent_nodes": [select(item, CONTEXT_NODE_FIELDS) for item in recent_nodes],
        "work_lines": [lane(item) for item in context.get("work_lines", [])],
        "pitfalls": pitfalls,
        **({"pitfalls_more": pitfalls_more} if pitfalls_more else {}),
        **({"related_pitfalls": context["related_pitfalls"]} if context.get("related_pitfalls") else {}),
        **({"related_methods": context["related_methods"]} if context.get("related_methods") else {}),
        **({"related_methods_more": context["related_methods_more"]} if context.get("related_methods_more") else {}),
        **({"related_pitfalls_more": context["related_pitfalls_more"]} if context.get("related_pitfalls_more") else {}),
        "review_count": context.get("review_count", 0),
        "meta": {
            "completed_task_count": len(completed_tasks),
            "issue_count": len(issues),
            "available_method_count": len(methods),
            "overview_omitted": bool(context.get("overview")),
            "compact": True,
        },
    }


def _json_size(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str))


def fit_compact_context(context: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Shrink a compact context until its JSON fits ``max_chars``; the project and open tasks are always kept."""
    result = json.loads(json.dumps(context, ensure_ascii=False, default=str))
    meta = result.setdefault("meta", {})
    meta["max_chars"] = max_chars
    if max_chars <= 0 or _json_size(result) <= max_chars:
        meta["truncated"] = False
        return result
    steps: list[str] = []
    # Reserve room for the truncation metadata appended below.
    budget = max(max_chars - 300, max_chars // 2)

    def over() -> bool:
        return _json_size(result) > budget

    # Related methods, then peer-project pitfalls, are the first things to go.
    if over() and result.get("related_methods"):
        meta["omitted_related_methods"] = len(result.pop("related_methods")) + int(result.pop("related_methods_more", 0) or 0)
        steps.append("related_methods-dropped")
    if over() and result.get("related_pitfalls"):
        meta["omitted_related_pitfalls"] = len(result.pop("related_pitfalls")) + int(result.pop("related_pitfalls_more", 0) or 0)
        steps.append("related_pitfalls-dropped")

    for limit in (240, 120):
        for node in result.get("recent_nodes", []):
            node["summary"] = _clip(node.get("summary"), limit)
            node["next_action"] = _clip(node.get("next_action"), limit)
        steps.append(f"recent_nodes.summary<={limit}")
        if not over():
            break
    dropped = 0
    while over() and len(result.get("recent_nodes", [])) > 3:
        result["recent_nodes"].pop()
        dropped += 1
    if dropped:
        steps.append(f"recent_nodes-{dropped}")
    if over():
        for task in result.get("open_tasks", []):
            task["next_action"] = _clip(task.get("next_action"), 120)
        steps.append("open_tasks.next_action<=120")
    if over() and len(result.get("work_lines", [])) > 5:
        meta["work_line_count"] = len(result["work_lines"])
        result["work_lines"] = result["work_lines"][:5]
        steps.append("work_lines<=5")
    if over() and len(result.get("pitfalls", [])) > 3:
        result["pitfalls_more"] = int(result.get("pitfalls_more") or 0) + len(result["pitfalls"]) - 3
        result["pitfalls"] = result["pitfalls"][:3]
        steps.append("pitfalls<=3")
    meta["truncated"] = True
    meta["truncation_steps"] = steps
    meta["omitted_recent_nodes"] = dropped
    meta["over_budget"] = _json_size(result) > max_chars
    return result


def build_brief(
    projects: list[dict[str, Any]], tasks: list[dict[str, Any]], *, since_days: int = 7,
    today: date | None = None, summary_chars: int = 80, review_count: int = 0,
    nodes: list[dict[str, Any]] | None = None, issues: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Smallest useful overview: recently active visible projects plus waiting or blocked tasks."""
    visible = [item for item in projects if item.get("display_in_views", True)]
    issues_by_project: dict[Any, list[dict[str, Any]]] = {}
    for issue in issues or []:
        issues_by_project.setdefault(issue.get("project_id"), []).append(issue)
    name_to_id = {item.get("name"): item.get("project_id") for item in visible}

    def with_pitfalls(row: dict[str, Any]) -> dict[str, Any]:
        selected, _ = select_pitfalls(
            issues_by_project.get(name_to_id.get(row.get("name")), []), limit=BRIEF_PITFALL_LIMIT,
            note_chars=BRIEF_PITFALL_NOTE_CHARS, total_chars=BRIEF_PITFALL_TOTAL_CHARS,
        )
        if selected:
            row["pitfalls"] = [{key: item[key] for key in ("issue_id", "title", "note")} for item in selected]
        return row
    updates = recent_task_updates(
        tasks, nodes or [], since=(today or date.today()) - timedelta(days=since_days),
        summary_chars=summary_chars,
    ) if nodes else None
    recent, recent_meta = select_projects(
        visible, since_days=since_days, sort_by="last_activity", compact=True,
        today=today, summary_chars=summary_chars, task_updates=updates,
    )
    active = [item for item in visible if item.get("project_status") in {"进行中", "待确认"}]
    recent_names = {item["name"] for item in recent}
    other_active = sorted(
        (item for item in active if item.get("name") not in recent_names),
        key=_project_activity_value, reverse=True,
    )
    visible_names = {item.get("project_id"): item.get("name") for item in visible}
    waiting = [
        {"project": visible_names[task.get("project_id")], "task_id": task.get("task_id"),
         "title": task.get("title"), "status": task.get("status")}
        for task in tasks
        if task.get("status") in {"等待中", "阻塞", "待确认"} and task.get("project_id") in visible_names
    ]
    items, items_more = recent_item_lines(
        visible, tasks, nodes or [], since=(today or date.today()) - timedelta(days=since_days), today=today,
    ) if nodes else ([], 0)
    return {
        "since_days": since_days,
        **({"recent_items": items} if items else {}),
        **({"recent_items_more": items_more} if items_more else {}),
        "recent_projects": [
            with_pitfalls({key: item[key] for key in ("name", "project_status", "last_activity_at", "latest_summary", "next_action",
                                                      "open_task_count", "recent_task_updates", "more_task_updates") if key in item})
            for item in recent
        ],
        "other_active_projects": [
            with_pitfalls({"name": item.get("name"), "project_status": item.get("project_status"),
                           "last_activity_at": item.get("last_activity_at")})
            for item in other_active
        ],
        "waiting_or_blocked_tasks": waiting,
        "counts": {
            "visible_projects": len(visible),
            "active_projects": len(active),
            "recent_projects": recent_meta["matched"],
            "open_tasks": sum(1 for task in tasks if task.get("status") in OPEN_TASK_STATUSES and task.get("project_id") in visible_names),
            "pending_review_nodes": review_count,
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Obsidian 周报系统统一记录命令")
    # 历史维护与旧入口仍可调用，但不出现在 --help；日常命令见 Skill 文档。
    sub = parser.add_subparsers(dest="command", required=True, metavar="<命令>")
    projects = sub.add_parser("projects", help="列出项目台账")
    projects.add_argument("--status", action="append", default=[], help="按项目状态筛选，可重复")
    projects.add_argument("--since-days", type=_positive_int, help="只返回最近 N 天有活动的项目")
    projects.add_argument("--visible-only", action="store_true", help="兼容选项：默认已只返回进入工作视图的项目")
    projects.add_argument("--include-hidden", action="store_true", help="同时返回不进入工作视图的项目")
    projects.add_argument("--summary-chars", type=int, default=PROJECT_SUMMARY_CHARS,
                          help=f"--compact 时摘要与下一步的截断长度，默认 {PROJECT_SUMMARY_CHARS}；0 表示不截断")
    projects.add_argument("--sort-by", choices=("name", "last_activity"), default="")
    projects.add_argument("--limit", type=_positive_int, help="限制返回数量；meta.truncated 会标明是否省略")
    projects.add_argument("--compact", action="store_true", help="只返回日常查阅字段并压缩 JSON")
    projects.add_argument("--pretty", action="store_true", help="多行格式化 JSON；可与 --compact 同时使用")
    changes = sub.add_parser("changes", help="只读：按任务列出近期有变化的条目，适合回答“本周有什么变动”")
    changes.add_argument("--since-days", "--since", dest="since_days", type=_positive_int, default=7)
    changes.add_argument("--summary-chars", type=int, default=80)
    changes.add_argument("--include-hidden", action="store_true", help="包含不在视图中显示的项目")
    changes.add_argument("--pretty", action="store_true", help="多行格式化 JSON")
    brief = sub.add_parser("brief", help="最小工作概览：近期项目、其他进行中项目、等待/阻塞任务")
    brief.add_argument("--since-days", type=_positive_int, default=7)
    brief.add_argument("--summary-chars", type=int, default=80)
    brief.add_argument("--pretty", action="store_true", help="多行格式化 JSON")
    context = sub.add_parser("context", help="读取项目任务、最近进展和工作线（默认精简）")
    context.add_argument("--project", required=True)
    context.add_argument("--recent", type=int, default=12)
    context.add_argument("--max-chars", type=int, default=None,
                         help=f"精简输出的总字符上限（默认 {CONTEXT_MAX_CHARS}）；--full 时只限制总览正文（默认 {FULL_CONTEXT_MAX_CHARS}）")
    context.add_argument("--full", action="store_true", help="返回总览正文、完整任务、问题与方法列表（体积大）")
    context.add_argument("--compact", action="store_true", help="兼容选项：默认已是精简输出")
    context.add_argument("--pretty", action="store_true", help="多行格式化 JSON；可与 --compact 同时使用")
    tasks = sub.add_parser("tasks", help="查询任务台账")
    tasks.add_argument("--project", default="")
    tasks.add_argument("--status", action="append", default=[])
    search = sub.add_parser("search", help="搜索项目、任务、进展和成果")
    search.add_argument("--query", required=True)
    search.add_argument("--limit", type=int, default=20)
    search.add_argument("--business-only", action="store_true", help="只返回项目、任务、进展和问题，不扫描普通页面")
    search.add_argument("--scope", choices=("default", "all", "personal"), default="default",
                        help="default 跳过 config.yaml 的 search_exclude 目录；all 扫描全部普通页面；personal 只查个人笔记")
    graph = sub.add_parser("graph", help="读取项目主线、支线和节点关系")
    graph.add_argument("--project", required=True)
    node = sub.add_parser("node", help="只读取得指定节点及当前文件哈希，用于受控修订")
    node.add_argument("--node-id", required=True)
    integrity = sub.add_parser("audit-integrity", help="只读核查项目、任务、节点及关系完整性")
    integrity.add_argument("--pretty", action="store_true", help="兼容格式选项；审计默认已输出多行JSON")
    duplicates = sub.add_parser("audit-duplicates", help="只读找出同一事项在多个项目重复记录、会让周报月报重复的节点对")
    duplicates.add_argument("--since-days", type=int, default=90, help="只看最近 N 天发生的记录，默认 90")
    duplicates.add_argument("--start", help="起始日期 YYYY-MM-DD（与 --end 一起用时忽略 --since-days）")
    duplicates.add_argument("--end", help="结束日期 YYYY-MM-DD")
    duplicates.add_argument("--include-hidden", action="store_true", help="同时检查不进工作视图的隐藏项目")
    duplicates.add_argument("--pretty", action="store_true", help="兼容格式选项；审计默认已输出多行JSON")
    structure = sub.add_parser("audit-structure", help="只读检查项目路径、分类、重复占用及疑似未关联文件")
    structure.add_argument("--pretty", action="store_true", help="兼容格式选项；审计默认已输出多行JSON")
    repair = sub.add_parser("repair-integrity", help="备份并修复重复ID、断链和派生字段")
    repair.add_argument("--views-only", action="store_true", help="仅刷新派生视图，不修改工作节点、任务或业务状态")
    sub.add_parser("revise-overview-json", help="按哈希核对并备份后精确修订项目总览")
    sub.add_parser("save-review-json", help="验证来源后保存周报整理稿，不导出Excel")
    add = sub.add_parser("add-project", help="新增项目")
    add.add_argument("--name", required=True)
    add.add_argument("--major-work", default="", help="周报主要工作；省略时按领域自动填写")
    add.add_argument("--key-point", default="", help="周报关键点；省略时按领域自动填写")
    add.add_argument("--status", default="进行中")
    add.add_argument("--overview-path", default="")
    add.add_argument("--work-domain", choices=WORK_DOMAINS, default="", help="显式指定领域，优先于名称推断")
    add.add_argument("--work-category", default="", help="显式指定分类，创建时据此派生默认目录")
    add.add_argument("--work-type", choices=("项目", "持续工作", "单次事项"), default="")
    add.add_argument("--project-mode", choices=("bounded", "ongoing"), default="")
    setup_experience = sub.add_parser("setup-project-experience", help="为项目建立流程、问题、产出和复盘目录")
    setup_experience.add_argument("--project", required=True)
    setup_experience.add_argument("--source-root", default="")
    index_materials = sub.add_parser("index-project-materials", help="生成项目资料、课件与视频的可搜索索引")
    index_materials.add_argument("--project", required=True)
    index_materials.add_argument("--source-root", required=True)
    index_materials.add_argument("--exclude", action="append", default=None,
                                 help="不索引的子目录（相对来源目录的通配符，可重复，如 outputs、obs拉取_*）；传入即整体替换并保存到项目经验索引，省略则沿用已保存规则")
    index_materials.add_argument("--clear-excludes", action="store_true", help="清空已保存的项目排除规则（隐藏目录始终跳过）")
    audit_materials = sub.add_parser("audit-project-materials", help="核查资料索引的漏录、重复和识别错误")
    audit_materials.add_argument("--project", required=True)
    audit_materials.add_argument("--source-root", required=True)
    audit_materials.add_argument("--write-report", action="store_true", help="将核查结果写入项目产出页")
    record_intent = sub.add_parser("record-intent-json", help="从标准输入读取AI判断后的记录意图；写前预检，命中需确认时不写入")
    record_intent.add_argument("--dry-run", action="store_true", help="只做预检并给出将写入的项目、任务和节点，不写文件")
    undo = sub.add_parser("undo", help="排除误归档节点（自动取哈希，保留审计历史）")
    undo_target = undo.add_mutually_exclusive_group(required=True)
    undo_target.add_argument("--node-id")
    undo_target.add_argument("--last", action="store_true", help="最近 24 小时内最新录入的有效节点")
    undo.add_argument("--source", default="", help="与 --last 合用：只看指定来源工具写入的节点")
    undo.add_argument("--reason", required=True)
    undo.add_argument("--dry-run", action="store_true", help="只显示将排除的节点，不写入")
    dashboard_cmd = sub.add_parser("dashboard", help="导出看板 JSON 和静态 HTML（写到 Vault 之外）")
    dashboard_cmd.add_argument("--output-dir", default="")
    retro_cmd = sub.add_parser("retro", help="只读汇总一条工作线的证据，生成方法候选草稿")
    retro_cmd.add_argument("--project", required=True)
    retro_cmd.add_argument("--lane", default="")
    retro_cmd.add_argument("--task-id", default="")
    retro_cmd.add_argument("--since", default="", help="YYYY-MM-DD")
    retro_cmd.add_argument("--limit", type=_positive_int, default=30, help="时间线只保留最近 N 条（默认 30）")
    retro_cmd.add_argument("--summary-chars", type=_positive_int, default=120)
    schema = sub.add_parser("schema", help="输出 *-json 命令的输入 JSON Schema 和最小样例")
    schema.add_argument("--command", dest="target", choices=sorted(SCHEMAS), required=True)
    sub.add_parser("revise-node-json", help="从标准输入修订已有节点并保留历史关系")
    sub.add_parser("record-issue-json", help="从标准输入读取问题与决策记录")
    sub.add_parser("resolve-issue-json", help="从标准输入更新问题卡的决策、结果或状态")
    method = sub.add_parser("method", help="方法论：读取、列候选、提交候选、确认、修订、刷新索引")
    method.add_argument("--action", choices=METHOD_ACTIONS, default="read",
                        help="read 读取正式方法（默认）；list 列候选；propose/revise 从标准输入读 JSON；confirm 确认候选；refresh-index 刷新索引")
    method.add_argument("--method-id", default="")
    method.add_argument("--project", default="")
    method.add_argument("--candidate-id", default="")
    method.add_argument("--expected-hash", default="")
    sub.add_parser("record-workflow-json", help="从标准输入写入非业务工作机制资产")
    close_project = sub.add_parser("close-project", help="生成项目复盘并结项")
    close_project.add_argument("--project", required=True)
    close_project.add_argument("--summary", default="")
    close_project.add_argument("--allow-open", action="store_true")
    update_project = sub.add_parser("update-project", help="更新项目状态、分类或别名")
    update_project.add_argument("--project", required=True)
    update_project.add_argument("--name")
    update_project.add_argument("--status")
    update_project.add_argument("--major-work")
    update_project.add_argument("--key-point")
    update_project.add_argument("--work-domain")
    update_project.add_argument("--work-category")
    update_project.add_argument("--work-type")
    update_project.add_argument("--project-mode")
    update_project.add_argument("--overview-path")
    update_project.add_argument("--display-in-views", choices=("true", "false"))
    update_project.add_argument("--summary-scope", choices=("主线", "全部"),
                                help="项目摘要取值范围：主线（默认，支线不顶掉摘要）或全部节点")
    update_project.add_argument("--view-tag", action="append", default=[], help="全量替换标签集合；重复传入所有需保留的标签")
    update_project.add_argument("--add-alias", action="append", default=[])
    move_project = sub.add_parser("move-project", help="只读预览单项目目录搬移及引用变更，不直接执行")
    move_project.add_argument("--project", required=True)
    move_project.add_argument("--to-category", required=True)
    move_project.add_argument("--to-domain", choices=WORK_DOMAINS, default="")
    move_project.add_argument("--to-directory", default="", help="可选：所选领域内独立项目目录的Vault相对路径")
    move_project.add_argument("--dry-run", action="store_true", help="兼容选项：本命令始终只读预览")
    rename_project = sub.add_parser("rename-project", help="只读预览项目改名、台账/任务目录整理及旧关系图备份")
    rename_project.add_argument("--project", required=True)
    rename_project.add_argument("--name", required=True)
    rename_project.add_argument("--dry-run", action="store_true", help="兼容选项：本命令始终只读预览")
    apply_maintenance = sub.add_parser("apply-project-maintenance", help="按已审阅计划及完整哈希执行维护，失败自动恢复")
    apply_maintenance.add_argument("--plan-file", required=True)
    apply_maintenance.add_argument("--expected-plan-hash", required=True)
    recover = sub.add_parser("recover-project-maintenance", help="检查维护事务恢复条件；仅--execute执行恢复")
    recover.add_argument("--plan-hash", required=True)
    recover.add_argument("--execute", action="store_true")
    merge_projects = sub.add_parser("merge-projects", help="将重复项目合并到一个正式项目")
    merge_projects.add_argument("--canonical", required=True)
    merge_projects.add_argument("--duplicate", action="append", required=True)
    merge_tasks = sub.add_parser("merge-tasks", help="将同项目内的重复任务合并到一个正式任务")
    merge_tasks.add_argument("--canonical-task", required=True)
    merge_tasks.add_argument("--duplicate-task", action="append", required=True)
    move_task = sub.add_parser("move-task", help="将误分类任务及其工作节点迁移到正确项目")
    move_task.add_argument("--task-id", required=True)
    move_task.add_argument("--target-project", required=True)
    update_task = sub.add_parser("task-update", help="更新任务状态或名称")
    update_task.add_argument("--task-id", required=True)
    update_task.add_argument("--status")
    update_task.add_argument("--title")
    update_task.add_argument("--related-path")
    update_task.add_argument("--description")
    update_task.add_argument("--track-type", choices=("主线", "支线", "子任务"))
    update_task.add_argument("--lane-name")
    update_task.add_argument("--primary-task-id",
                             help="把本任务关联为另一项目中主事项的引用：进展与状态以主事项为准，本侧新记录自动只留档")
    update_task.add_argument("--unlink-primary", action="store_true", help="解除与主事项的关联，恢复独立维护")
    preview = sub.add_parser("preview", help="生成周报预览JSON")
    preview.add_argument("--start")
    preview.add_argument("--end")
    preview.add_argument("--raw", action="store_true", help="返回完整候选事项及来源，不复用已核验整理稿")
    preview.add_argument("--draft-review", action="store_true", help="输出已关联来源的整理稿草稿（不保存）；改写后用 save-review-json 或 export --review-file")
    export = sub.add_parser("export", help="生成并验证周报Excel")
    export.add_argument("--start")
    export.add_argument("--end")
    export.add_argument("--output-dir", default="")
    export.add_argument("--review-file", default="", help="带来源关联及预览指纹的内容整理JSON")
    # Help shows the daily commands only; the rest stay callable (see the skill's reference docs).
    sub._choices_actions = [action for action in sub._choices_actions if action.dest in DAILY_COMMANDS]
    sub.metavar = "{" + ",".join(DAILY_COMMANDS) + "}"
    parser.epilog = "以上为日常命令；维护、经验类命令见 Skill 的 references/maintenance.md、experience.md。"
    for command_parser in sub.choices.values():
        command_parser.add_argument(
            "--timing", action="store_true",
            help="在JSON结果中增加锁等待、节点加载和派生刷新耗时；默认不输出",
        )
    return parser


def main(argv: list[str] | None = None) -> int:
    global _TIMING_CONTEXT, _COMMAND_STORE
    command_started = time.perf_counter()
    settings = load_settings()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    first = next((item for item in raw_argv if not item.startswith("-")), "")
    if first in RETIRED_COMMANDS:
        # Reject before parsing, store initialization or schema migration can write files.
        print(json.dumps({"ok": False, "error": RETIRED_COMMANDS[first]}, ensure_ascii=False))
        return 2
    args = build_parser().parse_args(argv)
    if args.command in RETIRED_COMMANDS:
        # Reject before store initialization or schema migration can write files.
        print(json.dumps({"ok": False, "error": RETIRED_COMMANDS[args.command]}, ensure_ascii=False))
        return 2
    if args.command in {"move-project", "rename-project", "apply-project-maintenance", "recover-project-maintenance"}:
        # Maintenance owns its lock, snapshot and transaction. Never migrate or
        # initialize business files before validating the reviewed plan.
        from worklog_maintenance import plan_maintenance, apply_maintenance, recover_maintenance
        _TIMING_CONTEXT = None
        _COMMAND_STORE = None
        maintenance_store = WorklogStore(settings["vault_root"], read_only=True, backups_dir=settings.get("backups_dir"))
        try:
            if args.command == "move-project":
                result = plan_maintenance(maintenance_store, {"operation": "move", "project": args.project,
                    "to_domain": args.to_domain, "to_category": args.to_category, "to_directory": args.to_directory})
                return emit({"ok": True, "plan": result})
            if args.command == "rename-project":
                return emit({"ok": True, "plan": plan_maintenance(maintenance_store,
                    {"operation": "rename", "project": args.project, "name": args.name})})
            if args.command == "apply-project-maintenance":
                payload = json.loads(Path(args.plan_file).read_text(encoding="utf-8"))
                return emit({"ok": True, "result": apply_maintenance(maintenance_store,
                    payload.get("plan", payload), args.expected_plan_hash)})
            return emit({"ok": True, "result": recover_maintenance(maintenance_store, args.plan_hash, execute=args.execute)})
        except (WorklogError, OSError, ValueError) as exc:
            return emit({"ok": False, "error": str(exc)}, 2)
    read_only = command_is_read_only(args)
    store = WorklogStore(
        settings["vault_root"], read_only=read_only,
        node_index_path=settings.get("node_index_path"),
        entity_index_path=settings.get("entity_index_path"),
        backups_dir=settings.get("backups_dir"),
    )
    store.enable_timing(args.timing)
    _COMMAND_STORE = store
    _TIMING_CONTEXT = {"started": command_started, "store": store} if args.timing else None
    process_lock = None
    snapshot_scope = store.node_snapshot_scope()
    try:
        snapshot_scope.__enter__()
        if not read_only:
            process_lock = store.mutation_lock()
            process_lock.__enter__()
        with store.timed_stage("migration_check"):
            migration = {"migrated": False, "reason": "read-only"} if read_only else store.migrate_schema_v6()
        if args.command == "projects":
            updates = None
            if args.compact:
                window = args.since_days if args.since_days is not None else TASK_UPDATE_DEFAULT_DAYS
                updates = recent_task_updates(
                    store.list_tasks(), store.list_nodes(), since=date.today() - timedelta(days=window),
                    summary_chars=min(args.summary_chars or 120, 120),
                )
            projects, meta = select_projects(
                store.list_projects(), statuses=args.status, since_days=args.since_days,
                visible_only=not args.include_hidden, sort_by=args.sort_by, limit=args.limit,
                compact=args.compact, summary_chars=args.summary_chars, task_updates=updates,
            )
            return emit({"ok": True, "meta": meta, "projects": projects}, compact=compact_json_output(args))
        if args.command == "changes":
            since = date.today() - timedelta(days=args.since_days)
            rows = list_changes(store.list_projects(), store.list_tasks(), store.list_nodes(), since=since,
                                summary_chars=args.summary_chars, include_hidden=args.include_hidden)
            return emit({"ok": True, "since": since.isoformat(), "count": len(rows), "changes": rows},
                        compact=not args.pretty)
        if args.command == "brief":
            all_nodes = store.list_nodes()
            review_count = sum(1 for node in all_nodes if node.get("review_state") == "待确认")
            brief_result = build_brief(
                store.list_projects(), store.list_tasks(), since_days=args.since_days,
                summary_chars=args.summary_chars, review_count=review_count,
                nodes=all_nodes, issues=store.list_issues(),
            )
            return emit({"ok": True, "brief": brief_result}, compact=not args.pretty)
        if args.command == "context":
            overview_limit = args.max_chars if args.full and args.max_chars else FULL_CONTEXT_MAX_CHARS
            with store.timed_stage("command_context"):
                context_result = store.project_context(args.project, args.recent, overview_limit)
            # Same select_pitfalls output in compact and --full modes; --full keeps the raw issues too.
            own_pitfalls, own_more = select_pitfalls(context_result.get("issues", []))
            related, related_more = store.related_pitfalls(context_result["project"])
            methods, methods_more = store.related_methods(context_result["project"])
            if methods:
                context_result["related_methods"] = methods
            if methods_more:
                context_result["related_methods_more"] = methods_more
            if args.full:
                context_result["pitfalls"] = own_pitfalls
                if own_more:
                    context_result["pitfalls_more"] = own_more
                if related:
                    context_result["related_pitfalls"] = related
                if related_more:
                    context_result["related_pitfalls_more"] = related_more
                return emit({"ok": True, "context": context_result}, compact=compact_json_output(args))
            if related:
                context_result["related_pitfalls"] = related
            if related_more:
                context_result["related_pitfalls_more"] = related_more
            context_result = fit_compact_context(
                compact_project_context(context_result),
                CONTEXT_MAX_CHARS if args.max_chars is None else args.max_chars,
            )
            return emit({"ok": True, "context": context_result}, compact=not args.pretty)
        if args.command == "tasks":
            return emit({"ok": True, "tasks": store.tasks_with_current_progress(store.list_tasks(args.project, args.status))})
        if args.command == "search":
            search_limit = max(args.limit * 5, 100) if args.business_only else args.limit
            exclude = [] if args.scope != "default" else list(settings.get("search_exclude", []))
            if args.scope == "personal":
                results = store.search(args.query, args.limit, include_entities=False,
                                       only_prefixes=settings.get("personal_prefixes", ["个人/"]))
            else:
                results = store.search(args.query, search_limit, exclude_prefixes=exclude,
                                       include_pages=not args.business_only)
            if args.business_only:
                results = [item for item in results if item.get("kind") in {"project", "task", "node", "issue"}][:args.limit]
            return emit({"ok": True, "meta": {"scope": args.scope, "excluded_prefixes": exclude,
                                              "returned": len(results)}, "results": results})
        if args.command == "graph":
            project = store.get_project(args.project)
            if not project:
                raise WorklogError(f"项目未登记：{args.project}")
            return emit({"ok": True, "graph": store.project_graph(project["project_id"])})
        if args.command == "node":
            node = store.get_node(args.node_id)
            if not node:
                raise WorklogError(f"节点不存在：{args.node_id}")
            return emit({"ok": True, "node": node})
        if args.command == "audit-integrity":
            with store.timed_stage("command_audit_integrity"):
                audit = store.audit_integrity()
            return emit({"ok": audit["ok"], "audit": audit}, 0 if audit["ok"] else 2)
        if args.command == "audit-duplicates":
            from worklog_crossdup import cross_project_pairs
            end_day = date.fromisoformat(args.end) if args.end else date.today()
            start_day = date.fromisoformat(args.start) if args.start else end_day - timedelta(days=max(args.since_days, 1))
            visible = {item["project_id"] for item in store.list_projects()
                       if args.include_hidden or item.get("display_in_views", True) is not False}
            nodes = [item for item in store.list_nodes(effective_only=False)
                     if item.get("project_id") in visible
                     and start_day.isoformat() <= str(item.get("occurred_at") or "")[:10] <= end_day.isoformat()]
            pairs = cross_project_pairs(nodes, store.list_tasks())
            return emit({"ok": True, "range": {"start": start_day.isoformat(), "end": end_day.isoformat()},
                         "pair_count": len(pairs), "pairs": pairs,
                         "hint": "逐对核对：同一事项只保留主记录（另一条 revise-node-json 设只留档），"
                                 "并用 task-update --primary-task-id 关联两个任务；确属不同事项的不处理。"})
        if args.command == "audit-structure":
            with store.timed_stage("command_audit_structure"):
                audit = store.audit_structure()
            return emit({"ok": audit["ok"], "audit": audit}, 0 if audit["ok"] else 2)
        if args.command == "repair-integrity":
            result = store.repair_integrity(views_only=args.views_only)
            return emit({"ok": result["audit"]["ok"], "result": result}, 0 if result["audit"]["ok"] else 2)
        if args.command == "revise-overview-json":
            payload = json.load(sys.stdin)
            result = store.revise_overview(payload.get("project", ""), payload.get("expected_hash", ""), payload.get("replacements", []), payload.get("reason", ""))
            return emit({"ok": True, "result": result})
        if args.command == "save-review-json":
            from reporting import build_report_preview
            from report_content import apply_review
            from worklog_core import _atomic_write
            payload = json.load(sys.stdin)
            period = payload.get("range", {})
            report = build_report_preview(store, period.get("start"), period.get("end"), use_review=False)
            reviewed = apply_review(report, payload)
            destination = store.drafts_dir / f"{report['range']['start']}_{report['range']['end']}.content-review.json"
            if destination.exists():
                import shutil
                backup = store.backups_dir / f"review-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.json"
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(destination, backup)
            _atomic_write(destination, json.dumps(payload, ensure_ascii=False, indent=2))
            return emit({"ok": True, "path": str(destination), "report": reviewed})
        if args.command == "add-project":
            project = store.create_project(
                name=args.name, major_work=args.major_work, key_point=args.key_point,
                status=args.status, overview_path=args.overview_path, create_overview=True,
                work_domain=args.work_domain, work_category=args.work_category,
                work_type=args.work_type, project_mode=args.project_mode,
            )
            related, related_more = store.related_pitfalls(project)
            methods, methods_more = store.related_methods(project)
            return emit({"ok": True, "project": project,
                         **({"related_pitfalls": related} if related else {}),
                         **({"related_pitfalls_more": related_more} if related_more else {}),
                         **({"related_methods": methods} if methods else {}),
                         **({"related_methods_more": methods_more} if methods_more else {})})
        if args.command == "setup-project-experience":
            return emit({"ok": True, "experience": store.initialize_project_experience(args.project, args.source_root)})
        if args.command == "index-project-materials":
            excludes = [] if args.clear_excludes else args.exclude
            return emit({"ok": True, "index": store.build_material_index(args.project, args.source_root, excludes)})
        if args.command == "audit-project-materials":
            audit = store.audit_material_index(args.project, args.source_root, write_report=args.write_report)
            return emit({"ok": audit["ok"], "audit": audit}, 0 if audit["ok"] else 2)
        if args.command == "dashboard":
            from worklog_dashboard import export_dashboard
            output_dir = args.output_dir or settings.get("dashboard_dir") or str(Path(__file__).resolve().parent / "runtime" / "dashboard")
            return emit({"ok": True, **export_dashboard(store, output_dir)})
        if args.command == "retro":
            from worklog_retro import build_retro
            return emit({"ok": True, "retro": build_retro(store, args.project, lane=args.lane, task_id=args.task_id, since=args.since,
                                                          limit=args.limit, summary_chars=args.summary_chars)})
        if args.command == "schema":
            return emit({"ok": True, "command": args.target, **SCHEMAS[args.target]})
        if args.command == "record-intent-json":
            payload = json.load(sys.stdin)
            items = payload if isinstance(payload, list) else (payload.get("items") if isinstance(payload.get("items"), list) else None)
            if items is not None:
                return run_intent_batch(store, items, dry_run=args.dry_run)
            require_tool_source([payload])
            project_ref = str(payload.get("project_id") or payload.get("project") or "").strip()
            project = store.get_project(project_ref) if project_ref else None
            visibility_warnings = intent_warnings(project)
            findings = classify_intent(
                payload, project=project,
                nodes=store.list_nodes(effective_only=False), projects=store.list_projects(),
                tasks=store.list_tasks(),
            )
            blocking = unacknowledged(findings, payload)
            if args.dry_run:
                return emit({"ok": True, "dry_run": True, "plan": plan_intent(store, payload),
                             "findings": findings, "needs_confirmation": bool(blocking),
                             **({"warnings": visibility_warnings} if visibility_warnings else {})})
            if blocking:
                return emit({
                    "ok": False, "needs_confirmation": True, "findings": blocking,
                    **({"warnings": visibility_warnings} if visibility_warnings else {}),
                    "error": "预检未通过，未写入。向用户说明后，如确认仍要记录，在原 JSON 中加入 "
                             "acknowledged_flags（列出确认放行的 code）重新提交。",
                }, NEEDS_CONFIRMATION_EXIT)
            with store.timed_stage("command_record_intent"):
                result = store.record_intent(payload)
            return emit({"ok": True, "result": result,
                         **({"warnings": visibility_warnings} if visibility_warnings else {}),
                         **({"acknowledged_findings": findings} if findings else {})})
        if args.command == "undo":
            if args.node_id:
                node = store.get_node(args.node_id)
                if not node:
                    raise WorklogError(f"节点不存在：{args.node_id}")
            else:
                cutoff = datetime.now() - UNDO_WINDOW
                candidates = [
                    item for item in store.list_nodes()
                    if (not args.source or item.get("source") == args.source)
                    and str(item.get("created_at") or "") >= cutoff.isoformat(timespec="seconds")
                ]
                if not candidates:
                    raise WorklogError("最近 24 小时内没有可撤销的有效节点；请用 --node-id 指定")
                latest = max(str(item.get("created_at") or "") for item in candidates)
                tied = [item for item in candidates if str(item.get("created_at") or "") == latest]
                if len(tied) > 1:
                    choices = "；".join(f"{item['node_id']}（{str(item.get('summary') or '')[:30]}）" for item in tied)
                    raise WorklogError(f"有 {len(tied)} 条节点录入时间相同（{latest}），无法确定最新一条；请用 --node-id 指定：{choices}")
                node = tied[0]
            if node.get("excluded"):
                raise WorklogError(f"节点已被排除：{node['node_id']}")
            summary = {key: node.get(key) for key in ("node_id", "project_name", "task_id", "occurred_at", "created_at", "source", "summary")}
            if args.dry_run:
                return emit({"ok": True, "dry_run": True, "node": summary})
            with store.timed_stage("command_exclude_node"):
                result = store.exclude_node(node["node_id"], node["hash"], args.reason)
            return emit({"ok": True, "node": summary, "result": result})
        if args.command == "revise-node-json":
            payload = json.load(sys.stdin)
            node_id = str(payload.get("node_id") or "").strip()
            expected_hash = str(payload.get("expected_hash") or "").strip()
            changes = payload.get("changes") or {
                key: value for key, value in payload.items()
                if key not in {"node_id", "expected_hash"}
            }
            if not node_id or not expected_hash:
                raise WorklogError("revise-node-json需要node_id和expected_hash")
            return emit({"ok": True, "node": store.revise_node(node_id, changes, expected_hash)})
        if args.command == "record-issue-json":
            return emit({"ok": True, "issue": store.record_issue(json.load(sys.stdin))})
        if args.command == "resolve-issue-json":
            payload = json.load(sys.stdin)
            return emit({"ok": True, "issue": store.resolve_issue(str(payload.get("issue_id") or ""), payload)})
        if args.command == "method":
            return emit({"ok": True, **run_method_action(store, args)})
        if args.command == "record-workflow-json":
            from workflow_assets import record_workflow_asset
            return emit({"ok": True, "workflow": record_workflow_asset(store, json.load(sys.stdin))})
        if args.command == "close-project":
            return emit({"ok": True, "result": store.close_project(args.project, allow_open=args.allow_open, summary=args.summary)})
        if args.command == "update-project":
            project = store.get_project(args.project)
            if not project:
                raise WorklogError(f"项目未登记：{args.project}")
            aliases = sorted({*(project.get("aliases") or []), *args.add_alias})
            changes = {
                key: value for key, value in {
                    "name": args.name, "project_status": args.status, "major_work": args.major_work, "key_point": args.key_point,
                    "work_domain": args.work_domain, "work_category": args.work_category,
                    "work_type": args.work_type, "project_mode": args.project_mode,
                    "overview_path": args.overview_path, "summary_scope": args.summary_scope,
                }.items() if value is not None
            }
            if args.display_in_views is not None:
                changes["display_in_views"] = args.display_in_views == "true"
            if args.add_alias:
                changes["aliases"] = aliases
            if args.view_tag:
                changes["view_tags"] = sorted(set(args.view_tag))
            return emit({"ok": True, "project": store.update_project(project["project_id"], changes)})
        if args.command == "merge-projects":
            return emit({"ok": True, "project": store.merge_projects(args.canonical, args.duplicate)})
        if args.command == "merge-tasks":
            return emit({"ok": True, "task": store.merge_tasks(args.canonical_task, args.duplicate_task)})
        if args.command == "move-task":
            return emit({"ok": True, "task": store.move_task(args.task_id, args.target_project)})
        if args.command == "task-update":
            changes = {
                key: value for key, value in {
                    "status": args.status, "title": args.title, "related_path": args.related_path,
                    "description": args.description, "track_type": args.track_type,
                    "lane_name": args.lane_name,
                }.items() if value is not None
            }
            if args.primary_task_id and args.unlink_primary:
                raise WorklogError("--primary-task-id 与 --unlink-primary 不能同时使用")
            if args.unlink_primary:
                store.unlink_task(args.task_id)
            if args.primary_task_id:
                store.link_task(args.task_id, args.primary_task_id)
            task = store.update_task(args.task_id, changes) if changes else store.get_task(args.task_id)
            store.write_work_panorama_pages()
            return emit({"ok": True, "task": task})
        if args.command == "preview":
            from reporting import build_report_preview
            if args.draft_review:
                from report_draft import build_review_draft
                report = build_report_preview(store, args.start, args.end, use_review=False)
                return emit({"ok": True, "draft": build_review_draft(report, store)})
            return emit({"ok": True, "report": build_report_preview(store, args.start, args.end, use_review=not args.raw)})
        if args.command == "export":
            from reporting import build_report_preview
            from weekly_export import (
                export_weekly_report,
                prepare_weekly_report_items,
                verify_weekly_report,
            )
            report = build_report_preview(store, args.start, args.end)
            review = json.loads(Path(args.review_file).read_text(encoding="utf-8")) if args.review_file else None
            from report_draft import pair_key, unresolved_cross_project_pairs
            unresolved = unresolved_cross_project_pairs(report, review or report.get("review"))
            if unresolved:
                return emit({
                    "ok": False, "needs_confirmation": True,
                    "cross_project_duplicates": [{"pair": pair_key([n["node_id"] for n in item["nodes"]]),
                                                  "projects": [n["project_name"] for n in item["nodes"]],
                                                  "summaries": [n["summary"] for n in item["nodes"]],
                                                  "shared_ids": item["shared_ids"]} for item in unresolved],
                    "error": "整理稿把疑似同一事项在两个项目各写了一次。只保留主记录那条（另一条放 omitted_sources 并写理由），"
                             "或确属不同事项时在整理稿 kept_cross_project_pairs 中按 pair 写明理由后重新导出。",
                }, NEEDS_CONFIRMATION_EXIT)
            output = export_weekly_report(
                store,
                template_path=settings.get("template_path"),
                export_dir=args.output_dir or settings["export_dir"],
                start=args.start,
                end=args.end,
                current_items=report["current_items"],
                plan_items=report["plan_items"],
                review=review,
                source_digest=report["source_digest"],
            )
            verified = json.loads(output.with_suffix(".verification.json").read_text(encoding="utf-8"))
            return emit({
                "ok": True,
                "output": str(output),
                "range": report["range"],
                "current_items": len(verified["current_items"]),
                "plan_items": len(verified["plan_items"]),
                "verification": verified["verification"],
            })
    except WorklogError as exc:
        return emit({"ok": False, "error": str(exc)}, 2)
    finally:
        store.flush_node_index()
        store.flush_entity_index()
        if process_lock is not None:
            process_lock.__exit__(None, None, None)
        snapshot_scope.__exit__(None, None, None)
        _TIMING_CONTEXT = None
        _COMMAND_STORE = None
    return emit({"ok": False, "error": "未知命令"}, 2)


if __name__ == "__main__":
    raise SystemExit(main())
